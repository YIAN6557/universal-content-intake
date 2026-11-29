import argparse
import io
import os
import shutil
import subprocess
import tarfile
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from src import browser_relay
from src.browser_relay import Checked, Pieces, RelayError, find_bundle, info_markdown, mux_command, unpack


def make_bundle(path: Path, members: dict[str, bytes]) -> Path:
    with tarfile.open(path, "w") as archive:
        for name, body in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body))
    return path


class BundleTests(unittest.TestCase):
    def test_the_newest_finished_bundle_is_used(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root)
            old = make_bundle(folder / "uci-browser-42.tar", {"video.mp4": b"v"})
            new = make_bundle(folder / "uci-browser-42 (1).tar", {"video.mp4": b"v"})
            make_bundle(folder / "uci-browser-7.tar", {"video.mp4": b"v"})
            (folder / "uci-browser-42 (2).tar.crdownload").write_bytes(b"x")
            os.utime(old, (time.time() - 100, time.time() - 100))
            self.assertEqual(find_bundle(folder, "42"), new)

    def test_missing_or_unfinished_bundles_say_what_to_do(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root)
            with self.assertRaisesRegex(RelayError, "没找到"):
                find_bundle(folder, "42")
            (folder / "uci-browser-42.tar.crdownload").write_bytes(b"x")
            with self.assertRaisesRegex(RelayError, "还在下载"):
                find_bundle(folder, "42")
            with self.assertRaisesRegex(RelayError, "数字"):
                find_bundle(folder, "../42")

    def test_unpacking_keeps_only_the_known_streams(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root)
            both = make_bundle(folder / "a.tar", {"video.mp4": b"v", "audio.m4a": b"a"})
            out = folder / "both"
            out.mkdir()
            self.assertEqual(unpack(both, out), Pieces(out / "video.mp4", out / "audio.m4a"))
            self.assertEqual((out / "audio.m4a").read_bytes(), b"a")
            only = make_bundle(folder / "b.tar", {"video.ts": b"v"})
            out = folder / "only"
            out.mkdir()
            self.assertEqual(unpack(only, out), Pieces(out / "video.ts", None))
            for members in ({"../escape.mp4": b"x"}, {"audio.m4a": b"a"}):
                bad = make_bundle(folder / "bad.tar", members)
                with self.assertRaises(RelayError):
                    unpack(bad, out)
            (folder / "cut.tar").write_bytes(both.read_bytes()[:700])
            with self.assertRaises(RelayError):
                unpack(folder / "cut.tar", out)


class CommandTests(unittest.TestCase):
    def test_streams_are_copied_not_re_encoded(self) -> None:
        both = mux_command("ffmpeg", Pieces(Path("v.mp4"), Path("a.m4a")), Path("out.mp4"))
        self.assertEqual(both[both.index("-c") + 1], "copy")
        self.assertIn("1:a:0", both)
        picture_only = mux_command("ffmpeg", Pieces(Path("v.mp4"), None), Path("out.mp4"))
        self.assertNotIn("1:a:0", picture_only)
        self.assertEqual(picture_only[-1], "out.mp4")

    def test_the_description_drops_query_strings_and_names_the_route(self) -> None:
        text = info_markdown(source="https://studio.example/p/film?token=secret", video_id="42", title="Film",
                             author="Studio", checked=Checked(1920, 1080, 44.6, "h264", "aac"), has_audio=True,
                             now=datetime(2026, 11, 30, tzinfo=timezone.utc))
        self.assertIn("- Original Title: Film", text)
        self.assertIn("- Source URL: https://studio.example/p/film\n", text)
        self.assertNotIn("secret", text)
        self.assertIn("Chrome 接力", text)
        self.assertIn("1920x1080", text)

    def test_script_and_help_are_printed(self) -> None:
        lines = []
        self.assertEqual(browser_relay.main(["script"], out=lines.append), 0)
        self.assertIn("playerConfig", lines[0])
        self.assertIn("uci-browser-", lines[0])
        lines.clear()
        self.assertEqual(browser_relay.main([], out=lines.append), 0)
        self.assertIn("bin/uci browser import", lines[0])


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
class ImportTests(unittest.TestCase):
    def test_pieces_become_one_checked_mp4_with_its_description(self) -> None:
        ffmpeg = shutil.which("ffmpeg")
        with tempfile.TemporaryDirectory() as root:
            downloads, target = Path(root) / "dl", Path(root) / "out"
            downloads.mkdir()
            video, audio = Path(root) / "video.mp4", Path(root) / "audio.m4a"
            subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=10", "-t", "1",
                            "-pix_fmt", "yuv420p", str(video)], check=True)
            subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440", "-t", "1", "-c:a", "aac",
                            str(audio)], check=True)
            bundle = make_bundle(downloads / "uci-browser-42.tar",
                                 {"video.mp4": video.read_bytes(), "audio.m4a": audio.read_bytes()})
            args = argparse.Namespace(page="https://studio.example/p/film", id="42", title="Film", author="Studio",
                                      source_folder=downloads, to=target)
            with mock.patch.object(browser_relay, "_put_away") as put_away, \
                    mock.patch("src.providers.video.FFMPEG_PATH", Path(ffmpeg)), \
                    mock.patch("src.providers.video.FFPROBE_PATH", Path(shutil.which("ffprobe"))):
                files = browser_relay.run_import(args, out=lambda line: None)
            self.assertEqual(sorted(path.name for path in files), ["Film - 信息.md", "Film.mp4"])
            checked = browser_relay.check(shutil.which("ffprobe"), target / "Film.mp4", expect_audio=True)
            self.assertEqual((checked.width, checked.height), (320, 180))
            put_away.assert_called_once_with([bundle], mock.ANY)


if __name__ == "__main__":
    unittest.main()
