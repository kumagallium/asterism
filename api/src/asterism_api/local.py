"""Local mode — one-command, loopback-only Asterism for a single machine.

``asterism-local`` turns the hosted stack into a local-first run (ADR
``docs/architecture/local-first-distribution.md``):

* user-data directory defaults (macOS / Linux / Windows) instead of the
  compose ``/data/sources`` tree,
* a per-install write token minted once and injected server-side for
  loopback clients — the in-process equivalent of production caddy's
  ``header_up X-Asterism-Token {$ASTERISM_API_TOKEN}``, so the browser
  never sees or pastes a token,
* a guard in front of that injection: non-loopback Host names (DNS
  rebinding) and writes from other origins (any site the browser has open)
  are refused, so the injected authority only reaches this app's own pages
  and Origin-less clients (curl, MCP),
* the built SPA (``ui/dist``) served same-origin, replicating the caddy
  split: ``/assets/*`` misses stay real 404s (the ``vite:preloadError``
  stale-chunk self-heal depends on that), everything else falls back to
  ``index.html`` with no-cache,
* an Oxigraph child process on a free loopback port (no Docker),
* a browser tab opened once the server is up.

``main.py`` is deliberately untouched: everything here decorates the app
``build_app`` returns. ``asterism_api.main`` must be imported only AFTER
the env defaults are applied — it reads ``ASTERISM_MAX_UPLOAD_BYTES`` at
module import time.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import logging
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx
from asterism import loopback_auth, outer_netcheck, record_store, records, substrate
from asterism import subjects as subjects_mod
from asterism.dataset_summary import DEMO_DATASET_ID
from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
from asterism.record_ticket import RecordTicket
from asterism.store_role import verify_stores
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, Response
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.websockets import WebSocketClose

from asterism_api import appdata, demo_env, demo_sample, exchange, process_lock, registry
from asterism_api.demo_relay import create_demo_relay
from asterism_api.loopback import LOOPBACK_HOST_RE, is_loopback_client
from asterism_api.mcp_mount import MCP_PATH, attach_mcp

if TYPE_CHECKING:
    from fastapi import FastAPI

    from asterism_api.main import Settings
    from asterism_api.pdf_runtime import PdfRuntime

logger = logging.getLogger("asterism.local")

_DEFAULT_PORT = 8080

_NO_OXIGRAPH_MSG = (
    "oxigraph binary not found. Local mode runs Oxigraph (a single static binary) "
    "as a child process.\n"
    "  install:  brew install oxigraph            (macOS)\n"
    "            cargo install oxigraph-cli       (any platform)\n"
    "            https://github.com/oxigraph/oxigraph/releases\n"
    "  or point at a running server:  asterism-local --oxigraph-url "
    "http://127.0.0.1:7878\n"
    "  (ASTERISM_OXIGRAPH_BIN overrides binary discovery)"
)


# ---------------------------------------------------------------------------
# user-data directory + write token


def legacy_data_home() -> Path:
    """The pre-``~/Documents/Asterism`` OS-conventional data directory.

    Existing installs keep using this location (see ``default_data_home``);
    it is only a fresh-install default that moved.
    """
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Asterism"
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        return (Path(appdata) if appdata else Path.home()) / "Asterism"
    xdg = os.environ.get("XDG_DATA_HOME")
    return (Path(xdg) if xdg else Path.home() / ".local" / "share") / "asterism"


def _has_existing_data(home: Path) -> bool:
    """True if ``home`` exists and is non-empty (used, not just created)."""
    try:
        return home.is_dir() and any(home.iterdir())
    except OSError:
        return False


def default_data_home() -> Path:
    """Default per-user data directory (override: ``--data-dir``).

    Fresh installs default to ``~/Documents/Asterism`` — a visible,
    Finder-browsable location shared with the sister app Graphium
    (``~/Documents/Graphium``). Installs that already have data under the
    legacy OS-conventional location (macOS ``~/Library/Application
    Support/Asterism``, Windows ``%APPDATA%/Asterism``) keep using it
    unchanged; nothing is moved or copied.
    """
    legacy = legacy_data_home()
    if _has_existing_data(legacy):
        logger.info("data home: using existing legacy location %s", legacy)
        return legacy
    try:
        documents = Path.home() / "Documents" / "Asterism"
    except RuntimeError:
        # Path.home() can raise if $HOME is unresolvable.
        logger.info(
            "data home: could not resolve ~/Documents, falling back to %s",
            legacy,
        )
        return legacy
    logger.info("data home: using %s", documents)
    return documents


def ensure_write_token(home: Path) -> str:
    """Read or mint the per-install write token (0600, ``<home>/write_token``).

    The token gates the same routes as in the hosted deployment
    (``require_write_auth`` is fail-closed without one); local mode mints it so
    zero-config startup still has working writes.
    """
    token_file = home / "write_token"
    if token_file.is_file():
        existing = token_file.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    token = secrets.token_urlsafe(32)
    home.mkdir(parents=True, exist_ok=True)
    fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(token + "\n")
    return token


def local_env(
    home: Path,
    oxigraph_url: str,
    token: str,
    *,
    mcp_url: str | None = None,
    outer_url: str | None = None,
    outer_net_policy: str | None = None,
) -> dict[str, str]:
    """Env defaults for a local run, applied with ``setdefault`` (user wins).

    ``ASTERISM_EXPOSE_RAW_SPARQL=1``: the single-user loopback box is the
    "co-located / open store" end of the exposure profile (ADR
    store-mcp-split.md) — the operator owns the store, and the SPA's SPARQL
    view is part of the product. ``ASTERISM_ALLOW_PRIVATE_LLM_BASE=1``: a
    local Ollama / LM Studio base URL must be listable in the model picker.
    """
    sources = home / "sources"
    return {
        "CSV2RDF_DROP_ROOT": str(sources / "csv"),
        "CSV2RDF_RDF_ROOT": str(sources / "rdf"),
        "CSV2RDF_ERROR_ROOT": str(sources / "errors"),
        "CSV2RDF_JOBS_LOG": str(sources / "jobs.jsonl"),
        "CSV2RDF_REGISTRY_ROOT": str(sources / "registry"),
        # 内側のストア（今までのストア）。今までの名前も同じ先を指す。
        "CSV2RDF_OXIGRAPH_URL": oxigraph_url,
        "ASTERISM_INNER_STORE_URL": oxigraph_url,
        # 外側のストア（公開済みの写し）。起きていないときは入れない（外側なし）。
        **({"ASTERISM_OUTER_STORE_URL": outer_url} if outer_url else {}),
        # 外側が外へつなげない物かの確かめの方針（require＝確かめられたときだけ口を開ける・
        # warn＝開発の形だけ）。指定が無ければ入れない（api の既定＝require）。
        **({"ASTERISM_OUTER_NET_POLICY": outer_net_policy} if outer_net_policy else {}),
        "ASTERISM_API_TOKEN": token,
        "ASTERISM_EXPOSE_RAW_SPARQL": "1",
        "ASTERISM_ALLOW_PRIVATE_LLM_BASE": "1",
        # Single-user mode (ADR app-data-on-disk.md): Ask chat history
        # and app settings get a server-side home under the data dir instead
        # of the browser's localStorage. Unset in the shared/hosted api, so
        # the appdata routes there stay 404 and behaviour is unchanged.
        "ASTERISM_SINGLE_USER": "1",
        "ASTERISM_APPDATA_ROOT": str(home / "appdata"),
        # The MCP endpoint to register in an external AI client (ADR
        # mcp-endpoint-on-the-app.md). Built from the port that was actually
        # bound, not from the 8765 preference: the settings screen shows this
        # string verbatim, and a confident wrong URL is worse than none.
        **({"ASTERISM_MCP_URL": mcp_url} if mcp_url else {}),
        # 外側の読むだけの戸口（``<アプリ>/outer`` の ``/query`` だけ）。アプリの外へ MCP（stdio）を
        # 登録する人は、``ASTERISM_OUTER_DOOR_URL`` にこれを渡す。内側の在りか・外側の更新の口は
        # 出さない。
        **(
            {"ASTERISM_OUTER_DOOR_URL": mcp_url.rsplit("/mcp", 1)[0] + "/outer"}
            if mcp_url
            else {}
        ),
    }


# 空・空白だけを「未設定」として扱う名前（鍵）。ほかの設定は、利用者がわざと空にして無効にできる
# （``ASTERISM_SINGLE_USER=""``・``ASTERISM_ALLOW_PRIVATE_LLM_BASE=""`` など）ので、空は空のまま。
_EMPTY_MEANS_UNSET = frozenset({"ASTERISM_API_TOKEN"})


def demo_agent_env(
    environ: Any, *, door_token: str | None = None, store_urls: Sequence[str] = ()
) -> dict[str, str]:
    """demo-agent の子へ渡す環境。**渡す一覧**（``asterism_api.demo_env``）に在る名前だけを、
    親の環境から写す。アプリの鍵（``ASTERISM_API_TOKEN``）・鍵のファイル・ゲートの合言葉・
    ``*_PASSWORD`` など、demo-agent が読まない物は、親の環境にあっても渡らない
    （除く一覧ではない）。

    loopback の口の合言葉（``asterism.loopback_auth``）は親の環境には無いので、ここで足す:
    ``door_token``＝子が自分の口に掛ける合言葉。``store_urls``＝子がつなぐストア。登録の在る
    出どころの合言葉だけが、出どころと対で渡る。"""
    env = {k: v for k, v in dict(environ).items() if demo_env.passes(k)}
    if door_token is not None:
        env[loopback_auth.DOOR_TOKEN_ENV] = door_token
    env.update(loopback_auth.peer_tokens_env(store_urls))
    return env


def apply_env_defaults(values: dict[str, str], environ: Any) -> None:
    """``values`` を環境へ入れる。利用者が決めた値が勝つ（空も利用者の決めた値）。ただし鍵
    （``ASTERISM_API_TOKEN``）だけは、空・空白だけなら未設定として生成した値を使う
    （空の鍵のままだと、全部の口が 503 になる）。"""
    for key, value in values.items():
        if key in _EMPTY_MEANS_UNSET:
            if not (environ.get(key) or "").strip():
                environ[key] = value
        elif key not in environ:
            environ[key] = value


# ---------------------------------------------------------------------------
# loopback token injection (caddy header_up equivalent)


class LoopbackTokenInjector:
    """Inject the write token server-side for loopback clients.

    Mirrors production caddy's ``header_up X-Asterism-Token`` *replace*
    semantics: client-sent ``Authorization`` / ``X-Asterism-Token`` headers are
    dropped first, because ``require_write_auth`` prefers ``Authorization`` —
    a stray Bearer header would otherwise shadow the injected token.

    Injection only happens when the ASGI ``client`` address is loopback.
    Local mode always binds 127.0.0.1, so this is defense in depth (and the
    reason local mode has no ``--host``: a wider bind would hand write access
    to any LAN peer).
    """

    _STRIP = (b"authorization", b"x-asterism-token")

    def __init__(self, app: ASGIApp, token: str) -> None:
        self._app = app
        self._token = token.encode("ascii")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket") and _is_loopback(scope.get("client")):
            headers = [
                (name, value) for name, value in scope["headers"] if name.lower() not in self._STRIP
            ]
            headers.append((b"x-asterism-token", self._token))
            scope = dict(scope, headers=headers)
        await self._app(scope, receive, send)


# 判定は loopback.py の関数（鍵を足す・/mcp を断るのと同じ）
_is_loopback = is_loopback_client


# ---------------------------------------------------------------------------
# cross-site guard（トークン注入の手前に置く門）

# 窓（Tauri）とブラウザがこのサーバを開くときの名前。``--host`` が無く
# 127.0.0.1 にしか bind しないので、正規の Host はこの 3 つのどれか（＋ポート）。
# 文字列として厳密に照らす（URL として解釈すると ``evil@127.0.0.1`` も通る）。
_LOOPBACK_HOST_RE = LOOPBACK_HOST_RE
# 状態を変えないメソッド。OPTIONS は CORS のプリフライトで、通しても
# 405 が返るだけ（CORS の許可ヘッダは出さない）＝本番の要求は送られない。
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# Sec-Fetch-Site のうち「同じオリジンのページ自身」か「利用者が直接開いた」もの。
_SAME_ORIGIN_FETCH_SITES = frozenset({"same-origin", "none"})

_HOST_REFUSED = "このアドレスでは開けません。127.0.0.1 か localhost で開いてください。"
_ORIGIN_REFUSED = "ほかのサイトからの書き込みは受け付けません。"


class LoopbackOriginGuard:
    """ブラウザで開いたよそのページから来た要求を、トークン注入の前に断る。

    ``LoopbackTokenInjector`` は接続元がループバックなら誰にでも書き込み
    トークンを足す。ブラウザもループバックの接続元なので、利用者が開いている
    **任意のサイト**のスクリプトが、プリフライトの要らない要求（multipart や
    本文なしの POST）でトークンつきの書き込みを起こせた。応答は読めなくても
    副作用（取り込み・引用対象から外す・AI 呼び出し）は起きる。さらに書き込み
    ゲートの無い経路も多く、注入を絞るだけでは守れない。そこで入口で止める:

    1. **Host がループバックの名前でなければ断る**（全メソッド・全経路）。
       DNS リバインディングでは、よそのドメインが 127.0.0.1 を指すように
       なり、ブラウザから見て同一オリジンになる＝Origin と Host が一致して
       しまい 2. では止まらない。Host だけが攻撃者のドメイン名のまま残る。
    2. **状態を変えるメソッドで、出どころが同じオリジンでなければ断る。**
       Origin があればその host:port が Host と一致すること。Origin が
       無ければ Sec-Fetch-Site が same-origin／none であること。どちらも
       無い要求（curl・MCP クライアント・demo-agent の子）は今までどおり通す
       ── ブラウザは書き込み系の要求に必ずどちらかを付けるので、ここを
       通れるのはブラウザ以外だけ。

    GET はよそのサイトからのリンクや ``<img>`` でも飛んでくるので 2. の対象に
    しない。その代わり **GET の経路は状態を変えてはいけない**（ADR
    local-first-distribution.md のセキュリティ意味論）。WebSocket はブラウザが
    CORS をかけないので、メソッドに関係なく 2. を当てる。

    本番（caddy＋authgate の後ろ）は ``build_local_app`` を通らないので、
    この門は掛からない。
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self._app(scope, receive, send)
            return
        headers = {
            name.lower(): value.decode("latin-1").strip() for name, value in scope["headers"]
        }
        host = headers.get(b"host", "").lower()
        method = scope.get("method", "GET")
        refusal: str | None = None
        if not _LOOPBACK_HOST_RE.fullmatch(host):
            refusal = _HOST_REFUSED
            logger.warning(
                "refused %s %s: Host %r is not a loopback name", method, scope["path"], host
            )
        elif scope["type"] == "websocket" or method not in _SAFE_METHODS:
            origin = headers.get(b"origin")
            fetch_site = headers.get(b"sec-fetch-site")
            if origin is not None:
                cross_origin = not _same_origin(origin, host)
            else:
                # Origin も Sec-Fetch-Site も無い＝ブラウザ以外（curl・MCP）は通す。
                cross_origin = (
                    fetch_site is not None and fetch_site.lower() not in _SAME_ORIGIN_FETCH_SITES
                )
            if cross_origin:
                refusal = _ORIGIN_REFUSED
                logger.warning(
                    "refused %s %s: cross-origin (Origin %r, Sec-Fetch-Site %r, Host %r)",
                    method,
                    scope["path"],
                    origin,
                    fetch_site,
                    host,
                )
        if refusal is None:
            await self._app(scope, receive, send)
        elif scope["type"] == "websocket":
            # accept 前の close は、ハンドシェイクへの 403 として返る。
            await WebSocketClose(code=1008, reason=refusal)(scope, receive, send)
        else:
            await JSONResponse({"detail": refusal}, status_code=403)(scope, receive, send)


def _same_origin(origin: str, host: str) -> bool:
    """Origin の host:port が Host と同じか（``null`` などの不透明なオリジンは別物）。

    ``host`` は門の 1. を通った後＝ループバックの名前＋ポートだけなので、一致すれば
    Origin もそのループバックの同じポートを指している。ローカルモードは http しか
    話さないので、scheme も http に限る。
    """
    parts = urlsplit(origin.lower())
    return parts.scheme == "http" and parts.netloc == host


# ---------------------------------------------------------------------------
# SPA serving (caddy split replicated)


class SpaStaticFiles(StaticFiles):
    """``ui/dist`` with the production caddy split replicated.

    * ``/assets/*`` misses stay REAL 404s — the SPA reloads once on
      ``vite:preloadError`` (``ui/src/main.tsx``) and that self-heal breaks if
      a missing chunk resolves to index.html (the 2026-07 stale-chunk
      incident, ``infra/caddy/Caddyfile``).
    * every other unmatched path serves ``index.html`` (the SPA routes by
      hash, so this is only reached for hard reloads and typos) with
      no-cache, so a redeployed page always fetches the current chunk map.
    """

    async def get_response(self, path: str, scope: Scope) -> Response:
        try:
            response = await super().get_response(path, scope)
        except HTTPException as exc:
            if exc.status_code != 404 or _is_asset_path(path):
                raise
            response = await super().get_response("index.html", scope)
        else:
            if response.status_code == 404 and not _is_asset_path(path):
                response = await super().get_response("index.html", scope)
        served = getattr(response, "path", None)
        if served is not None and str(served).endswith("index.html"):
            response.headers["Cache-Control"] = "no-cache"
        return response


def _is_asset_path(path: str) -> bool:
    return path == "assets" or path.startswith("assets/")


def find_ui_dist(explicit: str | None = None) -> Path | None:
    """Locate the built SPA: flag > ``ASTERISM_UI_DIST`` > repo ``ui/dist``."""
    env = (os.environ.get("ASTERISM_UI_DIST") or "").strip()
    if explicit or env:
        # An explicit location that is wrong must NOT silently fall back to the
        # repo default — the caller warns and runs API-only instead.
        chosen = Path(explicit or env).expanduser()
        return chosen if (chosen / "index.html").is_file() else None
    repo_dist = Path(__file__).resolve().parents[3] / "ui" / "dist"
    return repo_dist if (repo_dist / "index.html").is_file() else None


# ---------------------------------------------------------------------------
# oxigraph child process


def find_oxigraph_binary() -> str | None:
    override = (os.environ.get("ASTERISM_OXIGRAPH_BIN") or "").strip()
    if override:
        path = Path(override).expanduser()
        if path.is_file():
            return str(path)
        return shutil.which(override)
    return shutil.which("oxigraph")


OUTER_BIN_ENV = "ASTERISM_OXIGRAPH_OUTER_BIN"
NET_POLICY_ENV = "ASTERISM_OUTER_NET_POLICY"


def resolve_outer_net_policy(environ: Any = None) -> str:
    """外側の確かめの方針（``require``／``warn``）。

    * 製品の入口（デスクトップの殻）は ``ASTERISM_OUTER_NET_POLICY=require`` を明示して渡し、
      HTTP クライアントなしの外側用バイナリ（``ASTERISM_OXIGRAPH_OUTER_BIN``）の在りかも渡す。
    * 明示が無いとき: 外側用バイナリが渡されていれば ``require``（束ねた形）。無ければ ``warn``
      （手元で ``asterism-local`` を公式の Oxigraph で起こす開発の形）。
    * 読めない値は ``require``（閉じる側）。
    """
    env = os.environ if environ is None else environ
    raw = (env.get(NET_POLICY_ENV) or "").strip().lower()
    if raw in (outer_netcheck.POLICY_REQUIRE, outer_netcheck.POLICY_WARN):
        return raw
    if raw:
        return outer_netcheck.POLICY_REQUIRE
    if (env.get(OUTER_BIN_ENV) or "").strip():
        return outer_netcheck.POLICY_REQUIRE
    return outer_netcheck.POLICY_WARN


def resolve_door_policy(environ: Any = None) -> str:
    """起こした子の口（loopback）の合言葉の方針（``require``／``warn``）。

    * 製品の入口（デスクトップの殻）が ``ASTERISM_OUTER_NET_POLICY`` を**明示**して渡したときは、
      その値（読めない値は ``require``＝閉じる側）。``require`` では、合言葉なしの要求を断らない
      子を使わない（内側のストアなら起動しない）。
    * 明示が無いとき（手元でソースから起こす開発の形）は ``warn``。外側用バイナリだけを渡した形
      （:func:`resolve_outer_net_policy` が ``require`` を返す）でも ``warn`` のまま: 内側に公式の
      Oxigraph を使う今までの開発の起こし方を、起動できなくしない。警告は出る。
    """
    env = os.environ if environ is None else environ
    if (env.get(NET_POLICY_ENV) or "").strip():
        return resolve_outer_net_policy(env)
    return outer_netcheck.POLICY_WARN


def find_outer_oxigraph_binary(
    inner_binary: str, policy: str, environ: Any = None
) -> str | None:
    """外側の子を起こす Oxigraph。HTTP クライアントなしの物（``ASTERISM_OXIGRAPH_OUTER_BIN``）。

    * 渡されて在る → それ。
    * 渡されたが無い・渡されていない → ``require`` なら **None**
      （外側を起こさない＝外側の口は開かない）。``warn``（開発の形）なら、内側と同じ公式の物で
      起こして警告する。
    """
    env = os.environ if environ is None else environ
    override = (env.get(OUTER_BIN_ENV) or "").strip()
    if override:
        path = Path(override).expanduser()
        if path.is_file():
            return str(path)
        logger.error("outer store: %s is set but not a file (%s)", OUTER_BIN_ENV, path.name)
    if policy == outer_netcheck.POLICY_REQUIRE:
        logger.error(
            "outer store: the HTTP-client-less Oxigraph (%s) is required but not available — "
            "the outer store is not started, so the outer door stays closed",
            OUTER_BIN_ENV,
        )
        return None
    logger.warning(
        "outer store: using the same Oxigraph build as the inner store (dev form). It can reach "
        "other servers with SPARQL SERVICE/LOAD; the bundled app uses a build without an HTTP "
        "client (set %s to try it)",
        OUTER_BIN_ENV,
    )
    return inner_binary


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


#: 外側の Oxigraph の問いの時間の上限（秒）。重い問いは、呼び手が諦めても外側で走り続けるため
#: （契約 §8.1 E8）。**外側は ``--union-default-graph`` を付けて起こさない**（問いの ``FROM`` が
#: 無視され、全部のグラフが見えてしまう・E5）。``tests/test_outer_launch.py`` で固定する。
OUTER_QUERY_TIMEOUT_S: int = 60


def spawn_oxigraph(
    binary: str,
    store_dir: Path,
    log_path: Path,
    port: int,
    *,
    extra_args: Sequence[str] = (),
    access_token: str | None = None,
) -> subprocess.Popen[bytes]:
    """Start ``oxigraph serve`` on loopback (fixed argv, no shell).

    ``access_token``: この子の口に掛ける合言葉。**引数ではなく環境変数で渡す**（引数は、同じ機械の
    ほかの利用者にもプロセスの一覧で見える）。合言葉の名前は、親の環境に在っても子へ写さない。
    """
    store_dir.mkdir(parents=True, exist_ok=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    argv = [
        binary,
        "serve",
        "--location",
        str(store_dir),
        "--bind",
        f"127.0.0.1:{port}",
        *extra_args,
    ]
    with open(log_path, "ab") as log_file:
        return subprocess.Popen(
            argv,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=loopback_auth.oxigraph_env(access_token),
        )


def wait_oxigraph_ready(
    url: str, process: subprocess.Popen[bytes], timeout_s: float = 20.0
) -> bool:
    """Poll the child with the same trivial ASK the api's /health uses."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if process.poll() is not None:
            return False
        try:
            response = httpx.post(
                url + "/query",
                content="ASK { ?s ?p ?o }",
                headers={
                    "Content-Type": "application/sparql-query",
                    "Accept": "application/sparql-results+json",
                },
                timeout=2.0,
                auth=loopback_auth.BearerAuth(),
                trust_env=False,  # 起こした子へは直に（合言葉をプロキシへ送らない）
            )
            if response.status_code == 200:
                return True
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    return False


_STORE_DOOR_HINT = (
    "The bundled app ships an Oxigraph build that requires the token; point "
    "ASTERISM_OXIGRAPH_BIN / ASTERISM_OXIGRAPH_OUTER_BIN at such a build to close it."
)


def child_door_ok(url: str, policy: str, label: str, hint: str = "") -> bool:
    """起こした子の口が、合言葉なしの要求を**本当に断るか**を確かめる。続けてよければ True。

    名前や版では信じず、合言葉を付けない要求を 1 回送って決める（``loopback_auth.door_state``）。
    ``label`` は、ログに出す子の名前（``inner-store``・``outer-store``・``demo-agent``。
    文ではなく識別子）。

    * 断られた（401）→ True。
    * 断られなかった・確かめられなかった →
      ``require``（製品の形）なら False（呼び手はこの子を使わない）。
      ``warn``（手元でソースから起こす開発の形）なら、警告を出して True。
    """
    return _door_verdict(url, policy, label, hint)[0]


def _door_verdict(url: str, policy: str, label: str, hint: str) -> tuple[bool, str]:
    """:func:`child_door_ok` の中身。続けてよいかと、見えた口の状態（``loopback_auth.DOOR_*``）。"""
    state = loopback_auth.door_state(url)
    if state == loopback_auth.DOOR_CLOSED:
        return True, state
    if policy == outer_netcheck.POLICY_REQUIRE:
        logger.error(
            "%s: answers without the access token (check: %s) — not using it. %s",
            label,
            state,
            hint,
        )
        return False, state
    logger.warning(
        "%s: does not check the access token (check: %s), so other programs on this computer, "
        "and web pages open in a browser, can reach %s while this runs (dev form). %s",
        label,
        state,
        url,
        hint,
    )
    return True, state


def store_door_ok(url: str, policy: str, label: str) -> bool:
    """:func:`child_door_ok` の Oxigraph 版。

    合言葉を確かめるのは、そのように組んだ Oxigraph（束ねた物）だけ。公式の配布物は環境変数を
    読まないので、合言葉を渡しても口は開いたままになる。
    """
    return child_door_ok(url, policy, label, _STORE_DOOR_HINT)


def outer_store_args() -> list[str]:
    """外側の Oxigraph へ付ける引数（時間の上限だけ。``--union-default-graph`` は付けない）。"""
    return ["--timeout-s", str(OUTER_QUERY_TIMEOUT_S)]


def spawn_outer_store(
    binary: str,
    home: Path,
    *,
    port: int | None = None,
    door_policy: str | None = None,
    on_open_door: Callable[[], None] | None = None,
) -> tuple[str | None, subprocess.Popen[bytes] | None]:
    """外側のストア（2 つ目の Oxigraph）を起こす。起きなければ警告して ``(None, None)``。

    置き場は ``<データの家>/oxigraph_outer``・loopback の別の空きポート。内側（今の
    ``oxigraph_store``）には触れない。外側が起きなくても、外側なしで続ける（今の動きを変えない）。

    口には、起こすたびに作る合言葉を掛ける（起こし直しのたびに替わる。つなぐ側は
    ``loopback_auth`` の表から読むので、替わっても次の要求から付く）。``door_policy``（``require``／
    ``warn``。無ければ :func:`resolve_door_policy`）が ``require`` で、合言葉なしの要求が断られない
    ときは、止めて ``(None, None)``。

    ``on_open_door`` は、合言葉なしの要求に**答えた**ために止めたときに呼ぶ（同じ物をもう一度
    起こしても結果は変わらない。見張りは、これで起こし直しをやめる）。確かめが届かなかっただけ
    （``unknown``）のときは呼ばない。
    """
    try:
        port = port or _free_port()
        url = f"http://127.0.0.1:{port}"
        log = home / "logs" / "oxigraph_outer.log"
        token = loopback_auth.new_token()
        child = spawn_oxigraph(
            binary,
            home / "oxigraph_outer",
            log,
            port,
            extra_args=outer_store_args(),
            access_token=token,
        )
        loopback_auth.register(url, token)
    except OSError as exc:
        logger.warning("outer store: could not start (%s) — continuing without it", exc)
        return None, None
    if not wait_oxigraph_ready(url, child):
        _terminate(child)
        loopback_auth.forget(url)
        logger.warning("outer store did not become ready — continuing without it (see %s)", log)
        return None, None
    ok, state = _door_verdict(
        url, door_policy or resolve_door_policy(), "outer-store", _STORE_DOOR_HINT
    )
    if not ok:
        _terminate(child)
        loopback_auth.forget(url)
        logger.warning("outer store: stopped — continuing without it")
        if state == loopback_auth.DOOR_OPEN and on_open_door is not None:
            on_open_door()
        return None, None
    logger.info(
        "outer store: %s (pid %d, store %s)", url, child.pid, home / "oxigraph_outer"
    )
    return url, child


class OuterSupervisor:
    """外側の子が落ちたら、同じポートで起こし直す（落ちている間は、外す向きの操作が失敗する）。

    デスクトップの子は 2 つ（内側・外側）。内側と違い、外側は作り直せる物（内側から決まる）なので、
    落ちたら見張りが起こし直し、アプリの写す役が次の合わせで追いつく。"""

    def __init__(
        self,
        binary: str,
        home: Path,
        url: str,
        child: subprocess.Popen[bytes],
        *,
        interval_s: float = 2.0,
        door_policy: str | None = None,
    ) -> None:
        self._binary = binary
        self._home = home
        self._url = url
        #: 起こし直した外側にも、最初と同じ方針で口の確かめを掛ける
        self._door_policy = door_policy
        self._port = int(url.rsplit(":", 1)[1])
        self.child = child
        self.restarts = 0
        self._interval = interval_s
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="asterism-outer-watch", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            if self.child.poll() is None:
                continue
            logger.warning("outer store exited (code %s) — restarting", self.child.returncode)
            # 終わった子の合言葉は、もう使わない（起こし直せなかったときに、表に残さない）
            loopback_auth.forget(self._url)
            # 終わったと分かった時点で、覚えた「外へつなげない」を無効にする（起こし直すまでの間も、
            # 古い結果を使わない）。起こし直した後にも、もう 1 度進める
            # （別の物に替わったかもしれない）。
            outer_netcheck.note_store_replaced()
            url, child = spawn_outer_store(
                self._binary,
                self._home,
                port=self._port,
                door_policy=self._door_policy,
                on_open_door=self._give_up,
            )
            if child is None:
                continue  # 次の周期でもう一度（_give_up が呼ばれていれば、ここで終わる）
            self.child = child
            self.restarts += 1
            # 差し替わった物の「外へつなげない」を、覚えたまま信じない（次の確認で取り直す）
            outer_netcheck.note_store_replaced()
            logger.info("outer store restarted at %s", url)

    def _give_up(self) -> None:
        """合言葉なしの要求に答える物は、起こし直さない（外側なしで続ける）。"""
        logger.error("outer store: not restarting it (it answers without the access token)")
        self._stop.set()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=self._interval + 1.0)
        _terminate(self.child)
        loopback_auth.forget(self._url)


def _terminate(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


# ---------------------------------------------------------------------------
# demo-agent (Ask) child + same-origin /demo relay



def find_demo_agent_dir() -> Path | None:
    """``demo-agent/app.py`` — env override (bundled .app layout) first, then
    the repo-checkout location."""
    override = (os.environ.get("ASTERISM_DEMO_AGENT_DIR") or "").strip()
    if override:
        explicit = Path(override).expanduser()
        return explicit if (explicit / "app.py").is_file() else None
    candidate = Path(__file__).resolve().parents[3] / "demo-agent"
    return candidate if (candidate / "app.py").is_file() else None


def find_docling_sidecar_dir() -> Path | None:
    """``docling-sidecar/app.py`` — env override (bundled .app layout) first, then
    the repo-checkout location ``infra/docling-sidecar/``."""
    override = (os.environ.get("ASTERISM_DOCLING_SIDECAR_DIR") or "").strip()
    if override:
        explicit = Path(override).expanduser()
        return explicit if (explicit / "app.py").is_file() else None
    candidate = Path(__file__).resolve().parents[3] / "infra" / "docling-sidecar"
    return candidate if (candidate / "app.py").is_file() else None


def ask_dependencies_available() -> bool:
    """The app's own ``/mcp`` endpoint needs ``asterism_mcp`` + ``fastmcp``; real-mode Ask (the
    demo-agent child, an INNER process) only needs ``asterism.answer_tools`` (ingest), never
    ``asterism_mcp``. Neither pair is a base api dependency — the ``[local]`` extra installs them;
    this check keeps the old, stricter gate so the desktop bundle behaves as before.
    """
    return all(importlib.util.find_spec(name) is not None for name in ("asterism_mcp", "fastmcp"))


def spawn_demo_agent(
    app_dir: Path, log_path: Path, port: int, env: dict[str, str]
) -> subprocess.Popen[bytes]:
    """Start demo-agent the way prod does (``uvicorn app:app``), loopback-only."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    argv = [
        sys.executable,
        "-m",
        "uvicorn",
        "app:app",
        "--app-dir",
        str(app_dir),
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--log-level",
        "warning",
    ]
    with open(log_path, "ab") as log_file:
        return subprocess.Popen(
            argv,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=env,
        )


def wait_demo_agent_ready(
    url: str, process: subprocess.Popen[bytes], timeout_s: float = 30.0
) -> bool:
    """Poll the child's own ``/health`` (deliberately NOT relayed — the api owns
    ``/health``; the child's lives outside the ``/demo/*`` prefix)."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if process.poll() is not None:
            return False
        try:
            health = httpx.get(
                url + "/health",
                timeout=2.0,
                auth=loopback_auth.BearerAuth(),
                trust_env=False,  # 起こした子へは直に（合言葉をプロキシへ送らない）
            )
            if health.status_code == 200:
                return True
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    return False


def start_demo_agent(
    demo_dir: Path, home: Path, store_url: str, door_policy: str
) -> tuple[str | None, subprocess.Popen[bytes] | None]:
    """Ask の子（demo-agent）を loopback の空きポートで起こす。使えなければ ``(None, None)``。

    子にアプリの鍵・api の在りかは渡さない（P0 Step 4c。使用量は api の中継が返事から読んで
    記録する）。口には、起こすたびに作る合言葉を掛ける（届くのは api の中継だけ）。子がつなぐのは
    内側のストア（``store_url``）だけなので、その合言葉だけを渡す。起動を待ったあと、合言葉なしの
    要求が断られる事を確かめる（:func:`child_door_ok`）。
    """
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    log = home / "logs" / "demo-agent.log"
    token = loopback_auth.new_token()
    child_env = demo_agent_env(os.environ, door_token=token, store_urls=[store_url])
    child = spawn_demo_agent(demo_dir, log, port, child_env)
    loopback_auth.register(url, token)
    if not wait_demo_agent_ready(url, child):
        _terminate(child)
        loopback_auth.forget(url)
        logger.warning("demo-agent did not become ready — Ask relay disabled (see %s)", log)
        return None, None
    if not child_door_ok(url, door_policy, "demo-agent"):
        _terminate(child)
        loopback_auth.forget(url)
        logger.warning("demo-agent: stopped — Ask relay disabled")
        return None, None
    logger.info("demo-agent: %s (pid %d)", url, child.pid)
    return url, child


# ---------------------------------------------------------------------------
# demo dataset seed（契約メモ contract_pr_e.md §2）
#
# 初回起動で見本データセット「世界の国」を自動で載せる。「本物の取り込み経路」の
# 最後の 2 段（snapshot import → promote）を、main.py の HTTP ルートを経由せず、
# そのルートが呼ぶのと同じ内部関数を直接呼んで行う。

_DEMO_SEED_MARKER = "demo-seeded"
_DEMO_SNAPSHOT_ENV = "ASTERISM_DEMO_SNAPSHOT"
_DEMO_DATASET_ENV = "ASTERISM_DEMO_DATASET"
# api/src/asterism_api/cards_routes.py の _SUBJECTS_NAMESPACE と同じ文字列
# （appdata 上のディレクトリ名）。cards_routes.py は担当外なので値だけ揃える。
_DEMO_SUBJECTS_NAMESPACE = "subjects"

# 見本データ（datasets/world/、契約メモ §1）の中身に依存する値。分野固有名詞では
# なく見本データそのものの中身なので、コードに書いてよい（契約メモ §0）。
_DEMO_JAPAN_NAME = "Japan"  # world.csv の schema:name（英語国名）
_DEMO_JAPAN_LABEL_JA = "日本"
_DEMO_COUNTRY_LABEL_JA = "国"
_DEMO_REGION_JA_VALUE = "東アジア・太平洋"
_DEMO_SET_LABEL_JA = "東アジア・太平洋の国"
_DEMO_SET_LIMIT = 20

_SCHEMA_NAME_PREDICATES = ("http://schema.org/name", "https://schema.org/name")


def _bundled_world_snapshot_candidates() -> list[Path]:
    """``.app`` 同梱時、見本 snapshot がこのインタプリタの近くに来る場所。

    ``mcp/src/asterism_mcp/agent_cli.py`` の ``_bundled_oxigraph_candidates`` と
    同じ考え方: ``sys.executable`` の祖先ディレクトリを一定数だけ辿って探す —
    バンドルの正確な深さをハードコードしない。
    """
    exe = Path(sys.executable).resolve()
    return [ancestor / "datasets" / "world" / "snapshot.tar" for ancestor in list(exe.parents)[:6]]


def find_world_snapshot() -> Path | None:
    """見本 snapshot の在り処: repo チェックアウト → 同梱 ``.app`` → 環境変数
    ``ASTERISM_DEMO_SNAPSHOT``（契約メモ §2 の 3 候補、この順）。"""
    repo_relative = Path(__file__).resolve().parents[3] / "datasets" / "world" / "snapshot.tar"
    if repo_relative.is_file():
        return repo_relative
    for candidate in _bundled_world_snapshot_candidates():
        if candidate.is_file():
            return candidate
    override = (os.environ.get(_DEMO_SNAPSHOT_ENV) or "").strip()
    if override:
        path = Path(override).expanduser()
        if path.is_file():
            return path
    return None


async def _find_demo_japan_subject(client: Any, graph_iri: str) -> tuple[str, str, str] | None:
    """見本の 2 主語を組み立てるのに要る 3 つ組
    ``(japan_iri, country_class_iri, region_property_iri)`` を、1 本の SPARQL で
    引く。IRI を直書きしない（契約メモ §2）— 日本の IRI・国クラスの IRI・
    「地域（日本語）」述語の IRI は、すべてこの関数がストアに聞いて答える。
    見つからなければ ``None``。
    """
    names = " ".join(f"<{p}>" for p in _SCHEMA_NAME_PREDICATES)
    query = (
        f"SELECT ?japan ?class ?regionProp WHERE {{ "
        f"GRAPH <{graph_iri}> {{ "
        f"VALUES ?nameProp {{ {names} }} "
        f'?japan ?nameProp "{_DEMO_JAPAN_NAME}" . '
        f"?japan a ?class . "
        f'?japan ?regionProp "{_DEMO_REGION_JA_VALUE}" . '
        f"}} }} LIMIT 1"
    )
    result = await client.sparql_select(query)
    bindings = result.get("results", {}).get("bindings", []) if isinstance(result, dict) else []
    if not bindings:
        return None
    row = bindings[0]
    try:
        return (row["japan"]["value"], row["class"]["value"], row["regionProp"]["value"])
    except (KeyError, TypeError):
        return None


def _demo_subject_items(
    japan_iri: str,
    country_class_iri: str,
    region_property_iri: str,
    *,
    dataset_id: str,
    dataset_label: str,
) -> list[dict[str, Any]]:
    """見本の 2 主語（``ui/src/cards/cardsApi.ts`` の ``SubjectItem`` の形）を
    組み立てる。``thread_id`` は appdata のファイル名（uuid4）— ``SubjectItem.id``
    （IRI/set_id）とは別に持つ規律（契約メモ §5.4）。``dataset_id``/
    ``dataset_label`` は object-cards-ui PR F2 契約メモ §2.1・§3.1: 左レールが
    データセットごとに子を束ねるための紐付け（呼び出し元が :data:`DEMO_DATASET_ID`
    と :func:`asterism.subjects.resolve_dataset_label` で決める——ここでは
    直書きしない）。
    """
    now = datetime.now(UTC).isoformat()
    individual = {
        "kind": "individual",
        "id": japan_iri,
        "label": _DEMO_JAPAN_LABEL_JA,
        "class_label": _DEMO_COUNTRY_LABEL_JA,
        "source": "open",
        "dataset_id": dataset_id,
        "dataset_label": dataset_label,
        "card_count": None,
        "match": None,
        "subject_key": subjects_mod.subject_key_string({"kind": "individual", "iri": japan_iri}),
        "created_at": now,
        "thread_id": str(uuid.uuid4()),
    }
    spec = subjects_mod.normalize_set_spec(
        {
            "class": country_class_iri,
            "where": [
                {
                    "property": region_property_iri,
                    "op": "in",
                    "value": [_DEMO_REGION_JA_VALUE],
                }
            ],
            "order_by": None,
            "limit": _DEMO_SET_LIMIT,
            "source_scope": "open",
        }
    )
    set_id = subjects_mod.set_id_of(spec)
    region_set = {
        "kind": "set",
        "id": set_id,
        "label": _DEMO_SET_LABEL_JA,
        "class_label": _DEMO_COUNTRY_LABEL_JA,
        "source": "open",
        "dataset_id": dataset_id,
        "dataset_label": dataset_label,
        "card_count": None,
        "match": None,
        "subject_key": subjects_mod.subject_key_string(
            {"kind": "set", "set_id": set_id, "spec": spec}
        ),
        "spec": spec,
        "created_at": now,
        "thread_id": str(uuid.uuid4()),
    }
    return [individual, region_set]


async def _seed_demo_subjects(cfg: Settings, client: Any, graph_iri: str) -> None:
    """appdata の ``subjects`` に見本 2 件を書く（best-effort）。日本が見つから
    なければ 2 件とも書かない（契約メモ §2 の逃げ道 — IRI を直書きしない代わり
    に、引けなかったときは書かない）。
    """
    if cfg.appdata_root is None:
        return
    found = await _find_demo_japan_subject(client, graph_iri)
    if found is None:
        logger.warning(
            'seed_demo_dataset: schema:name "Japan" not found in the seeded '
            "graph — skipping the 2 starter subjects"
        )
        return
    dataset_label = subjects_mod.resolve_dataset_label(cfg.registry_root, DEMO_DATASET_ID)
    for item in _demo_subject_items(
        *found, dataset_id=DEMO_DATASET_ID, dataset_label=dataset_label
    ):
        appdata.write_thread(
            cfg.appdata_root,
            item["thread_id"],
            item,
            namespace=_DEMO_SUBJECTS_NAMESPACE,
        )


async def seed_demo_dataset(home: Path, cfg: Settings, client: Any) -> None:
    """種まき（記録の札を開いて :func:`_seed_demo_dataset` を呼ぶ）。同梱の見本は機械の処理で、
    ``rec:origin`` は ``built-in``。"""
    async with record_store.machine_ticket(
        client, records.ENTRY_SEED, origin=records.ORIGIN_BUILT_IN
    ) as ticket:
        await _seed_demo_dataset(home, cfg, client, ticket)


async def _seed_demo_dataset(home: Path, cfg: Settings, client: Any, ticket: RecordTicket) -> None:
    """初回起動で見本データセット「世界の国」を自動で載せる（契約メモ §2）。

    ``asterism-local`` の起動後（oxigraph ready・app 構築後）、ブラウザを開く前に
    一度だけ呼ぶ（``main()``）。条件: 単一ユーザー ∧ registry が空 ∧
    ``home/demo-seeded`` マーカーが無い ∧ ``ASTERISM_DEMO_DATASET`` が ``"0"``
    でない。中身は ``datasets/world/snapshot.tar`` を ``exchange.import_snapshot``
    で取り込み、:func:`_publish_seeded_sample` で公開する（公開・投影 2 つ・
    スターター主語のあと、見本の版の印＝meta.json の ``sample`` を
    :func:`asterism_api.demo_sample.write_seed_stamp` で書き、次の起動の入れ替えが
    1 回目から速い道になるようにする）。

    registry が空でなくても、前回の種まきが取り込みの後・公開の前で止まっていたら
    （:func:`_interrupted_seed` が見本を見つけたら）、取り込みを飛ばして公開の続きから
    やり直す。止まったまま印を書かずに戻ると、次の起動では registry が空でないので
    種まきが動かず、見本が未公開のまま残り続けるため。全体 best-effort — どこで失敗
    しても ``log.warning`` するだけで起動は止めない。
    """
    if not cfg.single_user:
        return
    if (os.environ.get(_DEMO_DATASET_ENV) or "").strip() == "0":
        return
    marker = home / _DEMO_SEED_MARKER
    if marker.is_file():
        return
    resume = any(not m.get("is_shared_vocab") for m in registry.list_datasets(cfg.registry_root))

    snapshot_path = find_world_snapshot()
    if snapshot_path is None:
        if not resume:
            logger.warning("seed_demo_dataset: no bundled world snapshot found — skipping")
        return

    try:
        payload = snapshot_path.read_bytes()
        if resume:
            found = await _interrupted_seed(cfg, client, payload)
            if found is None:
                return
            dataset_id, staged_iri = found
            logger.info(
                "seed_demo_dataset: the previous seed stopped before publishing %s "
                "— resuming from the promote",
                dataset_id,
            )
        else:
            # main.py の POST /api/datasets/import ルートと同じ内部関数（HTTP は
            # 叩かない）。
            from asterism_api.main import _MAX_UPLOAD_BYTES

            imported = await exchange.import_snapshot(
                cfg, client, payload, max_extracted_bytes=_MAX_UPLOAD_BYTES
            )
            dataset_id = imported["dataset_id"]
            staged_iri = imported["staged_graph"]
    except Exception:
        logger.warning(
            "seed_demo_dataset: %s failed (continuing)",
            "checking the interrupted seed" if resume else "snapshot import",
            exc_info=True,
        )
        return

    await _publish_seeded_sample(home, cfg, client, dataset_id, staged_iri, payload, ticket)


# 取り込みが見本に振る版の番号。新しいフォルダでは registry.reserve_data_seq が 1 を
# 返す（exchange.import_snapshot）。これと違えば、取り込みの後に取り込み直しがあった。
_IMPORTED_DATA_SEQ = 1
# 取り込みが meta.json を書いた後に、取り込み済みの印として書き足す欄
# （registry.reserve_data_seq・registry.mark_ingested）。値は個別に確かめる。
_INGEST_KEYS = frozenset(
    {"ingested", "promoted", "graph_iri", "triple_count", "ingested_at", "data_seq"}
)


def _meta_changes_since_import(meta: dict[str, Any], imported_meta: dict[str, Any]) -> list[str]:
    """取り込みの書いた meta.json から変わった欄の名前（足された欄・消えた欄を含む）。

    取り込み済みの印の欄（:data:`_INGEST_KEYS`）と、取り込みの時刻
    （``imported.imported_at``）は比べない。
    """

    def without_time(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: v for k, v in value.items() if k != "imported_at"}
        return value

    changed = set(meta) ^ (set(imported_meta) | _INGEST_KEYS)
    for key, value in imported_meta.items():
        if key in _INGEST_KEYS:
            continue
        if without_time(meta.get(key)) != without_time(value):
            changed.add(key)
    return sorted(changed)


async def _interrupted_seed(cfg: Settings, client: Any, payload: bytes) -> tuple[str, str] | None:
    """前回の種まきが、見本を取り込んだ後・公開する前で止まっていたなら
    ``(dataset_id, staged_iri)``。そうでなければ ``None``。

    利用者が触った見本を勝手に公開しないよう、見本のフォルダが「取り込みが書いた
    まま」のときだけ、止まった種まきの見本とみなす（1 つでも外れたら何もしない）:

    * meta.json が、取り込みの書いたものと同じ（取り込み済みの印の欄と取り込みの
      時刻を除く）。出どころ（``origin``・``imported`` のデータの指紋）が同梱の見本と
      違う・表示名の変更・取り下げなどの印・そのほかどの書き手が欄を書いても外れる
    * 取り込み済み・未公開
    * 取り込みの後に取り込み直していない（版の番号が取り込みの振ったまま・graph も
      その版。失敗した取り込み直しも含む）
    * フォルダのファイルが、取り込みの書いたものとバイトまで同じで、ほかのファイルも
      無い（設計の保存し直しの控え ``history/``・説明の書き換え・つなぐ列や表示名など
      の決めごとのファイルで外れる）
    * ストアの版の graph に、取り込みが数えた数の 3 つ組が残っている（欠けた見本を
      公開しない）
    """
    from asterism_api.main import _MAX_UPLOAD_BYTES

    plan = exchange.snapshot_import_plan(cfg, payload, max_extracted_bytes=_MAX_UPLOAD_BYTES)
    dataset_id = str(plan.manifest["dataset_id"])
    dataset_dir = cfg.registry_root / dataset_id
    try:
        meta = json.loads((dataset_dir / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict):
        return None

    def skip(reason: str) -> None:
        logger.info("seed_demo_dataset: not resuming %s — %s", dataset_id, reason)

    changed = _meta_changes_since_import(meta, plan.meta)
    if changed:
        return skip(f"meta.json differs from what the import wrote ({', '.join(changed)})")
    if meta.get("promoted") or not meta.get("ingested"):
        return skip("not in the imported-but-unpublished state")
    staged_iri = substrate.versioned_graph_iri(dataset_id, _IMPORTED_DATA_SEQ)
    if meta.get("data_seq") != _IMPORTED_DATA_SEQ or meta.get("graph_iri") != staged_iri:
        return skip("ingested again after the import")
    on_disk = {
        path.relative_to(dataset_dir).as_posix()
        for path in dataset_dir.rglob("*")
        if path.is_file()
    } - {"meta.json"}
    if on_disk != set(plan.files) or any(
        (dataset_dir / rel).read_bytes() != blob for rel, blob in plan.files.items()
    ):
        return skip("the files differ from what the import wrote")
    expected = int(meta.get("triple_count") or 0)
    if expected <= 0 or await client.graph_triple_count(staged_iri) != expected:
        logger.warning(
            "seed_demo_dataset: not resuming %s — the imported graph is not in the store "
            "as the import left it",
            dataset_id,
        )
        return None
    return dataset_id, staged_iri


async def _publish_seeded_sample(
    home: Path,
    cfg: Settings,
    client: Any,
    dataset_id: str,
    staged_iri: str,
    payload: bytes,
    ticket: RecordTicket,
) -> None:
    """種まきの後半: 取り込んだ見本を公開し、投影 2 つ・スターター主語・印を書く。

    初回の種まきと、前回の種まきが公開の前で止まったときの続き
    （:func:`_interrupted_seed`）の両方がここを通る。公開で落ちたら印を書かずに
    戻る — 次の起動で、また公開の続きからやり直す。``payload`` は同梱の見本の中身
    （見本の版の印を、取り込んだ版から計算するため）。
    """
    try:
        from asterism_api.main import (
            _project_meta_graph,
            _project_ontology_graph,
            _subjects_of_design,
        )

        # main.py の POST /api/datasets/{id}/promote ルートが呼ぶのと同じ内部
        # 関数、同じ順番（HTTP は叩かない）。促進の副作用のうち、オントロジーの
        # graph の投影と説明の graph の投影は公開の後に呼ぶ（下）— 呼ばないと
        # 見本のことばにストア上の名前が無く「ことば」で英字＋名前未設定に
        # なり、説明も MCP の schema_summary に出ない。クエリツール合成・
        # crosswalk 再構築・togomcp 配信は公開に必須ではないので呼ばない —
        # クエリツールは見本の query_tools.yaml（人が vet 済み、契約メモ §1）を
        # そのまま使う。
        data = registry.load_dataset(cfg.registry_root, dataset_id) or {}
        dataset_key = substrate.canonical_graph_iri(dataset_id)
        alignment = await substrate.alignment_report(client, staged_iri)
        await substrate.promote_to_canonical(client, dataset_key, staged_iri, ticket=ticket)
        triples_promoted = int(data.get("meta", {}).get("triple_count") or 0)
        registry.mark_promoted(
            cfg.registry_root,
            dataset_id,
            triples_promoted=triples_promoted,
            alignment=alignment,
            promoted_at=datetime.now(UTC).isoformat(),
            canonical_graph=dataset_key,
            live_graph=staged_iri,
            published_subjects=_subjects_of_design(data.get("artifacts", {})),
        )
    except Exception:
        logger.warning(
            "seed_demo_dataset: promote failed (continuing)",
            exc_info=True,
        )
        return

    # 公開のルートと同じ投影 2 つ。失敗しても見本の公開は済んでいるので先へ進む。
    artifacts = data.get("artifacts", {})
    design_ok = False
    description_ok = False
    try:
        design_ok = bool(await _project_ontology_graph(client, dataset_id, artifacts))
    except Exception:
        logger.warning(
            "seed_demo_dataset: ontology graph projection failed (continuing)",
            exc_info=True,
        )
    try:
        # 失敗を 0 件に丸めさせない（説明が空のとき、DROP の失敗を「届いた」と書かないため）。
        written = await _project_meta_graph(client, dataset_id, artifacts, raise_on_failure=True)
        # 説明が空なら 0 件が正しい答え（投影は空の graph の DROP になる）。
        description_ok = bool(written) or not (artifacts.get("metadata.ttl") or "").strip()
    except Exception:
        logger.warning(
            "seed_demo_dataset: meta graph projection failed (continuing)",
            exc_info=True,
        )

    # 取り込み・公開・投影が済んだ後に、見本の版の印を書く（refresh と同じ計算）。
    # 新しい環境では、次の起動の入れ替えが 1 回目から速い道になる。
    await demo_sample.write_seed_stamp(
        cfg, dataset_id, payload, design_ok=design_ok, description_ok=description_ok
    )

    try:
        await _seed_demo_subjects(cfg, client, staged_iri)
    except Exception:
        logger.warning(
            "seed_demo_dataset: writing the starter subjects failed (continuing)",
            exc_info=True,
        )

    marker = home / _DEMO_SEED_MARKER
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()


_BACKFILL_ID_RE = re.compile(r"[a-z0-9-]{1,128}")


def _redesigned_after_promote(dataset_dir: Path, meta: dict) -> bool:
    """公開より後に設計を保存し直した記録があるか。

    設計の保存し直し（``registry.update_dataset_artifacts``）は公開済みの印を
    残したまま成果物を上書きし、上書きの前の成果物を ``history/<UTC 時刻>/`` に
    控える。控えが公開の時刻より後にあれば、いまの成果物はまだ公開していない
    下書きなので、それを公開側の graph に投影してはいけない。公開の時刻が
    読めないときも、控えが 1 つでもあれば保存し直しがあったものとみなす（安全側）。
    """
    history = dataset_dir / "history"
    if not history.is_dir():
        return False
    stamps = [c.name[:16] for c in history.iterdir() if c.is_dir()]
    if not stamps:
        return False
    try:
        promoted_at = datetime.fromisoformat(str(meta.get("promoted_at") or ""))
    except ValueError:
        return True
    if promoted_at.tzinfo is None:
        promoted_at = promoted_at.replace(tzinfo=UTC)
    for stamp in stamps:
        try:
            saved_at = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        except ValueError:
            return True
        if saved_at >= promoted_at.replace(microsecond=0):
            return True
    return False


async def backfill_store_projections(cfg: Settings, client: Any) -> None:
    """公開済みなのにストアに名前の graph／説明の graph が無いデータセットを補う。

    種まきが投影を呼ばなかった版で入れた見本など、すでにある環境を直すため、
    起動のたびに呼ぶ。中身は公開のルートと同じ投影なので何度呼んでも同じ結果。
    つながりのハブと、公開より後に設計を保存し直したデータセット
    （:func:`_redesigned_after_promote`。いまの成果物は未公開の下書き）は対象外。
    全体 best-effort — 例外は外へ出さない。
    """
    try:
        from asterism_api.main import _project_meta_graph, _project_ontology_graph

        root = cfg.registry_root
        if not root.is_dir():
            return
        targets: list[str] = []
        for child in sorted(root.iterdir()):
            if not child.is_dir() or not _BACKFILL_ID_RE.fullmatch(child.name):
                continue
            try:
                meta = json.loads((child / "meta.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(meta, dict) or not meta.get("promoted"):
                continue
            if meta.get("is_shared_vocab"):
                continue  # 共有の言葉はデータセットではない（メタ・ontology の投影を作らない）
            canonical = meta.get("canonical_graph")
            if canonical and substrate.is_hub_graph(str(canonical)):
                continue
            if _redesigned_after_promote(child, meta):
                logger.info(
                    "backfill_store_projections: %s was redesigned after publishing "
                    "— not projecting the unpublished design",
                    child.name,
                )
                continue
            targets.append(child.name)
        if not targets:
            return
        onto_have = set(await substrate.ontology_graphs(client))
        meta_have = set(await substrate.meta_graphs(client))
    except Exception:
        logger.warning("backfill_store_projections: listing failed (continuing)", exc_info=True)
        return

    filled = 0
    for dataset_id in targets:
        need_onto = substrate.ontology_graph_iri(dataset_id) not in onto_have
        need_meta = substrate.meta_graph_iri(dataset_id) not in meta_have
        if not (need_onto or need_meta):
            continue
        try:
            data = registry.load_dataset(cfg.registry_root, dataset_id) or {}
        except Exception:
            logger.warning(
                "backfill_store_projections: %s failed (continuing)", dataset_id, exc_info=True
            )
            continue
        artifacts = data.get("artifacts", {})
        # 2 つの投影は別々に試す（片方の失敗で、もう片方を次の起動まで待たせない）。
        # 投影する中身が無い（説明の無い見本など）ときは、起動のたびにここへ来るが、
        # 書き込むのは空の graph の DROP だけで、結果は変わらない。そのときは
        # 「補った」と数えない。
        written = 0
        for need, project in (
            (need_onto, _project_ontology_graph),
            (need_meta, _project_meta_graph),
        ):
            if not need:
                continue
            try:
                # 説明の投影には論文の表の出所（13e）を重ねる登録の場所を渡す
                extra = (
                    {"registry_root": cfg.registry_root} if project is _project_meta_graph else {}
                )
                written += await project(client, dataset_id, artifacts, **extra)
            except Exception:
                logger.warning(
                    "backfill_store_projections: %s failed (continuing)",
                    dataset_id,
                    exc_info=True,
                )
        if written:
            filled += 1
    if filled:
        logger.info("backfill_store_projections: filled %d dataset(s)", filled)


async def run_startup_sample(home: Path, settings: Settings, client: Any) -> None:
    """起動時の見本まわりの処理を、順に 1 回ずつ行う: **種まき → 入れ替え → 補い**。

    それぞれ別の try — どれかが落ちても次へ進み、起動は止めない。
    種まきは初回だけ見本を入れる（:func:`seed_demo_dataset`）。入れ替えは、すでに
    入っている見本のうち利用者が触っていない単位だけを、同梱の新しい版にする
    （:func:`asterism_api.demo_sample.refresh_bundled_sample`）。補いは、公開済みなのに
    ストアに名前／説明の graph が無いものを埋める（:func:`backfill_store_projections`）。
    入れ替えを補いより前に置くのは、補いが古い設計の graph を作ってしまわないように。

    ``main()`` は、これを ``build_local_app`` より前に呼ぶ — MCP の型付きツールは
    ``build_local_app`` の中で registry を読んで 1 回だけ登録されるので、種まき・
    入れ替えの後の registry を読ませるため。
    """
    # 記録: 最初の写し（前から在る物に pre-model）。**どの札よりも先**に行う
    try:
        await record_store.first_copy(client)
    except Exception:
        logger.warning("record first copy failed (continuing)", exc_info=True)
    try:
        await seed_demo_dataset(home, settings, client)
    except Exception:
        logger.warning("seed_demo_dataset: failed (continuing)", exc_info=True)
    try:
        await demo_sample.refresh_bundled_sample(settings, client, find_world_snapshot())
    except Exception:
        logger.warning("refresh_bundled_sample: failed (continuing)", exc_info=True)
    try:
        await backfill_store_projections(settings, client)
    except Exception:
        logger.warning("backfill_store_projections: failed (continuing)", exc_info=True)


# ---------------------------------------------------------------------------
# app assembly + entrypoint


def build_local_app(
    *,
    token: str,
    ui_dist: Path | None,
    settings: Settings | None = None,
    oxigraph_client: OxigraphClient | None = None,
    start_watcher: bool = True,
    demo_agent_url: str | None = None,
    demo_relay_client: httpx.AsyncClient | None = None,
    mcp: bool = True,
    pdf_runtime: PdfRuntime | None = None,
) -> FastAPI:
    """``build_app`` + optional /demo relay + /mcp + SPA mount + token injection.

    Route order matters: ``build_app`` registers the api routes first, the
    ``/demo/*`` relay is included next, the MCP endpoint after that, and the
    static catch-all mount goes last — so ``/api/*``, ``/jobs``, ``/health``,
    ``/describe``, ``/upload/{kind}``, ``/demo/*`` and ``/mcp`` all win over
    the SPA fallback. (Before ``/mcp`` had a route of its own, that fallback
    answered it with the SPA's index.html — a 200 full of HTML, which is why
    the endpoint looked present and was not.)
    """
    from asterism_api.main import Settings, build_app

    if settings is None:
        settings = Settings()  # 書き込みゲート・/mcp の門が build_app と同じ設定を見るため
    app = build_app(settings, oxigraph_client=oxigraph_client, start_watcher=start_watcher)
    if demo_agent_url is not None:
        app.state.demo_agent_url = demo_agent_url  # チャットの「答えて」の行き先
        # 環境変数で build_app がもう中継を付けていたら、二重に付けない
        if not getattr(app.state, "demo_relay_attached", False):
            app.include_router(
                create_demo_relay(
                    demo_agent_url,
                    demo_relay_client,
                    on_usage=getattr(app.state, "record_ask_usage", None),
                )
            )
    if pdf_runtime is not None:
        from asterism_api.pdf_runtime.routes import create_pdf_runtime_router

        assert settings is not None
        app.include_router(create_pdf_runtime_router(pdf_runtime, settings))
    if mcp:
        attach_mcp(app, settings)
    if ui_dist is not None:
        app.mount("/", SpaStaticFiles(directory=str(ui_dist), html=True), name="spa")
    app.add_middleware(LoopbackTokenInjector, token=token)
    # 後から足したものが外側。断った要求にはトークンを足さない。
    app.add_middleware(LoopbackOriginGuard)
    return app


async def _open_when_ready(server: Any, url: str) -> None:
    while not server.started:
        await asyncio.sleep(0.1)
    webbrowser.open(url)


def _serve(app: FastAPI, *, port: int, log_level: str, open_url: str | None) -> None:
    import uvicorn

    # _Server is defined here, not at module scope, because it subclasses
    # uvicorn.Server and uvicorn is only imported lazily inside this function
    # — the rest of this module (CLI arg parsing, env setup) must stay
    # importable without pulling in uvicorn.
    class _Server(uvicorn.Server):
        """``uvicorn.Server`` without the terminal signal re-raise.

        Upstream's ``capture_signals`` (``uvicorn/server.py`` — private, no
        public hook exists for this) installs ``self.handle_exit`` for the
        duration of ``serve()``, then on the way out restores the *original*
        handlers (for SIGTERM that is the default, i.e. terminate-immediately)
        and re-raises the captured signal at itself with ``signal.raise_signal``.
        That re-raise exists so a process killed by SIGTERM also *reports*
        SIGTERM in its exit status — reasonable in isolation, but it kills the
        process before control ever returns to the ``await server.serve()``
        caller, which for local mode is ``main()``'s ``finally`` — the place
        that ``_terminate()``s the Oxigraph / demo-agent children. With the
        re-raise, that ``finally`` never runs and the children are orphaned
        (confirmed in production: v0.22.1, twice, both Oxigraph and
        demo-agent). This process's job is to not leave children behind, not
        to report an accurate signal-based exit status, so the re-raise is
        dropped. Handler installation/removal and ``handle_exit``'s graceful-
        shutdown semantics are copied from upstream unchanged; only a log
        line is added so a future incident shows *why* the process is going
        down instead of only uvicorn's own "Shutting down".
        """

        @contextlib.contextmanager
        def capture_signals(self) -> Iterator[None]:
            # Mirrors uvicorn.Server.capture_signals: signals can only be
            # listened to from the main thread.
            if threading.current_thread() is not threading.main_thread():
                yield
                return

            def _handle_and_log(sig: int, frame: Any) -> None:
                logger.warning(
                    "received %s (signal %d) — shutting down and stopping "
                    "children (pid %d, ppid %d)",
                    signal.Signals(sig).name,
                    sig,
                    os.getpid(),
                    os.getppid(),
                )
                self.handle_exit(sig, frame)

            # uvicorn.server.HANDLED_SIGNALS, not a local copy: this stays in
            # step with whatever signal set upstream decides to handle
            # (SIGINT/SIGTERM today, plus SIGBREAK on Windows).
            original_handlers = {
                sig: signal.signal(sig, _handle_and_log) for sig in uvicorn.server.HANDLED_SIGNALS
            }
            try:
                yield
            finally:
                for sig, handler in original_handlers.items():
                    signal.signal(sig, handler)
            # Deliberately no ``signal.raise_signal`` here — see the class
            # docstring above.

    # timeout_graceful_shutdown: SIGTERM must reach main()'s finally (which
    # terminates the oxigraph / demo-agent children) BEFORE a supervising shell
    # (the desktop app) escalates to SIGKILL — unbounded graceful shutdown can
    # linger on keep-alive connections and orphan the grandchildren. _Server
    # above is what makes that true: without it, uvicorn's own signal handling
    # re-kills the process on the way out and main()'s finally never runs.
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level=log_level,
        timeout_graceful_shutdown=5,
    )
    server = _Server(config)

    async def _run() -> None:
        opener = asyncio.create_task(_open_when_ready(server, open_url)) if open_url else None
        try:
            await server.serve()
        finally:
            if opener is not None and not opener.done():
                opener.cancel()

    asyncio.run(_run())


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="asterism-local",
        description=(
            "Run Asterism locally: loopback-only api + SPA + Oxigraph child "
            "process, data under a per-user directory."
        ),
    )
    parser.add_argument("--port", type=int, default=_DEFAULT_PORT)
    parser.add_argument(
        "--data-dir",
        default=None,
        help="data home (default: ~/Documents/Asterism, or the legacy OS "
        "user-data dir if it already has data; env ASTERISM_LOCAL_HOME)",
    )
    parser.add_argument(
        "--oxigraph-url",
        default=None,
        help="use a running Oxigraph (the inner store) instead of spawning one "
        "(also honored: env ASTERISM_INNER_STORE_URL, then CSV2RDF_OXIGRAPH_URL)",
    )
    parser.add_argument(
        "--outer-store-url",
        default=None,
        help="the outer store (a running Oxigraph) to use with --oxigraph-url "
        "(also honored: env ASTERISM_OUTER_STORE_URL). Without it, no outer store "
        "when the inner store is an external one",
    )
    parser.add_argument(
        "--ui-dist", default=None, help="path to the built SPA (default: repo ui/dist)"
    )
    parser.add_argument(
        "--demo-agent-url",
        default=None,
        help="relay /demo/* to an already-running demo-agent instead of spawning one",
    )
    parser.add_argument(
        "--no-ask",
        action="store_true",
        help="do not spawn the demo-agent child (Ask view degrades)",
    )
    parser.add_argument(
        "--no-mcp",
        action="store_true",
        help="do not serve the MCP endpoint at /mcp",
    )
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--log-level", default="info")
    args = parser.parse_args(argv)

    logging.basicConfig(level=args.log_level.upper(), format="%(asctime)s %(message)s")
    if args.log_level.upper() != "DEBUG":
        # httpx logs one INFO line per request, and the Oxigraph readiness
        # probe (wait_oxigraph_ready) polls it every ~10s for as long as the
        # process runs. In a real backend.log this was 180,621 of 183,451
        # lines (98.5%) — pure liveness-check noise that buried the handful
        # of lines an actual investigation needed (see PR #430/#431). Leave
        # it alone under --log-level debug, where seeing every request is
        # the point.
        logging.getLogger("httpx").setLevel(logging.WARNING)
    # Private-by-default at-rest, same rationale as asterism-api (_main).
    os.umask(0o077)

    home = Path(
        args.data_dir or os.environ.get("ASTERISM_LOCAL_HOME") or default_data_home()
    ).expanduser()
    home.mkdir(parents=True, exist_ok=True)

    # 同じデータの置き場で、アプリのプロセスは 1 つだけ（ADR §17.13）。
    # ストアを開く前・置き場のほかの物（トークン・控え・台帳）を触る前に握る。
    # 握れなければ、殻に分かる終了コードで終わる。
    # 握るのは製品の入口だけ（``build_local_app`` を直に組む検査は握らない）。
    try:
        plock = process_lock.acquire(
            home,
            port=args.port,
            shell_pid=process_lock.shell_pid_from_env(os.environ),
            shell_start=process_lock.shell_start_from_env(os.environ),
        )
    except process_lock.AlreadyRunning:
        logger.error(process_lock.ALREADY_RUNNING_MESSAGE)
        return process_lock.EXIT_ALREADY_RUNNING
    except process_lock.LockUnavailable:
        logger.error(process_lock.LOCK_UNAVAILABLE_MESSAGE, exc_info=True)
        return 1
    try:
        return _run_local(args, home)
    finally:
        plock.release()


def _run_local(args: Any, home: Path) -> int:
    token = (os.environ.get("ASTERISM_API_TOKEN") or "").strip() or ensure_write_token(home)

    oxigraph_url = (
        args.oxigraph_url
        or (os.environ.get("ASTERISM_INNER_STORE_URL") or "").strip()
        or os.environ.get("CSV2RDF_OXIGRAPH_URL")
    )
    # 外側: 外のストアを指す分岐（--oxigraph-url）では子を起こさず、渡された URL があればそれ。
    outer_url: str | None = (
        args.outer_store_url or (os.environ.get("ASTERISM_OUTER_STORE_URL") or "").strip() or None
    )
    outer_net_policy = resolve_outer_net_policy()
    door_policy = resolve_door_policy()
    child: subprocess.Popen[bytes] | None = None
    outer_child: subprocess.Popen[bytes] | None = None
    outer_supervisor: OuterSupervisor | None = None
    if not oxigraph_url:
        binary = find_oxigraph_binary()
        if binary is None:
            logger.error(_NO_OXIGRAPH_MSG)
            return 2
        oxi_port = _free_port()
        oxigraph_url = f"http://127.0.0.1:{oxi_port}"
        oxi_log = home / "logs" / "oxigraph.log"
        # 内側の口には、この起動だけの合言葉を掛ける（loopback の口には、ほかのプログラムも
        # ブラウザで開いたよそのページも届く）。つなぐ側は loopback_auth の表から読んで付ける。
        inner_token = loopback_auth.new_token()
        child = spawn_oxigraph(
            binary, home / "oxigraph_store", oxi_log, oxi_port, access_token=inner_token
        )
        loopback_auth.register(oxigraph_url, inner_token)
        if not wait_oxigraph_ready(oxigraph_url, child):
            _terminate(child)
            loopback_auth.forget(oxigraph_url)
            logger.error("oxigraph did not become ready — see %s", oxi_log)
            return 2
        # 合言葉なしの要求が本当に断られるかを確かめる。製品の形（require）で断られなければ、
        # 内側（未公開の物も入る）を開けたまま動かさない＝起動しない。
        if not store_door_ok(oxigraph_url, door_policy, "inner-store"):
            _terminate(child)
            loopback_auth.forget(oxigraph_url)
            return 2
        logger.info(
            "oxigraph: %s (pid %d, store %s)",
            oxigraph_url,
            child.pid,
            home / "oxigraph_store",
        )
        # 2 つ目の子（外側）。URL が明示されていなければ起こす。起きなければ外側なしで続ける。
        if not outer_url:
            outer_binary = find_outer_oxigraph_binary(binary, outer_net_policy)
            if outer_binary is not None:
                outer_url, outer_child = spawn_outer_store(
                    outer_binary, home, door_policy=door_policy
                )
                if outer_child is not None and outer_url:
                    outer_supervisor = OuterSupervisor(
                        outer_binary, home, outer_url, outer_child, door_policy=door_policy
                    )
                    outer_supervisor.start()

    mcp_url = None if args.no_mcp else f"http://127.0.0.1:{args.port}{MCP_PATH}"
    apply_env_defaults(
        local_env(
            home,
            oxigraph_url,
            token,
            mcp_url=mcp_url,
            outer_url=outer_url,
            outer_net_policy=outer_net_policy,
        ),
        os.environ,
    )

    ui_dist = find_ui_dist(args.ui_dist)
    if ui_dist is None:
        logger.warning(
            "ui/dist not found — running API-only. Build the SPA with: "
            "cd ui && VITE_DEMO_MODE=live VITE_DEMO_AGENT_URL=/ npm run build"
        )

    demo_url: str | None = args.demo_agent_url
    demo_child: subprocess.Popen[bytes] | None = None
    if demo_url is None and not args.no_ask:
        demo_dir = find_demo_agent_dir()
        if demo_dir is None:
            logger.warning("demo-agent/app.py not found — Ask relay disabled")
        elif not ask_dependencies_available():
            logger.warning(
                "Ask needs asterism-mcp-tools + fastmcp — install them with: "
                "uv pip install -e '.[local]' — Ask relay disabled"
            )
        else:
            demo_url, demo_child = start_demo_agent(demo_dir, home, oxigraph_url, door_policy)

    pdf_runtime: PdfRuntime | None = None
    try:
        # Import AFTER the env defaults: asterism_api.main reads
        # ASTERISM_MAX_UPLOAD_BYTES at module import time.
        from asterism_api.main import Settings

        settings = Settings()

        # つないだ先の印（内側／外側）を確かめる。種まきが最初の書き込みなので、その前に。
        # 取り違えていたら何も書かずに止める（子はこの finally で止まる）。
        try:
            asyncio.run(verify_stores(oxigraph_url, outer_url))
        except Exception as exc:
            logger.error("store role check failed — nothing was written: %s", exc)
            return 2

        # PDF を読み取る部品（Docling サイドカー。ADR desktop-pdf-runtime.md）。
        # 入っていれば、サイドカーの起動待ちは別スレッドで行う＝起動を止めない
        # （demo-agent のように起動前に最大 30 秒待つことはしない）。応答したら
        # settings.docling_url に入り、/api/instance の can_convert_pdf が true になる。
        # 入っていない・対応していない・ASTERISM_DOCLING_URL が外から設定されている
        # ときは、何も起こさない。
        # 何があっても asterism-local の起動は止めない: 部品まわりが落ちたら、ログに 1 行書いて
        # 部品の経路は無しにする(PDF は今までどおり「読み取れない」と案内される)。
        try:
            from asterism_api import pdf_runtime as pdf_runtime_mod

            def _set_docling_url(url: str | None) -> None:
                settings.docling_url = url

            pdf_runtime = pdf_runtime_mod.PdfRuntime(
                sidecar_dir=find_docling_sidecar_dir(),
                log_dir=home / "logs",
                external_url=settings.docling_url,
                on_url=_set_docling_url,
            )
            pdf_runtime.startup()
        except Exception as exc:
            logger.warning("pdf-runtime: disabled (%s: %s)", type(exc).__name__, exc)
            pdf_runtime = None

        # 見本まわりの起動時処理（種まき → 入れ替え → 補い）。build_local_app より
        # **前**に呼ぶ: MCP の型付きツールは build_local_app（attach_mcp →
        # build_server）の中で registry を読んで 1 回だけ登録されるので、種まき・
        # 入れ替えの後の registry を読ませるため。前に出せるのは、ここまでに
        # Settings（環境変数の既定を入れた後）と oxigraph が揃っていて、
        # build_local_app が種まきの結果を要らない（app.state.client は ASGI lifespan
        # の startup で初めて生える）から。app がまだ無いので、同じ oxigraph へ向けた
        # 別クライアントを使う。best-effort — 各段は run_startup_sample の中で別の
        # try に入っており、クライアントの生成・破棄まわりの不測の失敗もここで
        # 飲み込む（起動は止めない）。
        async def _run_startup_sample() -> None:
            seed_client = OxigraphClient(OxigraphConfig(base_url=oxigraph_url))
            try:
                await run_startup_sample(home, settings, seed_client)
            finally:
                await seed_client.aclose()

        try:
            asyncio.run(_run_startup_sample())
        except Exception:
            logger.warning("startup sample: setup failed (continuing)", exc_info=True)

        app = build_local_app(
            token=token,
            ui_dist=ui_dist,
            settings=settings,
            demo_agent_url=demo_url,
            mcp=not args.no_mcp,
            pdf_runtime=pdf_runtime,
        )
        url = f"http://127.0.0.1:{args.port}/"
        logger.info("Asterism local: %s (data: %s)", url, home)
        if mcp_url:
            # The literal string a person registers in their AI client.
            logger.info("MCP endpoint: %s", mcp_url)

        _serve(
            app,
            port=args.port,
            log_level=args.log_level,
            open_url=None if args.no_browser else url,
        )
    finally:
        # 止めた子の合言葉は、表にも残さない
        if demo_child is not None:
            _terminate(demo_child)
            if demo_url:
                loopback_auth.forget(demo_url)
        if outer_supervisor is not None:
            outer_supervisor.stop()
        elif outer_child is not None:
            _terminate(outer_child)
            if outer_url:
                loopback_auth.forget(outer_url)
        if child is not None:
            _terminate(child)
            loopback_auth.forget(oxigraph_url)
        # Oxigraph の穏やかな停止を待たせないよう、部品の停止は最後(shutdown は 2 秒ほどで返る)。
        if pdf_runtime is not None:
            try:
                pdf_runtime.shutdown()
            except Exception:
                logger.warning("pdf-runtime: shutdown failed", exc_info=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
