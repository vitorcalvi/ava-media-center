"""Workers + real Fireshare scanner/database tests using synthetic MP4s only."""

from datetime import datetime
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "app/server"), str(ROOT / "instagram-importer")]

import importer
import instagram_source
import job_store
import web_worker
from fireshare import create_app, db, logger, util
from fireshare.instagram_jobs import store
from fireshare import instagram_worker
from fireshare.instagram_privacy import reservation, suppress_notification
from fireshare.models import MediaFolder, User, Video, VideoInfo


def post(code, video=True):
    return SimpleNamespace(shortcode=code, typename="GraphVideo" if video else "GraphImage",
                           is_video=video, video_url="https://video.cdninstagram.com/example.mp4")


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools are required")
class WorkerScannerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture_dir = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.fixture_dir.cleanup)
        cls.media = {}
        for code, color in (("first", "red"), ("second", "blue"), ("third", "green")):
            path = Path(cls.fixture_dir.name) / (code + ".mp4")
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                            f"color=c={color}:s=64x64:r=10", "-t", "0.5", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", "-threads", "1", str(path)],
                           check=True, capture_output=True, timeout=30)
            cls.media[code] = path.read_bytes()

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        for name in ("data", "videos", "images", "processed", "state", "jobs/control", "jobs/progress", "jobs/results"):
            (self.root / name).mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {
            "ENVIRONMENT": "test", "DATA_DIRECTORY": str(self.root / "data"),
            "VIDEO_DIRECTORY": str(self.root / "videos"), "IMAGE_DIRECTORY": str(self.root / "images"),
            "PROCESSED_DIRECTORY": str(self.root / "processed"), "DISABLE_ADMINCREATE": "true",
            "AVA_IMPORT_ENABLED": "true", "AVA_IMPORT_JOBS": str(self.root / "jobs"),
            "AVA_IMPORTER_PATH": str(ROOT / "instagram-importer"), "STATE_DIR": str(self.root / "state"),
            "PYTHONPATH": str(ROOT / "app/server"), "SECRET_KEY": "synthetic-test-secret",
            "MINUTES_BETWEEN_VIDEO_SCANS": "0", "DEMO_MODE": "false", "DOMAIN": "",
            "DISCORD_WEBHOOK_URL": "", "GENERIC_WEBHOOK_URL": "", "GENERIC_WEBHOOK_PAYLOAD": "",
        }))
        logger.setLevel("ERROR")
        self.app = create_app()
        self.app.config.update(TESTING=True)
        self.context = self.app.app_context()
        self.context.push()
        self.addCleanup(self.context.pop)
        db.create_all()
        self.addCleanup(self.cleanup_db)
        self.admin = User(username="worker-test-admin", password="unused", admin=True)
        self.folder = MediaFolder(path="selected", media_type="video", private=False, available=True)
        self.other = MediaFolder(path="elsewhere", media_type="video", private=True, available=True)
        db.session.add_all([self.admin, self.folder, self.other])
        db.session.commit()
        self.admin_id, self.folder_id, self.folder_uuid, self.other_id = (
            self.admin.id, self.folder.id, self.folder.uuid, self.other.id)
        for name in ("selected", "elsewhere"):
            (self.root / "videos" / name).mkdir()
        config_path = self.root / "data/config.json"
        config = json.loads(config_path.read_text())
        config["app_config"]["video_defaults"]["private"] = False
        config_path.write_text(json.dumps(config))
        self.client = self.app.test_client()
        self.anonymous = self.app.test_client()
        with self.client.session_transaction() as session:
            session["_user_id"] = str(self.admin_id)
            session["_fresh"] = True
        self.jobs = store()

    def cleanup_db(self):
        db.session.remove()
        db.engine.dispose()

    def submit(self, url="https://www.instagram.com/creator/"):
        response = self.client.post("/api/instagram-imports", json={
            "url": url, "folder_id": self.folder_id, "permission_confirmed": True,
        }, headers={"X-Requested-With": "XMLHttpRequest"})
        self.assertIn(response.status_code, (200, 202), response.get_data(as_text=True))
        return response.json["job"]["id"]

    def status(self, job_id):
        response = self.client.get("/api/instagram-imports/" + job_id)
        self.assertEqual(response.status_code, 200)
        return response.json["job"]

    def action(self, job_id, action):
        response = self.client.post(f"/api/instagram-imports/{job_id}/{action}", json={},
                                    headers={"X-Requested-With": "XMLHttpRequest"})
        self.assertEqual(response.status_code, 202, response.get_data(as_text=True))
        return response.json["job"]

    def download(self, posts=None, reels=None, fetch=None, stop=None):
        account = Mock(is_private=False)
        account.get_posts.return_value = posts if posts is not None else [post("first"), post("second")]
        if isinstance(reels, BaseException):
            account.get_reels.side_effect = reels
        else:
            account.get_reels.return_value = reels if reels is not None else []

        def stream(url, ingest, item, provenance, deadline):
            return ingest(item, BytesIO(self.media[item]), provenance)

        with patch("instaloader.Profile.from_username", return_value=account), \
                patch.object(instagram_source, "_fetch", side_effect=fetch or stream) as fetched:
            self.assertTrue(web_worker.run_once(self.jobs, self.root / "state", stop))
            return [call.args[2] for call in fetched.call_args_list]

    def publish(self, scan=None):
        self.assertTrue(instagram_worker.run_once(self.jobs, self.root / "state", scan=scan))

    def assert_indexed(self, count):
        db.session.remove()
        rows = Video.query.all()
        self.assertEqual(len(rows), count)
        for row in rows:
            self.assertEqual(row.folder_id, self.folder_id)
            self.assertTrue(row.available)
            self.assertIsNotNone(row.info)
            self.assertTrue(row.info.private)
            self.assertTrue((self.root / "videos" / row.path).is_file())
            self.assertIsNotNone(reservation(row.path, row.video_id))
            self.assertTrue(suppress_notification(row.video_id))
        authenticated = self.client.get("/api/videos?sort=updated_at%20desc")
        self.assertEqual(authenticated.status_code, 200)
        self.assertEqual(len(authenticated.json["videos"]), count)
        self.assertEqual(self.anonymous.get("/api/videos/public?sort=updated_at%20desc").json, {"videos": []})
        self.assertEqual(len(list((self.root / "videos/selected").glob("*.mp4"))), count)

    def test_real_scanner_public_defaults_pagination_dedup_and_repeat(self):
        job_id = self.submit()

        def pages():
            yield post("photo", False)
            yield post("first")
            yield post("second")

        self.assertEqual(self.download(posts=pages(), reels=[post("first")]), ["first", "second"])
        self.assertEqual(list((self.root / "videos/selected").iterdir()), [])
        self.publish()
        self.assertEqual(self.status(job_id)["status"], "imported", self.status(job_id))
        self.assertEqual(self.status(job_id)["counts"], {
            "discovered": 2, "downloaded": 2, "skipped": 2, "failed": 0, "imported": 2,
        })
        self.assert_indexed(2)
        repeated = self.submit()
        self.assertNotEqual(job_id, repeated)
        self.download()
        self.publish()
        self.assertEqual(self.status(repeated)["status"], "imported", self.status(repeated))
        self.assertEqual(self.status(repeated)["counts"]["skipped"], 2)
        self.assert_indexed(2)

    def test_partial_denial_stays_private_and_resume_skips_verified_downloads(self):
        import instaloader
        job_id = self.submit()
        self.download(posts=[post("first")], reels=instaloader.exceptions.AbortDownloadException("429 signed-url-secret"))
        self.assertEqual(self.status(job_id)["status"], "incomplete")
        self.assertIn("throttled", self.status(job_id)["message"])
        self.assertEqual(self.status(job_id)["counts"]["downloaded"], 1)
        self.assertFalse(instagram_worker.run_once(self.jobs, self.root / "state"))
        self.assertEqual(list((self.root / "videos/selected").iterdir()), [])
        self.action(job_id, "resume")
        self.assertEqual(self.download(), ["second"])
        self.publish()
        self.assertEqual(self.status(job_id)["status"], "imported", self.status(job_id))
        self.assert_indexed(2)

    def test_cancellation_checkpoint_and_resume(self):
        job_id = self.submit()

        def cancel_after_first(url, ingest, item, provenance, deadline):
            result = ingest(item, BytesIO(self.media[item]), provenance)
            self.action(job_id, "cancel")
            return result

        self.assertEqual(self.download(fetch=cancel_after_first), ["first"])
        self.assertEqual(self.status(job_id)["status"], "cancelled")
        self.assertEqual(list((self.root / "videos/selected").iterdir()), [])
        self.action(job_id, "resume")
        self.assertEqual(self.download(), ["second"])
        self.publish()
        self.assertEqual(self.status(job_id)["status"], "imported", self.status(job_id))
        self.assert_indexed(2)

    def test_worker_shutdown_automatically_resumes_after_restart(self):
        job_id = self.submit()
        stop = threading.Event()

        def shutdown(url, ingest, item, provenance, deadline):
            result = ingest(item, BytesIO(self.media[item]), provenance)
            stop.set()
            return result

        self.assertEqual(self.download(fetch=shutdown, stop=stop), ["first"])
        self.assertEqual(self.status(job_id)["status"], "downloading")
        self.assertEqual(self.download(), ["second"])
        self.publish()
        self.assertEqual(self.status(job_id)["status"], "imported", self.status(job_id))
        self.assert_indexed(2)

    def test_index_retry_uses_copies_even_when_staging_no_longer_exists(self):
        job_id = self.submit()
        self.download()
        self.publish(scan=Mock(side_effect=RuntimeError("scan failed /private/path")))
        self.assertEqual(self.status(job_id)["status"], "index_failed", self.status(job_id))
        self.assertEqual(self.status(job_id)["counts"]["imported"], 0)
        self.assertEqual(Video.query.count(), 0)
        self.assertEqual(len(list((self.root / "videos/selected").glob("*.mp4"))), 2)
        shutil.rmtree(self.root / "state/batches" / job_id)
        self.action(job_id, "retry-index")
        self.assertFalse(web_worker.run_once(self.jobs, self.root / "state"))
        self.publish()
        self.assertEqual(self.status(job_id)["status"], "imported", self.status(job_id))
        self.assert_indexed(2)

    def test_index_retry_recovers_scanner_crash_between_video_and_info_commits(self):
        job_id = self.submit()
        self.download()

        def interrupted_scan(folder_name):
            for path in (self.root / "videos" / folder_name).glob("*.mp4"):
                db.session.add(Video(video_id=util.video_id(path), path=folder_name + "/" + path.name,
                                     extension=".mp4", available=True, folder_id=self.folder_id))
            db.session.commit()
            raise RuntimeError("crash after first scanner commit")

        self.publish(scan=interrupted_scan)
        self.assertEqual(self.status(job_id)["status"], "index_failed")
        self.assertEqual(Video.query.count(), 2)
        self.assertEqual(VideoInfo.query.count(), 0)
        self.action(job_id, "retry-index")
        self.publish()
        self.assertEqual(self.status(job_id)["status"], "imported", self.status(job_id))
        self.assert_indexed(2)

    def test_restart_after_copy_is_idempotent(self):
        job_id = self.submit()
        self.download()
        self.publish(scan=Mock(side_effect=RuntimeError("interrupted")))
        result = self.jobs.read("results", job_id)
        result["status"] = "publishing"
        self.jobs.write("results", job_id, result)
        self.publish()
        self.assertEqual(self.status(job_id)["status"], "imported", self.status(job_id))
        self.assert_indexed(2)

    def test_existing_public_or_different_folder_media_is_not_modified(self):
        job_id = self.submit()
        self.download()
        outside = self.root / "videos/elsewhere/old.mp4"
        outside.write_bytes(self.media["second"])
        video_id = util.video_id(outside)
        row = Video(video_id=video_id, path="elsewhere/old.mp4", extension=".mp4",
                    available=True, folder_id=self.other_id)
        db.session.add_all([row, VideoInfo(video_id=video_id, title="Existing public clip", private=False)])
        db.session.commit()
        self.publish()
        self.assertEqual(self.status(job_id)["status"], "failed")
        self.assertIn("conflicting", self.status(job_id)["message"])
        self.assertEqual(list((self.root / "videos/selected").glob("*.mp4")), [])
        self.assertFalse(VideoInfo.query.one().private)
        self.assertEqual(outside.read_bytes(), self.media["second"])
        self.assertEqual(Video.query.one().folder_id, self.other_id)

    def test_corrupted_later_file_prevents_earlier_copy(self):
        job_id = self.submit()
        self.download()
        staged = self.root / "state/batches" / job_id / "media/second.mp4"
        staged.write_bytes(b"not the verified video")
        self.publish()
        self.assertEqual(self.status(job_id)["status"], "failed")
        self.assertEqual(list((self.root / "videos/selected").iterdir()), [])
        self.assertEqual(Video.query.count(), 0)

    def test_scanner_never_overrides_an_existing_administrator_visibility_choice(self):
        job_id = self.submit()
        self.download()
        self.publish()
        self.assertEqual(self.status(job_id)["status"], "imported", self.status(job_id))
        first = Video.query.first()
        first.info.private = False
        db.session.commit()
        instagram_worker.run_scan("selected")
        db.session.remove()
        self.assertEqual(VideoInfo.query.filter_by(private=False).count(), 1)

    def test_cancel_before_publisher_verification_never_copies(self):
        job_id = self.submit()
        self.download()
        self.action(job_id, "cancel")
        self.publish()
        self.assertEqual(self.status(job_id)["status"], "cancelled")
        self.assertEqual(list((self.root / "videos/selected").iterdir()), [])

    def test_valid_source_id_resembling_a_transcode_is_still_indexed(self):
        job_id = self.submit()

        def stream(url, ingest, item, provenance, deadline):
            return ingest(item, BytesIO(self.media["first"]), provenance)

        self.download(posts=[post("_original-720p")], fetch=stream)
        self.publish()
        self.assertEqual(self.status(job_id)["status"], "imported", self.status(job_id))
        self.assert_indexed(1)

    def test_empty_folder_marked_unavailable_by_a_periodic_scan_stays_usable(self):
        db.session.get(MediaFolder, self.folder_id).available = False
        db.session.commit()
        job_id = self.submit()
        self.download(posts=[post("first")])
        self.publish()
        self.assertEqual(self.status(job_id)["status"], "imported", self.status(job_id))
        self.assert_indexed(1)

    def test_eligible_manifest_must_match_the_authorized_job_source(self):
        job_id = self.submit()
        self.download()
        path = self.root / "state/batches" / job_id / "manifest.json"
        value = json.loads(path.read_text())
        value["url"] = "https://www.instagram.com/someone_else/"
        importer.atomic_json(path, value)
        self.publish()
        self.assertEqual(self.status(job_id)["status"], "failed")
        self.assertEqual(list((self.root / "videos/selected").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
