"""外形監視: 公開 URL を定期的に叩いて結果をメモリに保持する。

MONITOR_URLS（カンマ区切り）が環境変数に設定されている場合だけ
有効になる。Pi では設定しないので、従来の動作には一切影響しない。
Altare の App でのみ有効化し、結果は /monitor（トークン必須）で返す。
状態はメモリ保持のみで、再起動するとリセットされる。
"""

import json
import os
import threading
import time
import urllib.error
import urllib.request

URLS = [u.strip() for u in os.environ.get("MONITOR_URLS", "").split(",")
        if u.strip()]
INTERVAL = int(os.environ.get("MONITOR_INTERVAL", "300"))
ENABLED = bool(URLS)

_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

_lock = threading.Lock()
_state = {}  # url -> {ok, status, ms, checked_at, down_since}


def _check(url: str) -> dict:
    started = time.time()
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as res:
            res.read(1024)
            status = res.status
        ok = status < 400
    except urllib.error.HTTPError as exc:
        status, ok = exc.code, False
    except Exception as exc:  # 接続不可・タイムアウトなど
        status, ok = None, False
        return {"ok": False, "status": None, "error": type(exc).__name__,
                "ms": int((time.time() - started) * 1000)}
    return {"ok": ok, "status": status,
            "ms": int((time.time() - started) * 1000)}


def _loop() -> None:
    while True:
        for url in URLS:
            result = _check(url)
            now = int(time.time())
            with _lock:
                prev = _state.get(url, {})
                down_since = prev.get("down_since")
                if result["ok"]:
                    down_since = None
                elif down_since is None:
                    down_since = now
                _state[url] = {**result, "checked_at": now,
                               "down_since": down_since}
        time.sleep(INTERVAL)


def start() -> None:
    if ENABLED:
        threading.Thread(target=_loop, daemon=True).start()


def snapshot() -> dict:
    with _lock:
        targets = {url: dict(entry) for url, entry in _state.items()}
    return {"targets": targets,
            "all_ok": all(e["ok"] for e in targets.values()) and bool(targets)}
