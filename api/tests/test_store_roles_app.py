"""アプリ本体の 2 つのストア（内側・外側）まわりの検査。

* ``Settings`` が内側・外側の URL を読む（内側は ``ASTERISM_INNER_STORE_URL`` が先・無ければ
  今までの ``CSV2RDF_OXIGRAPH_URL``）
* 起動時の印の検査は、URL からクライアントを作ったときだけ（差し込まれたときは確かめない）。
  失敗は握りつぶさず起動を失敗にする
* ``/health`` は今の鍵 ``oxigraph`` と状態コードを変えず、外側を別の鍵 ``outer_store`` で足す
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
from asterism.store_copy import OuterStoreWriter
from asterism.store_inner import InnerStore
from asterism.store_role import StoreRoleError
from fastapi.testclient import TestClient

from asterism_api import main as main_mod
from asterism_api.main import Settings, build_app


def _settings(tmp: Path, **extra: str) -> Settings:
    env = {
        "CSV2RDF_DROP_ROOT": str(tmp / "csv"),
        "CSV2RDF_RDF_ROOT": str(tmp / "rdf"),
        "CSV2RDF_ERROR_ROOT": str(tmp / "errors"),
        "CSV2RDF_JOBS_LOG": str(tmp / "jobs.jsonl"),
        "CSV2RDF_REGISTRY_ROOT": str(tmp / "registry"),
        "CSV2RDF_OXIGRAPH_URL": "http://test",
        "CSV2RDF_SETTLE_S": "0.0",
        # サーバの形（ストアを URL から作る）の起動は鍵を要る（P0 Step 4c）。検査用の鍵
        "ASTERISM_API_TOKEN": "test-key-5f3a9c1e7b2d4a6e8c0b",
        **extra,
    }
    return Settings(env)


def _mock_client(handler) -> OxigraphClient:  # type: ignore[no-untyped-def]
    inner = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://test")
    return OxigraphClient(OxigraphConfig(base_url="http://test"), client=inner)


def _healthy() -> OxigraphClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/query":
            return httpx.Response(
                200,
                text=json.dumps({"head": {}, "boolean": True}),
                headers={"content-type": "application/sparql-results+json"},
            )
        return httpx.Response(204)

    return _mock_client(handler)


def _unreachable() -> OxigraphClient:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    return _mock_client(handler)


# ---------------------------------------------------------------------------
# Settings


def test_settings_inner_url_prefers_the_new_name_and_falls_back() -> None:
    both = Settings(
        {"ASTERISM_INNER_STORE_URL": "http://inner:1", "CSV2RDF_OXIGRAPH_URL": "http://old:2"}
    )
    assert both.inner_store_url == "http://inner:1"
    assert both.oxigraph_url == "http://inner:1"  # 今のコードが読む名前も内側
    old = Settings({"CSV2RDF_OXIGRAPH_URL": "http://old:2"})
    assert old.inner_store_url == "http://old:2"
    assert old.oxigraph_url == "http://old:2"
    assert Settings({}).inner_store_url == "http://oxigraph-inner:7878"
    assert (
        Settings({"ASTERISM_INNER_STORE_URL": "  "}).inner_store_url == "http://oxigraph-inner:7878"
    )


def test_settings_outer_url_is_optional() -> None:
    assert Settings({}).outer_store_url is None
    assert Settings({"ASTERISM_OUTER_STORE_URL": " "}).outer_store_url is None
    assert (
        Settings({"ASTERISM_OUTER_STORE_URL": "http://outer:3"}).outer_store_url == "http://outer:3"
    )


# ---------------------------------------------------------------------------
# 起動時の印


def test_injected_client_is_not_sealed_but_wrapped_as_inner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    called: list[tuple[str, str | None]] = []

    async def spy(inner_url: str, outer_url: str | None = None, **_: object) -> None:
        called.append((inner_url, outer_url))

    monkeypatch.setattr(main_mod, "verify_stores", spy)
    app = build_app(_settings(tmp_path), oxigraph_client=_healthy(), start_watcher=False)
    with TestClient(app):
        assert called == []  # 差し込まれたクライアントは確かめない
        assert isinstance(app.state.inner, InnerStore)
        assert app.state.outer_writer is None
        assert app.state.client is not None  # 今の口はそのまま


def test_url_client_is_verified_with_both_urls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    called: list[tuple[str, str | None]] = []

    async def spy(inner_url: str, outer_url: str | None = None, **_: object) -> None:
        called.append((inner_url, outer_url))

    monkeypatch.setattr(main_mod, "verify_stores", spy)
    cfg = _settings(
        tmp_path,
        ASTERISM_INNER_STORE_URL="http://127.0.0.1:1",
        ASTERISM_OUTER_STORE_URL="http://127.0.0.1:2",
    )
    app = build_app(cfg, start_watcher=False)
    with TestClient(app):
        assert called == [("http://127.0.0.1:1", "http://127.0.0.1:2")]
        assert isinstance(app.state.outer_writer, OuterStoreWriter)


def test_seal_failure_fails_the_startup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(inner_url: str, outer_url: str | None = None, **_: object) -> None:
        raise StoreRoleError("取り違え")

    monkeypatch.setattr(main_mod, "verify_stores", boom)
    app = build_app(_settings(tmp_path), start_watcher=False)
    with pytest.raises(StoreRoleError), TestClient(app):
        pass


# ---------------------------------------------------------------------------
# /health


def test_health_keeps_old_keys_and_adds_outer_store_unset(tmp_path: Path) -> None:
    app = build_app(_settings(tmp_path), oxigraph_client=_healthy(), start_watcher=False)
    with TestClient(app) as client:
        r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    # 消えた ID の控えの状態（Step 5）。欄の語と件数だけで、秘密・指紋・パスは出さない
    assert set(body.pop("retired_ids")) == {
        "status",
        "stopped",
        "loose_permissions",
        "pending_runs",
        "other_fingerprint_runs",
        "unrecorded_operations",
    }
    assert body == {
        "status": "ok",
        "oxigraph": True,
        "outer_store": "unset",
        "sparql_reader": "ok",
        "outer_leftover": 0,
        "startup_fixes": 0,
    }


def test_health_status_code_follows_the_inner_store_only(tmp_path: Path) -> None:
    app = build_app(_settings(tmp_path), oxigraph_client=_unreachable(), start_watcher=False)
    with TestClient(app) as client:
        r = client.get("/health")
    assert r.status_code == 503
    body = r.json()
    assert "retired_ids" in body
    body.pop("retired_ids")
    assert body == {
        "status": "degraded",
        "oxigraph": False,
        "outer_store": "unset",
        "sparql_reader": "ok",
        "outer_leftover": 0,
        "startup_fixes": 0,
    }


def test_health_outer_state_does_not_change_the_status_code(tmp_path: Path) -> None:
    """外側の状態は 4 つ（ok／building／down／unset）。200／503 は内側だけで決まる。"""
    import httpx

    from asterism_api.outer_door import DoorSettings, OuterDoor
    from tests.outer_stub import scripted_door

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    down_door = OuterDoor(
        DoorSettings(outer_url="http://outer-stub"),
        client=httpx.AsyncClient(transport=httpx.MockTransport(refuse), base_url="http://outer-stub"),
    )
    app = build_app(_settings(tmp_path), oxigraph_client=_healthy(), start_watcher=False)
    with TestClient(app) as client:
        app.state.outer_door = scripted_door(lambda r: httpx.Response(500))
        ok = client.get("/health")
        app.state.outer_door = scripted_door(lambda r: httpx.Response(500), built=False)
        building = client.get("/health")
        app.state.outer_door = down_door
        down = client.get("/health")
    assert (ok.status_code, ok.json()["outer_store"]) == (200, "ok")
    assert (building.status_code, building.json()["outer_store"]) == (200, "building")
    assert (down.status_code, down.json()["outer_store"]) == (200, "down")
    assert down.json()["oxigraph"] is True
