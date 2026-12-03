"""Local mode (``asterism-local``) — ADR ``local-first-distribution.md``.

Covers the pieces local mode adds AROUND the untouched api:

* loopback token injection (the in-process caddy ``header_up`` equivalent):
  replace semantics, loopback-only, end-to-end through ``require_write_auth``;
* the cross-site guard in front of it: non-loopback Host names (DNS
  rebinding) and cross-origin writes are refused, the window / same-URL
  browser / Origin-less clients (curl, MCP) still pass;
* SPA serving with the caddy split (``/assets/*`` real 404s for the
  stale-chunk self-heal; index.html fallback with no-cache; api routes never
  shadowed);
* user-data env defaults + 0600 write token;
* oxigraph binary discovery failure is a clear, non-crashing exit.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
from fastapi.testclient import TestClient

from asterism_api.local import (
    LoopbackOriginGuard,
    LoopbackTokenInjector,
    build_local_app,
    default_data_home,
    ensure_write_token,
    find_demo_agent_dir,
    find_oxigraph_binary,
    find_ui_dist,
    legacy_data_home,
    local_env,
    main,
    spawn_outer_store,
    spawn_oxigraph,
    wait_oxigraph_ready,
)
from asterism_api.main import Settings

_TEST_TOKEN = "local-test-token"
# 窓・ブラウザがこのサーバを開くときの URL。門（LoopbackOriginGuard）はループバック名の
# Host しか通さないので、TestClient 既定の ``testserver`` ではなくこれを使う。
_LOCAL_URL = "http://127.0.0.1:8765"


def _settings(tmp: Path) -> Settings:
    env = {
        "CSV2RDF_DROP_ROOT": str(tmp / "csv"),
        "CSV2RDF_RDF_ROOT": str(tmp / "rdf"),
        "CSV2RDF_ERROR_ROOT": str(tmp / "errors"),
        "CSV2RDF_JOBS_LOG": str(tmp / "jobs.jsonl"),
        "CSV2RDF_REGISTRY_ROOT": str(tmp / "registry"),
        "CSV2RDF_OXIGRAPH_URL": "http://test",
        "CSV2RDF_SETTLE_S": "0.0",
    }
    s = Settings(env)
    # Local mode enables the raw-SPARQL relay (single-user box); the tests use
    # POST /api/sparql as the token-gated probe route.
    s.expose_raw_sparql = True
    s.api_token = _TEST_TOKEN
    return s


def _fake_oxigraph() -> OxigraphClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/query":
            body = {"head": {"vars": []}, "results": {"bindings": []}}
            return httpx.Response(
                200, content=json.dumps(body), headers={"Content-Type": "application/json"}
            )
        return httpx.Response(204)

    inner = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    )
    return OxigraphClient(OxigraphConfig(base_url="http://test"), client=inner)


def _make_dist(tmp: Path) -> Path:
    dist = tmp / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html>asterism-local-spa</html>", encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log(1)", encoding="utf-8")
    (dist / "favicon.svg").write_text("<svg/>", encoding="utf-8")
    return dist


def _request_as(
    app: object, client_addr: tuple[str, int], method: str, path: str, **kwargs: object
) -> httpx.Response:
    """Drive the app with a chosen ASGI client address (lifespan included).

    ``TestClient`` hardcodes ``client=("testclient", 50000)``, which is not a
    loopback IP — the injector must NOT fire for it. To exercise the loopback
    branch the test needs control over the client address, which
    ``httpx.ASGITransport`` provides.
    """

    async def _run() -> httpx.Response:
        async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
            transport = httpx.ASGITransport(app=app, client=client_addr)  # type: ignore[arg-type]
            async with httpx.AsyncClient(
                transport=transport, base_url=_LOCAL_URL
            ) as client:
                return await client.request(method, path, **kwargs)  # type: ignore[arg-type]

    return asyncio.run(_run())


# ---------------------------------------------------------------------------
# token injection


def test_injector_adds_token_and_strips_client_auth() -> None:
    captured: dict[str, list[tuple[bytes, bytes]]] = {}

    async def inner(scope, receive, send) -> None:  # type: ignore[no-untyped-def]
        captured["headers"] = list(scope["headers"])

    mw = LoopbackTokenInjector(inner, "tok")
    scope = {
        "type": "http",
        "client": ("127.0.0.1", 1234),
        "headers": [(b"authorization", b"Bearer stray"), (b"accept", b"*/*")],
    }
    asyncio.run(mw(scope, None, None))  # type: ignore[arg-type]
    assert (b"x-asterism-token", b"tok") in captured["headers"]
    assert not any(k == b"authorization" for k, _ in captured["headers"])
    assert (b"accept", b"*/*") in captured["headers"]


def test_injector_ignores_non_loopback_clients() -> None:
    captured: dict[str, list[tuple[bytes, bytes]]] = {}

    async def inner(scope, receive, send) -> None:  # type: ignore[no-untyped-def]
        captured["headers"] = list(scope["headers"])

    mw = LoopbackTokenInjector(inner, "tok")
    for client in (("10.0.0.5", 1), ("testclient", 2), None):
        scope = {"type": "http", "client": client, "headers": [(b"accept", b"*/*")]}
        asyncio.run(mw(scope, None, None))  # type: ignore[arg-type]
        assert captured["headers"] == [(b"accept", b"*/*")]


def test_loopback_request_passes_write_auth_without_pasting_token(
    tmp_path: Path,
) -> None:
    app = build_local_app(
        token=_TEST_TOKEN,
        ui_dist=None,
        settings=_settings(tmp_path),
        oxigraph_client=_fake_oxigraph(),
        start_watcher=False,
    )
    r = _request_as(
        app,
        ("127.0.0.1", 4321),
        "POST",
        "/api/sparql",
        json={"query": "SELECT * WHERE { ?s ?p ?o } LIMIT 1"},
    )
    # 鍵は通る。外側のストアが無い（このテストでは起こしていない）ので、答えは 503「準備中」
    assert r.status_code == 503, r.text
    # A stray wrong Bearer header is replaced, not trusted (caddy semantics).
    r = _request_as(
        app,
        ("127.0.0.1", 4321),
        "POST",
        "/api/sparql",
        json={"query": "SELECT * WHERE { ?s ?p ?o } LIMIT 1"},
        headers={"Authorization": "Bearer wrong"},
    )
    assert r.status_code == 503, r.text


# ---------------------------------------------------------------------------
# cross-site guard（よそのページ・DNS リバインディングからの要求を断る）


def _guard_call(scope_extra: dict[str, object], headers: dict[str, str]) -> tuple[bool, list]:
    """門に 1 回通し、(内側が呼ばれたか, 門が送ったメッセージ) を返す。"""
    called: list[bool] = []
    sent: list[dict[str, object]] = []

    async def inner(scope, receive, send) -> None:  # type: ignore[no-untyped-def]
        called.append(True)

    async def receive() -> dict[str, object]:
        return {"type": "websocket.connect"}

    async def send(message: dict[str, object]) -> None:
        sent.append(message)

    scope: dict[str, object] = {
        "type": "http",
        "method": "POST",
        "path": "/api/staging",
        "client": ("127.0.0.1", 1234),
        "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()],
        **scope_extra,
    }
    # 値が None のキーは外す（WebSocket の scope には method が無い）。
    scope = {k: v for k, v in scope.items() if v is not None}
    asyncio.run(LoopbackOriginGuard(inner)(scope, receive, send))  # type: ignore[arg-type]
    return bool(called), sent


@pytest.mark.parametrize(
    "host",
    [
        "rebind.example:8765",  # DNS リバインディング: よその名前が 127.0.0.1 を指す
        "127.0.0.1.rebind.example:8765",
        "evil@127.0.0.1:8765",
        "rebind.localhost:8765",
        "0.0.0.0:8765",  # よそのページが 0.0.0.0 経由で手元のサーバに届く経路
        "",
    ],
)
@pytest.mark.parametrize("method", ["GET", "POST"])
def test_guard_refuses_non_loopback_host_names(host: str, method: str) -> None:
    # リバインディングでは Origin も同じ名前＝同一オリジンに見えるので、Host で止める。
    origin = {"Origin": f"http://{host}"} if host else {}
    called, sent = _guard_call({"method": method}, {"Host": host, **origin})
    assert not called
    assert sent[0]["status"] == 403


@pytest.mark.parametrize(
    "host", ["127.0.0.1:8765", "localhost:8765", "[::1]:8765", "LOCALHOST:57245"]
)
def test_guard_passes_same_origin_writes_on_loopback_names(host: str) -> None:
    # 窓（Tauri）・同じ URL を開いたブラウザ。localhost で開いた場合も同じ。
    called, _ = _guard_call({}, {"Host": host, "Origin": f"http://{host.lower()}"})
    assert called
    called, _ = _guard_call({}, {"Host": host, "Sec-Fetch-Site": "same-origin"})
    assert called


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://evil.example"},
        {"Origin": "http://localhost:18900"},  # 同じ機械の別のサイト
        {"Origin": "http://127.0.0.1:18900"},  # 同じ名前でも別のポート＝別オリジン
        {"Origin": "http://localhost:8765"},  # 127.0.0.1 で開いたサーバに対して別の名前
        {"Origin": "null"},  # sandbox iframe・file:// など
        {"Origin": "https://127.0.0.1:8765"},  # ローカルモードは http しか話さない
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
    ],
)
def test_guard_refuses_cross_origin_writes(headers: dict[str, str]) -> None:
    called, sent = _guard_call({}, {"Host": "127.0.0.1:8765", **headers})
    assert not called
    assert sent[0]["status"] == 403


def test_guard_passes_writes_without_browser_headers() -> None:
    # curl・MCP クライアント・demo-agent の子は Origin も Sec-Fetch-Site も付けない。
    called, _ = _guard_call({}, {"Host": "127.0.0.1:8765"})
    assert called
    # 利用者がアドレス欄から直接開いたもの（none）も通す。
    called, _ = _guard_call({}, {"Host": "127.0.0.1:8765", "Sec-Fetch-Site": "none"})
    assert called


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
def test_guard_leaves_safe_methods_from_other_sites_alone(method: str) -> None:
    # よそのサイトからのリンク・<img>・プリフライト。読めない／状態を変えないので通す。
    called, _ = _guard_call(
        {"method": method}, {"Host": "127.0.0.1:8765", "Origin": "https://evil.example"}
    )
    assert called


def test_guard_closes_cross_origin_websockets() -> None:
    # WebSocket はブラウザが CORS をかけないので、メソッドに関係なく出どころを見る。
    # 実際の scope と同じく method を持たせない（POST 扱いで断られたのでは検証にならない）。
    ws = {"type": "websocket", "path": "/ws", "method": None}
    called, sent = _guard_call(ws, {"Host": "127.0.0.1:8765", "Origin": "https://evil.example"})
    assert not called
    assert sent[0]["type"] == "websocket.close"
    assert sent[0]["code"] == 1008
    called, _ = _guard_call(ws, {"Host": "127.0.0.1:8765", "Origin": _LOCAL_URL})
    assert called
    called, _ = _guard_call(ws, {"Host": "127.0.0.1:8765"})
    assert called


def test_guard_sits_outside_the_token_injection(tmp_path: Path) -> None:
    # 後から足した middleware が外側。断った要求にはトークンが足されない並び。
    app = build_local_app(
        token=_TEST_TOKEN,
        ui_dist=None,
        settings=_settings(tmp_path),
        oxigraph_client=_fake_oxigraph(),
        start_watcher=False,
    )
    order = [m.cls for m in app.user_middleware]  # type: ignore[attr-defined]
    assert order.index(LoopbackOriginGuard) < order.index(LoopbackTokenInjector)


def test_cross_site_upload_is_refused_end_to_end(tmp_path: Path) -> None:
    """2026-10-05 の再現（別サイトの no-cors multipart POST が取り込みを置けた）の回帰。"""
    settings = _settings(tmp_path)
    app = build_local_app(
        token=_TEST_TOKEN,
        ui_dist=None,
        settings=settings,
        oxigraph_client=_fake_oxigraph(),
        start_watcher=False,
    )
    files = {"files": ("evil.csv", b"a,b\n1,2\n", "text/csv")}
    staging_root = settings.registry_root / "_staging"

    r = _request_as(
        app,
        ("127.0.0.1", 4321),
        "POST",
        "/api/staging",
        files=files,
        headers={"Origin": "http://localhost:18900", "Sec-Fetch-Site": "cross-site"},
    )
    assert r.status_code == 403
    assert r.json()["detail"] == "ほかのサイトからの書き込みは受け付けません。"
    assert not staging_root.exists() or not any(staging_root.iterdir())

    # 同じページ（窓・同じ URL のブラウザ）からは今までどおり置ける。
    r = _request_as(
        app,
        ("127.0.0.1", 4321),
        "POST",
        "/api/staging",
        files=files,
        headers={"Origin": _LOCAL_URL, "Sec-Fetch-Site": "same-origin"},
    )
    assert r.status_code == 200, r.text
    assert any(staging_root.iterdir())


def test_rebinding_host_cannot_read_token_gated_routes(tmp_path: Path) -> None:
    """リバインディングでは応答も読めるので、トークンの要る読み取りも Host で止める。"""
    app = build_local_app(
        token=_TEST_TOKEN,
        ui_dist=None,
        settings=_settings(tmp_path),
        oxigraph_client=_fake_oxigraph(),
        start_watcher=False,
    )
    query = {"query": "SELECT * WHERE { ?s ?p ?o } LIMIT 1"}
    r = _request_as(
        app,
        ("127.0.0.1", 4321),
        "POST",
        "/api/sparql",
        json=query,
        headers={"Host": "rebind.example:8765", "Origin": "http://rebind.example:8765"},
    )
    assert r.status_code == 403
    r = _request_as(
        app, ("127.0.0.1", 4321), "GET", "/health", headers={"Host": "rebind.example:8765"}
    )
    assert r.status_code == 403


def test_non_loopback_request_is_still_token_gated(tmp_path: Path) -> None:
    app = build_local_app(
        token=_TEST_TOKEN,
        ui_dist=None,
        settings=_settings(tmp_path),
        oxigraph_client=_fake_oxigraph(),
        start_watcher=False,
    )
    r = _request_as(
        app,
        ("10.0.0.5", 4321),
        "POST",
        "/api/sparql",
        json={"query": "SELECT * WHERE { ?s ?p ?o } LIMIT 1"},
    )
    assert r.status_code == 401


# ---------------------------------------------------------------------------
# SPA serving


def test_spa_serving_replicates_caddy_split(tmp_path: Path) -> None:
    dist = _make_dist(tmp_path)
    app = build_local_app(
        token=_TEST_TOKEN,
        ui_dist=dist,
        settings=_settings(tmp_path),
        oxigraph_client=_fake_oxigraph(),
        start_watcher=False,
    )
    with TestClient(app, base_url=_LOCAL_URL) as client:
        # index at /
        r = client.get("/")
        assert r.status_code == 200
        assert "asterism-local-spa" in r.text
        assert r.headers.get("cache-control") == "no-cache"
        # real asset
        assert client.get("/assets/app.js").status_code == 200
        # missing chunk stays a REAL 404 (vite:preloadError self-heal)
        assert client.get("/assets/missing-chunk.js").status_code == 404
        # any other path falls back to index.html (hash-routed SPA)
        r = client.get("/some/typoed/path")
        assert r.status_code == 200
        assert "asterism-local-spa" in r.text
        assert r.headers.get("cache-control") == "no-cache"
        # api routes are not shadowed by the mount
        r = client.get("/health")
        assert r.status_code == 200
        assert r.json()["status"] == "ok"
        # 鍵の要る読み口（TestClient の相手は loopback でなく鍵は足されない）
        assert client.get("/jobs").status_code == 401
        assert client.get("/jobs", headers={"X-Asterism-Token": _TEST_TOKEN}).status_code == 200


def test_api_only_mode_keeps_api_routes(tmp_path: Path) -> None:
    app = build_local_app(
        token=_TEST_TOKEN,
        ui_dist=None,
        settings=_settings(tmp_path),
        oxigraph_client=_fake_oxigraph(),
        start_watcher=False,
    )
    with TestClient(app, base_url=_LOCAL_URL) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/").status_code == 404


# ---------------------------------------------------------------------------
# data home, env defaults, token file


def test_local_env_points_everything_under_home(tmp_path: Path) -> None:
    home = tmp_path / "home"
    env = local_env(home, "http://127.0.0.1:17878", "tok")
    sources = home / "sources"
    assert env["CSV2RDF_DROP_ROOT"] == str(sources / "csv")
    assert env["CSV2RDF_RDF_ROOT"] == str(sources / "rdf")
    assert env["CSV2RDF_ERROR_ROOT"] == str(sources / "errors")
    assert env["CSV2RDF_JOBS_LOG"] == str(sources / "jobs.jsonl")
    assert env["CSV2RDF_REGISTRY_ROOT"] == str(sources / "registry")
    assert env["CSV2RDF_OXIGRAPH_URL"] == "http://127.0.0.1:17878"
    assert env["ASTERISM_API_TOKEN"] == "tok"
    assert env["ASTERISM_EXPOSE_RAW_SPARQL"] == "1"
    assert env["ASTERISM_ALLOW_PRIVATE_LLM_BASE"] == "1"


def test_write_token_is_minted_once_and_private(tmp_path: Path) -> None:
    home = tmp_path / "home"
    first = ensure_write_token(home)
    second = ensure_write_token(home)
    assert first == second
    assert len(first) >= 32
    mode = stat.S_IMODE(os.stat(home / "write_token").st_mode)
    assert mode == 0o600


def test_default_data_home_is_user_scoped() -> None:
    home = default_data_home()
    assert Path.home() in home.parents


def test_default_data_home_prefers_documents_for_fresh_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    home = default_data_home()
    assert home == tmp_path / "Documents" / "Asterism"
    # No side effects: calling the function does not create the directory.
    assert not home.exists()


def test_default_data_home_keeps_legacy_when_populated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("APPDATA", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    legacy = legacy_data_home()
    legacy.mkdir(parents=True)
    (legacy / "write_token").write_text("token\n", encoding="utf-8")

    home = default_data_home()

    assert home == legacy


def test_default_data_home_ignores_empty_legacy_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("APPDATA", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    legacy = legacy_data_home()
    legacy.mkdir(parents=True)  # exists, but empty

    home = default_data_home()

    assert home == tmp_path / "Documents" / "Asterism"


def test_default_data_home_has_no_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    default_data_home()
    assert list(tmp_path.iterdir()) == []


def test_find_ui_dist_requires_index(tmp_path: Path) -> None:
    assert find_ui_dist(str(tmp_path / "nope")) is None
    dist = _make_dist(tmp_path)
    assert find_ui_dist(str(dist)) == dist


# ---------------------------------------------------------------------------
# /demo relay (Ask)


def _relay_app(tmp_path: Path, handler) -> object:  # type: ignore[no-untyped-def]
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://demo"
    )
    return build_local_app(
        token=_TEST_TOKEN,
        ui_dist=None,
        settings=_settings(tmp_path),
        oxigraph_client=_fake_oxigraph(),
        start_watcher=False,
        demo_agent_url="http://demo",
        demo_relay_client=client,
    )


def test_demo_relay_forwards_ask_headers_but_never_the_write_token(
    tmp_path: Path,
) -> None:
    seen: dict[str, httpx.Request] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["req"] = request
        return httpx.Response(200, json={"answer": "ok", "citations": []})

    app = _relay_app(tmp_path, handler)
    r = _request_as(
        app,
        ("127.0.0.1", 999),
        "POST",
        "/demo/ask",
        json={"question": "ZT top3?"},
        headers={"X-API-Key": "sk-local", "X-LLM-Provider": "openai-compatible"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["answer"] == "ok"
    fwd = seen["req"]
    assert fwd.url.path == "/demo/ask"
    assert fwd.headers["x-api-key"] == "sk-local"
    assert fwd.headers["x-llm-provider"] == "openai-compatible"
    # The loopback injector added X-Asterism-Token to the inbound request;
    # the relay must NOT leak the write token to the child.
    assert "x-asterism-token" not in fwd.headers
    assert json.loads(fwd.content)["question"] == "ZT top3?"


def test_demo_relay_sends_the_answer_ai_as_plain_headers(tmp_path: Path) -> None:
    # design §21: Ask は答える AI。X-LLM-Answer-* を X-LLM-* に畳み、作る AI の組は送らない
    seen: dict[str, httpx.Request] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["req"] = request
        return httpx.Response(200, json={"answer": "ok", "citations": []})

    app = _relay_app(tmp_path, handler)
    r = _request_as(
        app,
        ("127.0.0.1", 999),
        "POST",
        "/demo/ask",
        json={"question": "q"},
        headers={
            "X-API-Key": "sk-make", "X-LLM-Provider": "anthropic", "X-LLM-Model": "big",
            "X-LLM-Answer-Provider": "openai-compatible", "X-LLM-Answer-Model": "small",
            "X-LLM-Answer-Key": "sk-answer",
        },
    )  # fmt: skip
    assert r.status_code == 200, r.text
    fwd = seen["req"].headers
    assert fwd["x-api-key"] == "sk-answer" and fwd["x-llm-provider"] == "openai-compatible"
    assert fwd["x-llm-model"] == "small"
    assert not any(k.startswith("x-llm-answer") for k in fwd)


def test_demo_relay_passes_query_params_and_status(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("iri") == "https://x/1":
            return httpx.Response(200, json={"iri": "https://x/1", "chain": []})
        return httpx.Response(404, json={"error": "nope"})

    app = _relay_app(tmp_path, handler)
    r = _request_as(
        app, ("127.0.0.1", 9), "GET", "/demo/provenance?iri=https://x/1"
    )
    assert r.status_code == 200
    r = _request_as(app, ("127.0.0.1", 9), "GET", "/demo/provenance?iri=other")
    assert r.status_code == 404


def test_demo_relay_unreachable_child_is_502(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    app = _relay_app(tmp_path, handler)
    r = _request_as(app, ("127.0.0.1", 9), "GET", "/demo/schema")
    assert r.status_code == 502
    assert "unreachable" in r.json()["error"]


def test_no_relay_when_ask_disabled(tmp_path: Path) -> None:
    app = build_local_app(
        token=_TEST_TOKEN,
        ui_dist=None,
        settings=_settings(tmp_path),
        oxigraph_client=_fake_oxigraph(),
        start_watcher=False,
    )
    with TestClient(app, base_url=_LOCAL_URL) as client:
        assert client.get("/demo/schema").status_code == 404


def test_find_demo_agent_dir_in_checkout() -> None:
    found = find_demo_agent_dir()
    assert found is not None
    assert (found / "app.py").is_file()


def test_find_demo_agent_dir_env_override_wins_and_never_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundled = tmp_path / "bundle-demo"
    bundled.mkdir()
    (bundled / "app.py").write_text("app = None\n", encoding="utf-8")
    monkeypatch.setenv("ASTERISM_DEMO_AGENT_DIR", str(bundled))
    assert find_demo_agent_dir() == bundled
    # A wrong explicit location must NOT silently fall back to the checkout.
    monkeypatch.setenv("ASTERISM_DEMO_AGENT_DIR", str(tmp_path / "missing"))
    assert find_demo_agent_dir() is None


# ---------------------------------------------------------------------------
# oxigraph discovery


def test_missing_oxigraph_binary_is_a_clear_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CSV2RDF_OXIGRAPH_URL", raising=False)
    monkeypatch.delenv("ASTERISM_OXIGRAPH_BIN", raising=False)
    monkeypatch.setattr("asterism_api.local.shutil.which", lambda _name: None)
    assert find_oxigraph_binary() is None
    prev_umask = os.umask(0o022)
    try:
        rc = main(["--data-dir", str(tmp_path / "home"), "--no-browser"])
    finally:
        os.umask(prev_umask)
    assert rc == 2


def test_default_log_level_quiets_httpx(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """httpx's per-request INFO line (the Oxigraph liveness probe, every
    ~10s) was 98.5% of a real backend.log (180,621 of 183,451 lines) and
    buried the handful of lines an actual investigation needed. Default
    runs must drop it to WARNING; ``--log-level debug`` must not touch it.
    """
    monkeypatch.delenv("CSV2RDF_OXIGRAPH_URL", raising=False)
    monkeypatch.delenv("ASTERISM_OXIGRAPH_BIN", raising=False)
    monkeypatch.setattr("asterism_api.local.shutil.which", lambda _name: None)
    httpx_logger = logging.getLogger("httpx")
    prev_level = httpx_logger.level
    try:
        httpx_logger.setLevel(logging.NOTSET)
        rc = main(["--data-dir", str(tmp_path / "home"), "--no-browser"])
        assert rc == 2
        assert httpx_logger.level == logging.WARNING
    finally:
        httpx_logger.setLevel(prev_level)


def test_debug_log_level_leaves_httpx_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CSV2RDF_OXIGRAPH_URL", raising=False)
    monkeypatch.delenv("ASTERISM_OXIGRAPH_BIN", raising=False)
    monkeypatch.setattr("asterism_api.local.shutil.which", lambda _name: None)
    httpx_logger = logging.getLogger("httpx")
    prev_level = httpx_logger.level
    try:
        httpx_logger.setLevel(logging.NOTSET)
        rc = main(
            [
                "--data-dir",
                str(tmp_path / "home"),
                "--no-browser",
                "--log-level",
                "debug",
            ]
        )
        assert rc == 2
        assert httpx_logger.level == logging.NOTSET
    finally:
        httpx_logger.setLevel(prev_level)


def test_oxigraph_binary_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = tmp_path / "oxigraph-bin"
    fake.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setenv("ASTERISM_OXIGRAPH_BIN", str(fake))
    assert find_oxigraph_binary() == str(fake)


# ---------------------------------------------------------------------------
# SIGTERM must not orphan children (real subprocess — this is a regression
# test for a bug that only exists in uvicorn's actual signal handling, so a
# mock/TestClient run cannot see it: see _Server in asterism_api.local).

_HAS_PS = shutil.which("ps") is not None


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_health(url: str, process: subprocess.Popen[bytes], timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if process.poll() is not None:
            return False
        try:
            if httpx.get(url, timeout=2.0).status_code == 200:
                return True
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    return False


def _descendant_pids(parent_pid: int) -> set[int]:
    """Every live pid whose ppid is ``parent_pid`` (``ps`` — no new dependency;
    ``psutil`` is not in the api's dependencies)."""
    out = subprocess.run(
        ["ps", "-eo", "pid=,ppid="], capture_output=True, text=True, check=True
    ).stdout
    children = set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        pid, ppid = parts
        if ppid.isdigit() and int(ppid) == parent_pid and pid.isdigit():
            children.add(int(pid))
    return children


@pytest.mark.skipif(
    find_oxigraph_binary() is None, reason="no oxigraph binary (ASTERISM_OXIGRAPH_BIN / PATH)"
)
@pytest.mark.skipif(not _HAS_PS, reason="no `ps` on this platform")
def test_sigterm_does_not_orphan_children(tmp_path: Path) -> None:
    """Reproduces the production incident (v0.22.1, Oxigraph + demo-agent left
    running as pid 1 orphans): start ``asterism-local`` for real, SIGTERM the
    parent, and require that every child it spawned (at least Oxigraph) is
    also gone — not just the parent."""
    port = _free_port()
    home = tmp_path / "home"
    env = dict(os.environ)
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "asterism_api.local",
            "--port",
            str(port),
            "--data-dir",
            str(home),
            "--no-browser",
            "--log-level",
            "warning",
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        ready = _wait_for_health(f"http://127.0.0.1:{port}/health", proc, timeout_s=30.0)
        if not ready:
            output = proc.stdout.read().decode("utf-8", "replace") if proc.stdout else ""
            pytest.fail(f"asterism-local did not become ready:\n{output}")

        children_before = _descendant_pids(proc.pid)
        assert children_before, (
            "no children detected under the asterism-local process — the test "
            "cannot exercise the orphan bug (expected at least the Oxigraph child)"
        )

        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=10.0)
        except subprocess.TimeoutExpired:
            output = proc.stdout.read().decode("utf-8", "replace") if proc.stdout else ""
            proc.kill()
            proc.wait(timeout=5.0)
            pytest.fail(f"asterism-local did not exit within 10s of SIGTERM:\n{output}")

        # Give the OS a moment to reap; then NONE of the children spawned
        # before SIGTERM may still be alive (as themselves, or reparented to
        # pid 1 — either way they are still descendants of nothing we own).
        deadline = time.monotonic() + 5.0
        survivors = children_before
        while time.monotonic() < deadline:
            survivors = {
                pid
                for pid in children_before
                if subprocess.run(
                    ["ps", "-p", str(pid)], capture_output=True
                ).returncode
                == 0
            }
            if not survivors:
                break
            time.sleep(0.2)
        assert not survivors, f"orphaned child pid(s) after SIGTERM: {survivors}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
        if proc.stdout:
            proc.stdout.close()


def test_local_env_carries_the_mcp_endpoint(tmp_path: Path) -> None:
    """The settings screen reads this back through /api/appdata/info."""
    home = tmp_path / "home"
    url = "http://127.0.0.1:8801/mcp"
    assert local_env(home, "http://x", "tok", mcp_url=url)["ASTERISM_MCP_URL"] == url
    # --no-mcp: absent, not empty — Settings must see "no endpoint here".
    assert "ASTERISM_MCP_URL" not in local_env(home, "http://x", "tok")
    # 外の部品（stdio の MCP）へ渡す URL は戸口。内側・外側のストアの更新の口ではない
    env = local_env(home, "http://x", "tok", mcp_url=url, outer_url="http://127.0.0.1:9")
    assert env["ASTERISM_OUTER_DOOR_URL"] == url.rsplit("/mcp", 1)[0] + "/outer"
    assert "127.0.0.1:9" not in env["ASTERISM_OUTER_DOOR_URL"]
    assert "ASTERISM_OUTER_DOOR_URL" not in local_env(home, "http://x", "tok")


# ---------------------------------------------------------------------------
# 2 つのストア（内側・外側）: 子が 2 つ起きる・2 つとも止まる・今のフォルダが内側になる

_STORE_ROLE_ASK = (
    "ASK { GRAPH <https://kumagallium.github.io/asterism/graph/store-role> "
    '{ ?s <https://kumagallium.github.io/asterism/vocab#storeRole> "%s" } }'
)
_has_oxigraph = pytest.mark.skipif(
    find_oxigraph_binary() is None, reason="no oxigraph binary (ASTERISM_OXIGRAPH_BIN / PATH)"
)


def test_local_env_carries_both_store_urls(tmp_path: Path) -> None:
    home = tmp_path / "home"
    env = local_env(home, "http://127.0.0.1:1", "tok", outer_url="http://127.0.0.1:2")
    assert env["ASTERISM_INNER_STORE_URL"] == "http://127.0.0.1:1"
    assert env["CSV2RDF_OXIGRAPH_URL"] == "http://127.0.0.1:1"  # 今までの名前も内側
    assert env["ASTERISM_OUTER_STORE_URL"] == "http://127.0.0.1:2"
    # 外側が起きていないときは、入れない（外側なし）
    assert "ASTERISM_OUTER_STORE_URL" not in local_env(home, "http://127.0.0.1:1", "tok")


def test_outer_store_that_cannot_start_is_a_warning_not_a_failure(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # すぐ終わるコマンドを「oxigraph」として渡す＝2 つ目が起きない
    caplog.set_level(logging.WARNING)
    url, child = spawn_outer_store("/usr/bin/false", tmp_path / "home")
    assert (url, child) == (None, None)
    assert any("outer store" in r.message for r in caplog.records)


def _query_ask(url: str, query: str) -> bool:
    r = httpx.post(
        url + "/query",
        content=query,
        headers={
            "Content-Type": "application/sparql-query",
            "Accept": "application/sparql-results+json",
        },
        timeout=5.0,
    )
    r.raise_for_status()
    return bool(r.json()["boolean"])


def _ps_children_commands(parent_pid: int) -> dict[int, str]:
    out = subprocess.run(
        ["ps", "-eo", "pid=,ppid=,command="], capture_output=True, text=True, check=True
    ).stdout
    found: dict[int, str] = {}
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[1].isdigit() and int(parts[1]) == parent_pid:
            found[int(parts[0])] = parts[2]
    return found


def _run_local(home: Path, port: int) -> subprocess.Popen[bytes]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("CSV2RDF_OXIGRAPH_URL", "ASTERISM_INNER_STORE_URL", "ASTERISM_OUTER_STORE_URL")
    }
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "asterism_api.local",
            "--port",
            str(port),
            "--data-dir",
            str(home),
            "--no-browser",
            "--no-ask",
            "--no-mcp",
            "--log-level",
            "warning",
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )


def _stop_local(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=15.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5.0)
    if proc.stdout:
        proc.stdout.close()


@_has_oxigraph
@pytest.mark.skipif(not _HAS_PS, reason="no `ps` on this platform")
def test_local_runs_two_oxigraph_children_and_stops_both(tmp_path: Path) -> None:
    home = tmp_path / "home"
    port = _free_port()
    proc = _run_local(home, port)
    try:
        if not _wait_for_health(f"http://127.0.0.1:{port}/health", proc, timeout_s=40.0):
            output = proc.stdout.read().decode("utf-8", "replace") if proc.stdout else ""
            pytest.fail(f"asterism-local did not become ready:\n{output}")
        body = httpx.get(f"http://127.0.0.1:{port}/health", timeout=3.0).json()
        assert body["oxigraph"] is True
        # 2 つ目が起きて、アプリがつないでいる。どれも準備中:
        # 出来た印が立つまでは building、この起動の最初の合わせが済むまでは startup_sync、
        # 外へつなげないかの確かめの間は net_pending。
        # 機械が混んでいると長くなるので、固定の時間でなく、準備中を抜けるのを上限つきで待つ
        deadline_ok = time.monotonic() + 60.0
        while body["outer_store"] != "ok" and time.monotonic() < deadline_ok:
            assert body["outer_store"] in ("building", "startup_sync", "net_pending", "ok"), body
            time.sleep(0.3)
            body = httpx.get(f"http://127.0.0.1:{port}/health", timeout=3.0).json()
        assert body["outer_store"] == "ok", body
        kids = _ps_children_commands(proc.pid)
        inner = [pid for pid, cmd in kids.items() if "oxigraph_store" in cmd]
        outer = [pid for pid, cmd in kids.items() if "oxigraph_outer" in cmd]
        assert len(inner) == 1 and len(outer) == 1, kids
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=15.0)
        deadline = time.monotonic() + 5.0
        alive = {inner[0], outer[0]}
        while alive and time.monotonic() < deadline:
            alive = {
                pid
                for pid in alive
                if subprocess.run(["ps", "-p", str(pid)], capture_output=True).returncode == 0
            }
            time.sleep(0.2)
        assert not alive, f"children left after SIGTERM: {alive}"
    finally:
        _stop_local(proc)


@_has_oxigraph
@pytest.mark.skipif(not _HAS_PS, reason="no `ps` on this platform")
def test_existing_data_home_keeps_its_data_and_becomes_the_inner_store(tmp_path: Path) -> None:
    """データのある家（oxigraph_store にデータがあり印が無い）を上げる。"""
    home = tmp_path / "home"
    binary = find_oxigraph_binary()
    assert binary is not None
    # 今までの家を作る: 印の無いストアに、名前つきグラフと既定グラフのデータ
    seed_port = _free_port()
    seed_url = f"http://127.0.0.1:{seed_port}"
    seed = spawn_oxigraph(binary, home / "oxigraph_store", tmp_path / "seed.log", seed_port)
    try:
        assert wait_oxigraph_ready(seed_url, seed)
        for update in (
            'INSERT DATA { GRAPH <https://ex/old> { <https://ex#s> <https://ex#p> "kept" } }',
            'INSERT DATA { <https://ex#d> <https://ex#p> "kept-default" }',
        ):
            httpx.post(
                seed_url + "/update",
                content=update,
                headers={"Content-Type": "application/sparql-update"},
                timeout=5.0,
            ).raise_for_status()
    finally:
        seed.terminate()
        seed.wait(timeout=10)
    store = home / "oxigraph_store"
    assert not _query_ask_after(binary, store, tmp_path, _STORE_ROLE_ASK % "inner")

    port = _free_port()
    proc = _run_local(home, port)
    try:
        if not _wait_for_health(f"http://127.0.0.1:{port}/health", proc, timeout_s=40.0):
            output = proc.stdout.read().decode("utf-8", "replace") if proc.stdout else ""
            pytest.fail(f"asterism-local did not become ready:\n{output}")
    finally:
        _stop_local(proc)

    # 今のフォルダが内側になり、データは残り、外側は別のフォルダで外側の印を持つ
    assert _query_ask_after(binary, home / "oxigraph_store", tmp_path, _STORE_ROLE_ASK % "inner")
    assert _query_ask_after(
        binary,
        home / "oxigraph_store",
        tmp_path,
        'ASK { GRAPH <https://ex/old> { <https://ex#s> <https://ex#p> "kept" } }',
    )
    assert _query_ask_after(
        # 既定グラフの三つ組は、起動の移し替え（今までの動き）で canonical/legacy へ移る。
        # 消えてはいない
        binary,
        home / "oxigraph_store",
        tmp_path,
        'ASK { GRAPH ?g { <https://ex#d> <https://ex#p> "kept-default" } }',
    )
    assert _query_ask_after(binary, home / "oxigraph_outer", tmp_path, _STORE_ROLE_ASK % "outer")
    assert not _query_ask_after(
        binary,
        home / "oxigraph_outer",
        tmp_path,
        'ASK { GRAPH ?g { ?s <https://ex#p> "kept" } }',
    )


def _query_ask_after(binary: str, store: Path, tmp_path: Path, query: str) -> bool:
    """止めたストアのフォルダをもう一度起こして問う（取り違えた子が残らないように）。"""
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    child = spawn_oxigraph(binary, store, tmp_path / "ask.log", port)
    try:
        assert wait_oxigraph_ready(url, child)
        return _query_ask(url, query)
    finally:
        child.terminate()
        child.wait(timeout=10)


@_has_oxigraph
def test_main_stops_before_seeding_when_the_inner_url_points_at_an_outer_store(
    tmp_path: Path,
) -> None:
    """外側の印のあるストアを内側として渡すと、種まきの前（何も書かずに）止まる。"""
    import asyncio
    from unittest import mock

    from asterism.store_role import ROLE_OUTER, ensure_seal

    binary = find_oxigraph_binary()
    assert binary is not None
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    child = spawn_oxigraph(binary, tmp_path / "wrong", tmp_path / "wrong.log", port)
    try:
        assert wait_oxigraph_ready(url, child)
        probe = OxigraphClient(OxigraphConfig(base_url=url))

        async def _seal_as_outer() -> None:
            try:
                await ensure_seal(probe, ROLE_OUTER, write=True, label="t")
            finally:
                await probe.aclose()

        asyncio.run(_seal_as_outer())
        with mock.patch.dict(os.environ):
            for k in (
                "CSV2RDF_OXIGRAPH_URL",
                "ASTERISM_INNER_STORE_URL",
                "ASTERISM_OUTER_STORE_URL",
            ):
                os.environ.pop(k, None)
            rc = main(["--data-dir", str(tmp_path / "home"), "--oxigraph-url", url, "--no-browser"])
        assert rc == 2
        assert not (tmp_path / "home" / "sources" / "registry").exists()  # 種まきは走っていない
    finally:
        child.terminate()
        child.wait(timeout=10)
