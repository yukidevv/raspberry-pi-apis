#!/usr/bin/env python3
"""自宅 Raspberry Pi 用の、Muse 専用の小規模 API サーバ（入口）。

単一目的のエンドポイントを同じポートに同居させる。各エンドポイントは
自分の仕事しかししない:

- /subtitles: YouTube 字幕の取得（subtitles モジュール）。
- /youtube/...: YouTube の一覧・動画メタデータ取得（youtube モジュール）。
- /x/...: FxEmbed（api.fxtwitter.com）への読み取り専用の中継
  （fx モジュール）。
- /garmin/...: Garmin Connect Personal API への読み取り専用の
  中継（garmin モジュール）。
- /wol: 登録済み機器への Wake-on-LAN 送信（wol モジュール）。
  Apache コンテナ内からのブロードキャストは LAN へ届かないため、
  送信だけをホスト側のこのアプリが担う。

このファイルは起動とルーティングだけを担い、設定は config
モジュールが .env と環境変数から読む。到達制御は原則として
Tailscale と玄関の Apache 側で行う前提だが、公開 URL で動かす
場合に備えて RELAY_TOKEN による任意のトークン認証も持つ
（config.TOKEN が空なら無効）。
ファイルアクセスなし、任意のコマンド実行なし。

使い方:
    python3 subtitle_api.py

    curl "http://localhost:8787/subtitles?url=https://youtu.be/VIDEOID"

レスポンス JSON:
    {"video_id": "...", "lang": "ja", "text": "..."}
エラー時は {"error": ...} と 4xx/5xx ステータスを返す。
"""

import hmac
import json
import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import config
import fx
import garmin
import monitor
import subtitles
import wol
import youtube


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # エラー以外は標準出力を静かに保つ
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _json(self, code: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _raw(self, code: int, body: bytes):
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _fx(self, u, qs: dict):
        """FxEmbed への読み取り専用中継。中継先は固定の3形状だけ。"""
        try:
            upstream = fx.map_path(u.path, (qs.get("q") or [""])[0])
        except fx.RelayError as exc:
            return self._json(exc.status, {"error": exc.message})
        if upstream is None:
            return self._json(404, {"error": "not found"})
        try:
            status, body = fx.fetch(upstream)
        except RuntimeError as exc:
            return self._json(502, {"error": str(exc)})
        return self._raw(status, body)

    def _garmin(self, u, qs: dict):
        """Garmin Connect Personal API への読み取り専用中継。"""
        if u.path == "/garmin/health":
            return self._json(200, garmin.health())
        try:
            if u.path == "/garmin/token-check":
                return self._json(200, garmin.token_check())
            upstream = garmin.map_path(u.path, qs)
            if upstream is None:
                return self._json(404, {"error": "not found"})
            status, body = garmin.fetch(upstream)
        except garmin.RelayError as exc:
            return self._json(exc.status, {"error": exc.message})
        except RuntimeError as exc:
            return self._json(502, {"error": str(exc)})
        return self._raw(status, body)

    def _subtitles(self, qs: dict):
        raw_url = (qs.get("url") or [""])[0]
        video_id = subtitles.extract_video_id(raw_url)
        if not video_id:
            return self._json(400, {"error": "url must be a YouTube video URL"})
        langs = (qs.get("langs") or ["en,ja"])[0]
        try:
            result = subtitles.fetch_subtitles(video_id, langs)
        except subprocess.TimeoutExpired:
            return self._json(504, {"error": "yt-dlp timed out"})
        except RuntimeError as exc:
            return self._json(502, {"error": str(exc)})
        if not result["text"]:
            return self._json(502, {"error": "subtitle track was empty"})
        return self._json(200, result)

    def _youtube_videos(self, qs: dict):
        raw_url = (qs.get("url") or [""])[0]
        try:
            limit = youtube.parse_limit((qs.get("limit") or [None])[0])
            result = youtube.fetch_videos(
                raw_url, limit, (qs.get("tab") or [None])[0]
            )
        except youtube.RequestError as exc:
            return self._json(exc.status, {"error": exc.message})
        except subprocess.TimeoutExpired:
            return self._json(504, {"error": "yt-dlp timed out"})
        except RuntimeError as exc:
            return self._json(502, {"error": str(exc)})
        return self._json(200, result)

    def _youtube_video(self, qs: dict):
        raw_url = (qs.get("url") or [""])[0]
        video_id = subtitles.extract_video_id(raw_url)
        if not video_id:
            return self._json(400, {"error": "url must be a YouTube video URL"})
        try:
            result = youtube.fetch_video(video_id)
        except subprocess.TimeoutExpired:
            return self._json(504, {"error": "yt-dlp timed out"})
        except RuntimeError as exc:
            return self._json(502, {"error": str(exc)})
        return self._json(200, result)

    def _token_ok(self) -> bool:
        # RELAY_TOKEN 設定時のみ、/health 以外にトークンを要求する。
        return not config.TOKEN or hmac.compare_digest(
            self.headers.get("X-Relay-Token", ""), config.TOKEN
        )

    def _wol(self):
        """機器名だけの JSON を受け取り、マジックパケットを送る。"""
        length_raw = self.headers.get("Content-Length", "")
        if not length_raw.isdigit() or int(length_raw) > 4096:
            return self._json(400, {"error": "body must be small JSON"})
        try:
            body = json.loads(self.rfile.read(int(length_raw)))
        except (ValueError, UnicodeDecodeError):
            return self._json(400, {"error": "body must be JSON"})
        try:
            result = wol.wake(body)
        except wol.WolError as exc:
            return self._json(exc.status, {"error": exc.message})
        return self._json(200, result)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path in ("/health", "/"):
            return self._json(200, {"ok": True})
        if not self._token_ok():
            return self._json(401, {"error": "unauthorized"})
        qs = parse_qs(u.query)
        if u.path == "/monitor":
            return self._json(200, monitor.snapshot())
        if u.path.startswith("/x/"):
            return self._fx(u, qs)
        if u.path.startswith("/garmin/"):
            return self._garmin(u, qs)
        if u.path == "/subtitles":
            return self._subtitles(qs)
        if u.path == "/youtube/videos":
            return self._youtube_videos(qs)
        if u.path == "/youtube/video":
            return self._youtube_video(qs)
        if u.path == "/wol":
            return self._json(405, {"error": "method not allowed"})
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        if urlparse(self.path).path == "/wol":
            if not self._token_ok():
                return self._json(401, {"error": "unauthorized"})
            return self._wol()
        return self.do_GET()


if __name__ == "__main__":
    # 診断: プラットフォームから渡されたポート環境変数と、実際に使うポートを出す。
    print(
        "DIAG port=%s SERVER_PORT=%s PORT=%s SUBTITLE_API_PORT=%s token=%s"
        % (
            config.PORT,
            os.environ.get("SERVER_PORT", "-"),
            os.environ.get("PORT", "-"),
            os.environ.get("SUBTITLE_API_PORT", "-"),
            "set" if config.TOKEN else "unset",
        ),
        flush=True,
    )
    monitor.start()
    ThreadingHTTPServer((config.HOST, config.PORT), Handler).serve_forever()
