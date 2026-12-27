"""loopback の子の口（Oxigraph・Ask の子・PDF の子）の合言葉。

デスクトップ（``asterism-local``）と束（``asterism-agent serve``）は、loopback の空きポートで子を
起こす。loopback の口には、同じ機械のほかのプログラムも、ブラウザで開いたよそのページも届くので、
「ポートを知られていない」事には頼れない。そこで、子を起こすたびに合言葉を作って子へ渡し、
つなぐ側は全部の要求に ``Authorization: Bearer <合言葉>`` を付ける。子は、合言葉の無い要求を
中身を見ずに断る（401）。

決めごと:

* 合言葉は**このプロセスの中の表**に持つ（:func:`register`）。プロセスの環境変数には置かない
  （置くと、このプロセスが起こす子の全部へ写る）。
* 付けるのは、登録した URL と**出どころ（scheme・host・port）が同じ**宛先だけ。
  :class:`BearerAuth` が要求ごとに宛先を見るので、別の名前（``localhost`` と ``127.0.0.1``）・
  別のポート・転送先には付かない。
* URL には埋めない（ログ・画面・履歴に残る）。
* 合言葉を付ける要求は、**プロキシを通さず直に**つなぐ。httpx は既定で環境のプロキシ設定
  （``HTTP_PROXY``・macOS のシステム設定）を読み、``NO_PROXY`` に無ければ loopback への
  要求もプロキシへ送る。そこで、``auth=BearerAuth()`` を付けるクライアントには
  ``mounts=DIRECT_MOUNTS`` も渡す（1 回だけの ``httpx.get``／``post`` は ``trust_env=False``）。
  片方だけの呼び出しは ``api/tests/test_loopback_auth_callers.py`` が落とす。
* 子へ渡す道は 2 つ。

  - **Oxigraph の子**: 環境変数 ``ASTERISM_OXIGRAPH_ACCESS_TOKEN``（:func:`oxigraph_env`）。
    読むのは、合言葉を確かめるように組んだ Oxigraph だけ
    （``desktop/third-party/oxigraph/access-token.patch``）。公式の配布物は読まない＝口は
    開いたまま。だから起こした側は、合言葉なしの要求が本当に断られる事を、起こすたびに確かめる
    （:func:`door_state`）。名前や版では信じない。
  - **Python の子**（Ask の子・PDF の子）: 自分の口の合言葉は ``ASTERISM_DOOR_TOKEN``、自分が
    つなぐ先の合言葉は ``ASTERISM_PEER_TOKENS``（出どころ → 合言葉の JSON）。受けた側は起動の
    直後に取り出して、環境から消す（:func:`take_door_token`・:func:`adopt_env`）。
"""

from __future__ import annotations

import hmac
import json
import os
import secrets
from collections.abc import Awaitable, Callable, Generator, Iterable, Mapping, MutableMapping
from typing import Any, Final

import httpx

#: 合言葉を確かめる組みの Oxigraph が読む名前（パッチの中の名前と同じ）
OXIGRAPH_TOKEN_ENV: Final[str] = "ASTERISM_OXIGRAPH_ACCESS_TOKEN"
#: Python の子が、自分の口に掛ける合言葉を受け取る名前
DOOR_TOKEN_ENV: Final[str] = "ASTERISM_DOOR_TOKEN"
#: Python の子が、つなぐ先の合言葉（出どころ → 合言葉の JSON）を受け取る名前
PEER_TOKENS_ENV: Final[str] = "ASTERISM_PEER_TOKENS"
#: 子へ環境を写すときに、必ず落とす名前（要る 1 つだけを、明示して足す）
TOKEN_ENVS: Final[frozenset[str]] = frozenset({OXIGRAPH_TOKEN_ENV, DOOR_TOKEN_ENV, PEER_TOKENS_ENV})

#: これより短い合言葉は受け付けない（Oxigraph の側の下限と同じ）
MIN_TOKEN_LEN: Final[int] = 32

DOOR_CLOSED: Final[str] = "closed"
DOOR_OPEN: Final[str] = "open"
DOOR_UNKNOWN: Final[str] = "unknown"

_WEAK_TOKEN: Final[str] = "an access token must be at least 32 visible ASCII characters"

#: loopback の宛先へは、環境のプロキシ設定に関わらず直につなぐ（httpx の ``mounts``。値が None＝
#: プロキシなしの既定の道）。``auth=BearerAuth()`` と対で渡す。loopback でない宛先の道は変えない。
DIRECT_MOUNTS: Final[Mapping[str, None]] = {
    "all://127.0.0.1": None,
    "all://localhost": None,
    "all://[::1]": None,
}

#: 出どころ → 合言葉。このプロセスが起こした子（と、親から受け取った分）だけが載る。
_TOKENS: dict[str, str] = {}


def new_token() -> str:
    """起動ごとの合言葉（URL に安全な 43 文字・256 ビット）。"""
    return secrets.token_urlsafe(32)


def _valid(token: object) -> bool:
    return (
        isinstance(token, str)
        and len(token) >= MIN_TOKEN_LEN
        and all(0x21 <= ord(c) <= 0x7E for c in token)
    )


def origin_of(url: str | httpx.URL) -> str | None:
    """``scheme://host:port``（既定のポートも書く）。http(s) でない・読めない物は None。

    クライアントが実際につなぐときと同じ読み方（``httpx.URL``）で決める。読み方が違うと、
    表の上の出どころと、実際の宛先が食い違う。
    """
    try:
        u = httpx.URL(url) if isinstance(url, str) else url
        scheme, host, port = u.scheme.lower(), u.host.lower(), u.port
    except Exception:
        return None
    if scheme not in ("http", "https") or not host:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return f"{scheme}://[{host}]:{port}" if ":" in host else f"{scheme}://{host}:{port}"


def register(url: str, token: str) -> None:
    """``url`` の出どころへの要求に、``token`` を付けるようにする。"""
    origin = origin_of(url)
    if origin is None:
        raise ValueError("not an http(s) URL")
    if not _valid(token):
        raise ValueError(_WEAK_TOKEN)
    _TOKENS[origin] = token


def forget(url: str) -> None:
    """``url`` の出どころの合言葉を忘れる（子を止めたとき）。"""
    origin = origin_of(url)
    if origin is not None:
        _TOKENS.pop(origin, None)


def token_for(url: str | httpx.URL) -> str | None:
    origin = origin_of(url)
    return _TOKENS.get(origin) if origin is not None else None


def headers_for(url: str | httpx.URL) -> dict[str, str]:
    """``url`` へ付けるヘッダ（登録が無ければ空）。httpx を通らない要求（生の接続）用。"""
    token = token_for(url)
    return {"Authorization": f"Bearer {token}"} if token is not None else {}


class BearerAuth(httpx.Auth):
    """httpx の ``auth=`` に渡す。要求ごとに宛先を見て、登録した出どころにだけ合言葉を付ける。

    クライアントを作ったあとに登録した合言葉・起こし直して替わった合言葉も、次の要求から効く。

    登録の無い宛先（外のサーバ）は、``auth`` を渡さないクライアントと同じ扱いのまま: URL に
    ``user:pass@`` が在れば Basic を付ける（httpx は ``auth`` を渡したクライアントでは URL の
    それを使わないので、ここで同じ事をする）。
    """

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        token = token_for(request.url)
        if token is not None:
            request.headers["Authorization"] = f"Bearer {token}"
        elif request.url.username or request.url.password:
            basic = httpx.BasicAuth(request.url.username, request.url.password)
            yield from basic.auth_flow(request)
            return
        yield request


def door_state(url: str, *, timeout_s: float = 2.0) -> str:
    """合言葉を**付けずに** ``GET /`` を 1 回送り、口が閉じているかを返す。

    ``closed``＝断られた（401）／``open``＝何かを答えた／``unknown``＝届かない。
    環境のプロキシ・netrc は使わない（付けない事を確かめる要求に、何かが足されないように）。
    """
    try:
        with httpx.Client(timeout=timeout_s, trust_env=False) as client:
            status = client.get(url.rstrip("/") + "/").status_code
    except httpx.HTTPError:
        return DOOR_UNKNOWN
    return DOOR_CLOSED if status == 401 else DOOR_OPEN


# -- 子へ渡す ---------------------------------------------------------------------------------


def scrub(environ: Mapping[str, str]) -> dict[str, str]:
    """``environ`` の写しから、合言葉の名前を落とした物。"""
    return {k: v for k, v in environ.items() if k not in TOKEN_ENVS}


def oxigraph_env(token: str | None, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Oxigraph の子へ渡す環境。合言葉の名前は、親の環境に在っても写さない。

    ``token`` が None のときは、合言葉を渡さない（公式の物と同じ動き）。
    """
    env = scrub(os.environ if environ is None else environ)
    if token is not None:
        if not _valid(token):
            raise ValueError(_WEAK_TOKEN)
        env[OXIGRAPH_TOKEN_ENV] = token
    return env


def peer_tokens_env(urls: Iterable[str]) -> dict[str, str]:
    """Python の子へ渡す「つなぐ先の合言葉」。登録の在る出どころの分だけ。無ければ空。"""
    table: dict[str, str] = {}
    for url in urls:
        origin = origin_of(url)
        if origin is not None and origin in _TOKENS:
            table[origin] = _TOKENS[origin]
    return {PEER_TOKENS_ENV: json.dumps(table)} if table else {}


def adopt_env(environ: MutableMapping[str, str] | None = None) -> int:
    """Python の子が、起動の直後に 1 回呼ぶ。``ASTERISM_PEER_TOKENS`` を表へ移し、環境から消す。

    移した数を返す。読めない値・弱い合言葉・出どころの形でない鍵は捨てる（何も付けない側に倒す）。
    """
    env = os.environ if environ is None else environ
    raw = env.pop(PEER_TOKENS_ENV, "")
    if not raw:
        return 0
    try:
        table = json.loads(raw)
    except ValueError:
        return 0
    if not isinstance(table, dict):
        return 0
    count = 0
    for origin, token in table.items():
        if isinstance(origin, str) and origin_of(origin) == origin and _valid(token):
            _TOKENS[origin] = token
            count += 1
    return count


def take_door_token(environ: MutableMapping[str, str] | None = None) -> str | None:
    """Python の子が、自分の口の合言葉を環境から取り出して消す。

    無ければ None（＝口に合言葉を掛けない。compose・単体で起こす今までの形）。在るのに弱い値は、
    守りなしで動かさずに失敗する。
    """
    env = os.environ if environ is None else environ
    token = env.pop(DOOR_TOKEN_ENV, "")
    if not token:
        return None
    if not _valid(token):
        raise ValueError(_WEAK_TOKEN)
    return token


# -- 口の側（Python の子） ------------------------------------------------------------------

_Scope = MutableMapping[str, Any]
_Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
_Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]
_ASGIApp = Callable[[_Scope, _Receive, _Send], Awaitable[None]]

_REFUSED_BODY: Final[bytes] = b"An access token is required"


class RequireBearer:
    """ASGI の門。``Authorization: Bearer <合言葉>`` がちょうど 1 つ付いた要求だけを通す。

    それ以外（無い・違う・2 つある）は、アプリへ渡さずに 401。CORS の下調べ（OPTIONS）も、
    ``/health`` も例外にしない。いちばん外側に置く。
    """

    def __init__(self, app: _ASGIApp, token: str) -> None:
        if not _valid(token):
            raise ValueError(_WEAK_TOKEN)
        self._app = app
        self._expected = f"Bearer {token}".encode("ascii")

    def _allows(self, scope: _Scope) -> bool:
        values = [v for k, v in scope.get("headers") or () if k.lower() == b"authorization"]
        return len(values) == 1 and hmac.compare_digest(values[0], self._expected)

    async def __call__(self, scope: _Scope, receive: _Receive, send: _Send) -> None:
        if scope["type"] not in ("http", "websocket") or self._allows(scope):
            await self._app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"www-authenticate", b"Bearer"),
                    (b"content-type", b"text/plain; charset=utf-8"),
                    (b"content-length", str(len(_REFUSED_BODY)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": _REFUSED_BODY})
