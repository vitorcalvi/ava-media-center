"""Durable job metadata shared by the web app and two least-privilege workers.

Control is writable only by Fireshare; progress only by the downloader; results
only by the network-disabled publisher. None of these files contains media.
"""

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import tempfile

JOB_ID = re.compile(r"[0-9]{8}T[0-9]{6}Z-[a-f0-9]{12}\Z")
MAX_RECORD_BYTES = 2 * 1024 * 1024
MAX_PENDING_JOBS = 20
MAX_SAVED_JOBS = 1000
COUNT_KEYS = ("discovered", "downloaded", "skipped", "failed", "imported")
ACTIVE = {"queued", "downloading", "verifying", "ready_to_publish", "publishing", "indexing"}
FINAL_DOWNLOAD = {"ready_to_publish", "incomplete", "cancelled", "failed", "empty"}
FINAL_PUBLISH = {"imported", "index_failed", "failed", "cancelled", "empty"}
MESSAGES = {
    "queued": "Queued. Downloads continue when you leave this page.",
    "downloading": "Discovering and downloading accessible Instagram videos into private staging.",
    "verifying": "Verifying the complete batch before copying any media into your library.",
    "ready_to_publish": "Download complete. Waiting for the private batch verification and library copy.",
    "publishing": "Copying the verified batch into the selected folder with link-only visibility.",
    "indexing": "Files copied. Waiting for Fireshare to confirm the indexed records in the selected folder.",
    "imported": "Imported. Fireshare confirmed the videos in the selected folder with link-only visibility.",
    "empty": "Finished: no video media was discoverable. Photos were skipped; no files were imported.",
    "cancelled": "Cancelled. Any downloaded media remains in private staging. Resume to try again.",
    "cancel_requested": "Cancellation requested. The current bounded source request will finish before the worker stops.",
    "incomplete": "Incomplete. The batch remains private. Resume to retry supported access, or use a creator export.",
    "login_required": "Incomplete: Instagram requires login or denied anonymous access. The batch remains private. Use an authorized creator export.",
    "throttled": "Incomplete: Instagram throttled access. No automatic retry is running. Wait before resuming, or use a creator export.",
    "safety_limit": "Incomplete: a documented safety limit was reached (5,000 videos, 10,000 listings, 1 hour, 2 GiB per clip, 8 GiB per batch, or 10 GiB free disk). The batch remains private.",
    "verification_failed": "Incomplete: media verification failed. Nothing from this batch was authorized for copying. Start a new import or use a creator export.",
    "destination_invalid": "The selected folder is no longer available or safe. The batch remains private; restore the original folder or start a new job in another folder.",
    "destination_conflict": "The destination or Fireshare already contains conflicting media. No existing file or visibility was changed. Resolve the conflict before resuming.",
    "copy_failed": "Copying did not finish. Verified files already copied remain link-only; resume safely to finish the copy without overwriting existing files.",
    "index_failed": "Copied, indexing failed. Retry indexing to confirm the library records without downloading again.",
    "failed": "The worker could not finish this job. Staged media remains private. Resume to retry or use an authorized creator export.",
    "worker_unavailable": "The worker is not responding. This job is saved and will continue when the worker restarts; you can also cancel it.",
}


def now():
    return datetime.now(timezone.utc).isoformat()


def regular_directory(path, create=False):
    path = Path(path)
    if create:
        path.mkdir(mode=0o750, parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise ValueError("Job storage is not a regular directory")
    return path


def atomic_record(path, value):
    """Commit a complete JSON record and its directory entry before returning."""
    path = Path(path)
    regular_directory(path.parent)
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError("Job metadata limit reached")
    fd, temporary = tempfile.mkstemp(prefix=".job-", suffix=".part", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


def read_record(path, default=None):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return default
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Job record is not a regular file")
        content = stream.read(MAX_RECORD_BYTES + 1)
    if len(content) > MAX_RECORD_BYTES:
        raise ValueError("Job record is too large")
    value = json.loads(content)
    if not isinstance(value, dict):
        raise ValueError("Invalid job record")
    return value


@contextmanager
def file_lock(path, *, create=False, blocking=True):
    # flock works on a read-only fd: workers can lock the app-created control
    # lock on their read-only mounts, without obtaining write access to requests.
    flags = os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_RDWR | os.O_CREAT if create else os.O_RDONLY)
    fd = os.open(path, flags, 0o640)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Job lock is not a regular file")
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        yield
    finally:
        os.close(fd)


def counts(record):
    supplied = record.get("counts", record)
    if not isinstance(supplied, dict):
        supplied = {}
    return {key: value if type(value := supplied.get(key)) is int and value >= 0 else 0
            for key in COUNT_KEYS}


class JobStore:
    def __init__(self, root):
        self.root = regular_directory(root)
        for section in ("control", "progress", "results"):
            regular_directory(self.root / section)

    def path(self, section, job_id):
        if section not in {"control", "progress", "results"} or not JOB_ID.fullmatch(job_id):
            raise ValueError("Invalid job identifier")
        return self.root / section / (job_id + ".json")

    def read(self, section, job_id):
        return read_record(self.path(section, job_id))

    def write(self, section, job_id, value):
        value = {**value, "updated_at": now()}
        atomic_record(self.path(section, job_id), value)
        return value

    def lock(self, job_id, *, create=False):
        self.path("control", job_id)
        return file_lock(self.root / "control" / ("." + job_id + ".lock"), create=create)

    def requests(self):
        for path in sorted((self.root / "control").iterdir()):
            if path.suffix == ".json" and JOB_ID.fullmatch(path.stem):
                value = read_record(path)
                if value and value.get("id") == path.stem:
                    yield value

    def snapshot(self, request):
        progress = self.read("progress", request["id"]) or {}
        result = self.read("results", request["id"]) or {}
        if progress.get("attempt") != request["attempt"]:
            progress = {}
        if (result.get("attempt"), result.get("index_attempt", 0)) != (
                request["attempt"], request.get("index_attempt", 0)):
            result = {}
        state = result or progress
        status = state.get("status", "queued")
        if status not in ACTIVE | FINAL_DOWNLOAD | FINAL_PUBLISH:
            status = "failed"
        code = state.get("message_code", status)
        if request.get("action") == "index" and not result:
            status, code = "indexing", "indexing"
        if request.get("cancel_requested") and status not in {"publishing", "indexing", "imported", "index_failed"}:
            status = "cancelled"
            code = "cancel_requested" if state.get("status") in {"downloading", "verifying"} else "cancelled"
        merged_counts = counts(progress)
        if result:
            merged_counts.update(counts(result))
        return {
            "id": request["id"], "url": request["url"], "source_kind": request["source_kind"],
            "folder_id": request["folder_id"], "folder_name": request["folder_name"],
            "status": status, "message": MESSAGES.get(code, MESSAGES.get(status, MESSAGES["failed"])),
            "counts": merged_counts, "created_at": request["created_at"],
            "updated_at": state.get("updated_at", request["updated_at"]),
            "can_cancel": status in {"queued", "downloading", "verifying", "ready_to_publish"},
            "can_resume": status in {"incomplete", "cancelled", "failed"},
            "can_retry_index": status == "index_failed",
        }
