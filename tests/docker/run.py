#!/usr/bin/env python3
"""Build and exercise an isolated Ava stack using synthetic videos and HTTP fixtures.

Run from any directory: python3 tests/docker/run.py
Requires a working Docker daemon and Compose v2, and >10 GiB free disk space.
No live Instagram account, credentials, library directory or application is used.
"""

import argparse
from http.cookiejar import CookieJar
import json
import os
from pathlib import Path
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener
import uuid

ROOT = Path(__file__).resolve().parents[2]
TERMINAL = {"imported", "incomplete", "cancelled", "index_failed", "failed", "empty"}


def require(condition, message):
    if not condition:
        raise AssertionError(message)


class Api:
    def __init__(self, base):
        self.base = base
        # Test requests target loopback directly, regardless of runner proxy env.
        self.opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))

    def call(self, path, method="GET", body=None, expected=200, timeout=30, parse_json=True):
        data = json.dumps(body).encode() if body is not None else None
        req = Request(self.base + path, data=data, method=method, headers={
            "Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest",
            "Origin": self.base,
        })
        try:
            with self.opener.open(req, timeout=timeout) as response:
                status, payload = response.status, response.read()
        except HTTPError as exc:
            status, payload = exc.code, exc.read()
        accepted = expected if isinstance(expected, tuple) else (expected,)
        require(status in accepted, f"{method} {path}: expected {accepted}, got {status}: {payload[:800]!r}")
        # Auth denials may be HTML from nginx/Flask. Status-only checks opt out
        # explicitly; successful API operations retain strict JSON decoding.
        if not parse_json:
            return None
        return json.loads(payload) if payload else None

    def login(self):
        self.call("/api/login", "POST", {"username": "test-admin", "password": "synthetic-test-password"})


def wait_ready(api, seconds=60):
    deadline = time.monotonic() + seconds
    last_error = "No HTTP request completed"
    while time.monotonic() < deadline:
        try:
            api.call("/api/loggedin", timeout=min(5, max(1, deadline - time.monotonic())))
            return
        except (URLError, OSError, AssertionError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            time.sleep(1)
    raise AssertionError(f"Fireshare at {api.base} did not become ready: {last_error}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-build", action="store_true", help="Use previously built local test images")
    args = parser.parse_args()
    if not shutil.which("docker"):
        print("NOT RUN: Docker is not installed; this test needs a Docker daemon and Compose v2.", file=sys.stderr)
        return 2
    for command in (["docker", "info"], ["docker", "compose", "version"]):
        check = subprocess.run(command, capture_output=True, text=True)
        if check.returncode:
            print("NOT RUN: Docker/Compose unavailable: " + check.stderr[:500], file=sys.stderr)
            return 2

    project = "ava-import-test-" + uuid.uuid4().hex[:10]
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with tempfile.TemporaryDirectory(prefix="ava-import-e2e-") as temp:
        base = Path(temp)
        for name in ("data", "processed", "images", "videos", "private/intake", "private/state",
                     "private/jobs/control", "private/jobs/progress", "private/jobs/results"):
            (base / name).mkdir(parents=True, mode=0o700, exist_ok=True)
        env = dict(os.environ, AVA_ADMIN_USERNAME="test-admin", AVA_ADMIN_PASSWORD="synthetic-test-password",
                   AVA_UID=str(os.getuid()), AVA_GID=str(os.getgid()), AVA_PORT=str(port),
                   AVA_DATA_DIR=str(base / "data"), AVA_PROCESSED_DIR=str(base / "processed"),
                   AVA_IMAGES_DIR=str(base / "images"), AVA_VIDEOS_DIR=str(base / "videos"),
                   AVA_PRIVATE_DIR=str(base / "private"), AVA_FIRESHARE_IMAGE="ava-media-center:e2e")
        compose = ["docker", "compose", "--env-file", os.devnull, "--project-name", project,
                   "-f", str(ROOT / "compose.media.yml"), "-f", str(ROOT / "tests/docker/compose.yml")]

        def dc(*arguments, capture=False, check=True):
            result = subprocess.run(compose + list(arguments), env=env, cwd=ROOT, check=check,
                                    capture_output=capture, text=True)
            return result.stdout.strip() if capture else result

        def inspect_service(service):
            cid = dc("ps", "--all", "-q", service, capture=True)
            if not cid:
                return None
            return json.loads(subprocess.check_output(["docker", "inspect", cid], text=True))[0]

        def diagnostics():
            # Select only non-secret fields; a full inspect dump includes env.
            print("Docker HTTP/network diagnostics:", flush=True)
            for service in ("fireshare", "instagram-download-worker", "instagram-publish-worker", "mock-source"):
                try:
                    inspection = inspect_service(service)
                    if inspection is None:
                        print(f"{service}: no container", flush=True)
                        continue
                    print(json.dumps({
                        "service": service,
                        "state": inspection["State"]["Status"],
                        "health": inspection["State"].get("Health", {}).get("Status"),
                        "ports": inspection["NetworkSettings"]["Ports"],
                        "networks": list(inspection["NetworkSettings"]["Networks"]),
                    }), flush=True)
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    print(f"{service}: diagnostics unavailable ({type(exc).__name__})", flush=True)

        try:
            if not args.no_build:
                dc("build", "fireshare", "instagram-download-worker")
            dc("up", "-d", "--wait", "--wait-timeout", "240")
            web_container = inspect_service("fireshare")
            bindings = web_container["NetworkSettings"]["Ports"].get("80/tcp") or []
            require(any(binding["HostIp"] == "127.0.0.1" and binding["HostPort"] == str(port)
                        for binding in bindings),
                    f"Docker did not publish Fireshare's localhost HTTP port; actual bindings: {bindings!r}")
            fixture_network = json.loads(subprocess.check_output(
                ["docker", "network", "inspect", project + "_default"], text=True))[0]
            require(fixture_network["Internal"], "Source fixture network must remain internal")
            admin, anonymous = Api(f"http://127.0.0.1:{port}"), Api(f"http://127.0.0.1:{port}")
            wait_ready(admin)
            admin.login()
            anonymous.call("/api/instagram-imports", expected=401, parse_json=False)
            anonymous.call("/api/instagram-imports", "POST", {}, expected=401, parse_json=False)

            # Assert the real container boundary, not just application policy.
            for service in ("fireshare", "instagram-download-worker", "instagram-publish-worker"):
                inspection = inspect_service(service)
                mounts = {m["Destination"]: m for m in inspection["Mounts"]}
                require("/var/run/docker.sock" not in mounts, "No Docker socket may be mounted")
                if service == "fireshare":
                    require(set(inspection["NetworkSettings"]["Networks"]) == {project + "_ingress"},
                            "Web ingress must be separate from the source fixture network")
                    require("/state" not in mounts and "/input" not in mounts,
                            "Fireshare must never receive private media staging")
                elif service == "instagram-download-worker":
                    require(set(inspection["NetworkSettings"]["Networks"]) == {project + "_default"},
                            "Downloader must stay exclusively on the internal fixture network")
                    require("/videos" not in mounts and "/data" not in mounts,
                            "Network downloader must not receive library or application DB")
                    require(not mounts["/jobs/control"]["RW"], "Downloader cannot edit trusted requests")
                else:
                    require(inspection["HostConfig"]["NetworkMode"] == "none", "Publisher must have no network")
                    require(not mounts["/jobs/control"]["RW"], "Publisher cannot edit trusted requests")

            # Deliberately choose PUBLIC instance defaults. Import visibility must
            # be private at creation, including scheduled scans racing a copy.
            config = admin.call("/api/admin/config")
            config["app_config"]["video_defaults"]["private"] = False
            admin.call("/api/admin/config", "PUT", {"config": config})
            admin.call("/api/admin/folders/create", "POST", {"name": "Instagram_Test"}, expected=201)
            folder = next(f for f in admin.call("/api/instagram-imports/folders")["folders"]
                          if f["name"] == "Instagram_Test")

            def public_empty():
                public = anonymous.call("/api/videos/public?sort=updated_at%20desc")["videos"]
                require(public == [], f"Importer leaked videos into the anonymous public feed: {public!r}")

            def submit(url):
                result = admin.call("/api/instagram-imports", "POST", {
                    "url": url, "folder_id": folder["id"], "permission_confirmed": True,
                }, expected=(200, 201, 202))
                return result["job"]["id"]

            def wait_job(job_id, expected="imported", predicate=None):
                deadline, previous = time.monotonic() + 180, None
                while time.monotonic() < deadline:
                    job = admin.call("/api/instagram-imports/" + job_id)["job"]
                    public_empty()
                    if job["status"] != previous:
                        print(f"Job {job_id}: {job['status']} {job.get('counts', {})}", flush=True)
                        previous = job["status"]
                    if predicate and predicate(job):
                        return job
                    if not predicate and job["status"] in TERMINAL:
                        require(job["status"] == expected, f"Unexpected terminal job: {job!r}")
                        return job
                    time.sleep(0.5)
                raise AssertionError(f"Job did not finish: {job!r}")

            def indexed(expected_count):
                # Verify actual authenticated API results AND actual isolated DB
                # folder assignment. An empty public feed cannot satisfy this test.
                videos = admin.call("/api/videos?sort=updated_at%20desc")["videos"]
                require(len(videos) == expected_count, f"Expected {expected_count} indexed videos: {videos!r}")
                require(all(v["available"] and v["info"]["private"] for v in videos),
                        "Imported API records must be available and link-only")
                require(all(v["path"].startswith("Instagram_Test/") for v in videos), "Wrong API folder paths")
                code = (
                    "import sqlite3,json; c=sqlite3.connect('/data/db.sqlite'); "
                    "print(json.dumps(c.execute('SELECT v.video_id,v.folder_id,v.available,i.private,f.path "
                    "FROM video v JOIN video_info i ON i.video_id=v.video_id "
                    "JOIN media_folder f ON f.id=v.folder_id').fetchall()))"
                )
                rows = json.loads(dc("exec", "-T", "fireshare", "python", "-c", code, capture=True))
                require(len(rows) == expected_count, f"Actual scanner records missing: {rows!r}")
                require(all(r[1] == folder["id"] and r[2] == 1 and r[3] == 1 and r[4] == "Instagram_Test"
                            for r in rows), f"Incorrect indexed folder/privacy: {rows!r}")
                require(len(list((base / "videos" / "Instagram_Test").glob("*.mp4"))) == expected_count,
                        "Repeated import created extra files")
                public_empty()

            profile_id = submit("https://www.instagram.com/fixture/")
            profile = wait_job(profile_id)
            require(profile["counts"]["downloaded"] == 3 and profile["counts"]["imported"] == 3,
                    f"Multi-page and duplicate profile coverage was wrong: {profile!r}")
            indexed(3)
            wait_job(submit("https://instagram.com/fixture/?utm_source=test"))
            indexed(3)
            wait_job(submit("https://www.instagram.com/reel/Single/"))
            indexed(4)
            wait_job(submit("https://www.instagram.com/p/Mixed/"))
            indexed(5)
            wait_job(submit("https://www.instagram.com/p/Photo/"), expected="empty")
            indexed(5)
            blocked = wait_job(submit("https://www.instagram.com/blocked/"), expected="incomplete")
            require(blocked["counts"]["downloaded"] == 1, "Partial fixture must actually stage one video")
            indexed(5)
            wait_job(submit("https://www.instagram.com/loginwall/"), expected="incomplete")
            indexed(5)

            slow_id = submit("https://www.instagram.com/slow/")
            wait_job(slow_id, predicate=lambda j: j["counts"]["downloaded"] >= 1)
            admin.call(f"/api/instagram-imports/{slow_id}/cancel", "POST", {}, expected=(200, 202))
            wait_job(slow_id, expected="cancelled")
            indexed(5)
            admin.call(f"/api/instagram-imports/{slow_id}/resume", "POST", {}, expected=(200, 202))
            wait_job(slow_id)
            indexed(6)
            restart_id = submit("https://www.instagram.com/slow_restart/")
            wait_job(restart_id, predicate=lambda j: j["counts"]["downloaded"] >= 1)
            dc("kill", "-s", "SIGKILL", "instagram-download-worker")
            dc("up", "-d", "instagram-download-worker")
            wait_job(restart_id)
            indexed(7)

            # Fail the actual scanner between its Video and VideoInfo commits.
            # Repairing permissions and retrying indexing must recover both rows
            # without a second request for the fixture's source bytes.
            links = base / "processed" / "video_links"
            prior_mode = stat.S_IMODE(links.stat().st_mode)
            links.chmod(0o500)
            try:
                retry_id = submit("https://www.instagram.com/reel/IndexRetry/")
                wait_job(retry_id, expected="index_failed")
                require((base / "videos" / "Instagram_Test" / "IndexRetry.mp4").is_file(),
                        "Index failure did not preserve the copied file")
            finally:
                links.chmod(prior_mode)

            def source_reads():
                code = ("import json,urllib.request; "
                        "print(json.load(urllib.request.urlopen('http://127.0.0.1:8090/stats'))"
                        "['/media/IndexRetry.mp4'])")
                return int(dc("exec", "-T", "mock-source", "python", "-c", code, capture=True))

            reads_before = source_reads()
            admin.call(f"/api/instagram-imports/{retry_id}/retry-index", "POST", {}, expected=(200, 202))
            wait_job(retry_id)
            indexed(8)
            require(source_reads() == reads_before, "Retry indexing re-downloaded media")

            # Status survives all worker/web processes being recreated and a new
            # authenticated browser session. Completed imports do not run again.
            dc("restart", "fireshare", "instagram-download-worker", "instagram-publish-worker")
            wait_ready(admin)
            reopened = Api(admin.base)
            reopened.login()
            persisted = reopened.call("/api/instagram-imports/" + profile_id)["job"]
            require(persisted["status"] == "imported", "Job status did not survive process restart")
            indexed(8)
            require(admin.call("/api/admin/config")["app_config"]["video_defaults"]["private"] is False,
                    "Importer changed the instance's default visibility")
            print("PASS: Docker URL → paginated source → verified private batch → copy → actual scanner records.")
            print("PASS: selected folder, single Reel/post, duplicate listings, photos, repeat imports, source denial,")
            print("      cancel/resume, crash recovery, indexing retry, persistent status and anonymous feed exclusion with PUBLIC defaults; isolation mounts verified.")
            return 0
        except BaseException:
            diagnostics()
            dc("logs", "--no-color", "--tail", "120", check=False)
            raise
        finally:
            dc("down", "--volumes", "--remove-orphans", check=False)


if __name__ == "__main__":
    raise SystemExit(main())
