"""Synthetic, offline tests of the reusable web importer and security boundary."""

from contextlib import nullcontext
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import importer
import instagram_source as source

CDN = "https://video.cdninstagram.com/example.mp4"
URL = "https://www.instagram.com/creator/"
BATCH = "20260101T000000Z-0123456789ab"


class SourceFailure(Exception):
    pass


class SourceAbort(Exception):
    pass


def post(code, video=True):
    return SimpleNamespace(shortcode=code, typename="GraphVideo" if video else "GraphImage",
                           is_video=video, video_url=CDN)


class URLTests(unittest.TestCase):
    def test_normalizes_profile_reel_post_and_legacy_video(self):
        samples = {
            "https://instagram.com/Creator.Name?igsh=abc#shared": "https://www.instagram.com/creator.name/",
            "https://WWW.INSTAGRAM.COM:443/reel/Abc_12-/": "https://www.instagram.com/reel/Abc_12-/",
            "https://www.instagram.com/p/ABC/?img_index=2": "https://www.instagram.com/p/ABC/",
            "https://www.instagram.com/tv/Old_42/": "https://www.instagram.com/p/Old_42/",
        }
        for original, normalized in samples.items():
            with self.subTest(original=original):
                self.assertEqual(source.normalize_instagram_url(original), normalized)

    def test_rejects_arbitrary_targets_ambiguous_urls_and_unsupported_paths(self):
        samples = [None, "", "creator", "http://www.instagram.com/creator/", "https://instagram.com.evil.test/creator/",
                   "https://evil.test@instagram.com/creator/", "https://user:pass@instagram.com/p/ABC/",
                   "https://instagram.com:444/creator/", "https://127.0.0.1/p/ABC/", "https://[::1]/creator/",
                   "https://www.instagram.com/../creator/", "https://www.instagram.com/%2e%2e/",
                   "https://www.instagram.com/creator/reels/", "https://www.instagram.com/stories/creator/123/",
                   "https://www.instagram.com/accounts/login/", "https://www.instagram.com//creator/",
                   "https://www.instagram.com/p/ABC/extra", "https://www.instagram.com\\@evil.test/p/ABC/",
                   " https://www.instagram.com/creator/", "https://www.instagram.com/crea\ntor/",
                   "https://www.instagram.com/p/ABC/;touch%20/tmp/pwned"]
        for url in samples:
            with self.subTest(url=url), self.assertRaises(ValueError):
                source.normalize_instagram_url(url)

    def test_dns_checks_exact_addresses_used_for_connection(self):
        global_answer = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))
        resolver = Mock(return_value=[global_answer])
        self.assertEqual(source._public_resolver(resolver)("video.cdninstagram.com", 443), [global_answer])
        resolver.assert_called_once_with("video.cdninstagram.com", 443)
        for address in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "192.168.1.1", "::1", "fc00::1", "::ffff:127.0.0.1"):
            with self.subTest(address=address), self.assertRaises(ValueError):
                source._public_resolver(lambda *a: [global_answer, (socket.AF_INET, 1, 6, "", (address, 443))])("cdn", 443)

    def test_metadata_redirect_is_checked_before_request_and_proxy_is_disabled(self):
        import requests
        normal = requests.Request("GET", "https://www.instagram.com/api/v1/example/").prepare()
        bad = requests.Request("GET", "https://169.254.169.254/latest/meta-data/").prepare()
        original_resolver = socket.getaddrinfo
        with patch.object(requests.sessions.Session, "send", return_value="ok") as original_send:
            session = requests.Session()
            with source._network_guard():
                self.assertEqual(session.send(normal, proxies={"https": "http://proxy"}), "ok")
                self.assertFalse(session.trust_env)
                self.assertEqual(original_send.call_args.kwargs["proxies"], {})
                with self.assertRaises(ValueError):
                    session.send(bad)
                self.assertEqual(original_send.call_count, 1)
            self.assertIs(socket.getaddrinfo, original_resolver)


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.account = Mock(is_private=False)
        self.account.get_posts.return_value = []
        self.account.get_reels.return_value = []
        self.adapter = SimpleNamespace(Instaloader=Mock(return_value=Mock()),
            Profile=SimpleNamespace(from_username=Mock(return_value=self.account)),
            Post=SimpleNamespace(from_shortcode=Mock(return_value=post("only"))),
            exceptions=SimpleNamespace(InstaloaderException=SourceFailure, AbortDownloadException=SourceAbort))
        self.enterContext(patch.dict(sys.modules, {"instaloader": self.adapter}))
        self.enterContext(patch.object(source, "_network_guard", lambda *a: nullcontext()))
        self.fetch = self.enterContext(patch.object(source, "_fetch"))

    def test_multiple_pages_duplicate_lists_photos_and_incremental_counts(self):
        def pages():
            yield post("one")
            yield post("photo", False)
            yield post("two")
            yield post("three")
        self.account.get_posts.side_effect = pages
        self.account.get_reels.return_value = [post("two"), post("four")]
        updates = []
        result = source.collect_instagram_url(URL, Mock(), progress=updates.append)
        self.assertEqual((result["coverage"], result["discovered"], result["downloaded"], result["skipped"]),
                         ("best_effort", 4, 4, 2))
        self.assertEqual([call.args[2] for call in self.fetch.call_args_list], ["one", "two", "three", "four"])
        self.assertTrue(any(event["discovered"] == 1 for event in updates))
        self.assertEqual(updates[-1]["downloaded"], 4)

    def test_single_reel_and_post_never_enumerate_profile(self):
        for prefix in ("p", "reel", "tv"):
            with self.subTest(prefix=prefix):
                self.fetch.reset_mock()
                result = source.collect_instagram_url(f"https://instagram.com/{prefix}/only/", Mock())
                self.assertEqual((result["coverage"], result["discovered"]), ("best_effort", 1))
                self.assertEqual(self.fetch.call_args.args[2], "only")
                self.account.get_posts.assert_not_called()
                self.account.get_reels.assert_not_called()
                self.adapter.Profile.from_username.assert_not_called()

    def test_single_carousel_skips_photos_and_uses_stable_video_positions(self):
        carousel = Mock(shortcode="only", typename="GraphSidecar")
        carousel.get_sidecar_nodes.return_value = [post("photo", False), post("video"), post("photo2", False)]
        self.adapter.Post.from_shortcode.return_value = carousel
        result = source.collect_instagram_url("https://instagram.com/p/only/", Mock())
        self.assertEqual((result["discovered"], result["skipped"]), (1, 2))
        self.assertEqual(self.fetch.call_args.args[2], "only_2")

    def test_single_item_cannot_return_other_media(self):
        self.adapter.Post.from_shortcode.return_value = post("wrong")
        result = source.collect_instagram_url("https://instagram.com/p/only/", Mock())
        self.assertEqual(result["coverage"], "partial")
        self.fetch.assert_not_called()

    def test_completed_ids_skip_media_fetch_while_reenumerating_all_pages(self):
        self.account.get_posts.return_value = [post("one"), post("two")]
        result = source.collect_instagram_url(URL, Mock(), completed_ids={"one"})
        self.assertEqual((result["discovered"], result["downloaded"], result["skipped"]), (2, 1, 1))
        self.assertEqual(self.fetch.call_args.args[2], "two")

    def test_cancellation_between_pages_is_incomplete(self):
        cancelled = False
        def pages():
            nonlocal cancelled
            yield post("one")
            cancelled = True
            yield post("two")
        self.account.get_posts.side_effect = pages
        result = source.collect_instagram_url(URL, Mock(), cancelled=lambda: cancelled)
        self.assertTrue(result["cancelled"])
        self.assertEqual((result["coverage"], result["downloaded"]), ("partial", 1))
        self.assertEqual(self.fetch.call_count, 1)
        self.account.get_reels.assert_not_called()

    def test_throttle_stops_without_retrying_or_leaking_exception_text(self):
        self.account.get_posts.return_value = [post("one"), post("two")]
        self.fetch.side_effect = SourceAbort("429 token=private-secret")
        result = source.collect_instagram_url(URL, Mock())
        self.assertEqual(result["coverage"], "partial")
        self.assertEqual(self.fetch.call_count, 1)
        self.assertNotIn("private-secret", json.dumps(result))
        self.assertIn("429", json.dumps(result))
        self.account.get_reels.assert_not_called()

    def test_deadline_is_reported_as_a_safety_limit_without_fetching(self):
        with patch.object(source, "WALL_SECONDS", -1):
            result = source.collect_instagram_url(URL, Mock())
        self.assertEqual(result["coverage"], "partial")
        self.assertIn("safety limit", result["errors"][0]["error"])
        self.fetch.assert_not_called()

    def test_safety_limit_is_explicit_partial(self):
        self.account.get_posts.return_value = [post("one"), post("two")]
        with patch.object(source, "MAX_CANDIDATES", 1):
            result = source.collect_instagram_url(URL, Mock())
        self.assertEqual(result["coverage"], "partial")
        self.assertIn("safety limit", result["errors"][0]["error"])


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools are required")
class StagingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        work = tempfile.TemporaryDirectory()
        cls.addClassCleanup(work.cleanup)
        cls.videos = {}
        for name, color in (("one", "red"), ("two", "blue")):
            path = Path(work.name) / f"{name}.mp4"
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", f"color=c={color}:s=64x64:r=10",
                            "-t", "0.5", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-threads", "1", str(path)],
                           capture_output=True, check=True, timeout=30)
            cls.videos[name] = path.read_bytes()

    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.state, self.target = self.root / "state", self.root / "videos" / "chosen"
        self.state.mkdir()
        self.target.mkdir(parents=True)
        self.account = Mock(is_private=False)
        self.account.get_posts.side_effect = lambda: iter([post("one"), post("two")])
        self.account.get_reels.return_value = []
        self.adapter = SimpleNamespace(Instaloader=Mock(return_value=Mock()),
            Profile=SimpleNamespace(from_username=Mock(return_value=self.account)),
            Post=SimpleNamespace(from_shortcode=Mock(return_value=post("one"))),
            exceptions=SimpleNamespace(InstaloaderException=SourceFailure, AbortDownloadException=SourceAbort))
        self.enterContext(patch.dict(sys.modules, {"instaloader": self.adapter}))
        self.enterContext(patch.object(source, "_network_guard", lambda *a: nullcontext()))
        self.fetch = self.enterContext(patch.object(source, "_fetch", side_effect=self.download))

    def download(self, url, ingest, item, provenance, deadline):
        return ingest(item, BytesIO(self.videos[item]), provenance)

    def stage(self, **kwargs):
        return importer.stage_job(self.state, BATCH, URL, **kwargs)

    def test_complete_batch_stays_private_until_publish_and_replay_is_idempotent(self):
        updates = []
        report = self.stage(progress=updates.append)
        self.assertTrue(report["publishable"])
        self.assertEqual(report["staged"], 2)
        self.assertEqual(list(self.target.iterdir()), [])
        self.assertTrue(any(item["staged"] == 1 and not item["publishable"] for item in updates))
        observed = []
        def reserve(planned):
            self.assertEqual(list(self.target.glob("*.mp4")), [])
            for item in planned:
                self.assertEqual(item["source_path"].read_bytes(), self.videos[item["item_id"]])
            observed.extend(planned)
        published = importer.publish_batch(self.state, BATCH, self.target, before_copy=reserve)
        self.assertEqual((published["published"], published["already_present"], published["errors"]), (2, 0, []))
        self.assertEqual(len(observed), 2)
        repeated = importer.publish_batch(self.state, BATCH, self.target)
        self.assertEqual((repeated["published"], repeated["already_present"]), (0, 2))
        self.assertEqual(sorted(file.name for file in self.target.iterdir()), ["one.mp4", "two.mp4"])

    def test_instagram_shortcodes_may_begin_with_underscore_or_dash(self):
        self.account.get_posts.side_effect = lambda: iter([post("_leading"), post("-leading")])
        self.fetch.side_effect = lambda url, ingest, item, provenance, deadline: ingest(
            item, BytesIO(self.videos["one" if item[0] == "_" else "two"]), provenance)
        report = self.stage()
        self.assertTrue(report["publishable"])
        self.assertEqual({entry["item_id"] for entry in report["entries"]}, {"_leading", "-leading"})

    def test_identical_video_content_is_counted_as_skipped_and_resumes_without_fetch(self):
        self.fetch.side_effect = lambda url, ingest, item, provenance, deadline: ingest(item, BytesIO(self.videos["one"]), provenance)
        report = self.stage()
        self.assertEqual((report["staged"], report["downloaded"], report["skipped"], report["duplicates"]), (1, 1, 1, 1))
        self.fetch.reset_mock()
        resumed = self.stage()
        self.assertTrue(resumed["publishable"])
        self.fetch.assert_not_called()

    def test_partial_download_is_never_publishable_even_if_manifest_flag_is_tampered(self):
        def fail_second(url, ingest, item, provenance, deadline):
            if item == "two":
                raise ValueError("bad video")
            self.download(url, ingest, item, provenance, deadline)
        self.fetch.side_effect = fail_second
        report = self.stage()
        self.assertEqual((report["staged"], report["coverage"], report["publishable"]), (1, "partial", False))
        report["publishable"] = True
        importer.atomic_json(self.state / "batches" / BATCH / "manifest.json", report)
        with self.assertRaises(ValueError):
            importer.publish_batch(self.state, BATCH, self.target)
        self.assertEqual(list(self.target.iterdir()), [])

    def test_cancel_resume_and_restart_do_not_redownload_verified_files(self):
        cancelled = False
        def progress(update):
            nonlocal cancelled
            if update["staged"] == 1:
                cancelled = True
        first = self.stage(progress=progress, cancelled=lambda: cancelled)
        self.assertEqual((first["cancelled"], first["staged"], first["publishable"]), (True, 1, False))
        self.fetch.reset_mock()
        resumed = self.stage(cancelled=lambda: False)
        self.assertTrue(resumed["publishable"])
        self.assertEqual(resumed["staged"], 2)
        self.assertEqual([call.args[2] for call in self.fetch.call_args_list], ["two"])
        self.fetch.reset_mock()
        restarted = self.stage()
        self.assertTrue(restarted["publishable"])
        self.assertEqual(restarted["staged"], 2)
        self.fetch.assert_not_called()
        self.assertEqual(list(self.target.iterdir()), [])

    def test_cancel_during_stream_does_not_checkpoint_incomplete_media(self):
        cancelled = False
        class Stream(BytesIO):
            def read(inner, size):
                nonlocal cancelled
                data = super().read(size)
                cancelled = True
                return data
        self.fetch.side_effect = lambda url, ingest, item, provenance, deadline: ingest(item, Stream(self.videos[item]), provenance)
        report = self.stage(cancelled=lambda: cancelled)
        self.assertTrue(report["cancelled"])
        self.assertEqual(report["staged"], 0)
        self.assertEqual(list((self.state / "batches" / BATCH / "media").iterdir()), [])

    def test_interrupted_worker_checkpoint_is_resumable(self):
        class Interrupted(BaseException):
            pass
        interrupted = False
        def progress(update):
            nonlocal interrupted
            if update["staged"] == 1 and not interrupted:
                interrupted = True
                raise Interrupted
        with self.assertRaises(Interrupted):
            self.stage(progress=progress)
        self.fetch.reset_mock()
        report = self.stage()
        self.assertTrue(report["publishable"])
        self.assertEqual([call.args[2] for call in self.fetch.call_args_list], ["two"])

    def test_resume_reverifies_staged_files_and_preserves_a_bad_checkpoint(self):
        self.stage()
        damaged = self.state / "batches" / BATCH / "media" / "one.mp4"
        damaged.write_bytes(b"corrupt")
        self.fetch.reset_mock()
        report = self.stage()
        self.assertFalse(report["publishable"])
        self.assertEqual(report["coverage"], "partial")
        self.assertEqual(len(report["entries"]), 2)
        self.assertEqual(damaged.read_bytes(), b"corrupt")
        self.fetch.assert_not_called()

    def test_publisher_verifies_every_file_before_copying_any_video(self):
        self.stage()
        (self.state / "batches" / BATCH / "media" / "two.mp4").write_bytes(b"corrupt")
        reserve = Mock()
        report = importer.publish_batch(self.state, BATCH, self.target, before_copy=reserve)
        self.assertEqual(report["published"], 0)
        self.assertTrue(report["errors"])
        self.assertEqual(list(self.target.iterdir()), [])
        reserve.assert_not_called()

    def test_destination_collision_preflight_never_replaces_files(self):
        self.stage()
        (self.target / "two.mp4").write_bytes(b"a different library video")
        result = importer.publish_batch(self.state, BATCH, self.target)
        self.assertTrue(result["errors"])
        self.assertFalse((self.target / "one.mp4").exists())
        self.assertEqual((self.target / "two.mp4").read_bytes(), b"a different library video")

    def test_pinned_directory_cannot_be_redirected_by_symlink_swap(self):
        self.stage()
        outside = self.root / "outside"
        outside.mkdir()
        original = self.target.with_name("retained")
        target_fd = os.open(self.target, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            def swap(planned):
                self.target.rename(original)
                self.target.symlink_to(outside, target_is_directory=True)
            report = importer.publish_batch(self.state, BATCH, self.target, before_copy=swap, target_fd=target_fd)
        finally:
            os.close(target_fd)
        self.assertEqual(report["published"], 2)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(len(list(original.glob("*.mp4"))), 2)

    def test_photos_only_complete_with_no_publishable_batch(self):
        self.account.get_posts.side_effect = lambda: iter([post("photo", False)])
        report = self.stage()
        self.assertEqual((report["empty"], report["publishable"], report["staged"], report["coverage"]),
                         (True, False, 0, "best_effort"))
        self.fetch.assert_not_called()

    def test_wrong_resume_source_does_not_replace_checkpoint(self):
        self.stage()
        path = self.state / "batches" / BATCH / "manifest.json"
        before = path.read_bytes()
        with self.assertRaises(ValueError):
            importer.stage_job(self.state, BATCH, "https://www.instagram.com/someone_else/")
        self.assertEqual(path.read_bytes(), before)

    def test_staging_and_destination_must_be_separate(self):
        self.stage()
        with self.assertRaises(ValueError):
            importer.publish_batch(self.state, BATCH, self.state)


if __name__ == "__main__":
    unittest.main()
