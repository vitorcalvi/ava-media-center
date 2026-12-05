"""Offline tests for Instagram discovery, access limits, and CDN streaming."""

from io import BytesIO
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request

import instagram_source as source

CDN = "https://video.cdninstagram.com/media.mp4"


class InstaloaderException(Exception):
    pass


class AbortDownloadException(Exception):
    """Independent exception class for aborted downloads (not derived from InstaloaderException)."""
    pass


def post(code, video=True):
    return SimpleNamespace(shortcode=code, typename="GraphVideo" if video else "GraphImage",
                           is_video=video, video_url=CDN)


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.profile = Mock(is_private=False)
        self.profile.get_posts.return_value = []
        self.profile.get_reels.return_value = []
        self.loader = Mock()
        adapter = SimpleNamespace(Instaloader=Mock(return_value=self.loader),
                                  Profile=SimpleNamespace(from_username=Mock(return_value=self.profile)),
                                  exceptions=SimpleNamespace(InstaloaderException=InstaloaderException,
                                                               AbortDownloadException=AbortDownloadException))
        self.enterContext(patch.dict(sys.modules, {"instaloader": adapter}))
        self.fetch = self.enterContext(patch.object(source, "_fetch"))
        self.ingest = Mock()

    def collect(self, limit=0):
        return source.collect_instagram("creator", self.ingest, limit)

    def fetched(self):
        return [(call.args[2], call.args[3]) for call in self.fetch.call_args_list]

    def test_posts_reels_deduplicate_and_carousel_uses_original_positions(self):
        carousel = Mock(shortcode="multi", typename="GraphSidecar")
        carousel.get_sidecar_nodes.return_value = [post("photo", False), post("second"),
                                                  post("another_photo", False), post("fourth")]
        self.profile.get_posts.return_value = [post("photo", False), post("shared"), carousel]
        self.profile.get_reels.return_value = [post("shared"), post("reel_only")]
        self.assertEqual(self.collect(), {"seen": 4, "errors": [], "coverage": "best_effort"})
        self.assertEqual(self.fetched(), [
            ("shared", "https://www.instagram.com/p/shared/"),
            ("multi_2", "https://www.instagram.com/p/multi/"),
            ("multi_4", "https://www.instagram.com/p/multi/"),
            ("reel_only", "https://www.instagram.com/reel/reel_only/"),
        ])

    def test_denied_reels_reports_partial_after_posts(self):
        self.profile.get_posts.return_value = [post("saved")]
        self.profile.get_reels.side_effect = InstaloaderException(f"401 Unauthorized {CDN}?signature=secret")
        self.assertEqual(self.collect(), {"seen": 1, "coverage": "partial", "errors": [
            {"scope": "reels", "error": "Access unavailable (HTTP 401)"},
        ]})
        self.fetch.assert_called_once()

    def test_abort_download_exception_on_reels_is_independent_and_handled(self):
        """AbortDownloadException is independent (not subclass of InstaloaderException) and handled correctly."""
        self.profile.get_posts.return_value = [post("saved")]
        # Raise AbortDownloadException with HTTP 401 and private text after one post
        self.profile.get_reels.side_effect = AbortDownloadException("401 Unauthorized - This is a private profile")
        self.assertEqual(self.collect(), {"seen": 1, "coverage": "partial", "errors": [
            {"scope": "reels", "error": "Access unavailable (HTTP 401)"},
        ]})
        self.fetch.assert_called_once()
        # No further fetches after the exception
        self.assertEqual(self.fetch.call_count, 1)

    def test_malformed_page_during_pagination_stops_with_partial_report(self):
        """Instaloader raises KeyError('data') when a later page is a login wall or throttle reply."""
        def pages():
            yield post("first")
            raise KeyError("data")

        self.profile.get_posts.side_effect = lambda: pages()
        self.assertEqual(self.collect(), {"seen": 1, "coverage": "partial", "errors": [
            {"scope": "posts", "error": "Unexpected response from Instagram (likely login wall or throttling)"},
        ]})
        self.fetch.assert_called_once()
        self.profile.get_reels.assert_not_called()

    def test_malformed_single_item_is_skipped_and_run_continues(self):
        broken = Mock(shortcode="broken", typename="GraphVideo", is_video=True)
        type(broken).video_url = property(lambda self: {}["video_url"])
        self.profile.get_posts.return_value = [broken, post("good")]
        self.assertEqual(self.collect(), {"seen": 1, "coverage": "partial", "errors": [
            {"scope": "posts", "error": "Unexpected item metadata from Instagram"},
        ]})
        self.assertEqual(self.fetched(), [("good", "https://www.instagram.com/p/good/")])

    def test_media_denials_stop_the_run_and_do_not_leak_the_url(self):
        self.profile.get_posts.return_value = [post("denied"), post("must_not_fetch")]
        for status in (401, 403, 429):
            with self.subTest(status=status):
                self.fetch.reset_mock()
                self.fetch.side_effect = HTTPError(CDN + "?signature=secret", status, "denied", None, None)
                self.assertEqual(self.collect(), {"seen": 1, "coverage": "partial", "errors": [
                    {"scope": "denied", "error": f"Access unavailable (HTTP {status})"},
                ]})
                self.fetch.assert_called_once()
                self.profile.get_reels.assert_not_called()

    def test_private_profile_never_enumerates_media(self):
        self.profile.is_private = True
        result = self.collect()
        self.assertEqual((result["coverage"], result["seen"]), ("partial", 0))
        self.profile.get_posts.assert_not_called()
        self.profile.get_reels.assert_not_called()
        self.fetch.assert_not_called()

    def test_limit_zero_uses_default_cap_and_explicit_limit_stops_early(self):
        self.profile.get_posts.return_value = [post("first"), post("second"), post("third")]
        with patch.object(source, "MAX_CANDIDATES", 2):
            for limit, count in ((0, 2), (1, 1)):
                with self.subTest(limit=limit):
                    self.fetch.reset_mock()
                    result = self.collect(limit)
                    self.assertEqual((result["coverage"], result["seen"], self.fetch.call_count),
                                     ("partial", count, count))
        self.profile.get_reels.assert_not_called()

    def test_invalid_profile_and_limit_fail_before_enumeration(self):
        for name, limit in (("../creator", 0), ("a" * 31, 0), ("creator", -1), ("creator", None)):
            with self.subTest(name=name, limit=limit), self.assertRaises(ValueError):
                source.collect_instagram(name, self.ingest, limit)
        self.profile.get_posts.assert_not_called()
        self.fetch.assert_not_called()


class StreamTests(unittest.TestCase):
    def test_disallowed_url_is_rejected_before_opening(self):
        urls = ("http://video.cdninstagram.com/media.mp4", "https://cdninstagram.com.example.org/x",
                "https://name@video.cdninstagram.com/x", "https://video.fbcdn.net:8443/x")
        with patch.object(source, "build_opener") as opener:
            for url in urls:
                with self.subTest(url=url), self.assertRaises(ValueError):
                    source._fetch(url, Mock(), "sample", "test", time.monotonic() + 10)
        opener.assert_not_called()

    def test_redirect_to_untrusted_host_is_rejected(self):
        handler = source._CDNRedirect()
        with self.assertRaises(ValueError):
            handler.redirect_request(Request(CDN), None, 302, "Found", {}, "https://example.org/media.mp4")
        accepted = handler.redirect_request(Request(CDN), None, 302, "Found", {},
                                            "https://media.fbcdn.net/safe.mp4")
        self.assertEqual(accepted.full_url, "https://media.fbcdn.net/safe.mp4")

    def response(self, length):
        response = BytesIO(b"video")
        response.headers = {"Content-Length": str(length)} if length is not None else {}
        response.geturl = lambda: CDN
        response.status = 200
        return response

    def test_fetch_streams_with_or_without_declared_length(self):
        def ingest(item, stream, provenance):
            self.assertEqual((item, provenance), ("sample", "test"))
            self.assertEqual([stream.read(2) for _ in range(4)], [b"vi", b"de", b"o", b""])

        for length in (5, None):
            with self.subTest(length=length), patch.object(source, "build_opener") as opener:
                opener.return_value.open.return_value = response = self.response(length)
                source._fetch(CDN, ingest, "sample", "test", time.monotonic() + 10)
                self.assertTrue(response.closed)

    def test_truncated_response_cannot_finish_ingest(self):
        def ingest(item, stream, provenance):
            self.assertEqual(stream.read(10), b"video")
            stream.read(10)

        with patch.object(source, "build_opener") as opener:
            opener.return_value.open.return_value = response = self.response(10)
            with self.assertRaisesRegex(ValueError, "Incomplete media response"):
                source._fetch(CDN, ingest, "sample", "test", time.monotonic() + 10)
        self.assertTrue(response.closed)

    def test_stream_honors_deadline(self):
        with self.response(5) as response:
            stream = source._MediaStream(response, time.monotonic() - 1)
            with self.assertRaises(TimeoutError):
                stream.read(1)
            self.assertEqual(response.tell(), 0)


if __name__ == "__main__":
    unittest.main()
