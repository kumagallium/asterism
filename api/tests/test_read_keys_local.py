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
