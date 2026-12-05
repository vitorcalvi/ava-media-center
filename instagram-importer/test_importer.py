"""Offline integration tests; all input and output are disposable synthetic fixtures."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

APP = Path(__file__).with_name("importer.py").resolve()


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools are required")
class ImporterTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        work = tempfile.TemporaryDirectory()
        cls.addClassCleanup(work.cleanup)
        fixture = Path(work.name) / "fixture.mp4"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=64x64:r=10",
                        "-t", "0.5", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-threads", "1", str(fixture)],
                       check=True, capture_output=True, timeout=30)
        cls.mp4 = fixture.read_bytes()

    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.intake, self.state, self.gallery = [self.root / p for p in ("in", "state", "gallery")]
        for path in (self.intake, self.state, self.gallery):
            path.mkdir()

    def cli(self, *args, expected=0, role=None):
        env = os.environ.copy()
        env.pop("IMPORT_ROLE", None)
        if role:
            env["IMPORT_ROLE"] = role
        result = subprocess.run([sys.executable, "-IB", str(APP), "--input-dir", str(self.intake),
                                 "--state-dir", str(self.state), "--publish-dir", str(self.gallery), *args],
                                env=env, text=True, capture_output=True, timeout=40)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return json.loads(result.stdout) if result.stdout else None

    def stage_one(self):
        (self.intake / "sample.mp4").write_bytes(self.mp4)
        report = self.cli("stage-export", "--input", "sample.mp4", role="stager")
        self.assertEqual(report["staged"], 1)
        manifest = self.cli("show", "--batch", report["batch"])
        return report["batch"], manifest["entries"][0]["item_id"] + ".mp4"

    def test_explicit_publish_and_replay(self):
        batch, name = self.stage_one()
        self.assertEqual(self.cli("status")[0]["batch"], batch)
        self.assertEqual(list(self.gallery.iterdir()), [])
        self.cli("publish", expected=2, role="publisher")
        self.cli("publish", "--batch", batch, expected=2, role="stager")
        self.assertEqual(list(self.gallery.iterdir()), [])
        published = self.cli("publish", "--batch", batch, role="publisher")
        self.assertEqual(published["published"], 1)
        self.assertEqual((self.gallery / name).read_bytes(), self.mp4)
        replay = self.cli("publish", "--batch", batch, role="publisher")
        self.assertEqual((replay["published"], replay["already_present"]), (0, 1))
        self.assertEqual(list(self.gallery.iterdir()), [self.gallery / name])

    def test_collection_places_clip_under_gallery_not_at_root(self):
        batch, name = self.stage_one()
        selected = self.gallery / "creator.example"
        selected.mkdir()
        other = self.gallery / "other"
        other.mkdir()
        result = self.cli("publish", "--batch", batch, "--collection", selected.name, role="publisher")
        self.assertEqual(result["published"], 1)
        self.assertEqual((selected / name).read_bytes(), self.mp4)
        self.assertFalse((self.gallery / name).exists())
        self.assertEqual(list(other.iterdir()), [])

    def test_invalid_missing_and_symlink_collections_do_not_publish(self):
        batch, _ = self.stage_one()
        outside = self.root / "outside"
        outside.mkdir()
        (self.gallery / "alias").symlink_to(outside, target_is_directory=True)
        for collection in ("", ".", "..", "../outside", "nested/child", str(outside), "missing", "alias"):
            with self.subTest(collection=collection):
                self.assertIsNone(self.cli("publish", "--batch", batch, "--collection", collection,
                                           expected=2, role="publisher"))
        self.assertEqual(list(self.gallery.iterdir()), [self.gallery / "alias"])
        self.assertEqual(list(outside.iterdir()), [])

    def test_fetch_requires_explicit_profile(self):
        self.assertIsNone(self.cli("fetch", expected=2, role="stager"))
        self.assertEqual(list(self.state.iterdir()), [])

    def test_same_content_skipped_even_with_different_filename(self):
        batch, _ = self.stage_one()
        (self.gallery / "different.mp4").write_bytes(self.mp4)
        result = self.cli("publish", "--batch", batch)
        self.assertEqual(result["already_present"], 1)
        self.assertEqual([p.name for p in self.gallery.iterdir()], ["different.mp4"])

    def test_name_conflict_does_not_overwrite(self):
        batch, name = self.stage_one()
        existing = self.gallery / name
        existing.write_bytes(b"existing bytes")
        self.assertEqual(self.cli("publish", "--batch", batch, expected=2)["published"], 0)
        self.assertEqual(existing.read_bytes(), b"existing bytes")

    def test_changed_staged_clip_is_rejected(self):
        batch, name = self.stage_one()
        stage = self.state / "batches" / batch / "media" / name
        stage.write_bytes(self.mp4[:-1] + bytes([self.mp4[-1] ^ 1]))
        report = self.cli("publish", "--batch", batch, expected=2)
        self.assertIn("checksum changed", report["errors"][0]["error"])
        self.assertEqual(list(self.gallery.iterdir()), [])

    def test_content_dedup_inside_directory(self):
        for name in ("copy.mp4", "original.mp4"):
            (self.intake / name).write_bytes(self.mp4)
        report = self.cli("stage-export")
        self.assertEqual((report["staged"], report["duplicates"]), (1, 1))

    def test_malformed_mp4_is_not_publishable(self):
        (self.intake / "bad.mp4").write_bytes(b"not a movie")
        report = self.cli("stage-export", expected=2)
        self.assertFalse(report["publishable"])
        self.assertEqual(report["staged"], 0)
        self.cli("publish", "--batch", report["batch"], expected=2)

    def test_zip_safe_entries_are_staged_and_unsafe_entries_reported(self):
        archive = self.intake / "export.zip"
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("media/reels/clip.mp4", self.mp4)
            z.writestr("../escape.mp4", self.mp4)
        report = self.cli("stage-export", "--input", archive.name, expected=2)
        self.assertEqual(report["staged"], 1)
        self.assertEqual(report["coverage"], "partial")
        self.assertFalse((self.root / "escape.mp4").exists())
        self.assertEqual(list(self.gallery.iterdir()), [])

    def test_published_path_symlink_is_not_followed(self):
        batch, name = self.stage_one()
        outside = self.root / "out-of-gallery.mp4"
        outside.write_bytes(b"not for publishing")
        (self.gallery / name).symlink_to(outside)
        result = self.cli("publish", "--batch", batch, expected=2)
        self.assertEqual(result["published"], 0)
        self.assertTrue((self.gallery / name).is_symlink())
        self.assertEqual(outside.read_bytes(), b"not for publishing")

    def test_unexpected_source_crash_is_recorded_in_report(self):
        sys.path.insert(0, str(APP.parent))
        import importer
        import export_source
        from contextlib import redirect_stdout
        from io import StringIO
        from unittest.mock import patch

        out = StringIO()
        with patch.object(export_source, "collect_export", side_effect=RuntimeError("boom")), redirect_stdout(out):
            rc = importer.main(["--input-dir", str(self.intake), "--state-dir", str(self.state), "stage-export"])
        report = json.loads(out.getvalue())
        self.assertEqual(rc, 2)
        self.assertEqual(report["errors"], [{"scope": "batch", "error": "Unexpected RuntimeError"}])
        manifest = json.loads((self.state / "batches" / report["batch"] / "manifest.json").read_text())
        self.assertEqual(manifest["errors"], report["errors"])

    def test_export_with_no_clips_is_not_publishable(self):
        (self.intake / "photo.jpg").write_bytes(b"not video")
        report = self.cli("stage-export", expected=2)
        self.assertEqual(report["staged"], 0)
        self.assertEqual(report["coverage"], "partial")
        self.assertFalse(report["publishable"])

    def test_only_intake_paths_are_allowed(self):
        outside = self.root / "outside.mp4"
        outside.write_bytes(self.mp4)
        (self.intake / "alias.mp4").symlink_to(outside)
        self.cli("stage-export", "--input", str(outside), expected=2)
        self.cli("stage-export", "--input", "alias.mp4", expected=2)
        self.assertEqual(list(self.state.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
