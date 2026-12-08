"""Garmin 中継: Garmin Connect Personal API への読み取り専用の薄い中継。

Personal API キーは環境変数 GARMIN_PERSONAL_API_KEY から読む（config
モジュールが .env を環境変数へ読み込むので、Pi では .env に書く）。
キーはトークン交換専用で、交換で得た JWT（24 時間有効）をメモリに
保持して各リクエストに使う。キーも JWT もログやレスポンスには出さない。

中継先は固定した形状のパスだけに限り、任意 URL のプロキシにはならない。
上流のステータスと本文はそのまま返す。
"""

import base64
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

UPSTREAM = "https://personal.connectapi.garmin.com"
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
TIMEOUT = 60

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ACTIVITY_RE = re.compile(r"^/garmin/activity/(\d{1,25})$")

_lock = threading.Lock()
_token = {"jwt": None, "exp": 0}


class RelayError(Exception):
    """HTTP ステータス付きで中継を中断する。"""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def health() -> dict:
    """死活と、キーが設定済みかだけを返す（キー自体は返さない）。"""
    return {"ok": True, "key_configured": bool(os.environ.get("GARMIN_PERSONAL_API_KEY"))}


def _api_key() -> str:
    key = os.environ.get("GARMIN_PERSONAL_API_KEY", "").strip()
    if not key:
        raise RelayError(500, "GARMIN_PERSONAL_API_KEY is not set")
    return key


def _jwt_exp(jwt: str) -> int:
    try:
        payload = jwt.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return int(json.loads(base64.urlsafe_b64decode(payload)).get("exp", 0))
    except Exception:
        return 0


def _exchange() -> str:
    """キーを JWT へ交換し、メモリに保持する。"""
    req = urllib.request.Request(UPSTREAM + TOKEN_PATH, method="POST", data=b"")
    req.add_header("Authorization", "ApiKey " + _api_key())
    req.add_header("Accept", "*/*")
    req.add_header("User-Agent", "pi-api-relay/1.0")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            jwt = resp.read().decode("utf-8", "replace").strip()
    except urllib.error.HTTPError as exc:
        raise RelayError(502, f"garmin token exchange failed: HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"garmin token endpoint unreachable: {exc.reason}") from exc
    if not jwt.startswith("eyJ"):
        raise RelayError(502, "garmin token exchange did not return a JWT")
    _token["jwt"] = jwt
    _token["exp"] = _jwt_exp(jwt)
    return jwt


def _get_jwt() -> str:
    with _lock:
        if _token["jwt"] and _token["exp"] - time.time() > 3600:
            return _token["jwt"]
        return _exchange()


def token_check() -> dict:
    """キー交換を実際に試す。成功なら {"ok": True}。"""
    with _lock:
        _token["jwt"] = None
        _token["exp"] = 0
        _exchange()
    return {"ok": True}


def fetch(upstream_path: str) -> tuple[int, bytes]:
    """Garmin の固定パスへ JWT 付きで GET し、ステータスと本文をそのまま返す。

    401 が返ったらトークンを捨てて再交換し、1 回だけ再試行する。
    """
    for attempt in range(2):
        req = urllib.request.Request(UPSTREAM + upstream_path)
        req.add_header("Authorization", "Bearer " + _get_jwt())
        req.add_header("User-Agent", "pi-api-relay/1.0")
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            body = exc.read()
            if exc.code == 401 and attempt == 0:
                with _lock:
                    _token["jwt"] = None
                    _token["exp"] = 0
                continue
            # 上流のエラー応答もステータスと本文をそのまま中継する。
            return exc.code, body
        except urllib.error.URLError as exc:
            raise RuntimeError(f"garmin upstream unreachable: {exc.reason}") from exc
    raise RuntimeError("garmin upstream unreachable: retry exhausted")


def _q(qs: dict, name: str) -> str | None:
    values = qs.get(name)
    return values[0] if values else None


def _parse_date(value: str | None, name: str) -> date:
    if value is None or not DATE_RE.match(value):
        raise RelayError(400, f"{name} must be YYYY-MM-DD")
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise RelayError(400, f"{name} must be a real date")


def _range(qs: dict, default_days: int, max_days: int) -> tuple[date, date]:
    end_raw = _q(qs, "end")
    end = _parse_date(end_raw, "end") if end_raw is not None else date.today()
    start_raw = _q(qs, "start")
    start = (
        _parse_date(start_raw, "start")
        if start_raw is not None
        else end - timedelta(days=default_days - 1)
    )
    if start > end:
        raise RelayError(400, "start must not be after end")
    if (end - start).days + 1 > max_days:
        raise RelayError(400, f"range must be at most {max_days} days")
    return start, end


def map_path(path: str, qs: dict) -> str | None:
    """公開パスを上流パスへ対応づける。

    対象外のパスなら None、引数の不備は RelayError（400）を送出する。
    /garmin/health と /garmin/token-check は上流へ行かないので対象外。
    """
    if path == "/garmin/activities":
        start, end = _range(qs, default_days=7, max_days=366)
        limit_raw = _q(qs, "limit") or "20"
        if not limit_raw.isdigit() or not 1 <= int(limit_raw) <= 100:
            raise RelayError(400, "limit must be between 1 and 100")
        params = {
            "startDate": start.isoformat(),
            "endDate": end.isoformat(),
            "limit": int(limit_raw),
            "start": 0,
        }
        activity_type = _q(qs, "type")
        if activity_type:
            params["activityType"] = activity_type
        return "/activitylist-service/activities/search/activities?" + urllib.parse.urlencode(params)
    m = ACTIVITY_RE.match(path)
    if m:
        return f"/activity-service/activity/{m.group(1)}"
    if path == "/garmin/sleep":
        raw = _q(qs, "date")
        day = _parse_date(raw, "date") if raw is not None else date.today()
        return "/sleep-service/sleep/dailySleep?" + urllib.parse.urlencode({"date": day.isoformat()})
    if path == "/garmin/hrv":
        raw = _q(qs, "date")
        day = _parse_date(raw, "date") if raw is not None else date.today()
        return f"/hrv-service/hrv/{day.isoformat()}"
    if path == "/garmin/daily-summary":
        raw = _q(qs, "date")
        day = _parse_date(raw, "date") if raw is not None else date.today()
        return "/usersummary-service/usersummary/daily?" + urllib.parse.urlencode(
            {"calendarDate": day.isoformat()}
        )
    if path == "/garmin/body-battery":
        start, end = _range(qs, default_days=7, max_days=31)
        params = {"startDate": start.isoformat(), "endDate": end.isoformat()}
        return "/wellness-service/wellness/bodyBattery/reports/daily?" + urllib.parse.urlencode(params)
    return None
