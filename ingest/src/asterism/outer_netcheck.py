# ruff: noqa: E501, RUF001
"""外側の Oxigraph が「外へつなげない」物かの起動時の確かめ（P0 Step 4d・契約 §11.2）。

守りの考え方: 戸口の読みが破られても、外側の Oxigraph が SPARQL の ``SERVICE``／``LOAD`` で
内側へ届かなければ、内側は読めない。Oxigraph 0.5.9 に、起動の引数でこれを止める設定は無い。
そこで外側は、HTTP クライアントの機能なしで組んだ物（``--no-default-features --features
geosparql,rdf-12``）にする。この部品は、いま外側として動いている物が**本当にそう組まれているか**
を、起動のたびに実際の返事で確かめる（束ねたファイルの名前や版では信じない）。

* 外側のストアへ書ける側（写す役）に置く。外側の口（戸口）は、この部品の答え（印の語）だけを受け取る。
* 宛先は外へ出ない所だけ（loopback の、いま閉じている空きポート）。機能が残っていた物でも、
  確かめそのものが外へ要求を出さない。
* ``LOAD`` は ``SILENT`` を付けない（付けると 204 で失敗が見えない）。``SERVICE`` も ``SILENT`` なし。
* 結果は 3 つ: ``sealed``（外へつなげない）・``open``（つなげる）・``unknown``（届かない・想定外の返事）。
  **開けてよいのは ``sealed`` だけ**（既定は閉じる）。言い回しが変わった版は ``unknown`` になる
  （＝版を上げるときは、この確かめの検査を必ず通す）。
"""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Final

import httpx

logger = logging.getLogger(__name__)

SEALED: Final[str] = "sealed"
OPEN: Final[str] = "open"
UNKNOWN: Final[str] = "unknown"

#: 方針。``require``＝外へつなげないと確かめられたときだけ外側の口を開ける（製品の形）。
#: ``warn``＝警告だけで開ける（開発の形）。
POLICY_REQUIRE: Final[str] = "require"
POLICY_WARN: Final[str] = "warn"



class NetPolicyRefused(RuntimeError):
    """サーバの形で、開発の印なしに ``warn`` が渡された。文は決まっていて、秘密を含まない。"""


NET_POLICY_REFUSED_MESSAGE: Final[str] = (
    "サーバの形では、ASTERISM_OUTER_NET_POLICY=warn は開発の印（ASTERISM_ALLOW_DEV_KEY=1）が"
    "あるときだけ使えます。外側のストアが外へつなげない事を確かめる守りは、本番では外せません。"
    "起動しません。"
)


def ensure_policy_allowed(*, warn_requested: bool, single_user: bool, allow_dev: bool) -> None:
    """サーバの形（単一ユーザーでない形）で、開発の印なしの ``warn`` なら、起動を失敗にする。

    デスクトップ（単一ユーザー）は対象外: 殻が ``require`` を明示して渡し、手で起こす開発の
    ``asterism-local`` は ``warn`` に倒れてよい。"""
    if warn_requested and not single_user and not allow_dev:
        raise NetPolicyRefused(NET_POLICY_REFUSED_MESSAGE)


def require_by_default() -> str:
    """方針が指定されていないときの既定: 求める（閉じる側）。"""
    return POLICY_REQUIRE


#: 指定が無い（または読めない）ときの方針を返す差し替え口。**環境変数では変えられない**。
#: 検査の側（``api/tests/conftest.py``）だけが、本物の Oxigraph（公式の物）を外側に使う既存の検査
#: のために ``warn`` へ差し替える。製品のコードはこの名前に触らない。
UNSET_POLICY: Callable[[], str] = require_by_default

#: 外側の口が閉じているときの、印の語（``/health`` の ``outer_store``）
STATE_PENDING: Final[str] = "net_pending"
STATE_OPEN: Final[str] = "net_open"
STATE_UNKNOWN: Final[str] = "net_unknown"

_STATE_OF: Final[dict[str, str]] = {OPEN: STATE_OPEN, UNKNOWN: STATE_UNKNOWN}

#: HTTP クライアントの機能が在る物が、接続に失敗したときの文に含む語（小文字で照合）
_ATTEMPT_MARKERS: Final[tuple[str, ...]] = (
    "connection refused",
    "connection reset",
    "connection closed",
    "broken pipe",
    "error sending request",
    "os error",
    "not allowed for http",
    "failed to lookup",
    "tcp connect",
    "connect error",
    "timed out",
)
#: HTTP クライアントの機能が無い物の ``LOAD`` の返事に含む語
_LOAD_SEALED: Final[tuple[str, ...]] = ("http client is not available",)
#: HTTP クライアントの機能が無い物の ``SERVICE`` の返事に含む語
_SERVICE_SEALED: Final[tuple[str, ...]] = ("is not supported",)

PROBE_TIMEOUT_S: Final[float] = 10.0
#: 確かめの結果を覚えておく秒数（過ぎたら、次の口の確認のときに取り直す）
DEFAULT_TTL_S: Final[float] = 30.0

#: 外側の子が差し替わった印の世代（同じプロセスの見張りが起こし直すたびに進める）。
#: 覚えた結果の世代が古ければ、古い「つなげない」を信じずに取り直す。
_EPOCH: int = 0


def note_store_replaced() -> None:
    """外側の Oxigraph が起こし直された・差し替わったとき（見張りが呼ぶ）。覚えた結果を無効にする。"""
    global _EPOCH
    _EPOCH += 1


def current_epoch() -> int:
    return _EPOCH


@dataclass(frozen=True)
class ProbeReply:
    """1 回の投げ込みの返事。届かなければ ``status`` が None で ``error`` に区分。"""

    status: int | None
    body: str = ""
    error: str | None = None


def _has(body: str, words: tuple[str, ...]) -> bool:
    low = body.lower()
    return any(w in low for w in words)


def _judge(reply: ProbeReply, sealed_words: tuple[str, ...]) -> str:
    if reply.status is None:
        return UNKNOWN
    if reply.status >= 500 and _has(reply.body, sealed_words):
        return SEALED
    if 200 <= reply.status < 300:
        # 失敗するはずの問い・更新が通った＝外へ出る機能が在る（成功の返事は非 SILENT の失敗しか許さない）
        return OPEN
    if reply.status >= 400 and _has(reply.body, _ATTEMPT_MARKERS):
        return OPEN
    return UNKNOWN


def judge_load(reply: ProbeReply) -> str:
    return _judge(reply, _LOAD_SEALED)


def judge_service(reply: ProbeReply) -> str:
    return _judge(reply, _SERVICE_SEALED)


@dataclass(frozen=True)
class Verdict:
    kind: str  # sealed | open | unknown
    load: str
    service: str
    load_reply: ProbeReply
    service_reply: ProbeReply
    #: 確かめの間 api が握った受け口（loopback の外側のとき）に、つながれた回数。1 回でもあれば ``open``
    sink_hits: int = 0
    checked_at: float = field(default_factory=time.time)

    @property
    def detail(self) -> str:
        """鍵つきの口に出す詳しい文（返事の頭だけ。長い本文は載せない）。"""

        def head(r: ProbeReply) -> str:
            return f"{r.status if r.status is not None else r.error}: {r.body.strip()[:160]}"

        return (
            f"LOAD={self.load} ({head(self.load_reply)}) / "
            f"SERVICE={self.service} ({head(self.service_reply)}) / sink_hits={self.sink_hits}"
        )


def verdict_of(load_reply: ProbeReply, service_reply: ProbeReply, sink_hits: int = 0) -> Verdict:
    """2 つの返事から 3 つの結果を決める（純粋。固定の返事で検査できる）。

    どちらかが「つなげる」なら ``open``。両方が「つなげない」のときだけ ``sealed``。残りは ``unknown``。
    """
    load = judge_load(load_reply)
    service = judge_service(service_reply)
    if sink_hits > 0:
        # 受け口につながれた＝外へ出る機能が在る（返事の文言には依らない・文言を偽られても騙されない）
        kind = OPEN
    elif OPEN in (load, service):
        kind = OPEN
    elif load == SEALED and service == SEALED:
        kind = SEALED
    else:
        kind = UNKNOWN
    return Verdict(kind, load, service, load_reply, service_reply, sink_hits)


def closed_loopback_port() -> int:
    """いま閉じている loopback のポートを 1 つ取る（一瞬 bind して閉じる）。"""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def probe_statements(port: int) -> tuple[str, str]:
    """``(LOAD の更新, SERVICE の問い)``。宛先は loopback の閉じたポートだけ。SILENT は付けない。"""
    target = f"http://127.0.0.1:{port}"
    load = f"LOAD <{target}/asterism-net-check>"
    service = f"ASK {{ SERVICE <{target}/sparql> {{ ?s ?p ?o }} }}"
    return load, service


async def _post(client: httpx.AsyncClient, path: str, ctype: str, text: str) -> ProbeReply:
    try:
        r = await client.post(
            path,
            content=text.encode("utf-8"),
            headers={"Content-Type": ctype, "Accept": "application/sparql-results+json"},
        )
    except httpx.TimeoutException:
        return ProbeReply(None, error="timeout")
    except httpx.HTTPError as exc:
        return ProbeReply(None, error=type(exc).__name__)
    return ProbeReply(r.status_code, r.text)


_LOOPBACK_HOSTS: Final[frozenset[str]] = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})


def is_loopback_url(url: str) -> bool:
    try:
        host = httpx.URL(url).host
    except Exception:
        return False
    return host in _LOOPBACK_HOSTS


class _Sink:
    """確かめの間、api 自身が握る loopback の受け口。つながれた回数を数え、何も返さずに閉じる。

    外側の Oxigraph が loopback（デスクトップ・手元）にいるとき、宛先のポートを他の物に
    先取りさせない（先に握っているので）。何も返さないので、``LOAD`` が何かを書く事も無い。"""

    def __init__(self) -> None:
        self.hits = 0
        self.port = 0
        self._server: asyncio.AbstractServer | None = None

    async def _on_connect(self, _r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        self.hits += 1
        w.close()

    async def __aenter__(self) -> _Sink:
        self._server = await asyncio.start_server(self._on_connect, "127.0.0.1", 0)
        self.port = int(self._server.sockets[0].getsockname()[1])
        return self

    async def __aexit__(self, *_exc: object) -> None:
        assert self._server is not None
        self._server.close()
        await self._server.wait_closed()


async def run_probe(base_url: str, *, port: int | None = None) -> Verdict:
    """外側の Oxigraph へ ``LOAD`` と ``SERVICE`` を 1 回ずつ投げ、返事から結果を決める。

    * 外側の URL が loopback: 確かめの間 api が loopback の空きポートに受け口を握り、そこを宛先に
      する。**受け口に 1 回でもつながれたら ``open``**（文言に依らない）。
    * loopback でない（compose。外側は別のコンテナで、宛先の loopback は外側のコンテナの中＝
      Oxigraph しか居ない）: 今までどおり、いま閉じているポート。先取りする物が居ない前提。
    * ``port`` を渡すと、受け口なしでそのポートを宛先にする（検査用）。
    """
    if port is None and is_loopback_url(base_url):
        async with _Sink() as sink:
            load, service = probe_statements(sink.port)
            async with httpx.AsyncClient(base_url=base_url, timeout=PROBE_TIMEOUT_S) as client:
                load_reply = await _post(client, "/update", "application/sparql-update", load)
                service_reply = await _post(client, "/query", "application/sparql-query", service)
            await asyncio.sleep(0.05)  # 受け口の接続の処理が済むのを待つ
            return verdict_of(load_reply, service_reply, sink.hits)
    load, service = probe_statements(port if port is not None else closed_loopback_port())
    async with httpx.AsyncClient(base_url=base_url, timeout=PROBE_TIMEOUT_S) as client:
        load_reply = await _post(client, "/update", "application/sparql-update", load)
        service_reply = await _post(client, "/query", "application/sparql-query", service)
    return verdict_of(load_reply, service_reply)


Gate = Callable[[], Awaitable[str | None]]


class OuterNetGuard:
    """確かめの結果を覚え、外側の口を開けてよいかを答える。

    * ``require``: ``sealed`` のときだけ開ける。まだ確かめていない・``open``・``unknown`` は閉じる。
    * ``warn``: 常に開ける（``sealed`` でなければ、変わったときに警告を 1 回出す）。
    * 覚えた結果は、時間（``ttl_s``）・外側の子の差し替わり（``note_store_replaced``）・
      ``reset()``（外側が届かなかったとき・作り直しのあと）で捨て、次の確認で取り直す。
    """

    def __init__(
        self,
        url: str,
        policy: str,
        *,
        ttl_s: float = DEFAULT_TTL_S,
        probe: Callable[[str], Awaitable[Verdict]] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.url = url
        self.policy = policy if policy in (POLICY_REQUIRE, POLICY_WARN) else POLICY_REQUIRE
        self._ttl = ttl_s
        self._probe = probe or run_probe
        self._clock = clock
        self._verdict: Verdict | None = None
        self._at = 0.0
        self._epoch = current_epoch()
        self._lock = asyncio.Lock()
        self._warned: str | None = None
        self.runs = 0
        self._task: asyncio.Task[Verdict] | None = None

    @property
    def verdict(self) -> Verdict | None:
        return self._verdict

    def reset(self) -> None:
        self._verdict = None

    def _fresh(self) -> bool:
        return (
            self._verdict is not None
            and self._epoch == current_epoch()
            and self._clock() - self._at < self._ttl
        )

    async def check(self, *, force: bool = False) -> Verdict:
        async with self._lock:
            if not force and self._fresh():
                assert self._verdict is not None
                return self._verdict
            epoch = current_epoch()
            try:
                v = await self._probe(self.url)
            except Exception as exc:  # 確かめそのものが失敗したら、分からない（閉じる側）
                logger.warning("outer store: net check failed to run (%s)", type(exc).__name__)
                err = ProbeReply(None, error=type(exc).__name__)
                v = verdict_of(err, err)
            self.runs += 1
            self._verdict, self._at, self._epoch = v, self._clock(), epoch
            self._log(v)
            return v

    def _log(self, v: Verdict) -> None:
        if v.kind == SEALED:
            self._warned = None
            return
        if self._warned == v.kind:
            return
        self._warned = v.kind
        if self.policy == POLICY_REQUIRE:
            logger.error("outer store: net check %s — outer door stays closed (%s)", v.kind, v.detail)
        else:
            logger.warning(
                "outer store: net check %s — dev form, door stays open; the bundled outer "
                "binary (no HTTP client) is what closes this (%s)",
                v.kind,
                v.detail,
            )

    def _decide(self, v: Verdict) -> str | None:
        if self.policy == POLICY_WARN or v.kind == SEALED:
            return None
        return _STATE_OF.get(v.kind, STATE_UNKNOWN)

    async def state(self) -> str | None:
        """確かめが済むのを待って、開けてよければ None・閉じるなら印の語（起動・検査用）。"""
        return self._decide(await self.check())

    def peek(self) -> str | None:
        """**待たない**版（戸口と ``/health`` が使う）。覚えている結果で答える。

        結果が無い（起動直後・取り直しの印・``reset`` のあと）なら ``net_pending``（閉じる）を返し、
        確かめは裏で走らせる。時間が過ぎただけなら、前の結果で答えつつ裏で取り直す。"""
        v = self._verdict
        usable = v is not None and self._epoch == current_epoch()
        if not usable or self._clock() - self._at >= self._ttl:
            self._kick()
        if not usable:
            return STATE_PENDING if self.policy == POLICY_REQUIRE else None
        assert v is not None
        return self._decide(v)

    def _kick(self) -> None:
        t = self._task
        if t is not None and not t.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._task = loop.create_task(self.check(force=True), name="asterism-net-check")

    def describe(self) -> dict[str, object]:
        """鍵つきの ``/api/outer/check`` に出す詳しい姿。"""
        v = self._verdict
        if v is None:
            return {"policy": self.policy, "result": None}
        return {
            "policy": self.policy,
            "result": v.kind,
            "load": v.load,
            "service": v.service,
            "detail": v.detail,
            "sink_hits": v.sink_hits,
            "checked_at": v.checked_at,
            "opens_door": self.policy == POLICY_WARN or v.kind == SEALED,
        }
