"""YouTube メタデータ取得: チャンネル／プレイリスト一覧と動画詳細。

動画本体はダウンロードせず、yt-dlp が返す JSON から必要な項目だけを
抜き出して返す。入力 URL は YouTube の固定した形状だけを受け付け、
検証済みの ID や名前から正規 URL を組み立て直して yt-dlp に渡す。
そのため、クエリやパス経由で yt-dlp へ任意のオプションは渡せない。
"""

import json
import os
import re
import subprocess
from urllib.parse import parse_qs, quote, urlparse

import subtitles

TIMEOUT = 120
DEFAULT_LIMIT = 50
MAX_LIMIT = 500
TABS = {"videos", "streams", "shorts"}

CHANNEL_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com"}
NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
CHANNEL_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,50}$")
PLAYLIST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,100}$")


class RequestError(Exception):
    """HTTP ステータス付きでリクエストを中断する。"""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def parse_limit(raw: str | None) -> int:
    if raw is None or raw == "":
        return DEFAULT_LIMIT
    if not raw.isdigit() or not 1 <= int(raw) <= MAX_LIMIT:
        raise RequestError(400, f"limit must be between 1 and {MAX_LIMIT}")
    return int(raw)


def _parse_youtube_url(url: str):
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        raise RequestError(400, "url must be a YouTube channel or playlist URL")
    if (
        parsed.scheme not in ("http", "https")
        or (parsed.hostname or "") not in CHANNEL_HOSTS
        or parsed.username is not None
        or parsed.password is not None
        or port is not None
    ):
        raise RequestError(400, "url must be a YouTube channel or playlist URL")
    return parsed


def normalize_videos_url(url: str, tab: str | None = None) -> tuple[str, str | None]:
    """チャンネル／プレイリスト URL を検証し、正規 URL とタブを返す。

    チャンネルの既定タブは videos。URL に videos / streams / shorts が
    付いていればそれを使い、tab 引数があればそちらを優先する。
    プレイリストに tab は指定できない。
    """
    if tab is not None and tab not in TABS:
        raise RequestError(400, "tab must be videos, streams or shorts")
    parsed = _parse_youtube_url(url)
    path = parsed.path.rstrip("/") or "/"

    if path == "/playlist":
        playlist_id = (parse_qs(parsed.query).get("list") or [""])[0]
        if not PLAYLIST_ID_RE.match(playlist_id):
            raise RequestError(400, "url must be a YouTube channel or playlist URL")
        if tab is not None:
            raise RequestError(400, "tab cannot be used with a playlist URL")
        return f"https://www.youtube.com/playlist?list={playlist_id}", None

    parts = path.strip("/").split("/")
    url_tab = None
    if len(parts) >= 2 and parts[-1] in TABS:
        url_tab = parts.pop()

    base = None
    if len(parts) == 1 and parts[0].startswith("@") and NAME_RE.match(parts[0][1:]):
        base = f"https://www.youtube.com/@{quote(parts[0][1:], safe='._-')}"
    elif len(parts) == 2 and parts[0] == "channel" and CHANNEL_ID_RE.match(parts[1]):
        base = f"https://www.youtube.com/channel/{parts[1]}"
    elif len(parts) == 2 and parts[0] in ("c", "user") and NAME_RE.match(parts[1]):
        base = f"https://www.youtube.com/{parts[0]}/{quote(parts[1], safe='._-')}"
    if base is None:
        raise RequestError(400, "url must be a YouTube channel or playlist URL")

    chosen_tab = tab or url_tab or "videos"
    return f"{base}/{chosen_tab}", chosen_tab


def _run_ytdlp(args: list[str], url: str) -> dict:
    cmd = [subtitles.YTDLP, "--ignore-config", "--no-warnings", "--skip-download"]
    if os.path.exists(subtitles.COOKIES):
        cmd += ["--cookies", subtitles.COOKIES]
    cmd += [*args, "--dump-single-json", "--", url]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-500:]
        raise RuntimeError(f"yt-dlp metadata fetch failed: {detail}")
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("yt-dlp returned invalid JSON") from exc
    if not isinstance(data, dict):
        raise RuntimeError("yt-dlp returned unexpected JSON")
    return data


def _upload_date(value) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"\d{8}", value):
        return f"{value[:4]}-{value[4:6]}-{value[6:]}"
    return None


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _text(value) -> str | None:
    return value if isinstance(value, str) else None


def format_video_list(data: dict, source_url: str, tab: str | None) -> dict:
    videos = []
    entries = data.get("entries")
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        video_id = entry.get("id")
        if not isinstance(video_id, str) or not subtitles.VIDEO_ID_RE.match(video_id):
            continue
        videos.append(
            {
                "video_id": video_id,
                "title": _text(entry.get("title")),
                "url": f"https://www.youtube.com/watch?v={video_id}",
                "duration_seconds": _number(entry.get("duration")),
                "upload_date": _upload_date(entry.get("upload_date")),
                "timestamp": _number(entry.get("timestamp")),
                "channel": _text(entry.get("channel") or entry.get("uploader")),
                "channel_id": _text(entry.get("channel_id")),
                "view_count": _number(entry.get("view_count")),
                "live_status": _text(entry.get("live_status")),
                "availability": _text(entry.get("availability")),
            }
        )
    return {
        "source_url": source_url,
        "tab": tab,
        "title": _text(data.get("title")),
        "channel": _text(data.get("channel") or data.get("uploader")),
        "channel_id": _text(data.get("channel_id")),
        "count": len(videos),
        "videos": videos,
    }


def fetch_videos(url: str, limit: int, tab: str | None = None) -> dict:
    source_url, chosen_tab = normalize_videos_url(url, tab)
    data = _run_ytdlp(
        ["--flat-playlist", "--playlist-end", str(limit)],
        source_url,
    )
    return format_video_list(data, source_url, chosen_tab)


def _languages(value) -> list[str]:
    if not isinstance(value, dict):
        return []
    return sorted(key for key in value if isinstance(key, str))


def format_video(data: dict) -> dict:
    video_id = data.get("id")
    if not isinstance(video_id, str) or not subtitles.VIDEO_ID_RE.match(video_id):
        raise RuntimeError("yt-dlp returned no video ID")
    chapters = []
    raw_chapters = data.get("chapters")
    for chapter in raw_chapters if isinstance(raw_chapters, list) else []:
        if isinstance(chapter, dict):
            chapters.append(
                {
                    "start_time": _number(chapter.get("start_time")),
                    "end_time": _number(chapter.get("end_time")),
                    "title": _text(chapter.get("title")),
                }
            )
    return {
        "video_id": video_id,
        "title": _text(data.get("title")),
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "description": _text(data.get("description")),
        "upload_date": _upload_date(data.get("upload_date")),
        "timestamp": _number(data.get("timestamp")),
        "duration_seconds": _number(data.get("duration")),
        "channel": _text(data.get("channel") or data.get("uploader")),
        "channel_id": _text(data.get("channel_id")),
        "channel_url": _text(data.get("channel_url") or data.get("uploader_url")),
        "chapters": chapters,
        "live_status": _text(data.get("live_status")),
        "is_live": data.get("is_live") if isinstance(data.get("is_live"), bool) else None,
        "was_live": data.get("was_live") if isinstance(data.get("was_live"), bool) else None,
        "availability": _text(data.get("availability")),
        "view_count": _number(data.get("view_count")),
        "subtitle_languages": _languages(data.get("subtitles")),
        "automatic_caption_languages": _languages(data.get("automatic_captions")),
    }


def fetch_video(video_id: str) -> dict:
    url = f"https://www.youtube.com/watch?v={video_id}"
    return format_video(_run_ytdlp(["--no-playlist"], url))
