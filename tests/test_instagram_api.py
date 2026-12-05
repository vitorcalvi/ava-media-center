"""Offline tests of the real Fireshare import endpoints and durable job controls."""

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app" / "server"))
sys.path.insert(0, str(ROOT / "instagram-importer"))

from flask import Flask
from flask_login import LoginManager
from fireshare import db
from fireshare.api import api
from fireshare.instagram_jobs import importer_modules, store
from fireshare.models import MediaFolder, User


HEADERS = {"X-Requested-With": "XMLHttpRequest", "Origin": "http://localhost"}
JOB_ID = "20261205T120000Z-0123456789ab"


class InstagramApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.tmp)
        self.videos = self.root / "videos"
        self.videos.mkdir()
        (self.videos / "Creator videos").mkdir()
        self.jobs = self.root / "jobs"
        for section in ("control", "progress", "results"):
            (self.jobs / section).mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {"AVA_IMPORTER_PATH": str(ROOT / "instagram-importer"), "CORS_ORIGINS": ""}))
        self.app = Flask(__name__)
        self.app.config.update(TESTING=True, SECRET_KEY="isolated-test-key",
                               SQLALCHEMY_DATABASE_URI=f"sqlite:///{self.root / 'db.sqlite'}",
                               SQLALCHEMY_TRACK_MODIFICATIONS=False,
                               PATHS={"video": self.videos}, AVA_IMPORT_ENABLED=True,
                               AVA_IMPORT_JOBS=str(self.jobs), DEMO_MODE=False)
        db.init_app(self.app)
        login = LoginManager(self.app)

        @login.user_loader
        def load_user(user_id):
            user = db.session.get(User, int(user_id))
            return user if user and not user.disabled else None

        self.app.register_blueprint(api)
        with self.app.app_context():
            db.create_all()
            db.session.add_all([
                User(id=1, username="test-admin", admin=True),
                User(id=2, username="test-member", admin=False, permissions=json.dumps(["manage_library", "upload"])),
                User(id=3, username="demo", admin=True),
                User(id=4, username="disabled-admin", admin=True, disabled=True),
                MediaFolder(id=1, path="Creator videos", media_type="video", available=True),
            ])
            db.session.commit()
        self.client = self.app.test_client()
        self.sign_in(1)

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()

    def sign_in(self, user_id, client=None):
        with (client or self.client).session_transaction() as session:
            session.clear()
            if user_id is not None:
                session["_user_id"] = str(user_id)
                session["_fresh"] = True

    def create(self, **overrides):
        body = {"url": "https://www.instagram.com/creator/", "folder_id": 1, "permission_confirmed": True}
        body.update(overrides)
        return self.client.post("/api/instagram-imports", json=body, headers=HEADERS)

    def record(self, section, job_id, **fields):
        with self.app.app_context():
            return store().write(section, job_id, fields)

    def read(self, section, job_id):
        with self.app.app_context():
            return store().read(section, job_id)

    def action(self, job_id, action, body=None):
        return self.client.post(f"/api/instagram-imports/{job_id}/{action}", json=body or {}, headers=HEADERS)

    def test_every_endpoint_requires_admin_including_status_cancel_resume_and_index_retry(self):
        routes = [
            ("GET", "/api/instagram-imports"), ("POST", "/api/instagram-imports"),
            ("GET", "/api/instagram-imports/folders"), ("GET", f"/api/instagram-imports/{JOB_ID}"),
            *[("POST", f"/api/instagram-imports/{JOB_ID}/{action}") for action in ("cancel", "resume", "retry-index")],
        ]
        for user_id, expected in ((None, 401), (2, 403), (4, 401)):
            self.sign_in(user_id)
            for method, path in routes:
                with self.subTest(user_id=user_id, method=method, path=path):
                    result = self.client.open(path, method=method, json={} if method == "POST" else None, headers=HEADERS)
                    self.assertEqual(result.status_code, expected)
        self.assertEqual(list((self.jobs / "control").glob("*.json")), [])

    def test_demo_mode_does_not_bypass_admin_or_mutation_restrictions(self):
        self.app.config["DEMO_MODE"] = True
        for user_id in (2, 3):
            self.sign_in(user_id)
            self.assertEqual(self.create().status_code, 403)
            self.assertEqual(self.client.get("/api/instagram-imports").status_code, 403)

    def test_mutations_require_json_custom_header_and_allowed_origin(self):
        body = {"url": "https://instagram.com/creator/", "folder_id": 1, "permission_confirmed": True}
        for headers in ({}, {"X-Requested-With": "fetch"}, {"Origin": "http://localhost"},
                        {"X-Requested-With": "XMLHttpRequest", "Origin": "https://evil.example"},
                        {"X-Requested-With": "XMLHttpRequest", "Origin": "http://localhost.evil.example"},
                        {"X-Requested-With": "XMLHttpRequest", "Origin": "http://user@localhost"},
                        {"X-Requested-With": "XMLHttpRequest", "Sec-Fetch-Site": "cross-site"}):
            with self.subTest(headers=headers):
                self.assertEqual(self.client.post("/api/instagram-imports", json=body, headers=headers).status_code, 403)
        self.assertEqual(self.client.post("/api/instagram-imports", data=body, headers=HEADERS).status_code, 403)
        self.assertEqual(self.client.post("/api/instagram-imports", json=body, headers={**HEADERS, "Origin": "http://localhost:80"}).status_code, 202)
        with patch.dict(os.environ, {"CORS_ORIGINS": "https://trusted.example"}):
            accepted = self.client.post("/api/instagram-imports", json={**body, "url": "https://instagram.com/another/"},
                                        headers={**HEADERS, "Origin": "https://trusted.example", "Sec-Fetch-Site": "cross-site"})
            self.assertEqual(accepted.status_code, 202)
        with patch.dict(os.environ, {"CORS_ORIGINS": "*"}):
            self.assertEqual(self.client.post("/api/instagram-imports", json=body,
                                             headers={**HEADERS, "Origin": "https://evil.example"}).status_code, 403)

    def test_https_reverse_proxy_and_explicit_domain_keep_origin_validation(self):
        body = {"url": "https://instagram.com/creator/", "folder_id": 1, "permission_confirmed": True}
        response = self.client.post("/api/instagram-imports", base_url="http://localhost", json=body,
                                    headers={**HEADERS, "Origin": "https://localhost"})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(self.client.post("/api/instagram-imports", json=body,
                                         headers={**HEADERS, "Origin": "https://unrelated.example"}).status_code, 403)
        for configured in ("ava.example", "https://ava.example"):
            self.app.config["DOMAIN"] = configured
            accepted = self.client.post("/api/instagram-imports", json=body,
                                        headers={**HEADERS, "Origin": "https://ava.example"})
            self.assertEqual(accepted.status_code, 200)  # same active job is reused
            self.assertEqual(self.client.post("/api/instagram-imports", json=body,
                                             headers={**HEADERS, "Origin": "https://ava.example.evil.test"}).status_code, 403)

    def test_normalizes_profile_reel_post_and_legacy_video_urls_server_side(self):
        for url, normalized, kind in (
            ("https://instagram.com/Creator.Name/?igsh=share#fragment", "https://www.instagram.com/creator.name/", "profile"),
            ("https://www.instagram.com/reel/AbC_123-/?utm_source=ig_web_copy_link", "https://www.instagram.com/reel/AbC_123-/", "reel"),
            ("https://instagram.com/p/Post123", "https://www.instagram.com/p/Post123/", "post"),
            ("https://instagram.com/tv/OldVideo/", "https://www.instagram.com/p/OldVideo/", "post"),
        ):
            with self.subTest(url=url):
                response = self.create(url=url)
                self.assertEqual(response.status_code, 202)
                job = response.get_json()["job"]
                self.assertEqual((job["url"], job["source_kind"]), (normalized, kind))
                self.assertEqual(job["folder_id"], 1)
                self.assertEqual(job["status"], "queued")
                self.assertEqual(job["counts"]["imported"], 0)

    def test_rejects_unsupported_hosts_credentials_encoded_paths_and_fetch_targets(self):
        for url in (None, 3, "", "creator", "http://instagram.com/creator/", "https://example.com/creator/",
                    "https://instagram.com.evil.example/creator/", "https://user:secret@instagram.com/creator/",
                    "https://instagram.com:8443/creator/", "https://127.0.0.1/creator/",
                    "https://[::1]/creator/", "file:///etc/passwd", "https://instagram.com/%2e%2e/",
                    "https://instagram.com/creator/../../accounts/", "https://instagram.com//creator/",
                    "https://instagram.com/stories/creator/", "https://instagram.com/accounts/login/",
                    "https://instagram.com/creator/\n", "https://instagram.com/creator\\evil",
                    "https://instagram.com/creator/;$(touch /tmp/injected)"):
            with self.subTest(url=url):
                response = self.create(url=url)
                self.assertEqual(response.status_code, 400)
                self.assertNotIn("secret", response.get_data(as_text=True))
        self.assertEqual(list((self.jobs / "control").glob("*.json")), [])

    def test_permission_and_folder_id_are_required_and_filesystem_fields_are_rejected(self):
        for permission in (False, None, "true", 1):
            with self.subTest(permission=permission):
                self.assertEqual(self.create(permission_confirmed=permission).status_code, 400)
        for value in (None, "1", True, -1, 0, 999, "../Creator videos", "/videos/Creator videos"):
            with self.subTest(folder_id=value):
                self.assertEqual(self.create(folder_id=value).status_code, 400)
        for key in ("path", "destination", "collection", "state_dir", "cookies", "limit"):
            with self.subTest(key=key):
                self.assertEqual(self.create(**{key: "/unsafe"}).status_code, 400)
        self.assertEqual(list((self.jobs / "control").glob("*.json")), [])

    def test_only_existing_safe_video_folders_are_offered_including_empty_folders(self):
        (self.videos / "image-folder").mkdir()
        (self.videos / "hidden-folder").mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        (self.videos / "escape").symlink_to(outside, target_is_directory=True)
        with self.app.app_context():
            db.session.add_all([
                MediaFolder(id=2, path="missing", media_type="video", available=True),
                MediaFolder(id=3, path="image-folder", media_type="image", available=True),
                MediaFolder(id=4, path="hidden-folder", media_type="video", available=False),
                MediaFolder(id=5, path="escape", media_type="video", available=True),
                MediaFolder(id=6, path="../outside", media_type="video", available=True),
                MediaFolder(id=7, path=str(outside), media_type="video", available=True),
            ])
            db.session.commit()
        response = self.client.get("/api/instagram-imports/folders")
        self.assertEqual(response.status_code, 200)
        # The scanner sets available=False for an empty folder; this is a media
        # count, not a permission flag. A safe existing empty folder is valid.
        self.assertEqual(response.get_json(), {"folders": [{"id": 1, "name": "Creator videos"}, {"id": 4, "name": "hidden-folder"}]})
        self.assertEqual(self.create(folder_id=4).status_code, 202)
        for value in (2, 3, 5, 6, 7):
            with self.subTest(folder_id=value):
                self.assertIn(self.create(folder_id=value).status_code, (400, 503))
        self.assertEqual(list(outside.iterdir()), [])

    def test_symlinked_video_root_component_cannot_escape_validation(self):
        aliased_root = self.root / "alias"
        aliased_root.symlink_to(self.videos, target_is_directory=True)
        self.app.config["PATHS"]["video"] = aliased_root
        self.assertEqual(self.client.get("/api/instagram-imports/folders").get_json(), {"folders": []})
        self.assertEqual(self.create().status_code, 503)

    def test_job_status_survives_new_sessions_and_metadata_store_instances(self):
        job = self.create().get_json()["job"]
        self.record("progress", job["id"], attempt=1, status="downloading",
                    counts={"discovered": 4, "downloaded": 2, "skipped": 1, "failed": 0, "imported": 0})
        other_client = self.app.test_client()
        self.sign_in(1, other_client)
        response = other_client.get(f"/api/instagram-imports/{job['id']}")
        self.assertEqual(response.status_code, 200)
        snapshot = response.get_json()["job"]
        self.assertEqual(snapshot["status"], "downloading")
        self.assertEqual(snapshot["counts"]["downloaded"], 2)
        listing = other_client.get("/api/instagram-imports").get_json()["jobs"]
        self.assertEqual(listing, [snapshot])
        self.assertEqual(self.read("control", job["id"])["folder_id"], 1)
        self.assertFalse(any(self.videos.rglob("*.mp4")))

    def test_cancellation_and_resume_use_persisted_control_and_ignore_previous_attempt_status(self):
        job_id = self.create().get_json()["job"]["id"]
        self.record("progress", job_id, attempt=1, status="downloading", counts={"downloaded": 2})
        cancelled = self.action(job_id, "cancel")
        self.assertEqual(cancelled.status_code, 202)
        self.assertEqual(cancelled.get_json()["job"]["status"], "cancelled")
        self.assertTrue(self.read("control", job_id)["cancel_requested"])
        resumed = self.action(job_id, "resume")
        self.assertEqual(resumed.status_code, 202)
        self.assertEqual(resumed.get_json()["job"]["status"], "queued")
        control = self.read("control", job_id)
        self.assertEqual((control["attempt"], control["action"], control["cancel_requested"]), (2, "download", False))
        self.assertEqual(self.action(job_id, "resume").status_code, 409)

    def test_index_retry_never_creates_a_new_download_attempt(self):
        job_id = self.create().get_json()["job"]["id"]
        self.record("progress", job_id, attempt=1, status="ready_to_publish", counts={"downloaded": 2})
        self.record("results", job_id, attempt=1, index_attempt=0, status="index_failed", counts={"downloaded": 2, "imported": 1})
        prior = self.read("control", job_id)
        response = self.action(job_id, "retry-index")
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.get_json()["job"]["status"], "indexing")
        after = self.read("control", job_id)
        self.assertEqual(after["attempt"], prior["attempt"])
        self.assertEqual((after["index_attempt"], after["action"]), (1, "index"))
        self.assertEqual(self.action(job_id, "retry-index").status_code, 409)

    def test_resume_revalidates_destination_identity_and_rejects_path_overrides(self):
        job_id = self.create().get_json()["job"]["id"]
        self.record("progress", job_id, attempt=1, status="incomplete", message_code="throttled")
        self.assertEqual(self.action(job_id, "resume", {"folder_id": 1}).status_code, 400)
        with self.app.app_context():
            db.session.get(MediaFolder, 1).uuid = "replacement-folder-identity"
            db.session.commit()
        self.assertEqual(self.action(job_id, "resume").status_code, 400)
        self.assertEqual(self.read("control", job_id)["attempt"], 1)

    def test_pending_repeat_submit_reuses_job_and_queue_is_bounded(self):
        job = self.create().get_json()["job"]
        again = self.create()
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.get_json()["job"]["id"], job["id"])
        with self.app.app_context():
            shared = importer_modules()[2]
        with patch.object(shared, "MAX_PENDING_JOBS", 1):
            response = self.create(url="https://instagram.com/another/")
            self.assertEqual(response.status_code, 429)
        self.assertEqual(len(list((self.jobs / "control").glob("*.json"))), 1)

    def test_responses_whitelist_messages_and_omit_credentials_paths_and_share_links(self):
        job_id = self.create(url="https://instagram.com/creator/?igsh=private-tracking-token").get_json()["job"]["id"]
        self.record("progress", job_id, attempt=1, status="incomplete", message_code="unknown-internal-message",
                    message="/state/batches/secret.mp4 secret-cookie", errors=["https://cdninstagram.com/x?signature=secret"],
                    path="/private/staging", source_credentials="secret-cookie", counts={"downloaded": 1})
        response = self.client.get(f"/api/instagram-imports/{job_id}")
        serialized = response.get_data(as_text=True)
        for secret in ("private-tracking-token", "secret-cookie", "/state", "/private", "/videos", "signature", "folder_uuid", "requested_by"):
            self.assertNotIn(secret, serialized)
        value = response.get_json()["job"]
        self.assertFalse(any("share" in key or "path" in key or "token" in key for key in value))
        self.assertEqual(value["counts"]["imported"], 0)
        self.assertNotEqual(value["status"], "imported")

    def test_disabled_feature_is_explicit_and_never_queues_work(self):
        self.app.config["AVA_IMPORT_ENABLED"] = False
        for method, path in (("GET", "/api/instagram-imports"), ("GET", "/api/instagram-imports/folders"),
                             ("POST", "/api/instagram-imports"), ("GET", f"/api/instagram-imports/{JOB_ID}"),
                             ("POST", f"/api/instagram-imports/{JOB_ID}/resume")):
            with self.subTest(method=method, path=path):
                result = self.client.open(path, method=method, json={} if method == "POST" else None, headers=HEADERS)
                self.assertEqual(result.status_code, 503)
        self.assertEqual(list((self.jobs / "control").glob("*.json")), [])


if __name__ == "__main__":
    unittest.main()
