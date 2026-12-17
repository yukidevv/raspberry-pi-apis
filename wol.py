"""Wake-on-LAN 送信: 登録済み機器へマジックパケットを送る。

Apache は Docker コンテナ内で動いており、コンテナ内から出した UDP
ブロードキャストは自宅 LAN へ届かない。そのため送信だけをホスト側で
動くこのアプリが担い、Apache は /api/ のプロキシとして前に立つ。

受け付けるのは機器名だけ。機器名と MAC アドレスの対応は環境変数
WOL_DEVICES（config モジュールが .env を環境変数へ読み込むので、Pi
では .env に書く）から読み、リクエストで任意の MAC は指定できない。
MAC はログやレスポンスには出さない。成功応答はパケットを送信できた
ことだけを表し、機器が実際に起動したかまでは確認しない。

設定（.env）:
    WOL_DEVICES=example=AA:BB:CC:DD:EE:FF
    WOL_BROADCAST=192.168.0.255
    WOL_PORT=9

WOL_DEVICES は「機器名=MAC」をカンマ区切りで並べる。WOL_BROADCAST
は自宅 LAN のブロードキャストアドレスで、送信先のインターフェースを
間違えないよう必須にした。WOL_PORT は省略時 9。
"""

import ipaddress
import os
import re
import socket

NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")
MAC_RE = re.compile(r"^[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}$")


class WolError(Exception):
    """HTTP ステータス付きで送信を中断する。"""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _devices() -> dict:
    """WOL_DEVICES を機器名から MAC バイト列への対応として読む。"""
    raw = os.environ.get("WOL_DEVICES", "").strip()
    if not raw:
        raise WolError(503, "WOL_DEVICES is not set")
    devices = {}
    for entry in raw.split(","):
        name, sep, mac = entry.strip().partition("=")
        name, mac = name.strip(), mac.strip()
        if not sep or not NAME_RE.match(name) or not MAC_RE.match(mac):
            raise WolError(500, "WOL_DEVICES is invalid")
        devices[name] = bytes(int(part, 16) for part in mac.split(":"))
    return devices


def _destination() -> tuple[str, int]:
    address = os.environ.get("WOL_BROADCAST", "").strip()
    if not address:
        raise WolError(503, "WOL_BROADCAST is not set")
    try:
        ipaddress.IPv4Address(address)
    except ValueError:
        raise WolError(500, "WOL_BROADCAST is invalid") from None
    port_raw = os.environ.get("WOL_PORT", "9").strip()
    if not port_raw.isdigit() or not 1 <= int(port_raw) <= 65535:
        raise WolError(500, "WOL_PORT is invalid")
    return address, int(port_raw)


def wake(body) -> dict:
    """機器名だけを受け取り、その機器へマジックパケットを送る。"""
    if not isinstance(body, dict):
        raise WolError(400, "body must be a JSON object")
    if "mac" in body:
        raise WolError(400, "mac must not be specified")
    name = body.get("device")
    if not isinstance(name, str) or not name:
        raise WolError(400, "device is required")
    mac = _devices().get(name)
    if mac is None:
        raise WolError(404, "unknown device")
    address, port = _destination()
    packet = b"\xff" * 6 + mac * 16
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sent = sock.sendto(packet, (address, port))
    except OSError as exc:
        raise WolError(500, f"failed to send magic packet: {exc.strerror}") from exc
    if sent != len(packet):
        raise WolError(500, "failed to send the whole magic packet")
    return {"ok": True, "device": name, "sent": True}
