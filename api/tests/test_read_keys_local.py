# ruff: noqa: E501
"""読み口の鍵: 単一ユーザーの形（デスクトップ・``build_local_app``）。

* loopback からは鍵を打たずに全部の画面の読み口が通る（注入が足す）。
* loopback 以外（ASGI の相手が loopback でない）からは 401。転送のヘッダで判定が緩まない。
* ``/demo/*`` は入口（api の中継）で鍵を確かめる。``demo-agent`` へは鍵を渡さない。
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
from fastapi.routing import APIRoute

from asterism_api import read_keys
from asterism_api.local import build_local_app
from asterism_api.main import Settings
from asterism_api.pdf_runtime import PdfRuntime

TOKEN = "desktop-test-token"
URL = "http://127.0.0.1:8765"
LOOPBACK = ("127.0.0.1", 50001)
LAN = ("192.0.2.77", 50002)


def _store() -> OxigraphClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/query":
            body = {"head": {"vars": []}, "results": {"bindings": []}}
            return httpx.Response(200, json=body, headers={"Content-Type": "application/json"})
        return httpx.Response(204)

    inner = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://test")
    return OxigraphClient(OxigraphConfig(base_url="http://test"), client=inner)


def _settings(tmp: Path) -> Settings:
    s = Settings(
        {
            "CSV2RDF_DROP_ROOT": str(tmp / "csv"),
            "CSV2RDF_RDF_ROOT": str(tmp / "rdf"),
            "CSV2RDF_ERROR_ROOT": str(tmp / "errors"),
            "CSV2RDF_JOBS_LOG": str(tmp / "jobs.jsonl"),
            "CSV2RDF_REGISTRY_ROOT": str(tmp / "registry"),
            "CSV2RDF_OXIGRAPH_URL": "http://test",
            "CSV2RDF_SETTLE_S": "0.0",
            "ASTERISM_SINGLE_USER": "1",
            "ASTERISM_APPDATA_ROOT": str(tmp / "appdata"),
            "ASTERISM_APPEND_WATCHER": "0",
        }
    )
    s.api_token = TOKEN
    return s


class _Demo:
    """demo-agent の代役。届いた要求を控える。"""

    def __init__(self) -> None:
        self.seen: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        return httpx.Response(200, json={"answer": "ok"})


def _app(tmp: Path, demo: _Demo | None = None, *, pdf: bool = False, mcp: bool = False) -> Any:
    kw: dict[str, Any] = {}
    if demo is not None:
        kw["demo_agent_url"] = "http://demo"
        kw["demo_relay_client"] = httpx.AsyncClient(
            transport=httpx.MockTransport(demo.handler), base_url="http://demo"
        )
    if pdf:
        kw["pdf_runtime"] = PdfRuntime(
            root=tmp / "pdf", sidecar_dir=None, log_dir=tmp / "logs", external_url=None
        )
    return build_local_app(
        token=TOKEN,
        ui_dist=None,
        settings=_settings(tmp),
        oxigraph_client=_store(),
        start_watcher=False,
        mcp=mcp,
        **kw,
    )


def _as(app: Any, client: tuple[str, int], method: str, path: str, **kw: Any) -> httpx.Response:
    async def run() -> httpx.Response:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app, client=client)
            async with httpx.AsyncClient(transport=transport, base_url=URL) as c:
                return await c.request(method, path, **kw)

    return asyncio.run(run())


def _sweep(
    app: Any, client: tuple[str, int], routes: list[tuple[str, str]], **kw: Any
) -> dict[tuple[str, str], int]:
    """1 回の lifespan の中で、複数の口を同じ相手として叩く。"""

    async def run() -> dict[tuple[str, str], int]:
        out: dict[tuple[str, str], int] = {}
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app, client=client, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport, base_url=URL) as c:
                for method, route in routes:
                    path = re.sub(r"\{[^}]+\}", "x", route)
                    extra = dict(kw)
                    if method != "GET":
                        extra["content"] = b"{}"
                        extra["headers"] = {
                            "Content-Type": "application/json",
                            **extra.get("headers", {}),
                        }
                    r = await c.request(method, path, **extra)
                    out[(method, route)] = r.status_code
        return out

    return asyncio.run(run())


def _keyed_routes(app: Any) -> list[tuple[str, str]]:
    out = []
    for path, r in read_keys.flatten_routes(app.routes):
        if isinstance(r, APIRoute):
            for m in sorted(r.methods or ()):
                if m in ("HEAD", "OPTIONS"):
                    continue
                if (m, path) not in read_keys.KEYLESS_ROUTES:
                    out.append((m, path))
    return out


def test_local_surface_contains_the_local_only_allowlist_entries(tmp_path: Path) -> None:
    demo = _Demo()
    app = _app(tmp_path, demo, pdf=True, mcp=True)
    have = {
        (m, p)
        for p, r in read_keys.flatten_routes(app.routes)
        if isinstance(r, APIRoute)
        for m in (r.methods or ())
    }
    assert ("GET", "/api/pdf-runtime") in have  # 失敗時に log_path（絶対パス）を返す＝鍵が要る
    assert ("GET", "/api/pdf-runtime") not in read_keys.KEYLESS_ROUTES
    # ルートでない入口は、理由つきの一覧に在る物だけ
    extra = [
        p
        for p, r in read_keys.flatten_routes(app.routes)
        if not isinstance(r, APIRoute) and p not in read_keys.KEYLESS_NON_API
    ]
    assert not extra, extra
    # 中継の 4 つ（GET/POST × /demo/{path}）も鍵が要る側に在る
    assert ("GET", "/demo/{path:path}") in _keyed_routes(app)
    assert ("POST", "/demo/{path:path}") in _keyed_routes(app)


def test_loopback_reads_every_keyed_route_without_typing_a_key(tmp_path: Path) -> None:
    app = _app(tmp_path, _Demo(), pdf=True)
    routes = _keyed_routes(app)
    got = _sweep(app, LOOPBACK, routes)
    refused = {k: v for k, v in got.items() if v == 401}
    assert not refused, refused  # 注入が鍵を足すので、401 は 1 本も無い


def test_non_loopback_is_refused_on_every_keyed_route(tmp_path: Path) -> None:
    app = _app(tmp_path, _Demo(), pdf=True)
    routes = _keyed_routes(app)
    got = _sweep(app, LAN, routes)
    ok = {k: v for k, v in got.items() if v != 401}
    assert not ok, ok


@pytest.mark.parametrize(
    "headers",
    [
        {"X-Forwarded-For": "127.0.0.1"},
        {"X-Forwarded-For": "127.0.0.1, 10.0.0.1"},
        {"X-Real-IP": "127.0.0.1"},
        {"Forwarded": "for=127.0.0.1"},
        {"X-Forwarded-Host": "127.0.0.1", "X-Forwarded-Proto": "http"},
        {"Authorization": "Bearer nope", "X-Asterism-Token": "nope"},
    ],
)
def test_forwarding_headers_do_not_loosen_the_decision(
    tmp_path: Path, headers: dict[str, str]
) -> None:
    app = _app(tmp_path, _Demo(), pdf=True)
    for path in ("/api/sky", "/api/datasets", "/jobs", "/api/themes"):
        r = _as(app, LAN, "GET", path, headers=headers)
        assert r.status_code == 401, (path, headers)


def test_the_real_server_ignores_forwarded_headers_from_other_peers() -> None:
    """uvicorn の ``--proxy-headers`` は、信頼する相手（127.0.0.1）からの転送ヘッダだけで相手を
    書き換える。書き換わる向きは「loopback → 別の相手」だけで、loopback を名乗らせる向きは無い。"""
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    seen: list[Any] = []

    async def inner(scope: Any, receive: Any, send: Any) -> None:
        seen.append(scope["client"])

    mw = ProxyHeadersMiddleware(inner, trusted_hosts="127.0.0.1")

    async def go(client: tuple[str, int]) -> None:
        scope = {
            "type": "http",
            "client": client,
            "headers": [(b"x-forwarded-for", b"127.0.0.1")],
        }
        await mw(scope, None, None)  # type: ignore[arg-type]

    asyncio.run(go(LAN))  # 信頼しない相手: 書き換わらない
    asyncio.run(go(("127.0.0.1", 1)))  # 信頼する相手: 名乗られた先（ここでは 127.0.0.1）
    assert seen[0] == LAN
    from asterism_api.local import _is_loopback

    assert not _is_loopback(seen[0])


# --------------------------------------------------------------------------- /demo


def test_demo_relay_checks_the_key_at_the_door_and_never_forwards_it(tmp_path: Path) -> None:
    demo = _Demo()
    app = _app(tmp_path, demo)
    # 4 つの口（Ask・要約・出所・SPARQL）が、鍵なし（loopback 以外）で 401・demo-agent に届かない
    for method, path in (
        ("POST", "/demo/ask"),
        ("GET", "/demo/schema"),
        ("GET", "/demo/provenance"),
        ("POST", "/demo/sparql"),
        ("POST", "/demo/summarize"),
    ):
        r = _as(app, LAN, method, path, content=b"{}" if method == "POST" else None)
        assert r.status_code == 401, (method, path)
    assert demo.seen == [], "鍵なしの要求が demo-agent に届いた"
    # 鍵つき（loopback 以外の相手が正しい鍵を持つ）は通る。鍵は demo-agent へ渡さない
    r = _as(
        app,
        LAN,
        "POST",
        "/demo/ask",
        content=b'{"question":"q"}',
        headers={"X-Asterism-Token": "x"},
    )
    assert r.status_code == 401  # 注入は loopback だけ。LAN の相手は自分で鍵を持たない限り通らない
    assert demo.seen == []
    # loopback は注入で通り、鍵はちゃんと落ちる
    r = _as(app, LOOPBACK, "POST", "/demo/ask", content=b'{"question":"q"}')
    assert r.status_code == 200
    assert len(demo.seen) == 1
    assert "x-asterism-token" not in demo.seen[0].headers
    assert "authorization" not in demo.seen[0].headers


def test_demo_relay_in_the_server_form_via_env(tmp_path: Path) -> None:
    """サーバの形（build_app）: ``ASTERISM_DEMO_RELAY_URL`` があれば中継が付き、入口で鍵を確かめる。"""
    from fastapi.testclient import TestClient

    from asterism_api.main import build_app

    s = _settings(tmp_path)
    s.demo_relay_url = "http://demo-agent:8090"
    app = build_app(s, oxigraph_client=_store(), start_watcher=False)
    with TestClient(app) as c:
        # 鍵なし: 401（中継の先へ届く前に断る。届けば 502 になる）
        assert c.post("/demo/ask", json={"question": "q"}).status_code == 401
        assert c.get("/demo/schema").status_code == 401
        # 鍵つき: 門を越えて中継へ（先は届かないので 502）
        r = c.post("/demo/ask", json={"question": "q"}, headers={"X-Asterism-Token": TOKEN})
        assert r.status_code == 502


def test_pdf_runtime_state_needs_the_key_but_loopback_reads_it(tmp_path: Path) -> None:
    app = _app(tmp_path, pdf=True)
    assert _as(app, LAN, "GET", "/api/pdf-runtime").status_code == 401
    assert _as(app, LOOPBACK, "GET", "/api/pdf-runtime").status_code == 200


# --------------------------------------------------------------------------- loopback の判定（LAN 側の相手の種類）

LAN_PEERS = [
    ("192.0.2.77", 5),
    ("192.168.1.20", 5),
    ("10.0.0.9", 5),
    ("172.16.4.3", 5),
    ("fe80::1", 5),  # IPv6 のリンクローカル
    ("fd00::5", 5),
    ("::ffff:192.168.1.20", 5),
]


@pytest.mark.parametrize("peer", LAN_PEERS, ids=[p[0] for p in LAN_PEERS])
def test_lan_peers_are_not_loopback_and_get_no_key(tmp_path: Path, peer: tuple[str, int]) -> None:
    from asterism_api.loopback import is_loopback_client

    assert not is_loopback_client(peer)
    app = _app(tmp_path, pdf=True)
    assert _as(app, peer, "GET", "/api/sky").status_code == 401  # 鍵は足されない
    assert _as(app, peer, "GET", "/health").status_code == 200  # 鍵なしで残す口は答える


@pytest.mark.parametrize("peer", [("127.0.0.1", 1), ("127.0.0.2", 1), ("::1", 1)])
def test_loopback_peers_are_loopback(peer: tuple[str, int]) -> None:
    from asterism_api.loopback import is_loopback_client

    assert is_loopback_client(peer)
    assert not is_loopback_client(None)
    assert not is_loopback_client(("not-an-ip", 1))


# --------------------------------------------------------------------------- /mcp の入口（デスクトップは loopback だけ）

_MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def _mcp_rpc(method: str, params: dict[str, Any] | None = None, rid: int = 1) -> dict[str, Any]:
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
    if params is not None:
        body["params"] = params
    return body


def test_desktop_mcp_refuses_anyone_who_is_not_loopback_with_a_loopback_host(
    tmp_path: Path,
) -> None:
    """0.0.0.0 で bind して LAN の IP から届く形（local_wide）を、コードで断る。"""
    app = _app(tmp_path, mcp=True)
    init = _mcp_rpc(
        "initialize",
        {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "1"},
        },
    )
    calls = [
        init,
        _mcp_rpc("tools/list", rid=2),
        _mcp_rpc("tools/call", {"name": "list_metrics", "arguments": {}}, rid=3),
    ]
    for peer in LAN_PEERS:
        for call in calls:
            for host in ("127.0.0.1:8765", "192.168.1.5:8765"):
                for path in ("/mcp", "/mcp/"):

                    async def go(peer=peer, call=call, host=host, path=path):  # type: ignore[no-untyped-def]
                        async with app.router.lifespan_context(app):
                            tr = httpx.ASGITransport(app=app, client=peer)
                            async with httpx.AsyncClient(
                                transport=tr, base_url=f"http://{host}"
                            ) as c:
                                return await c.post(
                                    path, headers={**_MCP_HEADERS, "Host": host}, json=call
                                )

                    r = asyncio.run(go())
                    assert r.status_code == 403, (peer, call["method"], host, path, r.status_code)
    # 鍵を持っていても、デスクトップの /mcp は LAN から通さない
    r = _as(
        app, LAN, "POST", "/mcp", headers={**_MCP_HEADERS, "X-Asterism-Token": TOKEN}, json=init
    )
    assert r.status_code == 403
    # loopback の相手でも、Host が loopback の名前でなければ断る（DNS リバインディング）
    r = _as(
        app, LOOPBACK, "POST", "/mcp", headers={**_MCP_HEADERS, "Host": "evil.example"}, json=init
    )
    assert r.status_code == 403
    # loopback かつ Host が loopback なら通る（今までどおり）
    r = _as(app, LOOPBACK, "POST", "/mcp", headers=_MCP_HEADERS, json=init)
    assert r.status_code == 200, r.text


def test_server_form_mcp_needs_the_key(tmp_path: Path) -> None:
    """サーバの形（単一ユーザーでない）で /mcp が付いていれば、鍵が要る。"""
    from asterism_api.main import build_app
    from asterism_api.mcp_mount import attach_mcp

    s = _settings(tmp_path)
    s.single_user = False
    app = build_app(s, oxigraph_client=_store(), start_watcher=False)
    assert attach_mcp(app, s)
    init = _mcp_rpc(
        "initialize",
        {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "1"},
        },
    )
    assert _as(app, LAN, "POST", "/mcp", headers=_MCP_HEADERS, json=init).status_code == 401
    assert (
        _as(
            app, LAN, "POST", "/mcp", headers={**_MCP_HEADERS, "X-Asterism-Token": "no"}, json=init
        ).status_code
        == 401
    )
    ok = _as(
        app, LAN, "POST", "/mcp", headers={**_MCP_HEADERS, "X-Asterism-Token": TOKEN}, json=init
    )
    assert ok.status_code == 200, ok.text


# --------------------------------------------------------------------------- 空の鍵（環境変数）


def test_an_empty_key_in_the_environment_is_treated_as_unset() -> None:
    from asterism_api.local import apply_env_defaults

    for empty in ("", "   ", "\t"):
        env = {"ASTERISM_API_TOKEN": empty}
        apply_env_defaults({"ASTERISM_API_TOKEN": "generated"}, env)
        assert env["ASTERISM_API_TOKEN"] == "generated"
    env = {"ASTERISM_API_TOKEN": "mine"}
    apply_env_defaults({"ASTERISM_API_TOKEN": "generated", "ASTERISM_X": "y"}, env)
    assert env == {"ASTERISM_API_TOKEN": "mine", "ASTERISM_X": "y"}  # 利用者の値が勝つ


def test_settings_a_user_emptied_on_purpose_stay_empty() -> None:
    """鍵のほかは、空にして無効にした設定が反転しない（前の動き）。"""
    from asterism_api.local import apply_env_defaults

    env = {
        "ASTERISM_ALLOW_PRIVATE_LLM_BASE": "",
        "ASTERISM_SINGLE_USER": "",
        "ASTERISM_EXPOSE_RAW_SPARQL": " ",
    }
    apply_env_defaults(
        {
            "ASTERISM_ALLOW_PRIVATE_LLM_BASE": "1",
            "ASTERISM_SINGLE_USER": "1",
            "ASTERISM_EXPOSE_RAW_SPARQL": "1",
            "ASTERISM_APPDATA_ROOT": "/x",
        },
        env,
    )
    assert env["ASTERISM_ALLOW_PRIVATE_LLM_BASE"] == ""
    assert env["ASTERISM_SINGLE_USER"] == ""
    assert env["ASTERISM_EXPOSE_RAW_SPARQL"] == " "
    assert env["ASTERISM_APPDATA_ROOT"] == "/x"  # 無い物は入る


# --------------------------------------------------------------------------- /demo の中継のパス


@pytest.mark.parametrize(
    "raw",
    [
        "/demo/%2e%2e/health",
        "/demo/%2E%2E/health",
        "/demo/..%2fhealth",
        "/demo/a%2fb",
        "/demo/a%5cb",
        "/demo/a//b",
        "/demo/%252e%252e/health",
        "/demo/a%00b",
    ],
)
def test_demo_relay_never_sends_a_path_that_leaves_demo(tmp_path: Path, raw: str) -> None:
    demo = _Demo()
    app = _app(tmp_path, demo)

    async def go() -> httpx.Response:
        async with app.router.lifespan_context(app):
            tr = httpx.ASGITransport(app=app, client=LOOPBACK)
            async with httpx.AsyncClient(transport=tr, base_url=URL) as c:
                return await c.get(raw)

    r = asyncio.run(go())
    assert r.status_code == 400, (raw, r.status_code)
    assert demo.seen == [], "上流へ送られた"


def test_demo_relay_still_passes_normal_paths(tmp_path: Path) -> None:
    demo = _Demo()
    app = _app(tmp_path, demo)
    r = _as(app, LOOPBACK, "GET", "/demo/provenance", params={"iri": "https://example.org/a"})
    assert r.status_code == 200
    assert demo.seen[0].url.path == "/demo/provenance"
    from asterism_api.demo_relay import _safe_relay_path

    assert _safe_relay_path("ask", b"/demo/ask")
    assert not _safe_relay_path("..", b"/demo/..")
    assert not _safe_relay_path(
        "./ask", b"/demo/./ask"
    )  # httpx は ./ を畳むので、ここでは単体で確かめる


# --------------------------------------------------------------------------- /mcp の門の単体（Host）


def test_mcp_door_refuses_a_loopback_peer_with_a_non_loopback_host() -> None:
    """門の単体: 相手は loopback・Host は loopback でない → 403（DNS リバインディング）。"""
    from types import SimpleNamespace

    from asterism_api.mcp_mount import _McpDoor

    reached: list[int] = []

    async def inner(scope: Any, receive: Any, send: Any) -> None:
        reached.append(1)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    door = _McpDoor(inner, lambda: SimpleNamespace(single_user=True, api_token="k"))

    async def call(client: tuple[str, int], host: str) -> int:
        status: list[int] = []

        async def send(msg: dict[str, Any]) -> None:
            if msg["type"] == "http.response.start":
                status.append(msg["status"])

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/mcp",
            "client": client,
            "headers": [(b"host", host.encode())],
        }
        await door(scope, receive, send)
        return status[0]

    for host in (
        "evil.example",
        "evil.example:80",
        "127.0.0.1.evil.example",
        "192.168.1.5:8765",
        "",
    ):
        assert asyncio.run(call(("127.0.0.1", 1), host)) == 403, host
    assert not reached
    assert asyncio.run(call(("127.0.0.1", 1), "127.0.0.1:8765")) == 200
    assert asyncio.run(call(("::1", 1), "[::1]:8765")) == 200
    assert asyncio.run(call(("192.168.1.5", 1), "127.0.0.1:8765")) == 403


def test_a_router_included_twice_is_keyless_only_if_every_path_is_allowlisted(
    tmp_path: Path,
) -> None:
    """同じルーターを接頭辞つき・なしで 2 回 include しても、表が上書きされない。"""
    from fastapi import APIRouter
    from fastapi.testclient import TestClient

    from asterism_api.main import build_app

    for order in ("prefixed-last", "prefixed-first"):
        app = build_app(_settings(tmp_path / order), oxigraph_client=_store(), start_watcher=False)
        rt = APIRouter()

        @rt.get("/api/instance")
        def inst() -> dict[str, int]:
            return {"x": 1}

        if order == "prefixed-last":
            app.include_router(rt)
            app.include_router(rt, prefix="/x")
        else:
            app.include_router(rt, prefix="/x")
            app.include_router(rt)
        with TestClient(app) as c:
            assert c.get("/x/api/instance").status_code == 401, order
            assert c.get("/api/instance").status_code == 200  # 本物の /api/instance は鍵なしのまま
            assert c.get("/x/api/instance", headers={"X-Asterism-Token": TOKEN}).status_code == 200
