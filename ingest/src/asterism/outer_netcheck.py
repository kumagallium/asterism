# ruff: noqa: E501, RUF001
"""外側の Oxigraph が「外へつなげない」物かの起動時の確かめ（P0 Step 4d・契約 §11.2）。

守りの考え方: 戸口の読みが破られても、外側の Oxigraph が SPARQL の ``SERVICE``／``LOAD`` で
内側へ届かなければ、内側は読めない。Oxigraph（0.5.9・0.5.13 とも）に、起動の引数でこれを止める設定は無い。
そこで外側は、HTTP クライアントの機能なしで組んだ物（``--no-default-features --features
geosparql,rdf-12``）にする。この部品は、いま外側として動いている物が**本当にそう組まれているか**
を、起動のたびに実際の返事で確かめる（束ねたファイルの名前や版では信じない）。

* 外側のストアへ書ける側（写す役）に置く。外側の口（戸口）は、この部品の答え（印の語）だけを受け取る。
* 宛先は api 自身が握る受け口だけ（外側が loopback なら loopback の、別の網なら外側から届く
  api 自身の住所の空きポート）。機能が残っていた物は受け口につなぐだけで、外へ要求は出ない。
* ``LOAD`` は ``SILENT`` を付けない（付けると 204 で失敗が見えない）。``SERVICE`` も ``SILENT`` なし。
* 結果は 3 つ: ``sealed``（外へつなげない）・``open``（つなげる）・``unknown``（届かない・想定外の返事）。
  **開けてよいのは ``sealed`` だけ**（既定は閉じる）。
* 判定に返事の文言は使わない: ``sealed`` ＝ 受け口に 0 回 かつ ``LOAD``・``SERVICE`` が両方とも誤り
  （4xx・5xx）で返り かつ 同じストアが直後のふつうの問い（``ASK {}``）に答えた。受け口に 1 回でも
  つながれた・成功（2xx）が返った＝``open``。残り（届かない・ふつうの問いに答えない・受け口を握れない）
  は ``unknown``。文言は診断（``net_check`` の ``detail``）にだけ残す。
* 確かめ 1 回には全体の期限がある（``CHECK_DEADLINE_S``）。覚えた結果は TTL の後、猶予（期限と
  同じ長さ）までしか使わない。
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import ipaddress
import json
import logging
import os
import socket
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Final

import httpx

from asterism import loopback_auth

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

PROBE_TIMEOUT_S: Final[float] = 10.0
#: 確かめの結果を覚えておく秒数（過ぎたら、次の口の確認のときに取り直す）
DEFAULT_TTL_S: Final[float] = 30.0
#: 確かめ 1 回の全体の期限（秒）。越えたら取り消して ``unknown``。本文を少しずつ送り続ける外側でも、
#: 確かめが終わらないまま古い結果で答え続けない。
CHECK_DEADLINE_S: Final[float] = 20.0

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


def _kind_of_reply(r: ProbeReply) -> str:
    """返事の種類（文言は見ない）: success（2xx）／rejected（4xx・5xx）／unreachable／unexpected（1xx・3xx）。"""
    if r.status is None:
        return "unreachable"
    if 200 <= r.status < 300:
        return "success"
    if r.status >= 400:
        return "rejected"
    return "unexpected"


@dataclass(frozen=True)
class Verdict:
    kind: str  # sealed | open | unknown
    load: str
    service: str
    load_reply: ProbeReply
    service_reply: ProbeReply
    #: 確かめの間 api が握った受け口に、つながれた回数。1 回でもあれば ``open``
    sink_hits: int = 0
    #: 確かめのあと、同じストアがふつうの問い（``ASK {}``）に答えたか（None＝問えなかった）
    store_alive: bool | None = None
    #: ``unknown`` の理由（診断用）
    note: str = ""
    checked_at: float = field(default_factory=time.time)

    @property
    def detail(self) -> str:
        """鍵つきの口に出す詳しい文（診断だけ。判定には使わない。返事の頭だけ・長い本文は載せない）。"""

        def head(r: ProbeReply) -> str:
            return f"{r.status if r.status is not None else r.error}: {r.body.strip()[:160]}"

        return (
            f"LOAD={self.load} ({head(self.load_reply)}) / SERVICE={self.service} "
            f"({head(self.service_reply)}) / sink_hits={self.sink_hits} / alive={self.store_alive}"
            + (f" / {self.note}" if self.note else "")
        )


def verdict_of(
    load_reply: ProbeReply,
    service_reply: ProbeReply,
    sink_hits: int = 0,
    *,
    store_alive: bool | None = True,
    sink_armed: bool = True,
) -> Verdict:
    """2 つの返事から 3 つの結果を決める（純粋。**返事の文言は見ない**）。

    * ``open``: 受け口に 1 回でもつながれた／``LOAD``・``SERVICE`` のどちらかが成功（2xx）で返った。
    * ``sealed``: 受け口に 0 回、かつ両方が誤り（4xx・5xx）で返り、かつ**同じストアが直後のふつうの
      問いに答えた**（落ちていて 0 回、を ``sealed`` にしない）、かつ受け口を握れていた。
    * それ以外（届かない・想定外の返事・ふつうの問いに答えない・受け口を握れていない）は ``unknown``。
    """
    load, service = _kind_of_reply(load_reply), _kind_of_reply(service_reply)
    note = ""
    if sink_hits > 0 or "success" in (load, service):
        kind = OPEN
    elif not sink_armed:
        kind, note = UNKNOWN, "sink_unavailable"
    elif load == service == "rejected" and store_alive is True:
        kind = SEALED
    else:
        kind = UNKNOWN
        note = "store_not_answering" if store_alive is not True else "replies_not_errors"
    return Verdict(kind, load, service, load_reply, service_reply, sink_hits, store_alive, note)


def _unknown(note: str) -> Verdict:
    err = ProbeReply(None, error=note)
    return Verdict(UNKNOWN, "unreachable", "unreachable", err, err, 0, None, note)


def probe_statements(host: str, port: int) -> tuple[str, str]:
    """``(LOAD の更新, SERVICE の問い)``。宛先は api が握る受け口だけ。SILENT・INTO は付けない。"""
    h = f"[{host}]" if ":" in host else host
    target = f"http://{h}:{port}"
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


async def _alive(client: httpx.AsyncClient) -> bool:
    """同じストアが、ふつうの問い（``ASK {}``）に正しく答えるか。"""
    r = await _post(client, "/query", "application/sparql-query", "ASK {}")
    if r.status != 200:
        return False
    try:
        return isinstance(json.loads(r.body).get("boolean"), bool)
    except ValueError:
        return False


def _host_of(url: str) -> str | None:
    try:
        host = httpx.URL(url).host
    except Exception:
        return None
    return host.strip("[]") if host else None


def is_loopback_url(url: str) -> bool:
    """``127.0.0.0/8`` の全部・``::1``・``localhost``。``0.0.0.0`` は loopback として扱わない。"""
    host = _host_of(url)
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _is_unspecified(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_unspecified
    except ValueError:
        return False


def resolve_sink_host(base_url: str, override: str | None = None) -> tuple[str | None, str]:
    """受け口を握る住所を決める。``(住所, 理由)``。決められなければ住所は None（＝``unknown``）。

    * 外側の URL が loopback: その loopback（``::1`` なら ``::1``・それ以外は ``127.0.0.1``）。
    * 外側が別の網（compose）: api 自身が、外側のストアへつなぐときの自分の側の住所
      （UDP の ``connect`` ＋ ``getsockname()``。要求は送らない）。設定で住所を渡せる（``override``）。
    * ``0.0.0.0`` など「どこでもない」住所は、設定の誤りとして決めない。
    """
    host = _host_of(base_url)
    if not host:
        return None, "sink_no_host"
    if _is_unspecified(host):
        return None, "sink_unspecified_store_host"
    if override:
        o = override.strip().strip("[]")
        return (None, "sink_override_unspecified") if _is_unspecified(o) else (o, "override")
    if is_loopback_url(base_url):
        return ("::1" if ":" in host else "127.0.0.1"), "loopback"
    try:
        port = httpx.URL(base_url).port or 80
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_DGRAM)
        fam, typ, proto, _c, addr = infos[0]
        with socket.socket(fam, typ, proto) as s:
            s.connect(addr)
            mine = str(s.getsockname()[0])
    except OSError:
        return None, "sink_no_route"
    if not mine or _is_unspecified(mine):
        return None, "sink_no_local_address"
    return mine, "route"


class _Sink:
    """確かめの間、api 自身が握る受け口。つながれた回数を数え、何も返さずに閉じる。

    宛先のポートを他の物に先取りさせない（先に握っているので）。何も返さないので、``LOAD`` が
    何かを書く事も無い。外側の URL が loopback でない形（compose）でも、外側から届く api 自身の
    住所で握る。"""

    def __init__(self, host: str) -> None:
        self.host = host
        self.hits = 0
        self.port = 0
        self._server: asyncio.AbstractServer | None = None

    async def _on_connect(self, _r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        self.hits += 1
        w.close()

    async def __aenter__(self) -> _Sink:
        self._server = await asyncio.start_server(self._on_connect, self.host, 0)
        self.port = int(self._server.sockets[0].getsockname()[1])
        return self

    async def __aexit__(self, *_exc: object) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()


async def run_probe(base_url: str, *, sink_host: str | None = None) -> Verdict:
    """外側の Oxigraph へ ``LOAD`` と ``SERVICE`` を 1 回ずつ投げ、返事から結果を決める。

    確かめの間、api が受け口を握って宛先にする（loopback の外側も、別の網の外側も同じ）。
    判定は **受け口へのつながり・返事の種類（成功か誤りか）・同じストアが直後にふつうの問いに
    答えたか** だけで決め、返事の文言は使わない。受け口を握れない・外側から届くか分からない形は
    ``unknown``（``sealed`` にしない）。
    """
    host, why = resolve_sink_host(base_url, sink_host)
    if host is None:
        return _unknown(why)
    try:
        sink_cm = _Sink(host)
        async with sink_cm as sink:
            load, service = probe_statements(host, sink.port)
            # ``auth``: 外側の口に合言葉が掛かっている形（デスクトップ）では、3 つの要求の全部に同じ
            # 合言葉を付ける（同じクライアント）。付かなければ 3 つとも断られ、ふつうの問いに
            # 答えない＝``unknown``（閉じる側）。
            async with httpx.AsyncClient(
                base_url=base_url,
                timeout=PROBE_TIMEOUT_S,
                auth=loopback_auth.BearerAuth(),
                mounts=loopback_auth.DIRECT_MOUNTS,
            ) as client:
                load_reply = await _post(client, "/update", "application/sparql-update", load)
                service_reply = await _post(client, "/query", "application/sparql-query", service)
                alive = await _alive(client)
            await asyncio.sleep(0.05)  # 受け口の接続の処理が済むのを待つ
            return verdict_of(load_reply, service_reply, sink.hits, store_alive=alive)
    except OSError:
        return _unknown("sink_bind_failed")


class _Sentinel:
    """外側の Oxigraph へ、確かめの間からつないだままにする 1 本の接続（**プロセスの同一性の印**）。

    Oxigraph は起動のたびに変わる印を返さない（ヘッダ・版・公式の物と HTTP クライアントなしの物の
    ``Server`` ヘッダまで同じ。ストアの中の印は、同じ保存先を別のバイナリで開くと同じ）。そこで、
    確かめる前にこの接続をつなぎ、確かめたあとも生きていれば、確かめた物と同じプロセスだと言える
    （プロセスが終われば OS が接続を閉じる。別のプロセスは、この接続を引き継げない）。覚えた結果は、
    この接続が閉じたら、その場で捨てる（30 秒の覚えに頼らない）。"""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._r = reader
        self._w = writer
        # 同じ接続の複製（同じ OS の接続を指す）。イベントループが閉じた事を読む前でも、OS の側の
        # 状態を直に見られるようにする（``MSG_PEEK``）。
        self._probe_sock: socket.socket | None = None
        raw = writer.get_extra_info("socket")
        if raw is not None:
            try:
                self._probe_sock = socket.socket(fileno=os.dup(raw.fileno()))
                self._probe_sock.setblocking(False)
            except OSError:
                self._probe_sock = None

    @classmethod
    async def open(cls, base_url: str) -> _Sentinel | None:
        try:
            u = httpx.URL(base_url)
            if u.scheme != "http" or not u.host:
                return None
            r, w = await asyncio.wait_for(asyncio.open_connection(u.host, u.port or 80), PROBE_TIMEOUT_S)
            body = b"ASK {}"
            # 外側の口に合言葉が掛かっている形では、この接続にも付ける（表の値は見える ASCII だけ）
            auth = "".join(f"{k}: {v}\r\n" for k, v in loopback_auth.headers_for(base_url).items())
            w.write(
                b"POST /query HTTP/1.1\r\nHost: sentinel\r\nContent-Type: application/sparql-query\r\n"
                b"Accept: application/sparql-results+json\r\n"
                + auth.encode("ascii")
                + b"Content-Length: "
                + str(len(body)).encode()
                + b"\r\n\r\n"
                + body
            )
            await w.drain()
            head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), PROBE_TIMEOUT_S)
            n = 0
            for line in head.split(b"\r\n"):
                if line.lower().startswith(b"content-length:"):
                    n = int(line.split(b":", 1)[1])
            if n:
                await asyncio.wait_for(r.readexactly(n), PROBE_TIMEOUT_S)
            return cls(r, w)
        except Exception:
            return None

    def alive(self) -> bool:
        if self._w.is_closing() or self._r.at_eof() or self._r.exception() is not None:
            return False
        if self._probe_sock is None:
            return True
        try:
            # 何も届いていなければ BlockingIOError（生きている）。EOF なら b""（相手が終わった）。
            # 何かが届いていたら（想定外）、同一性を言えないので死んだ扱い。
            self._probe_sock.recv(1, socket.MSG_PEEK)
        except BlockingIOError:
            return True
        except OSError:
            return False
        return False

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._w.close()
        if self._probe_sock is not None:
            with contextlib.suppress(OSError):
                self._probe_sock.close()
            self._probe_sock = None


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
        sink_host: str | None = None,
        deadline_s: float = CHECK_DEADLINE_S,
        sentinel: bool | None = None,
    ) -> None:
        self.url = url
        self.policy = policy if policy in (POLICY_REQUIRE, POLICY_WARN) else POLICY_REQUIRE
        self._ttl = ttl_s
        self._probe = probe or functools.partial(run_probe, sink_host=sink_host)
        self._deadline = deadline_s
        # 差し替わりを、その場で知る接続（本物の確かめのときだけ。偽の確かめを渡す検査は付けない）
        self._use_sentinel = (probe is None) if sentinel is None else sentinel
        self._sentinel: _Sentinel | None = None
        self._gen = 0
        self.sink_host = sink_host
        self._clock = clock
        self._verdict: Verdict | None = None
        self._at = 0.0
        self._epoch = current_epoch()
        self._lock = asyncio.Lock()
        self._warned: str | None = None
        self.runs = 0
        self._task: asyncio.Task[Verdict] | None = None
        self._pending_sentinel: _Sentinel | None = None

    @property
    def verdict(self) -> Verdict | None:
        return self._verdict

    def reset(self) -> None:
        """覚えた結果を捨て、走っている確かめを取り消す（次の確認で取り直す）。"""
        self._verdict = None
        self._gen += 1
        self._drop_sentinel()
        t, self._task = self._task, None
        if t is not None and not t.done():
            t.cancel()

    def _drop_sentinel(self) -> None:
        if self._sentinel is not None:
            self._sentinel.close()
            self._sentinel = None

    def _fresh(self) -> bool:
        return (
            self._verdict is not None
            and self._epoch == current_epoch()
            and self._clock() - self._at < self._ttl
        )

    async def _guarded_probe(self) -> Verdict:
        """確かめる前に外側へ印の接続をつなぎ（確かめたあとも生きていれば、同じプロセス）、確かめる。"""
        if not self._use_sentinel:
            return await self._probe(self.url)
        sent = await _Sentinel.open(self.url)
        if sent is None:
            return _unknown("sentinel_unavailable")
        self._pending_sentinel = sent
        return await self._probe(self.url)

    async def check(self, *, force: bool = False) -> Verdict:
        async with self._lock:
            if not force and self._fresh():
                assert self._verdict is not None
                return self._verdict
            epoch, gen = current_epoch(), self._gen
            sent: _Sentinel | None = None
            try:
                v = await asyncio.wait_for(self._guarded_probe(), self._deadline)
            except TimeoutError:
                logger.warning("outer store: net check hit its deadline (%.0fs)", self._deadline)
                v = _unknown("deadline")
            except Exception as exc:  # 確かめそのものが失敗したら、分からない（閉じる側）
                logger.warning("outer store: net check failed to run (%s)", type(exc).__name__)
                v = _unknown(type(exc).__name__)
            self.runs += 1
            sent, self._pending_sentinel = self._pending_sentinel, None
            if sent is not None and (not sent.alive() or gen != self._gen):
                # 確かめている間に外側が替わった（または reset された）。確かめた物と同じとは言えない
                sent.close()
                if gen == self._gen:
                    v = _unknown("store_restarted_during_check")
                sent = None
            if gen != self._gen:
                if sent is not None:
                    sent.close()
                return v  # 走っている間に reset された。古い結果は覚えない
            self._drop_sentinel()
            self._sentinel = sent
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
        確かめは裏で走らせる。TTL を過ぎただけなら、前の結果で答えつつ裏で取り直す。ただし前の結果を
        使えるのは、TTL を過ぎてから**猶予（確かめの期限と同じ長さ）まで**。それを過ぎたら、裏の確かめが
        終わっていなくても ``net_pending``（閉じる）。"""
        v = self._verdict
        age = self._clock() - self._at
        usable = v is not None and self._epoch == current_epoch() and age < self._ttl + self._deadline
        if usable and self._sentinel is not None and not self._sentinel.alive():
            # 確かめた物と同じプロセスの接続が閉じた＝外側が終わった（差し替わったかもしれない）。その場で捨てる
            self._verdict = None
            self._drop_sentinel()
            usable = False
        if not usable or age >= self._ttl:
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
            "store_alive": v.store_alive,
            "note": v.note,
            "sink_host": self.sink_host,
            "checked_at": v.checked_at,
            "opens_door": self.policy == POLICY_WARN or v.kind == SEALED,
        }
