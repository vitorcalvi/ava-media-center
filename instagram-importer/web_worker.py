"""One bounded, restartable downloader. No library, database or Docker access."""

import argparse
import os
from pathlib import Path
import signal
import sys
import threading

# Also works with the production Python -I entry point.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import importer
from job_store import FINAL_DOWNLOAD, JobStore, atomic_record, counts, file_lock, now


def failure_code(report):
    # Translate controlled importer errors into fixed public text. Never send
    # arbitrary exception strings, signed CDN URLs, paths or source responses.
    errors = " ".join(str(error.get("error", "")) for error in report.get("errors", []) if isinstance(error, dict)).lower()
    if "429" in errors or "toomanyrequests" in errors:
        return "throttled"
    if any(word in errors for word in ("401", "403", "login", "private", "anonymously")):
        return "login_required"
    if any(word in errors for word in ("limit", "budget", "disk space", "maximum", "oversized", "byte count")):
        return "safety_limit"
    if any(word in errors for word in ("checksum", "probe", "decode", "verification", "signature")):
        return "verification_failed"
    return "incomplete"


def process_job(jobs, state_dir, job, stop=None):
    job_id, attempt = job["id"], job["attempt"]

    def cancelled():
        if stop is not None and stop.is_set():
            return True
        current = jobs.read("control", job_id)
        return (not current or current.get("attempt") != attempt
                or current.get("cancel_requested") or current.get("action") != "download")

    def progress(report):
        jobs.write("progress", job_id, {"attempt": attempt, "status": "downloading",
                                       "counts": counts(report)})

    if job.get("cancel_requested"):
        jobs.write("progress", job_id, {"attempt": attempt, "status": "cancelled"})
        return
    try:
        progress({})
        report = importer.stage_job(Path(state_dir), job_id, job["url"], progress=progress,
                                    cancelled=cancelled, resume=True)
        if stop is not None and stop.is_set() and not jobs.read("control", job_id).get("cancel_requested"):
            # A service restart is not a user cancellation: leave the durable
            # checkpoint resumable automatically by the next elected worker.
            status, code = "downloading", "worker_unavailable"
        elif report.get("cancelled") or cancelled():
            status, code = "cancelled", "cancelled"
        elif report.get("publishable"):
            status, code = "ready_to_publish", "ready_to_publish"
        elif report.get("empty"):
            status, code = "empty", "empty"
        else:
            status, code = "incomplete", failure_code(report)
        jobs.write("progress", job_id, {"attempt": attempt, "status": status,
                                       "message_code": code, "counts": counts(report)})
    except Exception:
        # A failed worker is never represented as a complete batch; the manifest
        # remains private and a new explicit resume is required.
        jobs.write("progress", job_id, {"attempt": attempt, "status": "failed", "message_code": "failed"})


def run_once(jobs, state_dir, stop=None):
    for job in jobs.requests():
        if stop is not None and stop.is_set():
            return False
        if job.get("action") != "download":
            continue
        progress = jobs.read("progress", job["id"]) or {}
        if progress.get("attempt") == job["attempt"] and progress.get("status") in FINAL_DOWNLOAD:
            continue
        process_job(jobs, state_dir, job, stop)
        return True
    return False


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Process at most one saved job, then exit")
    args = parser.parse_args(argv)
    os.umask(0o027)
    jobs = JobStore(os.getenv("AVA_IMPORT_JOBS", "/jobs"))
    state = Path(os.getenv("STATE_DIR", "/state"))
    stop = threading.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: stop.set())
    with file_lock(jobs.root / "progress" / ".worker.lock", create=True, blocking=False):
        while not stop.is_set():
            atomic_record(jobs.root / "progress" / "heartbeat.json", {"updated_at": now()})
            worked = run_once(jobs, state, stop)
            if args.once:
                break
            if not worked:
                stop.wait(1)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        print("Instagram downloader unavailable; check service configuration and directory permissions.", file=sys.stderr)
        raise SystemExit(2) from None
