#!/usr/bin/env python3
"""Stage authorized media and explicitly release a validated batch to Fireshare."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid

# Python isolated mode drops the script path. Only trust modules beside this app.
sys.path.insert(0, str(Path(__file__).resolve().parent))

GIB = 1024 ** 3
CHUNK = 1024 ** 2
ITEM = re.compile(r"[A-Za-z0-9_-]{1,81}\Z")
COLLECTION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z")
BATCH = re.compile(r"[0-9]{8}T[0-9]{6}Z-[a-f0-9]{12}\Z")
SHA = re.compile(r"[a-f0-9]{64}\Z")
CANONICAL_SOURCE = re.compile(r"https://www\.instagram\.com/(?:p|reel)/[A-Za-z0-9_-]{1,32}/?\Z")
MAX_BYTES = 2 * GIB
MAX_BATCH_BYTES = 8 * GIB
MIN_FREE_BYTES = 10 * GIB
MAX_MANIFEST = 8 * CHUNK
MAX_ITEMS = 5000


class ImportLimitError(RuntimeError):
    """Stop the run instead of proceeding when a global resource cap is hit."""


def utcnow():
    return datetime.now(timezone.utc)


def json_out(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def atomic_json(path, value):
    fd, temp = tempfile.mkstemp(prefix=".report-", suffix=".part", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        Path(temp).unlink(missing_ok=True)


def directory(path, create=False):
    if create:
        path.mkdir(mode=0o750, parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise ValueError("Not a regular directory")
    return path


@contextmanager
def regular_read(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Not a regular file")
        yield stream


@contextmanager
def lock(state, name):
    fd = os.open(state / name, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Lock is not a regular file")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ImportLimitError("Another operation of this type is already running") from None
        yield
    finally:
        os.close(fd)


def min_free(directory_path, next_bytes=0):
    if isinstance(directory_path, int):
        statvfs = os.statvfs(directory_path)
        free = statvfs.f_bavail * statvfs.f_frsize
    else:
        free = shutil.disk_usage(directory_path).free
    if free - next_bytes < MIN_FREE_BYTES:
        raise ImportLimitError("Not enough disk space: 10 GiB must remain free")


def probe(path):
    # Operate only on MP4 input, not playlists, and disable external data references.
    with regular_read(path) as stream:
        head = stream.read(8)
    if len(head) != 8 or head[4:] != b"ftyp":
        raise ValueError("Missing an MP4 file signature")
    mov_input = ["-protocol_whitelist", "file", "-f", "mov", "-enable_drefs", "0", "-i", str(path)]
    try:
        report = subprocess.run(
            ["ffprobe", "-v", "error", *mov_input, "-select_streams", "V:0",
             "-show_entries", "stream=codec_name:format=duration", "-of", "json"],
            capture_output=True, check=True, timeout=30,
        )
        data = json.loads(report.stdout)
        duration = float(data["format"]["duration"])
        if report.stderr or not data["streams"][0]["codec_name"] or not math.isfinite(duration) or duration <= 0:
            raise ValueError("Invalid video stream or duration")
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-threads", "1", *mov_input,
             "-map", "0:V:0", "-frames:v", "1", "-an", "-f", "null", "-"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=30,
        )
    except FileNotFoundError:
        raise ImportLimitError("FFmpeg and FFprobe are both required") from None
    except (subprocess.SubprocessError, KeyError, IndexError, TypeError, ValueError):
        raise ValueError("MP4 probe or initial frame decode failed") from None
    return round(duration, 6)


def write_stream(stream, out, directory_path, max_bytes, batch_remaining=None):
    digest = hashlib.sha256()
    count = 0
    while chunk := stream.read(CHUNK):
        count += len(chunk)
        if count > max_bytes:
            raise ValueError("Clip exceeds allowed byte count")
        if batch_remaining is not None and count > batch_remaining:
            raise ImportLimitError("8 GiB per-run staging budget reached")
        min_free(directory_path, len(chunk))
        out.write(chunk)
        digest.update(chunk)
    out.flush()
    os.fsync(out.fileno())
    return count, digest.hexdigest()


def _stage_run(state, batch_id, kind, collect, metadata=None, progress=None, cancelled=None, resume=False):
    """The one staging engine used by the CLI and the web downloader."""
    from instagram_source import CancelledError
    state = directory(Path(state), create=True)
    if not isinstance(batch_id, str) or not BATCH.fullmatch(batch_id):
        raise ValueError("Invalid batch ID")
    with lock(state, ".stage.lock"):
        batch = directory(directory(state / "batches", create=True) / batch_id, create=True)
        media = directory(batch / "media", create=True)
        entries, completed = [], {}
        report = {"schema": 1, "batch": batch_id, "started": utcnow().isoformat(),
                  "kind": kind, "seen": 0, "coverage": "partial", "errors": [], "publishable": False,
                  "discovered": 0, "downloaded": 0, "skipped": 0, "failed": 0, "cancelled": False,
                  **(metadata or {})}
        hashes, ids = set(), set()
        duplicate_count, budget_used = 0, 0

        def checkpoint():
            report.update({"updated": utcnow().isoformat(), "staged": len(entries),
                           "duplicates": duplicate_count, "entries": entries, "completed": completed})
            atomic_json(batch / "manifest.json", report)
            if progress:
                progress({key: value for key, value in report.items() if key not in {"entries", "completed"}})

        def check_cancelled():
            if cancelled and cancelled():
                raise CancelledError

        def source_progress(counts):
            for key in ("discovered", "skipped", "failed"):
                if key in counts:
                    report[key] = counts[key]
            report["seen"] = report["discovered"]
            checkpoint()

        class CheckedStream:
            def __init__(self, stream):
                self.stream = stream

            def read(self, size):
                check_cancelled()
                return self.stream.read(size)

        def ingest(item_id, stream, source):
            nonlocal duplicate_count, budget_used
            check_cancelled()
            if not isinstance(item_id, str) or not ITEM.fullmatch(item_id):
                raise ValueError("Invalid source item ID")
            if item_id in ids:
                duplicate_count += 1
                checkpoint()
                return False
            if len(entries) >= MAX_ITEMS:
                raise ImportLimitError("Maximum staged clip safety limit reached")
            with tempfile.NamedTemporaryFile(mode="wb", suffix=".part", dir=media, delete=False) as out:
                temp = Path(out.name)
                try:
                    count, digest = write_stream(CheckedStream(stream), out, media, MAX_BYTES,
                                                 MAX_BATCH_BYTES - budget_used)
                    budget_used += count
                except BaseException:
                    temp.unlink(missing_ok=True)
                    raise
            try:
                if digest in hashes:
                    duplicate_count += 1
                    ids.add(item_id)
                    completed[item_id] = digest
                    checkpoint()
                    return False
                duration = probe(temp)
                check_cancelled()
                name = item_id + ".mp4"
                try:
                    os.link(temp, media / name)
                except FileExistsError:
                    # A crash can occur between linking a complete file and its
                    # checkpoint. Reuse an identical orphan; never replace it.
                    with regular_read(media / name) as old:
                        if hashlib.file_digest(old, "sha256").hexdigest() != digest:
                            raise ValueError("A staged filename contains different media") from None
                directory_fd = os.open(media, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
                entries.append({"item_id": item_id, "bytes": count, "sha256": digest,
                                "duration": duration, "source": source if isinstance(source, str)
                                and CANONICAL_SOURCE.fullmatch(source) else "authorized-export"})
                ids.add(item_id)
                hashes.add(digest)
                completed[item_id] = digest
                report["downloaded"] = len(entries)
                checkpoint()
                return True
            finally:
                temp.unlink(missing_ok=True)

        # Do not destroy an existing checkpoint when a wrong source, malformed
        # manifest, or exhausted disk prevents a resume from starting.
        previous = None
        if (batch / "manifest.json").exists():
            if not resume:
                raise ValueError("This staging batch already exists")
            _, previous = manifest(state, batch_id)
            if previous.get("kind") != kind or any(previous.get(k) != v for k, v in (metadata or {}).items()):
                raise ValueError("A resumed batch must keep the same source")
            entries.extend(validate_entries(previous, require_eligible=False))
            report["downloaded"] = len(entries)

        try:
            min_free(state)
            if previous is not None:
                for entry in entries:
                    _verify_media(media / (entry["item_id"] + ".mp4"), entry)
                ids.update(entry["item_id"] for entry in entries)
                hashes.update(entry["sha256"] for entry in entries)
                # Only skip completed IDs backed by a reverified staged digest.
                completed.update({key: digest for key, digest in previous.get("completed", {}).items()
                                  if isinstance(key, str) and ITEM.fullmatch(key) and digest in hashes})
                completed.update({entry["item_id"]: entry["sha256"] for entry in entries})
                ids.update(completed)
                budget_used = sum(entry["bytes"] for entry in entries)
                report["started"] = previous.get("started", report["started"])
                report["downloaded"] = len(entries)
            checkpoint()
            check_cancelled()
            result = collect(ingest, source_progress, set(completed))
            report.update({key: result[key] for key in ("seen", "coverage", "errors")})
            for key in ("discovered", "skipped", "failed", "cancelled"):
                if key in result:
                    report[key] = result[key]
            report["discovered"] = max(report["discovered"], report["seen"])
            report["publishable"] = bool(entries) and report["coverage"] in {"best_effort", "supplied_files"} and not report["errors"] and not report["cancelled"]
            report["empty"] = not entries and report["coverage"] != "partial" and not report["errors"]
        except CancelledError:
            report["cancelled"] = True
            report["coverage"] = "partial"
        except (ImportLimitError, ValueError, OSError) as exc:
            report["errors"].append({"scope": "batch", "error": str(exc) if isinstance(exc, (ImportLimitError, ValueError)) else type(exc).__name__})
            report["failed"] += 1
        except Exception as exc:
            report["errors"].append({"scope": "batch", "error": f"Unexpected {type(exc).__name__}"})
            report["failed"] += 1
        finally:
            if report["errors"] or report["cancelled"]:
                report["coverage"] = "partial"
                report["publishable"] = False
            report["finished"] = utcnow().isoformat()
            checkpoint()
        return report


def stage_job(state_dir, batch_id, url, progress=None, cancelled=None, resume=True):
    """Persist a web job's batch incrementally, with no public-library access."""
    from instagram_source import collect_instagram_url, normalize_instagram_url
    url = normalize_instagram_url(url)
    return _stage_run(state_dir, batch_id, "fetch", lambda ingest, update, completed:
                      collect_instagram_url(url, ingest, progress=update, cancelled=cancelled,
                                            completed_ids=completed),
                      {"url": url}, progress=progress, cancelled=cancelled, resume=resume)


def stage(args):
    if args.command == "stage-export":
        intake = directory(args.input_dir).resolve()
        candidate = args.input if args.input.is_absolute() else intake / args.input
        if not candidate.resolve().is_relative_to(intake):
            raise ValueError("Export input must be inside the intake directory")
        for part in [candidate, *candidate.parents]:
            if part == intake:
                break
            if part.is_symlink():
                raise ValueError("Export input may not traverse symlinks")
        from export_source import collect_export
        collect = lambda ingest, update, completed: collect_export(candidate, ingest, args.limit)
        metadata = {}
    else:
        from instagram_source import collect_instagram
        collect = lambda ingest, update, completed: collect_instagram(args.profile, ingest, args.limit)
        metadata = {"profile": args.profile}
    batch_id = f"{utcnow():%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:12]}"
    report = _stage_run(args.state_dir, batch_id, args.command, collect, metadata)
    json_out({key: value for key, value in report.items() if key not in {"entries", "completed"}})
    return 2 if report["coverage"] == "partial" or report["errors"] else 0


def manifest(state, batch_id):
    if not BATCH.fullmatch(batch_id):
        raise ValueError("Invalid batch ID")
    batch = directory(directory(state / "batches") / batch_id)
    with regular_read(batch / "manifest.json") as f:
        data = f.read(MAX_MANIFEST + 1)
    if len(data) > MAX_MANIFEST:
        raise ValueError("Manifest is too large")
    report = json.loads(data)
    if not isinstance(report, dict) or report.get("schema") != 1 or report.get("batch") != batch_id:
        raise ValueError("Invalid batch manifest")
    return batch, report


def inventory(directory):
    names = {}
    if isinstance(directory, int):
        fd = directory
        for name in sorted(os.listdir(fd)):
            if not name.lower().endswith(".mp4"):
                continue
            try:
                child_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                with os.fdopen(child_fd, "rb") as stream:
                    if not stat.S_ISREG(os.fstat(child_fd).st_mode):
                        raise ValueError("Not a regular file")
                    names[name] = hashlib.file_digest(stream, "sha256").hexdigest()
            except (OSError, ValueError):
                # This entry is still occupied even if it is not safe to open.
                names[name] = None
    else:
        for child in sorted(directory.iterdir()):
            if child.suffix.lower() != ".mp4":
                continue
            try:
                with regular_read(child) as stream:
                    names[child.name] = hashlib.file_digest(stream, "sha256").hexdigest()
            except (OSError, ValueError):
                # This entry is still occupied even if it is not safe to open.
                names[child.name] = None
    return names


def validate_entries(report, require_eligible=True):
    entries = report.get("entries")
    if (require_eligible and (report.get("publishable") is not True
            or report.get("coverage") not in {"best_effort", "supplied_files"}
            or report.get("errors") != [] or report.get("cancelled", False))):
        raise ValueError("Batch is incomplete or failed verification; retain it privately and resume or use a creator export")
    if not isinstance(entries, list) or not (1 if require_eligible else 0) <= len(entries) <= MAX_ITEMS:
        raise ValueError("No publishable clips in that batch")
    ids, hashes = set(), set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("Invalid media entry")
        item, digest, size = (entry.get(k) for k in ("item_id", "sha256", "bytes"))
        if (not isinstance(item, str) or not ITEM.fullmatch(item) or item in ids
                or not isinstance(digest, str) or not SHA.fullmatch(digest) or digest in hashes
                or type(size) is not int or not 1 <= size <= MAX_BYTES):
            raise ValueError("Invalid or duplicated media entry")
        ids.add(item)
        hashes.add(digest)
    if sum(entry["bytes"] for entry in entries) > MAX_BATCH_BYTES:
        raise ValueError("Staged batch exceeds the byte safety limit")
    return entries


def _verify_media(path, entry):
    with regular_read(path) as stream:
        if (os.fstat(stream.fileno()).st_size != entry["bytes"]
                or hashlib.file_digest(stream, "sha256").hexdigest() != entry["sha256"]):
            raise ValueError("Staged clip size or checksum changed")
    probe(path)


def verify_batch(state_dir, batch_id):
    """Verify the complete eligible manifest before exposing any of its files."""
    batch, report = manifest(Path(state_dir), batch_id)
    entries = validate_entries(report)
    media = directory(batch / "media")
    for entry in entries:
        _verify_media(media / (entry["item_id"] + ".mp4"), entry)
    return batch, report, entries


def publish_batch(state_dir, batch_id, target_path, before_copy=None, target_fd=None):
    """Copy a fully verified batch using a pinned destination directory handle.

    before_copy receives every planned filename and its verified source path,
    after private temporary copies are prepared but before any final MP4 exists.
    Web callers use it to reserve non-public scanner visibility. They must pass
    a directory FD opened beneath their server-resolved library root.
    """
    state, target = directory(Path(state_dir)), Path(target_path)
    staging = state.resolve()
    resolved = target.resolve()
    if resolved.is_relative_to(staging) or staging.is_relative_to(resolved):
        raise ValueError("Staging and gallery must be separate directories")
    # Reject static ancestor symlinks for CLI use. Web callers additionally pin
    # every path component beneath the library root before calling this method.
    if target_fd is None:
        for part in (target, *target.parents):
            if part.is_symlink():
                raise ValueError("Destination must not traverse symlinks")
        target_fd = os.open(directory(target), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    else:
        target_fd = os.dup(target_fd)
    # Linux resolves this through the pinned handle. Other platforms fall back to
    # the pathname; web callers re-check the directory inode in before_copy.
    proc_fd = Path(f"/proc/self/fd/{target_fd}")
    pinned = proc_fd if proc_fd.is_dir() else target
    result = {"batch": batch_id, "published": 0, "already_present": 0, "errors": [], "files": []}
    temp_names = []
    try:
        with lock(state, ".publish.lock"):
            batch, report = manifest(state, batch_id)
            entries = validate_entries(report)
            try:
                batch, report, entries = verify_batch(state, batch_id)
                media = directory(batch / "media")
                existing = inventory(target_fd)
                names_by_hash = {digest: name for name, digest in existing.items() if digest is not None}
                planned = []
                for entry in entries:
                    name, digest = entry["item_id"] + ".mp4", entry["sha256"]
                    if name in existing and existing[name] != digest:
                        raise ValueError("Destination exists with different content")
                    present_name = names_by_hash.get(digest)
                    item = {**entry, "filename": present_name or name,
                            "source_path": media / name, "already_present": present_name is not None}
                    planned.append(item)
                    if present_name is not None:
                        continue
                    # These .part files are prepared only after the entire batch
                    # is eligible, and never match Fireshare's video scanner.
                    temp_name = ".publish-" + secrets.token_hex(16) + ".part"
                    temp_fd = os.open(temp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                      0o600, dir_fd=target_fd)
                    temp_names.append(temp_name)
                    with os.fdopen(temp_fd, "wb") as dest, regular_read(media / name) as src:
                        size, copied = write_stream(src, dest, target_fd, entry["bytes"])
                        if size != entry["bytes"] or copied != digest:
                            raise ValueError("Staged clip size or checksum changed")
                        os.fchmod(dest.fileno(), 0o644)
                    # Hash the verified private copy, never the downloader-writable staging file.
                    item["temp"] = temp_name
                    item["source_path"] = pinned / temp_name
                if before_copy:
                    before_copy([{k: v for k, v in item.items() if k != "temp"} for item in planned])
                for item in planned:
                    if item["already_present"]:
                        result["already_present"] += 1
                    else:
                        # linkat never replaces a collision and follows the pinned
                        # directory, even if a pathname is swapped concurrently.
                        os.link(item["temp"], item["filename"], src_dir_fd=target_fd,
                                dst_dir_fd=target_fd, follow_symlinks=False)
                        result["published"] += 1
                    result["files"].append({k: item[k] for k in ("item_id", "filename", "sha256", "already_present")})
                os.fsync(target_fd)
            except (OSError, ValueError, ImportLimitError) as exc:
                result["errors"].append({"scope": "batch", "error": type(exc).__name__ if isinstance(exc, OSError) else str(exc)})
            finally:
                for name in temp_names:
                    try:
                        os.unlink(name, dir_fd=target_fd)
                    except FileNotFoundError:
                        pass
            result["finished"] = utcnow().isoformat()
            atomic_json(batch / "last-publish.json", result)
            return result
    finally:
        os.close(target_fd)


def publish(args):
    state = directory(args.state_dir)
    gallery = directory(args.publish_dir)
    if args.collection is not None and not COLLECTION.fullmatch(args.collection):
        raise ValueError("Invalid collection: use a single folder name with letters, digits, dots, underscores or hyphens")
    target = directory(gallery / args.collection) if args.collection is not None else gallery
    result = publish_batch(state, args.batch, target)
    json_out(result)
    return 2 if result["errors"] else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=Path(os.environ.get("STATE_DIR", "/state")))
    parser.add_argument("--input-dir", type=Path, default=Path(os.environ.get("INPUT_DIR", "/input")))
    parser.add_argument("--publish-dir", type=Path, default=Path(os.environ.get("PUBLISH_DIR", "/publish")))
    sub = parser.add_subparsers(dest="command", required=True)
    fetch = sub.add_parser("fetch", help="Stage clips from an authorized Instagram profile via anonymous discovery")
    fetch.add_argument("--profile", required=True, help="Instagram handle without @")
    fetch.add_argument("--limit", type=int, default=0)
    export = sub.add_parser("stage-export", help="Stage a supplied MP4, directory, or ZIP from the intake mount")
    export.add_argument("--input", type=Path, default=Path("."))
    export.add_argument("--limit", type=int, default=0)
    sub.add_parser("status", help="List batches without exposing source or destination paths")
    details = sub.add_parser("show", help="Inspect the manifest before publishing a batch")
    details.add_argument("--batch", required=True)
    release = sub.add_parser("publish", help="Release the explicitly selected batch to the gallery mount")
    release.add_argument("--batch", required=True)
    release.add_argument("--collection", help="Existing folder directly under the Fireshare videos directory")
    args = parser.parse_args(argv)
    role = os.environ.get("IMPORT_ROLE")
    if role and args.command not in {
        "stager": {"fetch", "stage-export", "status", "show"},
        "publisher": {"publish", "status", "show"},
    }.get(role, set()):
        parser.error("this command is not available in this service")
    if not 0 <= getattr(args, "limit", 0) <= MAX_ITEMS:
        parser.error(f"--limit must be in 0..{MAX_ITEMS}")
    os.umask(0o027)
    try:
        if args.command in ("fetch", "stage-export"):
            return stage(args)
        if args.command == "publish":
            return publish(args)
        if args.command == "show":
            _, report = manifest(args.state_dir, args.batch)
            json_out(report)
        else:
            batches = args.state_dir / "batches"
            listing = []
            if batches.exists():
                for batch in sorted(directory(batches).iterdir(), reverse=True):
                    if BATCH.fullmatch(batch.name) and (batch / "manifest.json").is_file():
                        _, report = manifest(args.state_dir, batch.name)
                        listing.append({k: report[k] for k in ("batch", "finished", "kind", "staged", "coverage", "publishable")})
            json_out(listing)
    except (ImportLimitError, ValueError, OSError) as exc:
        print(f"Import error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
