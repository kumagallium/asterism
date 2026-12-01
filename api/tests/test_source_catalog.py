"""取り込み元の目録（S0）— 設定の説明の部分だけを行にし、起動コマンドを外へ出さない。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pyoxigraph
import pytest
from asterism import operation_catalog, source_store
from fastapi.testclient import TestClient

from asterism_api import appdata, source_catalog
from asterism_api.main import build_app

from .test_local import _LOCAL_URL, _TEST_TOKEN, _fake_oxigraph, _settings

AT = "2026-11-30T00:00:00+00:00"

#: 外へ出てはいけない物に入れる目印。ストアの全トリプルと返りの JSON から探す。
MARKS = (
    "SECRET-COMMAND",
    "SECRET-ARG",
    "SECRET_ENV_NAME",
    "SECRET-ENV-VALUE",
    "SECRET-CWD",
    "secret-host",
)

SETTINGS: dict[str, Any] = {
    "mcpServers": {
        "graphium": {
            "transport": "stdio",
            "enabled": True,
            "command": "/opt/SECRET-COMMAND/node",
            "args": ["/x/SECRET-ARG/server.js", "--vault", "/home/me/SECRET-ARG"],
            "env": {"SECRET_ENV_NAME": "SECRET-ENV-VALUE"},
            "cwd": "/home/me/SECRET-CWD",
        },
        "lab-db": {"transport": "http", "enabled": False, "url": "http://secret-host:9999/mcp"},
        "broken": {"transport": "carrier-pigeon"},
    },
    "sourceHome": {"server": "graphium"},
    "sourceProvider": {
        "list": "list_media",
        "get": "get_media_file",
        "add": "add_material",
        "knowledge": "export_asterism_knowledge",
    },
}


class _Store:
    def __init__(self) -> None:
        self.store = pyoxigraph.Store()

    async def sparql_update(self, update: str) -> None:
        self.store.update(update)

    async def sparql_select(self, query: str) -> dict:
        result = self.store.query(query, use_default_graph_as_union=True)
        names = [v.value for v in result.variables]
        bindings = []
        for solution in result:
            row: dict[str, Any] = {}
            for name in names:
                term = solution[name]
                if term is None:
                    continue
                kind = "uri" if isinstance(term, pyoxigraph.NamedNode) else "literal"
                row[name] = {"type": kind, "value": term.value}
            bindings.append(row)
        return {"results": {"bindings": bindings}}

    def dump(self) -> str:
        return "\n".join(str(q) for q in self.store)


def _assert_clean(text: str) -> None:
    for mark in MARKS:
        assert mark not in text, mark


# ---- 設定 → 行 --------------------------------------------------------------


def test_rows_describe_the_registered_servers() -> None:
    rows = source_catalog.describe(SETTINGS)
    assert [r["name"] for r in rows] == ["graphium", "lab-db"]  # 読めない設定は行にしない
    home, other = rows
    assert home["is_home"] is True and home["enabled"] is True and home["transport"] == "stdio"
    assert [(r["role"], r["tool"], r["operation"]) for r in home["roles"]] == [
        ("list", "list_media", "source_list"),
        ("get", "get_media_file", "source_get"),
        ("knowledge", "export_asterism_knowledge", "source_knowledge"),
        ("add", "add_material", "source_add"),
    ]
    assert home["gives"] == ["file", "knowledge_bundle"] and home["takes"] == ["table_original"]
    assert home["reading"] == "copy"
    # 家でないサーバに、書く道（add）は付かない
    assert other["is_home"] is False and other["enabled"] is False and other["transport"] == "http"
    assert [r["role"] for r in other["roles"]] == ["list", "get", "knowledge"]
    assert other["takes"] == []


def test_rows_carry_only_the_allowed_fields_and_no_launch_command() -> None:
    rows = source_catalog.describe(SETTINGS)
    for row in rows:
        assert set(row) == set(source_catalog.ROW_FIELDS) == source_store.ALLOWED_FIELDS
    _assert_clean(json.dumps(rows, ensure_ascii=False))


def test_roles_point_at_rows_of_the_operation_catalog() -> None:
    known = {o["name"] for o in operation_catalog.OPERATIONS}
    for row in source_catalog.describe(SETTINGS):
        assert {r["operation"] for r in row["roles"]} <= known


def test_gives_and_takes_follow_the_roles() -> None:
    s = json.loads(json.dumps(SETTINGS))
    s["sourceProvider"] = {"list": "list_media", "knowledge": "export"}  # get が無い
    home = source_catalog.describe(s)[0]
    assert home["gives"] == ["knowledge_bundle"] and home["takes"] == []
    s = json.loads(json.dumps(SETTINGS))
    s["sendOriginalsToHome"] = False  # 送りを切ってある
    assert source_catalog.describe(s)[0]["takes"] == []
    assert source_catalog.describe({}) == []
    assert source_catalog.describe({"mcpServers": "nonsense"}) == []


# ---- ストアへの写し ----------------------------------------------------------


@pytest.mark.asyncio
async def test_projection_never_puts_the_launch_command_in_the_store(tmp_path: Path) -> None:
    appdata.write_settings(tmp_path, SETTINGS)
    client = _Store()
    assert await source_catalog.project(client, tmp_path, at=AT) is True
    _assert_clean(client.dump())
    assert "list_media" in client.dump()  # 役の道具名は出る（説明の部分）
    rows = await source_store.read_catalog(client)
    assert rows == source_catalog.describe(SETTINGS)
    _assert_clean(json.dumps(await source_store.listing(client), ensure_ascii=False))


@pytest.mark.asyncio
async def test_projection_follows_the_settings(tmp_path: Path) -> None:
    appdata.write_settings(tmp_path, SETTINGS)
    client = _Store()
    await source_catalog.project(client, tmp_path, at=AT)
    assert await source_catalog.project(client, tmp_path, at=AT) is False  # 同じなら書かない
    fewer = json.loads(json.dumps(SETTINGS))
    del fewer["mcpServers"]["graphium"]
    appdata.write_settings(tmp_path, fewer)
    assert await source_catalog.project(client, tmp_path, at=AT) is True
    assert [r["name"] for r in await source_store.read_catalog(client)] == ["lab-db"]
    _assert_clean(client.dump())


@pytest.mark.asyncio
async def test_projection_failure_does_not_raise(tmp_path: Path) -> None:
    class _Down:
        async def sparql_select(self, query: str) -> dict:
            raise RuntimeError("store down")

    appdata.write_settings(tmp_path, SETTINGS)
    assert await source_catalog.project(_Down(), tmp_path, at=AT) is False
    assert await source_catalog.project(None, tmp_path, at=AT) is False


# ---- 口 ---------------------------------------------------------------------


def _single_user_app(tmp_path: Path):
    settings = _settings(tmp_path)
    settings.single_user = True
    settings.appdata_root = tmp_path / "appdata"
    settings.appdata_root.mkdir()
    return build_app(settings, oxigraph_client=_fake_oxigraph(), start_watcher=False), settings


def test_get_source_catalog_returns_rows_without_the_launch_command(tmp_path: Path) -> None:
    app, settings = _single_user_app(tmp_path)
    appdata.write_settings(settings.appdata_root, SETTINGS)
    auth = {"Authorization": f"Bearer {_TEST_TOKEN}"}
    with TestClient(app, base_url=_LOCAL_URL) as client:
        assert client.get("/api/source-catalog").status_code == 401
        r = client.get("/api/source-catalog", headers=auth)
    assert r.status_code == 200
    _assert_clean(r.text)
    body = r.json()
    assert body["count"] == 2 and [s["name"] for s in body["sources"]] == ["graphium", "lab-db"]


def test_saving_settings_projects_the_catalog(tmp_path: Path, monkeypatch) -> None:
    app, _settings_obj = _single_user_app(tmp_path)
    seen: list[list[dict[str, Any]]] = []

    async def record(client: Any, rows: list[dict[str, Any]], *, at: str) -> bool:
        seen.append(rows)
        return True

    monkeypatch.setattr(source_store, "replace", record)
    auth = {"Authorization": f"Bearer {_TEST_TOKEN}"}
    with TestClient(app, base_url=_LOCAL_URL) as client:
        at_start = len(seen)
        assert at_start >= 1 and seen[-1] == []  # 起動時にも写す（設定が空なら 0 行）
        r = client.put("/api/appdata/settings", headers=auth, json=SETTINGS)
        assert r.status_code == 200 and r.json() == {"saved": True}
    assert len(seen) == at_start + 1
    assert [row["name"] for row in seen[-1]] == ["graphium", "lab-db"]
    _assert_clean(json.dumps(seen[-1], ensure_ascii=False))


def test_shared_mode_has_no_catalog(tmp_path: Path, monkeypatch) -> None:
    calls: list[Any] = []

    async def record(*a: Any, **k: Any) -> bool:
        calls.append(a)
        return True

    monkeypatch.setattr(source_store, "replace", record)
    app = build_app(_settings(tmp_path), oxigraph_client=_fake_oxigraph(), start_watcher=False)
    auth = {"Authorization": f"Bearer {_TEST_TOKEN}"}
    with TestClient(app, base_url=_LOCAL_URL) as client:
        assert client.get("/api/source-catalog", headers=auth).status_code == 404
    assert calls == []  # 共有の api はストアに何も写さない


# ---- 道具の役をサーバごとに（裁定 A・2026-11-30） ----------------------------


def _two_servers() -> dict[str, Any]:
    s = json.loads(json.dumps(SETTINGS))
    s["mcpServers"]["lab-db"]["enabled"] = True
    s["mcpServers"]["lab-db"]["roles"] = {"list": "db_list_tables", "get": "db_export_table"}
    return s


def test_a_server_without_roles_uses_the_shared_set() -> None:
    from asterism_api.mcp_client import parse_source_provider

    shared = parse_source_provider(SETTINGS)
    assert parse_source_provider(SETTINGS, "graphium") == shared
    assert parse_source_provider(SETTINGS, "lab-db") == shared
    assert parse_source_provider(SETTINGS, "not-registered") == shared
    assert parse_source_provider(SETTINGS, None) == shared


def test_a_server_with_roles_uses_only_its_own() -> None:
    from asterism_api.mcp_client import SourceProvider, parse_source_provider

    s = _two_servers()
    assert parse_source_provider(s, "lab-db") == SourceProvider(
        list="db_list_tables", get="db_export_table"
    )  # knowledge・add は共通の 1 組から借りない
    assert parse_source_provider(s, "graphium").list == "list_media"
    # 形の違う roles は無いのと同じ（共通の 1 組）
    s["mcpServers"]["lab-db"]["roles"] = "nonsense"
    assert parse_source_provider(s, "lab-db").list == "list_media"


def test_rows_show_each_servers_own_roles() -> None:
    home, other = source_catalog.describe(_two_servers())
    assert [(r["role"], r["tool"]) for r in other["roles"]] == [
        ("list", "db_list_tables"),
        ("get", "db_export_table"),
    ]
    assert other["gives"] == ["file"] and other["takes"] == []
    assert [r["tool"] for r in home["roles"]][:2] == ["list_media", "get_media_file"]


def test_the_call_route_uses_the_servers_own_roles(tmp_path: Path) -> None:
    from asterism_api.mcp_client import ToolResult

    class _Client:
        get_timeout_s = 1.0
        recent: tuple[Any, ...] = ()

        def __init__(self) -> None:
            self.calls: list[tuple[str, str, dict[str, Any]]] = []

        async def call_tool(self, cfg: Any, tool: str, args: dict[str, Any], **kw: Any) -> Any:
            self.calls.append((cfg.name, tool, args))
            return ToolResult(is_error=False, text="{}", data={"items": []})

    from asterism_api.mcp_client_routes import register_mcp_client_routes

    settings = _settings(tmp_path)
    settings.single_user = True
    settings.appdata_root = tmp_path / "appdata"
    settings.appdata_root.mkdir()
    appdata.write_settings(settings.appdata_root, _two_servers())
    from fastapi import FastAPI

    app = FastAPI()
    fake = _Client()
    register_mcp_client_routes(app, settings, client=fake)  # type: ignore[arg-type]
    auth = {"Authorization": f"Bearer {_TEST_TOKEN}"}
    with TestClient(app, base_url=_LOCAL_URL) as client:
        # 2 つ目のサーバ: 自分の道具名だけが通る。1 つ目の道具名は通らない
        ok = client.post(
            "/api/mcp-servers/lab-db/call", headers=auth, json={"tool": "db_list_tables"}
        )
        assert ok.status_code == 200, ok.text
        other = client.post(
            "/api/mcp-servers/lab-db/call", headers=auth, json={"tool": "list_media"}
        )
        assert other.status_code == 403
        # 1 つ目のサーバ: これまでどおり共通の 1 組
        assert client.post(
            "/api/mcp-servers/graphium/call", headers=auth, json={"tool": "list_media"}
        ).status_code == 200
        assert client.post(
            "/api/mcp-servers/graphium/call", headers=auth, json={"tool": "db_list_tables"}
        ).status_code == 403
        # 取り込み元の一覧も、サーバごとの道具で呼ぶ
        r = client.post(
            "/api/mcp-servers/lab-db/source-items", headers=auth, json={"exts": [".CSV"]}
        )
        assert r.status_code == 200
        # roles に knowledge の無いサーバからは、知識の束は取れない（共通から借りない）
    assert fake.calls == [
        ("lab-db", "db_list_tables", {}),
        ("graphium", "list_media", {}),
        ("lab-db", "db_list_tables", {"exts": [".csv"], "limit": 1000}),
    ]


def test_a_server_with_roles_does_not_borrow_knowledge_from_the_shared_set(tmp_path: Path) -> None:
    app, settings = _single_user_app(tmp_path)
    appdata.write_settings(settings.appdata_root, _two_servers())
    auth = {"Authorization": f"Bearer {_TEST_TOKEN}"}
    with TestClient(app, base_url=_LOCAL_URL) as client:
        # lab-db の roles に knowledge は無い → 共通の 1 組に在っても、道具は呼ばない（409）
        for path in ("knowledge-copy", "knowledge-import"):
            r = client.post(f"/api/mcp-servers/lab-db/{path}", headers=auth, json={"lang": "ja"})
            assert r.status_code == 409, (path, r.text)


def test_odd_tool_names_are_not_listed_and_a_disabled_home_takes_nothing() -> None:
    s = json.loads(json.dumps(SETTINGS))
    s["sourceProvider"]["list"] = "/usr/bin/SECRET-COMMAND --list"
    s["mcpServers"]["graphium"]["enabled"] = False
    home = source_catalog.describe(s)[0]
    assert "list" not in [r["role"] for r in home["roles"]]
    assert home["gives"] == ["knowledge_bundle"]  # list が無いので file は読めない
    assert home["takes"] == []  # 有効でない家は受け取らない
    _assert_clean(json.dumps(home))
    source_store.catalog_triples(source_catalog.describe(s))  # 書く側の検査も通る


@pytest.mark.asyncio
async def test_concurrent_saves_leave_the_store_matching_the_last_settings(tmp_path: Path) -> None:
    import asyncio

    class _Slow(_Store):
        async def sparql_select(self, query: str) -> dict:
            await asyncio.sleep(0.01)
            return await super().sparql_select(query)

        async def sparql_update(self, update: str) -> None:
            await asyncio.sleep(0.02)
            await super().sparql_update(update)

    client = _Slow()
    appdata.write_settings(tmp_path, SETTINGS)
    await source_catalog.project(client, tmp_path, at=AT)
    flipped = json.loads(json.dumps(SETTINGS))
    flipped["mcpServers"]["graphium"]["enabled"] = False

    async def save(payload: dict[str, Any], delay: float) -> None:
        await asyncio.sleep(delay)
        appdata.write_settings(tmp_path, payload)
        await source_catalog.project(client, tmp_path, at=AT)

    # 1 つ目（無効にする）と 2 つ目（元に戻す）を、ほぼ同時に
    await asyncio.gather(save(flipped, 0), save(SETTINGS, 0.001))
    rows = await source_store.read_catalog(client)
    assert rows == source_catalog.describe(SETTINGS)
    assert rows[0]["enabled"] is True


def test_saving_settings_succeeds_even_when_the_outer_store_cannot_be_cleared(
    tmp_path: Path, monkeypatch
) -> None:
    """設定の保存は成功のまま。目録の写しは、外側から外せなければ内側も変えずに警告して続ける。"""
    from asterism.outer_mirror import OuterWithdrawError

    app, settings_obj = _single_user_app(tmp_path)
    calls: list[int] = []

    async def down(client: Any, rows: list[dict[str, Any]], *, at: str) -> bool:
        calls.append(1)
        raise OuterWithdrawError("outer down")

    auth = {"Authorization": f"Bearer {_TEST_TOKEN}"}
    with TestClient(app, base_url=_LOCAL_URL) as client:
        monkeypatch.setattr(source_store, "replace", down)
        r = client.put("/api/appdata/settings", headers=auth, json=SETTINGS)
        assert r.status_code == 200 and r.json() == {"saved": True}
    assert calls
    assert appdata.read_settings(settings_obj.appdata_root)["mcpServers"]  # 設定は保存された
