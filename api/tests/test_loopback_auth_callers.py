# ruff: noqa: E501, RUF001
"""起こした子の口へつなぐ側（呼び手）が、合言葉の付け方を必ず決めている事を固定する。

子の口（内側・外側のストア、Ask の子、PDF の子）は、合言葉の無い要求を断る。だから、子へ届く
通信の呼び出しが 1 つでも合言葉を付け忘れると、その道だけが動かなくなる。通しの試験は全部の道を
通れない（AI の返事が要る道がある）ので、ソースの全部の ``httpx`` の呼び出しを構文木で見て、
次のどちらかである事を確かめる。

* 合言葉を付ける（``auth=loopback_auth.BearerAuth()``）。そのときは、**プロキシを通さず直に**
  つなぐ指定も対で持つ（クライアントは ``mounts=loopback_auth.DIRECT_MOUNTS``、1 回だけの
  ``httpx.get``／``post`` は ``trust_env=False``）。
* 付けない理由が下の一覧に書いてある（宛先が、起こした子ではない）。

新しい通信の呼び出しを足すと、この検査が「どちらか」を決めさせる。
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import http.server
import socket
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from asterism import documents, loopback_auth, outer_netcheck
from asterism.oxigraph_client import OxigraphClient, OxigraphConfig

from asterism_api import chat_turns, local

ROOT = Path(__file__).resolve().parents[2]

#: 見る範囲（実行時に動く Python の全部。試験・スクリプトは見ない）
SOURCES: tuple[str, ...] = (
    "api/src",
    "ingest/src",
    "mcp/src",
    "step0/src",
    "demo-agent/app.py",
    "infra/docling-sidecar/app.py",
)

#: クライアントを作る呼び出し（``mounts`` を取る）
_CLIENTS = frozenset({"AsyncClient", "Client"})
#: 1 回だけの呼び出し（``mounts`` を取らないので ``trust_env=False``）
_ONE_SHOT = frozenset({"get", "post", "put", "patch", "delete", "head", "options", "request", "stream"})

#: 合言葉を付けない呼び出し（ファイル, 囲む関数）→ 理由。宛先が「起こした子」ではない物だけ。
#: 見分ける単位は関数まで（ここに載っている関数に通信の呼び出しを足しても、この検査は気づかない。
#: 足すときは、その宛先にも同じ理由が当てはまるかを見る）。
NO_TOKEN: dict[tuple[str, str], str] = {
    ("api/src/asterism_api/chat_attach.py", "make_http"): "自分のアプリを ASGI で呼ぶ（通信しない）",
    ("api/src/asterism_api/mcp_write_tools.py", "_inbox_client"): (
        "自分のアプリを ASGI で呼ぶ（通信しない）"
    ),
    ("api/src/asterism_api/main.py", "build_app.desktop_update_check"): (
        "外の更新の知らせを読む（起こした子ではない）"
    ),
    ("ingest/src/asterism/store_outer.py", "HttpDoorTransport.__init__"): (
        "読み取り専用の窓口（アプリの …/outer・compose の中継）へ問う。起こした子ではない"
    ),
    ("ingest/src/asterism/loopback_auth.py", "door_state"): (
        "合言葉を付けない要求が断られるかを確かめる（付けないのが目的）"
    ),
}


@pytest.fixture(autouse=True)
def _empty_table(monkeypatch: pytest.MonkeyPatch) -> None:
    """合言葉の表を、試験ごとに空にする。"""
    monkeypatch.setattr(loopback_auth, "_TOKENS", {})


# -- ソースの全部の呼び出しを見る ----------------------------------------------------------------


def _files() -> list[Path]:
    out: list[Path] = []
    for rel in SOURCES:
        path = ROOT / rel
        out.extend(sorted(path.rglob("*.py")) if path.is_dir() else [path])
    return out


class _Calls(ast.NodeVisitor):
    """``httpx.<名前>(…)`` の呼び出しを、囲む関数の名前つきで集める。"""

    def __init__(self) -> None:
        self.scope: list[str] = []
        self.found: list[tuple[str, int, ast.Call]] = []

    def _scoped(self, node: ast.AST) -> None:
        self.scope.append(getattr(node, "name", "?"))
        self.generic_visit(node)
        self.scope.pop()

    visit_FunctionDef = _scoped
    visit_AsyncFunctionDef = _scoped
    visit_ClassDef = _scoped

    def visit_Call(self, node: ast.Call) -> None:
        fn = node.func
        if (
            isinstance(fn, ast.Attribute)
            and isinstance(fn.value, ast.Name)
            and fn.value.id == "httpx"
            and fn.attr in _CLIENTS | _ONE_SHOT
        ):
            self.found.append((".".join(self.scope) or "<module>", node.lineno, node))
        self.generic_visit(node)


def _httpx_calls() -> list[tuple[str, str, int, ast.Call]]:
    out = []
    for path in _files():
        visitor = _Calls()
        visitor.visit(ast.parse(path.read_text(encoding="utf-8")))
        rel = path.relative_to(ROOT).as_posix()
        out.extend((rel, scope, line, call) for scope, line, call in visitor.found)
    return out


def _is_loopback_attr(node: ast.AST | None, name: str) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == name
        and isinstance(node.value, ast.Name)
        and node.value.id == "loopback_auth"
    )


def _keyword(call: ast.Call, name: str) -> ast.AST | None:
    return next((k.value for k in call.keywords if k.arg == name), None)


def _carries_token(call: ast.Call) -> bool:
    auth = _keyword(call, "auth")
    return isinstance(auth, ast.Call) and _is_loopback_attr(auth.func, "BearerAuth")


def test_every_http_call_either_carries_the_token_or_says_why_not() -> None:
    calls = _httpx_calls()
    assert len(calls) >= 15  # 検査が空を見ていない
    undecided = [
        f"{rel}:{line} ({scope})"
        for rel, scope, line, call in calls
        if not _carries_token(call) and (rel, scope) not in NO_TOKEN
    ]
    assert undecided == [], (
        "合言葉の付け方を決めていない通信の呼び出し。起こした子（ストア・Ask の子・PDF の子）へ"
        "届きうるなら auth=loopback_auth.BearerAuth() を付け、届かないなら NO_TOKEN に理由を書く: "
        f"{undecided}"
    )


def test_a_call_that_carries_the_token_never_goes_through_a_proxy() -> None:
    carrying = [(rel, line, call) for rel, _scope, line, call in _httpx_calls() if _carries_token(call)]
    assert len(carrying) >= 10
    bad = []
    for rel, line, call in carrying:
        assert isinstance(call.func, ast.Attribute)
        if call.func.attr in _CLIENTS:
            ok = _is_loopback_attr(_keyword(call, "mounts"), "DIRECT_MOUNTS")
        else:
            trust = _keyword(call, "trust_env")
            ok = isinstance(trust, ast.Constant) and trust.value is False
        if not ok:
            bad.append(f"{rel}:{line}")
    assert bad == [], (
        "合言葉を付けるのに、プロキシを通さない指定が無い呼び出し（クライアントは "
        f"mounts=loopback_auth.DIRECT_MOUNTS、1 回だけの呼び出しは trust_env=False）: {bad}"
    )


def test_the_no_token_list_has_no_stale_entry() -> None:
    seen = {(rel, scope) for rel, scope, _line, call in _httpx_calls() if not _carries_token(call)}
    stale = sorted(set(NO_TOKEN) - seen)
    assert stale == [], f"NO_TOKEN に、もう無い呼び出しが残っている: {stale}"
    assert all(reason.strip() for reason in NO_TOKEN.values())


def test_the_sources_reach_http_only_through_httpx() -> None:
    """上の検査が見落とす道（別の部品・別名での取り込み）が無い事。"""
    other = {"requests", "aiohttp", "urllib3", "urllib.request", "http.client", "websockets"}
    bad: list[str] = []
    raw_sockets: set[str] = set()
    for path in _files():
        rel = path.relative_to(ROOT).as_posix()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in other:
                        bad.append(f"{rel}:{node.lineno} import {alias.name}")
                    if alias.name == "httpx" and alias.asname not in (None, "httpx"):
                        bad.append(f"{rel}:{node.lineno} httpx を別名で取り込んでいる")
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if module in other or module.split(".")[0] in {"requests", "aiohttp", "urllib3"}:
                    bad.append(f"{rel}:{node.lineno} from {module}")
                if module == "httpx" and any(a.name in _CLIENTS | _ONE_SHOT for a in node.names):
                    bad.append(f"{rel}:{node.lineno} httpx の呼び出しを名前で取り込んでいる")
                if module == "urllib" and any(a.name == "request" for a in node.names):
                    bad.append(f"{rel}:{node.lineno} from urllib import request")
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "open_connection"
            ):
                raw_sockets.add(rel)
    assert bad == [], f"httpx のほかの道で通信している: {bad}"
    # 手書きの要求は 1 か所だけ（外へつなげないかの確かめ。合言葉は headers_for で付ける）
    assert raw_sockets == {"ingest/src/asterism/outer_netcheck.py"}
    netcheck = (ROOT / "ingest/src/asterism/outer_netcheck.py").read_text(encoding="utf-8")
    assert "loopback_auth.headers_for(" in netcheck


def test_direct_mounts_cover_the_loopback_names_and_nothing_else() -> None:
    assert dict(loopback_auth.DIRECT_MOUNTS) == {
        "all://127.0.0.1": None,
        "all://localhost": None,
        "all://[::1]": None,
    }


# -- チャットの「答えて」の道 --------------------------------------------------------------------


def _ask(url: str, seen: list[httpx.Request]) -> dict[str, Any]:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"answer": "ok", "citations": [], "notes": []})

    return asyncio.run(
        chat_turns.ask_remote(
            url,
            "q",
            [],
            {"X-LLM-Provider": "none"},
            transport=httpx.MockTransport(handler),
        )
    )


def test_chat_ask_sends_the_token_to_the_registered_child() -> None:
    token = loopback_auth.new_token()
    url = "http://127.0.0.1:18090"
    loopback_auth.register(url, token)
    seen: list[httpx.Request] = []
    assert _ask(url, seen)["ok"] is True
    assert [r.headers.get("authorization") for r in seen] == [f"Bearer {token}"]
    assert seen[0].url.path == "/demo/ask"


def test_chat_ask_sends_no_token_to_a_child_it_did_not_start() -> None:
    """サーバの形（compose の中の demo-agent）・別の番号には、何も付かない。"""
    loopback_auth.register("http://127.0.0.1:18090", loopback_auth.new_token())
    for url in ("http://demo-agent:8090", "http://127.0.0.1:18091", "http://localhost:18090"):
        seen: list[httpx.Request] = []
        assert _ask(url, seen)["ok"] is True
        assert "authorization" not in seen[0].headers


# -- プロキシの設定がある環境 ----------------------------------------------------------------------


class _Recorder(http.server.BaseHTTPRequestHandler):
    """何にでも 200 を返し、受けた ``Authorization`` を控える小さな相手。"""

    seen: list[str | None]

    def _answer(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        type(self).seen.append(self.headers.get("Authorization"))
        body = b'{"head":{},"boolean":false}'
        self.send_response(200)
        self.send_header("Content-Type", "application/sparql-results+json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _answer
    do_POST = _answer

    def log_message(self, *_args: object) -> None:  # 試験の出力を汚さない
        pass


@pytest.fixture
def child_behind_a_proxy_setting(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[str, list[str | None]]]:
    """loopback で待つ相手と、「誰も待っていないプロキシ」を指す環境。

    プロキシへ回った要求は届かない（つながらない）ので、相手に届いた＝直につないだ、と分かる。
    """
    handler = type("Recorder", (_Recorder,), {"seen": []})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        dead = sock.getsockname()[1]
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{dead}")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    try:
        yield f"http://127.0.0.1:{server.server_port}", handler.seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


class _Running:
    """起きている子の代わり（``poll()`` が None）。"""

    def poll(self) -> None:
        return None


def test_the_proxy_setting_really_captures_loopback_by_default(
    child_behind_a_proxy_setting: tuple[str, list[str | None]],
) -> None:
    """下の 2 つの試験が空振りでない事（何も指定しない要求は、プロキシへ回って届かない）。"""
    url, seen = child_behind_a_proxy_setting
    with pytest.raises(httpx.HTTPError):
        httpx.get(url + "/health", timeout=2.0)
    assert seen == []


def test_store_client_reaches_the_child_directly_and_the_token_arrives(
    child_behind_a_proxy_setting: tuple[str, list[str | None]],
) -> None:
    url, seen = child_behind_a_proxy_setting
    token = loopback_auth.new_token()
    loopback_auth.register(url, token)

    async def ping() -> bool:
        async with OxigraphClient(OxigraphConfig(base_url=url)) as client:
            return await client.ping()

    assert asyncio.run(ping()) is True
    assert seen == [f"Bearer {token}"]


def test_startup_waits_reach_the_child_directly_and_the_token_arrives(
    child_behind_a_proxy_setting: tuple[str, list[str | None]],
) -> None:
    url, seen = child_behind_a_proxy_setting
    token = loopback_auth.new_token()
    loopback_auth.register(url, token)
    assert local.wait_oxigraph_ready(url, _Running(), timeout_s=5.0) is True  # type: ignore[arg-type]
    assert local.wait_demo_agent_ready(url, _Running(), timeout_s=5.0) is True  # type: ignore[arg-type]
    assert seen == [f"Bearer {token}", f"Bearer {token}"]


def test_pdf_request_reaches_the_child_directly_and_the_token_arrives(
    child_behind_a_proxy_setting: tuple[str, list[str | None]],
) -> None:
    """PDF の子へ送る道。見るのは届き方だけ（変換の結果には頼らない）。プロキシへ回れば、記録は空のまま。"""
    url, seen = child_behind_a_proxy_setting
    token = loopback_auth.new_token()
    loopback_auth.register(url, token)
    with contextlib.suppress(documents.ConversionError):
        documents.convert_pdf_to_jats(b"%PDF-1.7 test", sidecar_url=url, timeout=5.0)
    assert seen == [f"Bearer {token}"]


def test_pdf_request_sends_no_token_to_a_sidecar_it_did_not_start(
    child_behind_a_proxy_setting: tuple[str, list[str | None]],
) -> None:
    """外のサーバの形（``ASTERISM_DOCLING_URL``）＝登録の無い宛先には、何も付かない。"""
    url, seen = child_behind_a_proxy_setting
    loopback_auth.register("http://127.0.0.1:1", loopback_auth.new_token())
    with contextlib.suppress(documents.ConversionError):
        documents.convert_pdf_to_jats(b"%PDF-1.7 test", sidecar_url=url, timeout=5.0)
    assert seen == [None]


@pytest.mark.parametrize("registered", [True, False])
def test_the_raw_connection_of_the_net_check_carries_the_token_only_when_registered(
    child_behind_a_proxy_setting: tuple[str, list[str | None]], registered: bool
) -> None:
    """外への道の確かめが持ち続ける生の接続（httpx を通らない）にも、登録が在る宛先にだけ付く。"""
    url, seen = child_behind_a_proxy_setting
    token = loopback_auth.new_token()
    loopback_auth.register(url if registered else "http://127.0.0.1:1", token)

    async def go() -> None:
        sentinel = await outer_netcheck._Sentinel.open(url)
        assert sentinel is not None
        sentinel.close()

    asyncio.run(go())
    assert seen == [f"Bearer {token}" if registered else None]
