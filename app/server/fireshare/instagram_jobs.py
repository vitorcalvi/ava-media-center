"""Fireshare's bridge to the existing isolated importer (loaded only on use)."""

from contextlib import contextmanager
import os
from pathlib import Path
import sys

from flask import current_app


def importer_modules():
    configured = os.environ.get("AVA_IMPORTER_PATH")
    path = Path(configured) if configured else Path(__file__).resolve().parents[3] / "instagram-importer"
    path = path.resolve(strict=True)
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))
    import importer
    import instagram_source
    import job_store
    return importer, instagram_source, job_store


def store():
    _, _, jobs = importer_modules()
    return jobs.JobStore(current_app.config.get("AVA_IMPORT_JOBS") or os.getenv("AVA_IMPORT_JOBS", "/jobs"))


def enabled():
    return current_app.config.get("AVA_IMPORT_ENABLED", os.getenv("AVA_IMPORT_ENABLED", "").lower() in ("1", "true", "yes"))


@contextmanager
def destination(folder_id, expected_uuid=None):
    """Resolve an existing model, then pin its directory without following links.

    Fireshare assigns videos to top-level MediaFolder records. Client paths,
    nested folder lookalikes, symlinks and stale/replaced folder records are never
    accepted. The open fd also closes the resolve/check/use symlink race.
    """
    from . import db
    from .models import MediaFolder

    if type(folder_id) is not int or folder_id < 1:
        raise ValueError("Choose an existing video folder")
    folder = db.session.get(MediaFolder, folder_id)
    if (folder is None or folder.media_type != "video"
            or (expected_uuid is not None and folder.uuid != expected_uuid)):
        raise ValueError("The selected video folder is unavailable")
    name = folder.path
    if (not isinstance(name, str) or not name or name in (".", "..")
            or name.startswith(".") or "/" in name or "\\" in name or "\0" in name
            or any(ord(char) < 32 for char in name)):
        raise ValueError("The selected folder is not a supported library folder")
    root = Path(current_app.config["PATHS"]["video"])
    # Reject symlinks in every root component too, even for custom local setups.
    absolute = root.absolute()
    root_fd = os.open(absolute.anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    target_fd = None
    try:
        for component in absolute.parts[1:]:
            next_fd = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
            os.close(root_fd)
            root_fd = next_fd
        target_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
        yield folder, root / name, target_fd
    finally:
        if target_fd is not None:
            os.close(target_fd)
        os.close(root_fd)
