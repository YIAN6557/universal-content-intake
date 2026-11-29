"""``bin/uci browser``: Chrome 接力 (browser relay) for videos the downloaders cannot reach.

Some players refuse automated clients: a Vimeo video embedded in another site
answers yt-dlp with HTTP 401 and shows headless Chrome "We couldn't verify the
security of your connection". The user's own Chrome plays it normally. So the
work is split in two:

1. In the user's own Chrome (an agent drives it, e.g. Claude in Chrome), the
   script ``tools/browser/vimeo_embed.js`` packs the highest-quality picture and
   sound streams into one plain tar file, ``uci-browser-<id>.tar``, in Chrome's
   download folder. One download, so Chrome never holds a second file behind
   its "download multiple files" prompt.
2. ``bin/uci browser import <page> --id <id>`` joins them into one MP4 without
   re-encoding, checks it with ffprobe, writes the usual description file and
   files the result like any other download.

Nothing here works around a site's checks; the browser half is a person's own
browser playing the video.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Sequence
from urllib.parse import urlsplit, urlunsplit

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = PROJECT_ROOT / "tools" / "browser" / "vimeo_embed.js"
PREFIX = "uci-browser-"
UNFINISHED = (".crdownload", ".part", ".download", ".tmp")
MEMBERS = {"video.mp4", "video.ts", "audio.m4a", "audio.ts"}
MACOS_TRASH = Path("/usr/bin/trash")

HELP = """Chrome 接力：视频网站拦住自动下载时（例如嵌在别的网站里的 Vimeo），借用你自己的 Chrome 取视频。

  1. 在你自己的 Chrome 里打开嵌着视频的网页，运行 bin/uci browser script 打印出来的那段脚本；
     它会跳到播放器页。等页面加载好，在同一个标签页里再运行一次，最高清的画面和声音会打包成
     uci-browser-<视频编号>.tar 存进 Chrome 的下载文件夹。
     （这一步通常由 Claude 用 Claude in Chrome 来做。）
  2. bin/uci browser import <网页链接> --id <视频编号> [--title 标题] [--author 作者] [--to 文件夹]
     把画面和声音合成一个 MP4（不重新压缩），附上信息文件，放进“下载”文件夹或 --to 指定的文件夹。"""


class RelayError(RuntimeError):
    """The import cannot continue; the message says why."""


@dataclass(frozen=True)
class Pieces:
    video: Path
    audio: Path | None


@dataclass(frozen=True)
class Checked:
    width: int | None
    height: int | None
    duration: float | None
    video_codec: str | None
    audio_codec: str | None


def find_bundle(folder: Path, video_id: str) -> Path:
    """The newest finished ``uci-browser-<id>.tar`` the browser script saved."""

    if not video_id.isdigit():
        raise RelayError("视频编号应该是一串数字（浏览器脚本返回的 video_id）。")
    # Chrome names a repeat download "uci-browser-1 (1).tar"; take the newest finished one.
    found = [path for path in folder.glob(f"{PREFIX}{video_id}*.tar") if path.is_file()]
    if found:
        return max(found, key=lambda path: path.stat().st_mtime)
    unfinished = [path.name for path in folder.glob(f"{PREFIX}{video_id}*") if path.name.endswith(UNFINISHED)]
    if unfinished:
        raise RelayError(f"Chrome 还在下载（{unfinished[0]}），等它下完再运行。")
    raise RelayError(f"在 {folder} 里没找到 {PREFIX}{video_id}.tar。"
                     "先在你的 Chrome 里运行浏览器脚本（bin/uci browser script），或用 --from 指定 Chrome 的下载文件夹。")


def unpack(bundle: Path, into: Path) -> Pieces:
    """The picture and (when there is one) the sound stream from the browser's bundle."""

    try:
        with tarfile.open(bundle) as archive:
            members = archive.getmembers()
            for member in members:
                if member.name not in MEMBERS or not member.isfile():
                    raise RelayError(f"包里有不认识的内容（{member.name}），不是浏览器脚本存的包。")
            for member in members:
                source = archive.extractfile(member)
                if source is None:
                    raise RelayError(f"包里的 {member.name} 读不出来。")
                with source, (into / member.name).open("wb") as target:
                    shutil.copyfileobj(source, target)
    except (tarfile.TarError, EOFError) as error:
        raise RelayError(f"{bundle.name} 不是完整的包（{error}）。可能还没下载完。") from None
    names = {member.name for member in members}
    video = next((into / name for name in ("video.mp4", "video.ts") if name in names), None)
    audio = next((into / name for name in ("audio.m4a", "audio.ts") if name in names), None)
    if video is None:
        raise RelayError("包里没有画面。")
    return Pieces(video, audio)


def mux_command(ffmpeg: Path | str, pieces: Pieces, output: Path) -> list[str]:
    command = [str(ffmpeg), "-hide_banner", "-loglevel", "error", "-y", "-i", str(pieces.video)]
    if pieces.audio is not None:
        command += ["-i", str(pieces.audio), "-map", "0:v:0", "-map", "1:a:0"]
    else:
        command += ["-map", "0:v:0"]
    return command + ["-c", "copy", "-movflags", "+faststart", str(output)]


def check(ffprobe: Path | str, path: Path, *, expect_audio: bool) -> Checked:
    result = subprocess.run([str(ffprobe), "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
                            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, check=False)
    if result.returncode != 0:
        raise RelayError(f"合成后的文件读不出来：{(result.stderr or '').strip()[:200]}")
    data = json.loads(result.stdout or "{}")
    streams = data.get("streams") or []
    video = next((item for item in streams if item.get("codec_type") == "video"), None)
    audio = next((item for item in streams if item.get("codec_type") == "audio"), None)
    if video is None:
        raise RelayError("合成后的文件里没有画面。")
    if expect_audio and audio is None:
        raise RelayError("合成后的文件里没有声音。")
    try:
        duration = float((data.get("format") or {}).get("duration"))
    except (TypeError, ValueError):
        duration = None
    if not duration or duration <= 0:
        raise RelayError("合成后的文件时长为 0。")
    return Checked(video.get("width"), video.get("height"), duration, video.get("codec_name"),
                   audio.get("codec_name") if audio else None)


def _public_url(value: str) -> str:
    """The link without its query or fragment, which may carry tokens."""

    parts = urlsplit(value)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def info_markdown(*, source: str, video_id: str, title: str, author: str, checked: Checked, has_audio: bool,
                  now: datetime | None = None) -> str:
    moment = (now or datetime.now(timezone.utc)).astimezone().strftime("%Y-%m-%d %H:%M")
    size = f"{checked.width}x{checked.height}" if checked.width and checked.height else "未知"
    seconds = f"{checked.duration:.1f} 秒" if checked.duration else "未知"
    sound = f"有（{checked.audio_codec}）" if has_audio else "没有（只取到了画面）"
    lines = [
        f"# {title}",
        "",
        "- Type: VIDEO",
        f"- Platform: vimeo.com（嵌在 {urlsplit(source).hostname or '网页'} 里）",
        f"- Source URL: {_public_url(source)}",
        f"- Player URL: https://player.vimeo.com/video/{video_id}",
        f"- Original Title: {title}",
        f"- Author: {author}",
        f"- Resolution: {size}",
        f"- Duration: {seconds}",
        f"- Video Codec: {checked.video_codec}",
        f"- Audio: {sound}",
        "- Downloaded Via: Chrome 接力（在用户自己的 Chrome 里取最高清的 HLS 流，ffmpeg 合成，未重新压缩）",
        f"- Downloaded At: {moment}",
        "",
    ]
    return "\n".join(lines)


def _put_away(paths: Sequence[Path], out: Callable[[str], None]) -> None:
    """Move the browser's raw pieces to the Trash where that is possible; never delete them outright."""

    if sys.platform == "darwin" and MACOS_TRASH.is_file():
        result = subprocess.run([str(MACOS_TRASH), *map(str, paths)], capture_output=True, text=True, check=False)
        if result.returncode == 0:
            out("  浏览器存下的包已移到废纸篓。")
            return
    for path in paths:
        out(f"  浏览器存下的包还在：{path}（合成好了，可以自己删掉）")


def run_import(args: argparse.Namespace, *, out: Callable[[str], None] = print) -> list[Path]:
    from src.get_cli import deliver, downloads_root
    from src.providers.video import FFMPEG_PATH, FFPROBE_PATH

    source = args.page
    if urlsplit(source).scheme not in {"http", "https"}:
        raise RelayError("请给出嵌着视频的网页链接（http/https 开头）。")
    folder = (args.source_folder or Path("~/Downloads")).expanduser()
    bundle = find_bundle(folder, args.id)
    title = (args.title or "").strip() or f"Vimeo {args.id}"
    with tempfile.TemporaryDirectory(prefix="uci-browser-") as work:
        work_dir = Path(work)
        pieces = unpack(bundle, work_dir)
        out(f"包：{bundle.name}（画面{'和声音' if pieces.audio else '，这个视频没有单独的声音流'}）")
        final = work_dir / "final.mp4"
        result = subprocess.run(mux_command(FFMPEG_PATH, pieces, final), capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=600, check=False)
        if result.returncode != 0 or not final.is_file():
            raise RelayError(f"ffmpeg 合成没有完成：{(result.stderr or '').strip()[:300]}")
        checked = check(FFPROBE_PATH, final, expect_audio=pieces.audio is not None)
        info = work_dir / "info.md"
        info.write_text(info_markdown(source=source, video_id=args.id, title=title, author=(args.author or "").strip(),
                                      checked=checked, has_audio=pieces.audio is not None), encoding="utf-8")
        files = deliver([final, info], (args.to or downloads_root()).expanduser())
    out(f"检查：{checked.width}x{checked.height}，{checked.duration:.1f} 秒，"
        + ("有声音" if pieces.audio else "没有声音"))
    _put_away([bundle], out)
    return files


def main(argv: Sequence[str] | None = None, *, out: Callable[[str], None] = print) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in {"help", "-h", "--help"}:
        out(HELP)
        return 0
    if argv[0] == "script":
        out(SCRIPT_PATH.read_text(encoding="utf-8"))
        return 0
    if argv[0] != "import":
        out(HELP)
        return 2
    parser = argparse.ArgumentParser(prog="uci browser import", description="把 Chrome 接力存下的画面和声音合成一个 MP4")
    parser.add_argument("page", help="嵌着视频的网页链接（写进信息文件）")
    parser.add_argument("--id", required=True, help="视频编号（浏览器脚本返回的 video_id）")
    parser.add_argument("--title", help="视频标题（浏览器脚本返回的 title）")
    parser.add_argument("--author", help="作者（浏览器脚本返回的 author）")
    parser.add_argument("--from", dest="source_folder", type=Path, help="Chrome 的下载文件夹（默认：~/Downloads）")
    parser.add_argument("--to", type=Path, help="保存到这个文件夹（默认：“下载”文件夹）")
    args = parser.parse_args(argv[1:])
    try:
        files = run_import(args, out=out)
    except (RelayError, OSError, subprocess.SubprocessError) as error:
        print(f"✗ {error}", file=sys.stderr)
        return 2
    out("✓ 下载完成：")
    for path in files:
        out(f"  {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
