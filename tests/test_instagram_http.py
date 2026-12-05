"""Host integration: real HTTP login/API, daemon processes, migrations and scanner.

Uses the same isolated fixture adapter as the Docker test. This supplements the
Docker test, and cannot prove container mount or network isolation by itself.
"""

import importlib.util
import json
import os
from pathlib import Path
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "docker"
spec = importlib.util.spec_from_file_location("ava_docker_runner", FIXTURES / "run.py")
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class InstagramHttpTests(unittest.TestCase):
    def test_real_http_workers_scanner_cancellation_and_restart(self):
        with tempfile.TemporaryDirectory(prefix="ava-http-") as temporary:
            base = Path(temporary)
            for path in ("data", "videos", "images", "processed", "state", "jobs/control", "jobs/progress", "jobs/results"):
                (base / path).mkdir(parents=True, exist_ok=True)
            app_port, source_port = free_port(), free_port()
            env = dict(os.environ, DATA_DIRECTORY=str(base / "data"), VIDEO_DIRECTORY=str(base / "videos"),
                       IMAGE_DIRECTORY=str(base / "images"), PROCESSED_DIRECTORY=str(base / "processed"),
                       AVA_IMPORT_JOBS=str(base / "jobs"), STATE_DIR=str(base / "state"),
                       AVA_IMPORT_ENABLED="true", AVA_IMPORTER_PATH=str(ROOT / "instagram-importer"),
                       AVA_FIXTURE_PORT=str(source_port), ADMIN_USERNAME="test-admin",
                       ADMIN_PASSWORD="synthetic-test-password", SECRET_KEY="isolated-http-test-secret",
                       ENVIRONMENT="test", DISCORD_WEBHOOK_URL="", GENERIC_WEBHOOK_URL="",
                       GENERIC_WEBHOOK_PAYLOAD="", FIRESHARE_START_SCHEDULER="0", FS_LOGLEVEL="ERROR",
                       PYTHONPATH=os.pathsep.join([str(ROOT / "app" / "server"), str(ROOT / "instagram-importer"),
                                                 str(FIXTURES)]))
            processes = []
            log = open(base / "processes.log", "w+")

            def start(arguments):
                process = subprocess.Popen([sys.executable, *arguments], cwd=ROOT, env=env,
                                           stdout=log, stderr=log, start_new_session=True)
                processes.append(process)
                return process

            def stop(process, force=False):
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL if force else signal.SIGTERM)
                    try:
                        process.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait(timeout=5)

            def downloader():
                return start(["-c", "import downloader,web_worker; "
                              f"downloader.BASE='http://127.0.0.1:{source_port}'; "
                              "raise SystemExit(web_worker.main())"])

            try:
                migration = subprocess.run([sys.executable, "-m", "flask", "--app", "fireshare:create_app()",
                                            "db", "upgrade"], cwd=ROOT, env=env, stdout=log, stderr=log, timeout=60)
                self.assertEqual(migration.returncode, 0, "Real database migration failed")
                start([str(FIXTURES / "mock_source.py")])
                for _ in range(100):
                    try:
                        with urlopen(f"http://127.0.0.1:{source_port}/health", timeout=1) as response:
                            self.assertTrue(json.load(response)["ready"])
                        break
                    except OSError:
                        time.sleep(.1)
                else:
                    self.fail("Fixture source did not start")
                server = start(["-m", "flask", "--app", "fireshare:create_app()", "run", "--host", "127.0.0.1",
                                "--port", str(app_port), "--no-reload"])
                admin, anonymous = runner.Api(f"http://127.0.0.1:{app_port}"), runner.Api(f"http://127.0.0.1:{app_port}")
                runner.wait_ready(admin, 30)
                admin.login()
                download = downloader()
                publish = start(["-m", "fireshare.instagram_worker"])
                config = admin.call("/api/admin/config")
                config["app_config"]["video_defaults"]["private"] = False
                admin.call("/api/admin/config", "PUT", {"config": config})
                admin.call("/api/admin/folders/create", "POST", {"name": "Instagram_Test"}, expected=201)
                folder = next(f for f in admin.call("/api/instagram-imports/folders")["folders"]
                              if f["name"] == "Instagram_Test")

                def no_public():
                    self.assertEqual(anonymous.call("/api/videos/public?sort=updated_at%20desc")["videos"], [])

                def submit(path):
                    return admin.call("/api/instagram-imports", "POST", {
                        "url": "https://www.instagram.com/" + path, "folder_id": folder["id"],
                        "permission_confirmed": True,
                    }, expected=202)["job"]["id"]

                def wait_job(job_id, status="imported", predicate=None):
                    deadline = time.monotonic() + 45
                    while time.monotonic() < deadline:
                        job = admin.call("/api/instagram-imports/" + job_id)["job"]
                        no_public()
                        if predicate and predicate(job):
                            return job
                        if not predicate and job["status"] in runner.TERMINAL:
                            self.assertEqual(job["status"], status, job)
                            return job
                        time.sleep(.1)
                    self.fail(f"Job did not reach expected state: {job!r}")

                def indexed(count):
                    records = admin.call("/api/videos?sort=updated_at%20desc")["videos"]
                    self.assertEqual(len(records), count)
                    self.assertTrue(all(v["available"] and v["info"]["private"] for v in records))
                    with sqlite3.connect(base / "data" / "db.sqlite") as connection:
                        rows = connection.execute(
                            "SELECT v.folder_id,v.available,i.private,f.path FROM video v "
                            "JOIN video_info i ON i.video_id=v.video_id JOIN media_folder f ON f.id=v.folder_id"
                        ).fetchall()
                    self.assertEqual(len(rows), count)
                    self.assertTrue(all(r == (folder["id"], 1, 1, "Instagram_Test") for r in rows), rows)
                    self.assertEqual(len(list((base / "videos" / "Instagram_Test").glob("*.mp4"))), count)
                    no_public()

                profile_id = submit("fixture/")
                profile = wait_job(profile_id)
                self.assertEqual(profile["counts"]["imported"], 3)
                indexed(3)
                wait_job(submit("fixture/?igsh=ignored"))
                indexed(3)
                wait_job(submit("reel/Single/"))
                indexed(4)
                wait_job(submit("p/Mixed/"))
                indexed(5)
                wait_job(submit("p/Photo/"), "empty")
                partial = wait_job(submit("blocked/"), "incomplete")
                self.assertEqual(partial["counts"]["downloaded"], 1)
                wait_job(submit("loginwall/"), "incomplete")
                indexed(5)

                slow_id = submit("slow/")
                wait_job(slow_id, predicate=lambda j: j["counts"]["downloaded"] >= 1)
                admin.call(f"/api/instagram-imports/{slow_id}/cancel", "POST", {}, expected=(200, 202))
                wait_job(slow_id, "cancelled")
                indexed(5)
                admin.call(f"/api/instagram-imports/{slow_id}/resume", "POST", {}, expected=(200, 202))
                wait_job(slow_id)
                indexed(6)

                restart_id = submit("slow_restart/")
                wait_job(restart_id, predicate=lambda j: j["counts"]["downloaded"] >= 1)
                stop(download, force=True)
                indexed(6)
                download = downloader()
                wait_job(restart_id)
                indexed(7)

                # Make the real scanner fail AFTER its Video-row commit, before
                # its symlink/VideoInfo commit. Retrying must repair that state.
                links = base / "processed" / "video_links"
                prior_mode = stat.S_IMODE(links.stat().st_mode)
                links.chmod(0o500)
                try:
                    retry_id = submit("reel/IndexRetry/")
                    wait_job(retry_id, "index_failed")
                    self.assertTrue((base / "videos" / "Instagram_Test" / "IndexRetry.mp4").is_file())
                finally:
                    links.chmod(prior_mode)
                with urlopen(f"http://127.0.0.1:{source_port}/stats", timeout=5) as response:
                    reads_before = json.load(response)["/media/IndexRetry.mp4"]
                admin.call(f"/api/instagram-imports/{retry_id}/retry-index", "POST", {}, expected=(200, 202))
                wait_job(retry_id)
                indexed(8)
                with urlopen(f"http://127.0.0.1:{source_port}/stats", timeout=5) as response:
                    self.assertEqual(json.load(response)["/media/IndexRetry.mp4"], reads_before,
                                     "Retry indexing re-downloaded media")

                # The browser can close and reopen using a new HTTP session after
                # the web server and publisher processes have both restarted.
                stop(server)
                stop(publish)
                server = start(["-m", "flask", "--app", "fireshare:create_app()", "run", "--host", "127.0.0.1",
                                "--port", str(app_port), "--no-reload"])
                publish = start(["-m", "fireshare.instagram_worker"])
                reopened = runner.Api(admin.base)
                runner.wait_ready(reopened, 30)
                reopened.login()
                self.assertEqual(reopened.call("/api/instagram-imports/" + profile_id)["job"]["status"], "imported")
                indexed(8)
                self.assertIs(admin.call("/api/admin/config")["app_config"]["video_defaults"]["private"], False)
            except BaseException:
                log.flush()
                log.seek(0)
                print("\nHost integration process logs (tail):\n" + log.read()[-16000:], file=sys.stderr)
                raise
            finally:
                for process in reversed(processes):
                    stop(process)
                log.close()


if __name__ == "__main__":
    unittest.main()
