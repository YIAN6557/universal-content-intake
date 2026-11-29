import hashlib
import tempfile
import unittest
from pathlib import Path

from src.page_harvest import (
    Answer,
    HarvestError,
    follow_series,
    harvest,
    original_candidates,
    resolve_originals,
    scan_page,
    series_candidates,
)

BASE = "https://studio.example/assets/images/project"
PAGE = "https://studio.example/project/space"
PAGE_HTML = f"""<!doctype html><html><head><title>Space Film / Studio</title>
<meta property="og:image" content="{BASE}/_extraLarge/Shot_Hero.png">
<link rel="icon" href="/webkit/icons/favicon-32x32.png"></head><body>
<img srcset="{BASE}/_600x338_crop/Shot_01.jpg, {BASE}/_1200x675_crop/Shot_01.jpg 1.5x">
<img src="{BASE}/Shot_02.gif" alt="">
<img data-src="/assets/images/project/_800x450_crop/Shot_04.png">
<div style="background-image:url('{BASE}/_large/Shot_06.jpg')"></div>
<iframe src="https://player.vimeo.com/video/123456?api=1"></iframe>
<script>window.extra = {{"poster": "https:\\/\\/cdn.example\\/x.svg"}}</script>
</body></html>"""

# What the fake server holds: originals 01–07 as stills, 01–03 as GIFs, and the hero.
SERVER = {f"{BASE}/Shot_{n:02d}.jpg" for n in (1, 3, 5, 6)} | {f"{BASE}/Shot_{n:02d}.png" for n in (2, 4, 7)} \
    | {f"{BASE}/Shot_{n:02d}.gif" for n in (1, 2, 3)} | {f"{BASE}/Shot_Hero.png"}


def server_probe(url: str) -> Answer:
    return Answer(url in SERVER, "image/jpeg" if url in SERVER else "text/html")


class ScanTests(unittest.TestCase):
    def test_every_kind_of_media_link_is_collected_and_icons_are_not(self) -> None:
        scan = scan_page(PAGE_HTML, PAGE)
        self.assertEqual(scan.title, "Space Film / Studio")
        expected = {
            f"{BASE}/_extraLarge/Shot_Hero.png",
            f"{BASE}/_600x338_crop/Shot_01.jpg",
            f"{BASE}/_1200x675_crop/Shot_01.jpg",
            f"{BASE}/Shot_02.gif",
            f"{BASE}/_800x450_crop/Shot_04.png",
            f"{BASE}/_large/Shot_06.jpg",
        }
        self.assertEqual(set(scan.media), expected)
        self.assertEqual(scan.embeds, [("Vimeo", "123456")])


class OriginalTests(unittest.TestCase):
    def test_resized_copies_point_back_to_the_original(self) -> None:
        self.assertEqual(original_candidates(f"{BASE}/_1200x675_crop/Shot_01.jpg"), [f"{BASE}/Shot_01.jpg"])
        self.assertEqual(original_candidates("https://x.example/wp-content/uploads/2024/05/photo-300x200.jpg"),
                         ["https://x.example/wp-content/uploads/2024/05/photo.jpg"])
        self.assertEqual(original_candidates("https://x.example/img/photo.jpg?w=800"), ["https://x.example/img/photo.jpg"])
        self.assertEqual(original_candidates(f"{BASE}/Shot_02.gif"), [])

    def test_the_original_wins_and_the_largest_copy_is_the_fallback(self) -> None:
        links = [f"{BASE}/_600x338_crop/Shot_01.jpg", f"{BASE}/_1200x675_crop/Shot_01.jpg",
                 f"{BASE}/_600x338_crop/Missing_09.jpg", f"{BASE}/_2400x1350_crop/Missing_09.jpg", f"{BASE}/Shot_02.gif"]
        found = {item.url: item for item in resolve_originals(links, server_probe, [100])}
        self.assertIn(f"{BASE}/Shot_01.jpg", found)
        self.assertIn(f"{BASE}/_2400x1350_crop/Missing_09.jpg", found)
        self.assertIn(f"{BASE}/Shot_02.gif", found)
        self.assertEqual(len(found), 3)


class SeriesTests(unittest.TestCase):
    def test_neighbours_keep_the_zero_padding_and_try_other_formats(self) -> None:
        candidates = series_candidates([f"{BASE}/Shot_02.gif"])
        self.assertIn(f"{BASE}/Shot_00.gif", candidates)
        self.assertIn(f"{BASE}/Shot_02.jpg", candidates)
        self.assertIn(f"{BASE}/Shot_07.mp4", candidates)
        self.assertNotIn(f"{BASE}/Shot_02.gif", candidates)
        self.assertNotIn(f"{BASE}/Shot_8.jpg", candidates)

    def test_hidden_members_are_found_past_the_highest_number_seen(self) -> None:
        known = [f"{BASE}/Shot_01.jpg", f"{BASE}/Shot_02.gif"]
        found = {item.url for item in follow_series(known, server_probe, [10_000], workers=2)}
        self.assertEqual(found, (SERVER - set(known)) - {f"{BASE}/Shot_Hero.png"})

    def test_the_probe_budget_is_respected(self) -> None:
        asked = []

        def counting(url: str) -> Answer:
            asked.append(url)
            return server_probe(url)

        follow_series([f"{BASE}/Shot_01.jpg"], counting, [5], workers=1)
        self.assertEqual(len(asked), 5)


class HarvestTests(unittest.TestCase):
    def test_files_are_sorted_deduplicated_and_described(self) -> None:
        def save(url: str, target: Path) -> str:
            # Shot_05.jpg is a byte-for-byte copy of Shot_03.jpg on this server.
            body = b"same" if url.endswith(("Shot_03.jpg", "Shot_05.jpg")) else url.encode()
            target.write_bytes(body)
            return hashlib.sha256(body).hexdigest()

        with tempfile.TemporaryDirectory() as root:
            folder = harvest(PAGE, Path(root), out=lambda line: None, fetch=lambda url: PAGE_HTML,
                             probe=server_probe, save=save)
            self.assertEqual(folder.name, "Space Film Studio")
            stills = sorted(path.name for path in (folder / "图片").iterdir())
            gifs = sorted(path.name for path in (folder / "动图").iterdir())
            self.assertEqual(stills, ["Shot_01.jpg", "Shot_02.png", "Shot_03.jpg", "Shot_04.png", "Shot_06.jpg",
                                      "Shot_07.png", "Shot_Hero.png"])
            self.assertEqual(gifs, ["Shot_01.gif", "Shot_02.gif", "Shot_03.gif"])
            info = (folder / "信息.md").read_text(encoding="utf-8")
            self.assertIn("顺着文件编号找到", info)
            self.assertIn("Chrome 接力", info)
            self.assertNotIn("api=1", info.split("## 文件")[0])

    def test_a_page_without_media_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as root, self.assertRaises(HarvestError):
            harvest(PAGE, Path(root), out=lambda line: None, fetch=lambda url: "<html><title>x</title></html>",
                    probe=server_probe, save=lambda url, target: "")


if __name__ == "__main__":
    unittest.main()
