"""Stream MP4s from an operator-supplied file, directory, or ZIP."""

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path, PurePosixPath
import stat
import zipfile

MAX_CANDIDATES = 5000
MAX_ENTRIES = 20000
MAX_DEPTH = 10
MAX_CENTRAL_DIRECTORY = 32 * 1024 ** 2
MAX_MEDIA = 2 * 1024 ** 3


class _SourceLimit(Exception):
    """Return partial coverage without interrupting already staged clips."""


@contextmanager
def _regular_file(path):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Not a regular file")
        yield stream


def collect_export(path, ingest, limits):
    if not isinstance(limits, int) or limits < 0:
        raise ValueError("Invalid candidate limit")
    limit = min(limits or MAX_CANDIDATES, MAX_CANDIDATES)
    root = Path(path)
    seen = set()
    errors = []
    omitted = 0
    visited = 0

    def record(scope, message):
        nonlocal omitted
        if len(errors) < 100:
            errors.append({"scope": scope, "error": message})
        else:
            omitted += 1

    def reserve(key):
        # Never use an export member or filesystem name directly as an output path.
        ident = "export-" + hashlib.sha256(key.encode("utf-8", "surrogateescape")).hexdigest()[:32]
        if ident in seen:
            record(ident, "Duplicate source member skipped")
            return None
        if len(seen) >= limit:
            raise _SourceLimit("Candidate limit reached")
        seen.add(ident)
        return ident

    def add_file(file, relative_name):
        ident = reserve(relative_name)
        if ident is not None:
            try:
                with _regular_file(file) as stream:
                    ingest(ident, stream, "authorized-export")
            except (OSError, ValueError):
                record(ident, "MP4 could not be read or failed validation")

    def directory(folder, depth):
        nonlocal visited
        if depth > MAX_DEPTH:
            record("directory", "Directory nesting limit reached")
            return
        try:
            with os.scandir(folder) as listing:
                for entry in listing:
                    visited += 1
                    if visited > MAX_ENTRIES:
                        raise _SourceLimit("Directory entry limit reached")
                    if entry.is_symlink():
                        record("directory", "Skipped a symlink")
                    elif entry.is_dir(follow_symlinks=False):
                        directory(Path(entry.path), depth + 1)
                    elif Path(entry.name).suffix.lower() == ".mp4" and entry.is_file(follow_symlinks=False):
                        add_file(Path(entry.path), Path(entry.path).relative_to(root).as_posix())
        except OSError:
            record("directory", "Directory could not be read")

    def archive():
        with _regular_file(root) as stream:
            # CPython 3.12's ZipFile loads the entire central directory during
            # construction. Check its bounded EOCD/ZIP64 metadata first.
            end = zipfile._EndRecData(stream)
            if end is None:
                raise zipfile.BadZipFile("Missing ZIP directory")
            if end[zipfile._ECD_ENTRIES_TOTAL] > MAX_ENTRIES or end[zipfile._ECD_SIZE] > MAX_CENTRAL_DIRECTORY:
                raise _SourceLimit("Archive index is too large; split the export into smaller ZIPs")
            stream.seek(0)
            with zipfile.ZipFile(stream) as zf:
                members = zf.infolist()
                if len(members) > MAX_ENTRIES:
                    raise _SourceLimit("Archive entry limit reached")
                for member in members:
                    original = member.filename
                    name = PurePosixPath(original)
                    if member.is_dir() or name.suffix.lower() != ".mp4":
                        continue
                    if (name.is_absolute() or ".." in name.parts or "\\" in original
                            or ":" in original or "\0" in member.orig_filename):
                        record("archive", "Skipped an unsafe member path")
                        continue
                    kind = stat.S_IFMT(member.external_attr >> 16)
                    if (kind not in (0, stat.S_IFREG) or member.flag_bits & 1
                            or member.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                            or not 0 < member.file_size <= MAX_MEDIA):
                        record("archive", "Skipped an encrypted, nonregular, oversized, or unsupported member")
                        continue
                    ident = reserve(name.as_posix())
                    if ident is not None:
                        try:
                            with zf.open(member) as content:
                                ingest(ident, content, "authorized-export")
                        except (zipfile.BadZipFile, EOFError, OSError, ValueError):
                            record(ident, "ZIP member could not be read or failed validation")

    try:
        if root.is_symlink():
            record("input", "Symlink input is not allowed")
        elif root.is_dir():
            directory(root, 0)
        elif root.is_file() and root.suffix.lower() == ".mp4":
            add_file(root, root.name)
        elif root.is_file() and root.suffix.lower() == ".zip":
            archive()
        else:
            record("input", "Choose an existing MP4, ZIP, or directory of MP4s")
    except _SourceLimit as exc:
        record("input", str(exc))
    except (zipfile.BadZipFile, EOFError, OSError, ValueError):
        record("input", "Input could not be read or is not a valid ZIP")

    if not seen and not errors:
        record("input", "No MP4 clips found in the supplied media")
    if omitted:
        errors.append({"scope": "input", "error": f"{omitted} additional errors omitted"})
    return {"seen": len(seen), "errors": errors, "coverage": "partial" if errors else "supplied_files"}
