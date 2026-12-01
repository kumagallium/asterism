"""loopback の判定（P0 Step 4c）。鍵を足す・断る判定を、ここ 1 か所の関数にそろえる。

* ``is_loopback_client``: ASGI の ``client``（接続の相手）が loopback か。転送のヘッダ
  （``X-Forwarded-For`` など）は見ない。
* ``host_is_loopback``: ``Host`` が loopback の名前（127.0.0.1・localhost・[::1]＋ポート）か。
  文字列として厳密に照らす（URL として解釈すると ``evil@127.0.0.1`` も通る）。
"""

from __future__ import annotations

import ipaddress
import re
from typing import Any

LOOPBACK_HOST_RE = re.compile(r"(?:127\.0\.0\.1|localhost|\[::1\])(?::\d{1,5})?")


def is_loopback_client(client: tuple[str, int] | None) -> bool:
    if client is None:
        return False
    try:
        return ipaddress.ip_address(client[0]).is_loopback
    except ValueError:
        return False


def host_is_loopback(scope: dict[str, Any]) -> bool:
    host = ""
    for name, value in scope.get("headers", []):
        if name.lower() == b"host":
            host = value.decode("latin-1").lower()
            break
    return LOOPBACK_HOST_RE.fullmatch(host) is not None
