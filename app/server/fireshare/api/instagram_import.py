"""Session-authenticated administrator API; HTTP requests never download media."""

import os
import uuid
from urllib.parse import urlsplit

from flask import current_app, jsonify, request
from flask_login import current_user

from . import api
from .decorators import demo_restrict, json_body, strict_admin_required
from ..instagram_jobs import destination, enabled, importer_modules, store
from ..models import MediaFolder


def _origin(value):
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
            return None
        return parsed.scheme, parsed.hostname.lower(), parsed.port or (443 if parsed.scheme == "https" else 80)
    except (ValueError, TypeError):
        return None


def _guard():
    if not enabled():
        return jsonify(error="Instagram web imports are not enabled. Use the Ava Compose stack and build."), 503
    if request.method == "POST":
        # A non-simple header requires a preflight across origins. Fireshare's
        # credentialed CORS is off by default and only allows explicit origins.
        if request.headers.get("X-Requested-With") != "XMLHttpRequest" or not request.is_json:
            return jsonify(error="Use the authenticated JSON import form."), 403
        origin = request.headers.get("Origin")
        allowed = {_origin(request.host_url)}
        # Bundled nginx terminates plain HTTP even when an existing reverse
        # proxy serves HTTPS. It forwards Host but its own $scheme. Accept only
        # the HTTPS upgrade of that same host/port, not forwarded headers or an
        # arbitrary requesting origin.
        internal = _origin(request.host_url)
        if internal and internal[0] == "http":
            allowed.add(("https", internal[1], 443 if internal[2] == 80 else internal[2]))
        configured_domain = current_app.config.get("DOMAIN") or ""
        if configured_domain:
            allowed.add(_origin(configured_domain if "://" in configured_domain else "https://" + configured_domain))
        allowed.update(_origin(value.strip()) for value in os.getenv("CORS_ORIGINS", "").split(",") if value.strip() != "*")
        allowed.discard(None)
        if (origin is not None and _origin(origin) not in allowed) or (
                origin is None and request.headers.get("Sec-Fetch-Site") == "cross-site"):
            return jsonify(error="Cross-origin import requests are not allowed."), 403
    return None


@api.route("/api/instagram-imports/folders", methods=["GET"])
@strict_admin_required
@demo_restrict
def instagram_import_folders():
    rejected = _guard()
    if rejected:
        return rejected
    folders = []
    for candidate in MediaFolder.query.filter_by(media_type="video").order_by(MediaFolder.path):
        try:
            with destination(candidate.id) as (folder, _, __):
                folders.append({"id": folder.id, "name": folder.path})
        except (ValueError, OSError):
            continue
    return jsonify(folders=folders)


@api.route("/api/instagram-imports", methods=["GET", "POST"])
@strict_admin_required
@demo_restrict
@json_body
def instagram_imports():
    rejected = _guard()
    if rejected:
        return rejected
    try:
        jobs = store()
        if request.method == "GET":
            return jsonify(jobs=[jobs.snapshot(job) for job in reversed(list(jobs.requests()))])
        body = request.json_body
        if set(body) - {"url", "folder_id", "permission_confirmed"}:
            return jsonify(error="Only an Instagram URL, existing folder ID and permission confirmation are accepted."), 400
        if body.get("permission_confirmed") is not True:
            return jsonify(error="Confirm that you own or have permission to copy this media."), 400
        _, source, shared = importer_modules()
        url = source.normalize_instagram_url(body.get("url"))
        with destination(body.get("folder_id")) as (folder, _, __):
            # One app-wide lock bounds the queue across all gunicorn workers.
            with shared.file_lock(jobs.root / "control" / ".queue.lock", create=True):
                saved = list(jobs.requests())
                active = [job for job in saved if jobs.snapshot(job)["status"] in shared.ACTIVE]
                same = next((job for job in active if job["url"] == url and job["folder_id"] == folder.id), None)
                if same:
                    return jsonify(job=jobs.snapshot(same)), 200
                if len(active) >= shared.MAX_PENDING_JOBS or len(saved) >= shared.MAX_SAVED_JOBS:
                    return jsonify(error="The import job queue is full. Finish or cancel pending jobs before adding more."), 429
                created = shared.now()
                job_id = created[:19].replace("-", "").replace(":", "") + "Z-" + uuid.uuid4().hex[:12]
                source_kind = "profile" if len(urlsplit(url).path.strip("/").split("/")) == 1 else (
                    "reel" if "/reel/" in url else "post")
                job = {"id": job_id, "url": url, "source_kind": source_kind, "folder_id": folder.id,
                       "folder_uuid": folder.uuid, "folder_name": folder.path,
                       "created_at": created, "requested_by": current_user.id, "permission_confirmed": True,
                       "attempt": 1, "index_attempt": 0, "action": "download", "cancel_requested": False}
                with jobs.lock(job_id, create=True):
                    job = jobs.write("control", job_id, job)
        return jsonify(job=jobs.snapshot(job)), 202
    except ValueError:
        return jsonify(error="Use a supported Instagram profile, Reel or video-post URL and an existing video folder."), 400
    except OSError:
        return jsonify(error="Import job storage or the selected folder is unavailable."), 503


@api.route("/api/instagram-imports/<job_id>", methods=["GET"])
@strict_admin_required
@demo_restrict
def instagram_import_status(job_id):
    rejected = _guard()
    if rejected:
        return rejected
    try:
        jobs = store()
        job = jobs.read("control", job_id)
        return (jsonify(job=jobs.snapshot(job)), 200) if job else (jsonify(error="Import job not found."), 404)
    except ValueError:
        return jsonify(error="Import job not found."), 404
    except OSError:
        return jsonify(error="Import job storage is unavailable."), 503


@api.route("/api/instagram-imports/<job_id>/<action>", methods=["POST"])
@strict_admin_required
@demo_restrict
@json_body
def instagram_import_action(job_id, action):
    rejected = _guard()
    if rejected:
        return rejected
    if action not in {"cancel", "resume", "retry-index"} or request.json_body:
        return jsonify(error="Unsupported import action."), 400
    try:
        jobs = store()
        job = jobs.read("control", job_id)
        if not job:
            return jsonify(error="Import job not found."), 404
        with jobs.lock(job_id):
            job = jobs.read("control", job_id)
            status = jobs.snapshot(job)
            capability = {"cancel": "can_cancel", "resume": "can_resume", "retry-index": "can_retry_index"}[action]
            if not status[capability]:
                return jsonify(error="This action is unavailable in the job's current state."), 409
            if action == "cancel":
                job["cancel_requested"] = True
            else:
                with destination(job["folder_id"], job["folder_uuid"]):
                    pass
                job["cancel_requested"] = False
                if action == "resume":
                    job.update(attempt=job["attempt"] + 1, index_attempt=0, action="download")
                else:
                    job.update(index_attempt=job.get("index_attempt", 0) + 1, action="index")
            job = jobs.write("control", job_id, job)
        return jsonify(job=jobs.snapshot(job)), 202
    except ValueError:
        return jsonify(error="The job or selected folder is unavailable."), 400
    except OSError:
        return jsonify(error="Import job storage or the selected folder is unavailable."), 503
