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
import re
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


def _relative_parts(path):
    if (not isinstance(path, str) or not path or path.startswith("/")
            or "\\" in path or "\0" in path):
        raise ValueError("Invalid Instagram media path")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("Invalid Instagram media path")
    return parts


def _identity_filename(video_id):
    if not isinstance(video_id, str) or re.fullmatch(r"[a-f0-9]{32}", video_id) is None:
        raise ValueError("Invalid Instagram media identity")
    return "identity-" + video_id + ".json"


def _read_policy(filename):
    try:
        fd = os.open(_registry() / filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Invalid Instagram visibility policy")
        raw = stream.read(4097)
    if len(raw) > 4096:
        raise ValueError("Invalid Instagram visibility policy")
    value = json.loads(raw)
    if (not isinstance(value, dict) or value.get("private") is not True
            or not isinstance(value.get("sha256"), str)
            or re.fullmatch(r"[a-f0-9]{64}", value["sha256"]) is None):
        raise ValueError("Invalid Instagram visibility policy")
    _relative_parts(value.get("path"))
    _identity_filename(value.get("video_id"))
    return value


def _path_policy(path, video_id):
    value = _read_policy(_filename(path))
    if value is not None and (value.get("path") != path or value.get("video_id") != video_id):
        raise ValueError("Invalid Instagram visibility policy")
    return value


def _identity_policy(video_id):
    value = _read_policy(_identity_filename(video_id))
    if value is not None and value.get("video_id") != video_id:
        raise ValueError("Invalid Instagram visibility identity")
    return value


def _library_digest(path):
    """Hash the actual file through pinned, non-symlink root/path components."""
    parts = _relative_parts(path)
    absolute = Path(current_app.config["PATHS"]["video"]).absolute()
    directory_fd = os.open(absolute.anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for component in (*absolute.parts[1:], *parts[:-1]):
            if component in (".", ".."):
                raise ValueError("Invalid Instagram library root")
            child_fd = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory_fd)
            os.close(directory_fd)
            directory_fd = child_fd
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("Instagram media is not a regular file")
            return hashlib.file_digest(stream, "sha256").hexdigest()
    finally:
        os.close(directory_fd)


def reservation(path, video_id):
    """Keep initial privacy across a pre-index move, without trusting prefix IDs.

    Fireshare hashes only the first 16 MiB for video_id. A secondary identity
    marker is therefore a lookup hint: a moved file must also match the full
    verified SHA256 before the scanner may use that reservation. A mismatch or
    damaged marker fails closed, never falling back to public instance defaults.
    """
    exact = _path_policy(path, video_id)
    if exact is not None:
        return exact
    identity = _identity_policy(video_id)
    if identity is None:
        return None
    if _library_digest(path) != identity["sha256"]:
        raise ValueError("Instagram media checksum no longer matches its visibility policy")
    return identity


def _write_policy(root, filename, value):
    fd, temporary = tempfile.mkstemp(prefix=".reservation-", suffix=".part", dir=root)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
        # No replacement of an existing reservation, even across processes.
        os.link(temporary, root / filename)
        directory_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        Path(temporary).unlink(missing_ok=True)


def reserve(path, video_id, digest, folder_id, user_id):
    _relative_parts(path)
    identity_filename = _identity_filename(video_id)
    if not isinstance(digest, str) or re.fullmatch(r"[a-f0-9]{64}", digest) is None:
        raise ValueError("Invalid Instagram media checksum")
    root = _registry()
    root.mkdir(mode=0o750, exist_ok=True)
    # Persist the registry's own directory entry too, on its first creation.
    parent_fd = os.open(root.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(parent_fd)
    finally:
        os.close(parent_fd)
    value = {"path": path, "video_id": video_id, "sha256": digest,
             "folder_id": folder_id, "uploaded_by": user_id, "private": True}
    # Read metadata directly here. A restart can leave only the identity marker
    # before any destination file exists, so the content fallback is inapplicable.
    exact, identity = _path_policy(path, video_id), _identity_policy(video_id)
    if exact is not None and (exact.get("sha256") != digest or exact.get("folder_id") != folder_id):
        raise ValueError("Conflicting Instagram visibility policy")
    if identity is not None and identity["sha256"] != digest:
        raise ValueError("Conflicting Instagram content identity")
    if identity is None:
        _write_policy(root, identity_filename, value)
    if exact is None:
        _write_policy(root, _filename(path), value)


def initial_private(path, video_id, configured_default):
    return True if reservation(path, video_id) is not None else configured_default


def suppress_notification(video_id):
    from .models import Video
    return any(reservation(row.path, video_id) is not None for row in Video.query.filter_by(video_id=video_id))
