"""Network-disabled publisher and scanner coordinator for saved Instagram jobs."""

import argparse
import hashlib
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import threading

from . import create_app, db, logger, util
from .instagram_jobs import destination, importer_modules, store
from .instagram_privacy import indexing_lock, reservation, reserve
from .models import User, Video


class CancelledBeforeCopy(RuntimeError):
    pass


class MediaConflict(RuntimeError):
    pass


def run_scan(folder_name):
    """Use Fireshare's real scanner, with bounded runtime and no log disclosure."""
    process = subprocess.Popen(
        [sys.executable, "-m", "fireshare.cli", "scan-videos", "--root=" + folder_name],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
    )
    try:
        if process.wait(timeout=600) != 0:
            raise RuntimeError("Fireshare indexing failed")
    except BaseException:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        raise


def _check_files(plan, target_fd):
    if not isinstance(plan, list) or not plan:
        raise ValueError("Missing copy checkpoint")
    for item in plan:
        name = item["filename"]
        if not isinstance(name, str) or Path(name).name != name or "\\" in name or not name.endswith(".mp4"):
            raise ValueError("Invalid copy checkpoint")
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=target_fd)
        with os.fdopen(fd, "rb") as stream:
            if (not stat.S_ISREG(os.fstat(stream.fileno()).st_mode)
                    or hashlib.file_digest(stream, "sha256").hexdigest() != item["sha256"]):
                raise ValueError("Copied media changed")


def _confirm_records(plan, folder):
    db.session.remove()
    confirmed = 0
    for item in plan:
        records = Video.query.filter_by(video_id=item["video_id"]).all()
        if (len(records) != 1 or records[0].path != folder.path + "/" + item["filename"]
                or records[0].folder_id != folder.id or not records[0].available
                or records[0].info is None or records[0].info.private is not True):
            raise RuntimeError("Scanner has not confirmed the selected folder and visibility")
        confirmed += 1
    return confirmed


def process_job(jobs, state_dir, job, scan=None):
    """Complete one eligible job; restart checkpoints never imply success."""
    importer, _, shared = importer_modules()
    job_id = job["id"]
    progress = jobs.read("progress", job_id) or {}
    previous = jobs.read("results", job_id) or {}
    # Retry indexing must keep the durable copy plan through every checkpoint,
    # including a crash immediately after the initial status write or a folder
    # that becomes unavailable before destination() can open it. Staging may
    # already have been removed, so this is the only no-download recovery plan.
    copied_files = (previous.get("files", []) if job.get("action") == "index"
                    and previous.get("attempt") == job["attempt"] else [])
    result = {"attempt": job["attempt"], "index_attempt": job.get("index_attempt", 0),
              "counts": shared.counts(progress), "files": copied_files}
    copying_started = False

    def save(status, message_code=None):
        result.update(status=status, message_code=message_code or status)
        jobs.write("results", job_id, result)

    def permitted():
        latest = jobs.read("control", job_id)
        if (not latest or latest.get("attempt") != job["attempt"]
                or latest.get("index_attempt", 0) != job.get("index_attempt", 0)
                or latest.get("cancel_requested")):
            raise CancelledBeforeCopy
        if latest.get("permission_confirmed") is not True:
            raise MediaConflict

    try:
        with jobs.lock(job_id):
            permitted()
            user = db.session.get(User, job["requested_by"])
            if user is None or not user.admin or user.disabled:
                raise MediaConflict
            save("indexing" if job.get("action") == "index" else "verifying")
        with destination(job["folder_id"], job["folder_uuid"]) as (folder, target, target_fd):
            if job.get("action") == "index":
                # The copy plan was retained before any status write. This path
                # deliberately never opens the source/downloader.
                copying_started = True
                save("indexing")
            else:
                def before_copy(planned):
                    nonlocal copying_started
                    with jobs.lock(job_id):
                        permitted()
                        # Reopen by the trusted model, then compare inode identity.
                        with destination(folder.id, job["folder_uuid"]) as (_, __, fresh_fd):
                            fresh, pinned = os.fstat(fresh_fd), os.fstat(target_fd)
                            if (fresh.st_dev, fresh.st_ino) != (pinned.st_dev, pinned.st_ino):
                                raise MediaConflict
                        db.session.remove()
                        plan, ids = [], set()
                        for item in planned:
                            video_id = util.video_id(Path(item["source_path"]))
                            if video_id in ids:
                                raise MediaConflict
                            ids.add(video_id)
                            path = folder.path + "/" + item["filename"]
                            existing = Video.query.filter_by(video_id=video_id).all()
                            if len(existing) > 1 or any(
                                    row.path != path or row.folder_id != folder.id
                                    or (row.info is None and reservation(path, video_id) is None)
                                    or (row.info is not None and row.info.private is not True) for row in existing):
                                # Fireshare identifies media by a prefix hash. It
                                # cannot represent the same ID in two folders.
                                # Do not silently relocate or privatize old clips.
                                raise MediaConflict
                            plan.append({"filename": item["filename"], "sha256": item["sha256"],
                                         "video_id": video_id, "already_present": item["already_present"]})
                        for item in plan:
                            reserve(folder.path + "/" + item["filename"], item["video_id"],
                                    item["sha256"], folder.id, job["requested_by"])
                        result["files"] = plan
                        copying_started = True
                        # This checkpoint and all reservations are durable before
                        # any final video filename is exposed to either scanner.
                        save("publishing")

                # Both scanner commands take this same cross-container lock.
                # Copy decisions cannot race a scheduled scan's insert snapshot.
                with indexing_lock():
                    _, manifest = importer.manifest(Path(state_dir), job_id)
                    if manifest.get("kind") != "fetch" or manifest.get("url") != job["url"]:
                        raise MediaConflict
                    copied = importer.publish_batch(Path(state_dir), job_id, target,
                                                    before_copy=before_copy, target_fd=target_fd)
                if copied["errors"]:
                    text = " ".join(str(error.get("error", "")) for error in copied["errors"]).lower()
                    code = "copy_failed" if copying_started else (
                        "destination_conflict" if "destination" in text else "verification_failed")
                    save("failed", code)
                    return
                result["counts"]["skipped"] += copied["already_present"]
                save("indexing")

            try:
                _check_files(result["files"], target_fd)
                (scan or run_scan)(folder.path)
                _check_files(result["files"], target_fd)
                result["counts"]["imported"] = _confirm_records(result["files"], folder)
                save("imported")
            except Exception:
                save("index_failed")
    except CancelledBeforeCopy:
        save("cancelled")
    except MediaConflict:
        save("failed", "destination_conflict")
    except (ValueError, OSError):
        save("index_failed" if job.get("action") == "index" else "failed",
             "index_failed" if job.get("action") == "index" else (
                 "copy_failed" if copying_started else "destination_invalid"))
    except Exception:
        save("index_failed" if copying_started else "failed")
    finally:
        db.session.remove()


def run_once(jobs, state_dir, scan=None):
    _, _, shared = importer_modules()
    for job in jobs.requests():
        progress = jobs.read("progress", job["id"]) or {}
        previous = jobs.read("results", job["id"]) or {}
        if (previous.get("attempt"), previous.get("index_attempt", 0)) == (
                job["attempt"], job.get("index_attempt", 0)) and previous.get("status") in shared.FINAL_PUBLISH:
            continue
        if job.get("action") == "index" or (
                progress.get("attempt") == job["attempt"] and progress.get("status") == "ready_to_publish"):
            process_job(jobs, state_dir, job, scan=scan)
            return True
    return False


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Process at most one saved job, then exit")
    args = parser.parse_args(argv)
    os.umask(0o027)
    stop = threading.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: stop.set())
    # Scanner output is already captured. Do not copy application startup paths
    # or third-party exception strings into the dedicated import worker's logs.
    logger.setLevel("CRITICAL")
    app = create_app()
    with app.app_context():
        jobs = store()
        _, _, shared = importer_modules()
        with shared.file_lock(jobs.root / "results" / ".worker.lock", create=True, blocking=False):
            while not stop.is_set():
                shared.atomic_record(jobs.root / "results" / "heartbeat.json", {"updated_at": shared.now()})
                worked = run_once(jobs, Path(os.getenv("STATE_DIR", "/state")))
                if args.once:
                    break
                if not worked:
                    stop.wait(1)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        print("Instagram publisher unavailable; check service configuration and directory permissions.", file=sys.stderr)
        raise SystemExit(2) from None
