"""Durable initial visibility reservations consumed by every Fireshare scanner.

Reservations precede filesystem publication. They affect only the initial
VideoInfo record; subsequent administrator visibility controls keep working.
No importer job can alter the visibility of an existing video.
"""

from contextlib import contextmanager
import fcntl
from functools import wraps
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import time

from flask import current_app, has_app_context


@contextmanager
def indexing_lock(timeout=300):
    """Serialize video inserts across HTTP uploads, scans and the publisher.

    The existing bulk-import PID sentinel is local to one container and excludes
    neither scan-video nor a direct scan-videos. A flock in /data survives both
    process and container boundaries and releases automatically on a crash.
    """
    data = current_app.config["PATHS"]["data"] if has_app_context() else Path(os.environ["DATA_DIRECTORY"])
    fd = os.open(Path(data) / ".video-index.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o640)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Invalid video index lock")
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Video scanner is busy") from None
                time.sleep(0.1)
        yield
    finally:
        os.close(fd)


def serialized_video_scan(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        with indexing_lock():
            return function(*args, **kwargs)
    return wrapped


def _registry():
    root = Path(current_app.config["PATHS"]["data"]) / "instagram-import-reservations"
    if root.is_symlink():
        raise ValueError("Invalid Instagram visibility registry")
    return root


def _filename(path):
    return hashlib.sha256(path.encode("utf-8")).hexdigest() + ".json"


def reservation(path, video_id):
    """Return the matching policy or None; a damaged policy fails closed."""
    registry = _registry()
    try:
        fd = os.open(registry / _filename(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Invalid Instagram visibility policy")
        value = json.loads(stream.read(4097))
    if (not isinstance(value, dict) or value.get("path") != path
            or value.get("video_id") != video_id or value.get("private") is not True):
        raise ValueError("Invalid Instagram visibility policy")
    return value


def reserve(path, video_id, digest, folder_id, user_id):
    root = _registry()
    root.mkdir(mode=0o750, exist_ok=True)
    value = {"path": path, "video_id": video_id, "sha256": digest,
             "folder_id": folder_id, "uploaded_by": user_id, "private": True}
    existing = reservation(path, video_id)
    if existing is not None:
        if existing.get("sha256") != digest or existing.get("folder_id") != folder_id:
            raise ValueError("Conflicting Instagram visibility policy")
        return
    fd, temporary = tempfile.mkstemp(prefix=".reservation-", suffix=".part", dir=root)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
        # No replacement of an existing reservation, even across processes.
        os.link(temporary, root / _filename(path))
        directory_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        Path(temporary).unlink(missing_ok=True)


def initial_private(path, video_id, configured_default):
    return True if reservation(path, video_id) is not None else configured_default


def suppress_notification(video_id):
    from .models import Video
    return any(reservation(row.path, video_id) is not None for row in Video.query.filter_by(video_id=video_id))
