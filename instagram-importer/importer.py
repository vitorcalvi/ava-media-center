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
ITEM = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,80}\Z")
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
    finally:
        Path(temp).unlink(missing_ok=True)


def directory(path, create=False):
    if create:
        path.mkdir(mode=0o750, parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise ValueError(f"Not a regular directory: {path}")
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


def min_free(path, next_bytes=0):
    if shutil.disk_usage(path).free - next_bytes < MIN_FREE_BYTES:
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


def stage(args):
    state = directory(args.state_dir, create=True)
    if args.command == "stage-export":
        # The Compose service mounts the authorized intake area read-only. Confine
        # explicit input to that mount rather than allowing container file reads.
        intake = directory(args.input_dir).resolve()
        candidate = args.input if args.input.is_absolute() else intake / args.input
        if not candidate.resolve().is_relative_to(intake):
            raise ValueError("Export input must be inside the intake directory")
        for part in [candidate, *candidate.parents]:
            if part == intake:
                break
            if part.is_symlink():
                raise ValueError("Export input may not traverse symlinks")
    with lock(state, ".stage.lock"):
        min_free(state)
        batch_id = f"{utcnow():%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:12]}"
        batch = directory(directory(state / "batches", create=True) / batch_id, create=True)
        media = directory(batch / "media", create=True)
        entries = []
        ids, hashes = set(), set()
        duplicate_count = 0
        budget_used = 0

        def ingest(item_id, stream, source):
            nonlocal duplicate_count, budget_used
            if not isinstance(item_id, str) or not ITEM.fullmatch(item_id):
                raise ValueError("Invalid source item ID")
            if item_id in ids:
                duplicate_count += 1
                return
            if len(entries) >= MAX_ITEMS:
                raise ImportLimitError("Maximum staged clip count reached")
            with tempfile.NamedTemporaryFile(mode="wb", suffix=".part", dir=media, delete=False) as out:
                temp = Path(out.name)
                try:
                    count, digest = write_stream(stream, out, media, MAX_BYTES, MAX_BATCH_BYTES - budget_used)
                    budget_used += count
                except BaseException:
                    temp.unlink(missing_ok=True)
                    raise
            try:
                if digest in hashes:
                    duplicate_count += 1
                    ids.add(item_id)
                    return
                duration = probe(temp)
                name = item_id + ".mp4"
                os.link(temp, media / name)
                entries.append({"item_id": item_id, "bytes": count, "sha256": digest,
                                "duration": duration, "source": source if isinstance(source, str)
                                and CANONICAL_SOURCE.fullmatch(source) else "authorized-export"})
                ids.add(item_id)
                hashes.add(digest)
            finally:
                temp.unlink(missing_ok=True)

        report = {"schema": 1, "batch": batch_id, "started": utcnow().isoformat(),
                  "kind": args.command, "seen": 0, "coverage": "partial", "errors": [], "publishable": False}
        try:
            if args.command == "fetch":
                from instagram_source import collect_instagram
                report["profile"] = args.profile
                result = collect_instagram(args.profile, ingest, args.limit)
            else:
                from export_source import collect_export
                result = collect_export(candidate, ingest, args.limit)
            report.update({key: result[key] for key in ("seen", "coverage", "errors")})
            report["publishable"] = bool(entries)
        except (ImportLimitError, ValueError, OSError) as exc:
            report["errors"].append({"scope": "batch", "error": str(exc) if not isinstance(exc, OSError) else type(exc).__name__})
        except Exception as exc:
            # Source libraries can fail in ways we do not model; keep the report truthful.
            report["errors"].append({"scope": "batch", "error": f"Unexpected {type(exc).__name__}"})
        finally:
            report.update({"finished": utcnow().isoformat(), "staged": len(entries),
                           "duplicates": duplicate_count, "entries": entries})
            atomic_json(batch / "manifest.json", report)
            json_out({k: v for k, v in report.items() if k != "entries"})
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


def inventory(path):
    names = {}
    for child in sorted(path.iterdir()):
        if child.suffix.lower() != ".mp4":
            continue
        try:
            with regular_read(child) as stream:
                names[child.name] = hashlib.file_digest(stream, "sha256").hexdigest()
        except (OSError, ValueError):
            # This entry is still occupied even if it is not safe to open.
            names[child.name] = None
    return names


def validate_entries(report):
    entries = report.get("entries")
    if report.get("publishable") is not True or not isinstance(entries, list) or not 1 <= len(entries) <= MAX_ITEMS:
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
    return entries


def publish(args):
    state = directory(args.state_dir)
    gallery = directory(args.publish_dir).resolve()
    staging = state.resolve()
    if gallery.is_relative_to(staging) or staging.is_relative_to(gallery):
        raise ValueError("Staging and gallery must be separate directories")
    if args.collection is not None and not COLLECTION.fullmatch(args.collection):
        raise ValueError("Invalid collection: use a single folder name with letters, digits, dots, underscores or hyphens")
    target = directory(gallery / args.collection) if args.collection is not None else gallery
    with lock(state, ".publish.lock"):
        batch, report = manifest(state, args.batch)
        entries = validate_entries(report)
        media = directory(batch / "media")
        existing = inventory(target)
        hashes = set(existing.values())
        result = {"batch": args.batch, "published": 0, "already_present": 0, "errors": []}
        for entry in entries:
            name = entry["item_id"] + ".mp4"
            digest = entry["sha256"]
            if name in existing and existing[name] != digest:
                result["errors"].append({"file": name, "error": "Destination exists with different content"})
                continue
            if digest in hashes:
                result["already_present"] += 1
                continue
            temp = None
            try:
                with regular_read(media / name) as src:
                    with tempfile.NamedTemporaryFile(mode="wb", prefix=".publish-", suffix=".part", dir=target, delete=False) as dest:
                        temp = Path(dest.name)
                        size, copied = write_stream(src, dest, target, entry["bytes"])
                        if size != entry["bytes"] or copied != digest:
                            raise ValueError("Staged clip size or checksum changed")
                        os.fchmod(dest.fileno(), 0o644)
                # Hard-link *within* the destination mount, never rename from
                # staging across bind mounts. link() does not replace a collision.
                os.link(temp, target / name)
                hashes.add(digest)
                existing[name] = digest
                result["published"] += 1
            except (OSError, ValueError, ImportLimitError) as exc:
                result["errors"].append({"file": name, "error": type(exc).__name__ if isinstance(exc, OSError) else str(exc)})
                if isinstance(exc, ImportLimitError):
                    break
            finally:
                if temp is not None:
                    temp.unlink(missing_ok=True)
        result["finished"] = utcnow().isoformat()
        atomic_json(batch / "last-publish.json", result)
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
