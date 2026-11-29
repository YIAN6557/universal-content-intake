"""``bin/uci harvest <网页>``: every picture, GIF and video file on a page, at the largest size the site keeps.

What it does, in order:

1. Reads the page and collects every media link: ``<img>``/``<source>``/``<video>``
   sources and ``srcset`` lists, lazy-load attributes, ``og:image`` and similar
   tags, inline ``url(...)`` styles, and media links anywhere in the HTML.
2. Turns resized copies back into the original file where the site keeps it
   (``/_1200x675_crop/name.jpg`` → ``/name.jpg``, ``name-300x200.jpg`` →
   ``name.jpg``, ``?w=800`` → no query). When no original answers, the largest
   resized copy is kept.
3. Follows the numbering. Files named like ``Shot_03.jpg`` usually belong to a
   series; the page often shows only some of them. Every number from 0 up to
   past the highest one seen is tried in the common picture, GIF and video
   formats, so a still and its animated GIF with the same number are both found.
4. Downloads everything, drops exact duplicates, and sorts the files into
   ``图片/``, ``动图/`` and ``视频/`` with a ``信息.md`` that says which files the
   page showed and which were found through the numbering.

Players embedded from video sites (Vimeo, YouTube, Bilibili) are listed with the
command that downloads them; they are not part of this command.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import re
import ssl
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable, Sequence
from urllib.parse import urljoin, urlsplit, urlunsplit

USER_AGENT = "Mozilla/5.0 (Macintosh) universal-content-intake"
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".avif", ".bmp", ".tif", ".tiff", ".heic"}
GIF_EXTENSIONS = {".gif"}
VIDEO_EXTENSIONS = {".mp4", ".webm", ".mov", ".m4v"}
MEDIA_EXTENSIONS = IMAGE_EXTENSIONS | GIF_EXTENSIONS | VIDEO_EXTENSIONS
# Formats tried for every number in a series, besides the ones the page itself used.
SERIES_EXTENSIONS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".mp4")
SERIES_GAP = 5          # stop after this many numbers in a row past the highest seen have nothing
SERIES_MAX_NUMBER = 999
MAX_PROBES = 800        # requests spent on looking for originals and series members
MAX_FILE_BYTES = 2_000_000_000
ICON_MARKERS = ("favicon", "apple-touch-icon", "/icons/", "safari-pinned-tab", "mstile")
MEDIA_IN_TEXT = re.compile(
    r"""(?:https?:)?//[^\s"'<>()\\]+?\.(?:jpe?g|png|gif|webp|avif|mp4|webm|mov|m4v)(?:\?[^\s"'<>()\\]*)?(?=[\s"'<>()\\,]|$)"""
    r"""|(?<=["'(])/[^\s"'<>()\\]+?\.(?:jpe?g|png|gif|webp|avif|mp4|webm|mov|m4v)(?:\?[^\s"'<>()\\]*)?(?=["')])""",
    re.IGNORECASE,
)
STYLE_URL = re.compile(r"url\(\s*['\"]?([^'\")]+)['\"]?\s*\)", re.IGNORECASE)
SIZE_IN_PATH = re.compile(r"(\d{2,5})[x×](\d{2,5})")
EMBEDS = (
    ("Vimeo", re.compile(r"player\.vimeo\.com/video/(\d+)")),
    ("YouTube", re.compile(r"youtube(?:-nocookie)?\.com/embed/([\w-]{6,})")),
    ("Bilibili", re.compile(r"player\.bilibili\.com/player\.html\?[^\"'\s]*bvid=(\w+)")),
)


class HarvestError(RuntimeError):
    """The harvest cannot continue; the message says why."""


@dataclass(frozen=True)
class Answer:
    ok: bool
    content_type: str = ""


Prober = Callable[[str], Answer]


@dataclass
class Found:
    url: str
    on_page: bool
    via: str = ""


@dataclass
class PageScan:
    title: str = ""
    media: list[str] = field(default_factory=list)
    embeds: list[tuple[str, str]] = field(default_factory=list)


class _Collector(HTMLParser):
    LINK_ATTRIBUTES = ("src", "data-src", "data-original", "data-lazy-src", "data-full", "data-zoom", "poster",
                       "data-poster", "data-image", "data-bg", "data-background")
    SET_ATTRIBUTES = ("srcset", "data-srcset", "data-lazy-srcset")

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[str] = []
        self.frames: list[str] = []
        self.title_parts: list[str] = []
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {name.lower(): value or "" for name, value in attrs}
        if tag == "title":
            self._in_title = True
        if tag == "iframe" and values.get("src"):
            self.frames.append(values["src"])
        for name in self.LINK_ATTRIBUTES:
            if values.get(name):
                self.links.append(values[name])
        for name in self.SET_ATTRIBUTES:
            for entry in values.get(name, "").split(","):
                if entry.strip():
                    self.links.append(entry.strip().split()[0])
        if tag == "meta" and values.get("content") and any(
                key in (values.get("property", "") + values.get("name", "")).lower() for key in ("image", "video")):
            self.links.append(values["content"])
        if tag in {"a", "link"} and values.get("href"):
            self.links.append(values["href"])
        if values.get("style"):
            self.links.extend(STYLE_URL.findall(values["style"]))

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)


def media_kind(url: str) -> str | None:
    suffix = PurePosixPath(urlsplit(url).path).suffix.lower()
    if suffix in GIF_EXTENSIONS:
        return "gif"
    if suffix in IMAGE_EXTENSIONS:
        return "image"
    if suffix in VIDEO_EXTENSIONS:
        return "video"
    return None


def _is_icon(url: str) -> bool:
    lower = urlsplit(url).path.lower()
    return any(marker in lower for marker in ICON_MARKERS)


def scan_page(page_html: str, page_url: str) -> PageScan:
    """Media links, embedded players and the title of a page."""

    collector = _Collector()
    collector.feed(page_html)
    raw = list(collector.links)
    raw += [match.group(0) for match in MEDIA_IN_TEXT.finditer(html.unescape(page_html))]
    raw += STYLE_URL.findall(page_html)
    seen: dict[str, None] = {}
    for link in raw:
        link = html.unescape(link.strip()).rstrip(",")
        if not link or link.startswith(("data:", "blob:", "javascript:")):
            continue
        absolute = urljoin(page_url, link)
        if urlsplit(absolute).scheme not in {"http", "https"} or media_kind(absolute) is None or _is_icon(absolute):
            continue
        seen.setdefault(absolute, None)
    embeds: dict[tuple[str, str], None] = {}
    for source in [*collector.frames, page_html]:
        for name, pattern in EMBEDS:
            for match in pattern.finditer(source):
                embeds.setdefault((name, match.group(1)), None)
    title = re.sub(r"\s+", " ", "".join(collector.title_parts)).strip()
    return PageScan(title=title, media=list(seen), embeds=list(embeds))


def original_candidates(url: str) -> list[str]:
    """Where the full-size original of a resized copy would be, most likely first."""

    parts = urlsplit(url)
    path = PurePosixPath(parts.path)
    folders = list(path.parent.parts)
    name = path.name
    candidates: list[str] = []

    def add(new_folders: Sequence[str], new_name: str, keep_query: bool = False) -> None:
        new_path = str(PurePosixPath(*new_folders, new_name)) if new_folders else "/" + new_name
        candidate = urlunsplit((parts.scheme, parts.netloc, new_path, parts.query if keep_query else "", ""))
        if candidate != url and candidate not in candidates:
            candidates.append(candidate)

    # Craft CMS and similar keep transforms in a folder named "_<transform>" next to the original.
    stripped = [part for part in folders if not (part.startswith("_") and len(part) > 1)]
    # WordPress-style suffixes: name-300x200.jpg, name-scaled.jpg, name@2x.jpg
    plain = re.sub(r"(?:-\d{2,5}x\d{2,5}|-scaled|@\dx)(?=\.[A-Za-z0-9]+$)", "", name)
    if stripped != folders or plain != name:
        add(stripped, plain)
    if parts.query:
        add(folders, name)
    return candidates


def _size_score(url: str) -> int:
    path = urlsplit(url).path
    sizes = [int(width) * int(height) for width, height in SIZE_IN_PATH.findall(path)]
    if sizes:
        return max(sizes)
    lower = path.lower()
    for score, marker in ((4, "x2"), (3, "extralarge"), (3, "xlarge"), (2, "large"), (1, "medium")):
        if marker in lower:
            return score
    return 0


def resolve_originals(links: Iterable[str], probe: Prober, budget: list[int]) -> list[Found]:
    """One entry per picture: the original where the site keeps it, else the largest copy the page used."""

    groups: dict[str, list[str]] = {}
    for link in links:
        candidates = original_candidates(link)
        key = candidates[0] if candidates else link
        groups.setdefault(key, []).append(link)
    found: list[Found] = []
    for key, copies in groups.items():
        if key in copies:
            found.append(Found(key, on_page=True))
            continue
        if budget[0] > 0:
            budget[0] -= 1
            if probe(key).ok:
                found.append(Found(key, on_page=True, via="原图（网页上用的是缩小版）"))
                continue
        best = max(copies, key=_size_score)
        found.append(Found(best, on_page=True, via="网页上最大的版本（没找到原图）"))
    return found


def series_candidates(known: Sequence[str]) -> list[str]:
    """Numbered neighbours of known files, nearest first: Shot_03.jpg → Shot_00…, in several formats."""

    groups: dict[tuple[str, str, str, int], set[int]] = {}
    formats: dict[tuple[str, str, str, int], set[str]] = {}
    for url in known:
        parts = urlsplit(url)
        path = PurePosixPath(parts.path)
        match = re.fullmatch(r"(.*?)(\d{1,4})", path.stem)
        if not match:
            continue
        key = (f"{parts.scheme}://{parts.netloc}", str(path.parent), match.group(1), len(match.group(2)))
        groups.setdefault(key, set()).add(int(match.group(2)))
        formats.setdefault(key, set()).add(path.suffix.lower())
    known_set = set(known)
    out: list[str] = []
    for key, numbers in groups.items():
        origin, folder, prefix, width = key
        extensions = list(dict.fromkeys([*sorted(formats[key]), *SERIES_EXTENSIONS]))
        for number in range(0, min(max(numbers) + SERIES_GAP, SERIES_MAX_NUMBER) + 1):
            for extension in extensions:
                name = f"{prefix}{number:0{width}d}{extension}"
                candidate = f"{origin}{folder.rstrip('/')}/{name}"
                if candidate not in known_set:
                    out.append(candidate)
    return out


def follow_series(known: Sequence[str], probe: Prober, budget: list[int], *, workers: int = 8) -> list[Found]:
    """Files in the same numbered series that answer, found by asking the server for each number."""

    found: list[Found] = []
    known_now = list(known)
    asked: set[str] = set()
    # Repeat while new members push the highest number further (a series of 30 seen as 1–14).
    for _ in range(10):
        candidates = [url for url in series_candidates(known_now) if url not in asked]
        candidates = candidates[: max(budget[0], 0)]
        if not candidates:
            break
        asked.update(candidates)
        budget[0] -= len(candidates)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            answers = list(pool.map(probe, candidates))
        new = [Found(url, on_page=False, via="顺着文件编号找到（网页上没放出来）")
               for url, answer in zip(candidates, answers) if answer.ok]
        if not new:
            break
        found.extend(new)
        known_now.extend(item.url for item in new)
    return found


def _context() -> ssl.SSLContext:
    import certifi

    return ssl.create_default_context(cafile=certifi.where())


def http_probe(url: str) -> Answer:
    """Whether ``url`` is a real media file (not an HTML error page), asking for one byte."""

    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Range": "bytes=0-0"})
    try:
        with urllib.request.urlopen(request, timeout=20, context=_context()) as response:
            content_type = str(response.headers.get("Content-Type") or "").lower()
    except (urllib.error.URLError, OSError, ValueError):
        return Answer(False)
    return Answer(content_type.startswith(("image/", "video/")), content_type)


def fetch_page(url: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=30, context=_context()) as response:
            charset = response.headers.get_content_charset() or "utf-8"
            return response.read(10_000_000).decode(charset, errors="replace")
    except urllib.error.HTTPError as error:
        raise HarvestError(f"打不开这个网页（HTTP {error.code}）。") from None
    except (urllib.error.URLError, OSError, ValueError) as error:
        raise HarvestError(f"打不开这个网页（{getattr(error, 'reason', error)}）。") from None


def download_file(url: str, target: Path) -> str:
    """Save ``url`` to ``target``; returns its SHA-256."""

    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    digest = hashlib.sha256()
    written = 0
    partial = target.with_name(target.name + ".part")
    with urllib.request.urlopen(request, timeout=120, context=_context()) as response, partial.open("wb") as stream:
        content_type = str(response.headers.get("Content-Type") or "").lower()
        if not content_type.startswith(("image/", "video/")):
            raise HarvestError(f"{url} 返回的不是图片或视频（{content_type}）。")
        while block := response.read(1 << 20):
            written += len(block)
            if written > MAX_FILE_BYTES:
                raise HarvestError(f"{url} 超过 2 GB，跳过。")
            digest.update(block)
            stream.write(block)
    partial.replace(target)
    return digest.hexdigest()


FOLDERS = {"image": "图片", "gif": "动图", "video": "视频"}


def _free(path: Path) -> Path:
    candidate, counter = path, 2
    while candidate.exists():
        candidate = path.with_name(f"{path.stem} ({counter}){path.suffix}")
        counter += 1
    return candidate


def embed_hint(name: str, ident: str, page_url: str) -> str:
    if name == "Vimeo":
        return (f"Vimeo {ident}：先试 bin/uci https://player.vimeo.com/video/{ident} --type video；"
                f"被拦住时用 Chrome 接力（bin/uci browser），网页链接填 {page_url}")
    if name == "YouTube":
        return f"YouTube {ident}：bin/uci https://www.youtube.com/watch?v={ident}"
    return f"Bilibili {ident}：bin/uci https://www.bilibili.com/video/{ident}"


def info_markdown(page_url: str, title: str, saved: Sequence[tuple[Path, Found]], embeds: Sequence[tuple[str, str]],
                  destination: Path, *, now: datetime | None = None) -> str:
    moment = (now or datetime.now(timezone.utc)).astimezone().strftime("%Y-%m-%d %H:%M")
    hidden = sum(1 for _, item in saved if not item.on_page)
    counts = {kind: sum(1 for path, _ in saved if path.parent.name == folder) for kind, folder in FOLDERS.items()}
    lines = [
        f"# {title}",
        "",
        f"- Source URL: {urlunsplit(urlsplit(page_url)._replace(query='', fragment=''))}",
        f"- Original Title: {title}",
        f"- Downloaded At: {moment}",
        f"- 图片: {counts['image']}，动图: {counts['gif']}，视频文件: {counts['video']}",
        f"- 其中 {hidden} 个网页上没有放出来，是顺着文件编号找到的",
        "",
    ]
    if embeds:
        lines += ["## 网页里嵌的视频播放器（不在这次下载里）", ""]
        lines += [f"- {embed_hint(name, ident, page_url)}" for name, ident in embeds]
        lines.append("")
    lines += ["## 文件", ""]
    for path, item in saved:
        size = path.stat().st_size
        note = item.via or "网页上直接用的"
        lines.append(f"- {path.relative_to(destination).as_posix()} — {size / 1_048_576:.1f} MB — {note} — {item.url}")
    return "\n".join(lines) + "\n"


def harvest(page_url: str, destination_root: Path, *, out: Callable[[str], None] = print,
            fetch: Callable[[str], str] = fetch_page, probe: Prober = http_probe,
            save: Callable[[str, Path], str] = download_file) -> Path:
    from src.get_cli import _safe_name

    if urlsplit(page_url).scheme not in {"http", "https"}:
        raise HarvestError("请给出一个网页链接（http/https 开头）。")
    scan = scan_page(fetch(page_url), page_url)
    title = scan.title or urlsplit(page_url).path.rstrip("/").rsplit("/", 1)[-1] or "网页素材"
    out(f"网页：{title}")
    out(f"网页上的媒体链接：{len(scan.media)} 个")
    budget = [MAX_PROBES]
    originals = resolve_originals(scan.media, probe, budget)
    upgraded = sum(1 for item in originals if item.via.startswith("原图"))
    out(f"不同的文件：{len(originals)} 个，其中 {upgraded} 个换成了原图")
    series = follow_series([item.url for item in originals], probe, budget)
    out(f"顺着编号多找到：{len(series)} 个")
    if budget[0] <= 0:
        out(f"提示：探测次数到了上限（{MAX_PROBES} 次），编号很多的系列可能没有找全。")
    everything = originals + series
    if not everything:
        raise HarvestError("这个网页上没有找到图片、动图或视频文件。")
    destination = _free(destination_root.expanduser() / (_safe_name(title) or "网页素材"))
    hashes: set[str] = set()
    saved: list[tuple[Path, Found]] = []
    for item in everything:
        kind = media_kind(item.url) or "image"
        folder = destination / FOLDERS[kind]
        folder.mkdir(parents=True, exist_ok=True)
        name = PurePosixPath(urlsplit(item.url).path).name or "file"
        target = _free(folder / name)
        try:
            digest = save(item.url, target)
        except (HarvestError, urllib.error.URLError, OSError, ValueError) as error:
            out(f"  跳过 {name}：{error}")
            target.with_name(target.name + ".part").unlink(missing_ok=True)
            continue
        if digest in hashes:
            target.unlink()
            continue
        hashes.add(digest)
        saved.append((target, item))
    for folder in FOLDERS.values():
        path = destination / folder
        if path.is_dir() and not any(path.iterdir()):
            path.rmdir()
    if not saved:
        raise HarvestError("找到的文件都没能下载下来。")
    (destination / "信息.md").write_text(info_markdown(page_url, title, saved, scan.embeds, destination),
                                         encoding="utf-8")
    for name, ident in scan.embeds:
        out(f"网页里还嵌了视频播放器：{embed_hint(name, ident, page_url)}")
    return destination


HELP = """bin/uci harvest <网页链接> [--to 文件夹]
  把网页上的图片、动图和视频文件都下载下来，尽量取最大的原图；
  文件名带编号的（例如 Shot_03.jpg），会顺着编号把网页上没放出来的也找出来。
  嵌在网页里的视频播放器（Vimeo、YouTube 等）会列出来，并给出下载它们的命令。
  整页存档另用：bin/uci <网页链接> --type webpage"""


def main(argv: Sequence[str] | None = None, *, out: Callable[[str], None] = print) -> int:
    from src.get_cli import downloads_root

    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in {"help", "-h", "--help"}:
        out(HELP)
        return 0
    parser = argparse.ArgumentParser(prog="uci harvest", description="下载网页上的全部图片、动图和视频文件")
    parser.add_argument("page", help="网页链接")
    parser.add_argument("--to", type=Path, help="保存到这个文件夹（默认：“下载”文件夹）")
    args = parser.parse_args(argv)
    try:
        folder = harvest(args.page, (args.to or downloads_root()))
    except HarvestError as error:
        print(f"✗ {error}", file=sys.stderr)
        return 2
    out("✓ 下载完成：")
    out(f"  {folder}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
