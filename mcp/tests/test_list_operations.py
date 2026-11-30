"""list_operations — 操作の目録を構造のまま返す道具（説明だけ）。"""

from __future__ import annotations

from typing import Any

import pyoxigraph
from asterism import operation_catalog, operation_store
from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
from fastmcp import Client

from asterism_mcp.server import Settings, build_server

AT = "2026-11-30T00:00:00+00:00"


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


async def test_tool_is_registered_in_both_exposure_profiles(monkeypatch) -> None:
    monkeypatch.delenv("CSV2RDF_REGISTRY_ROOT", raising=False)
    client = OxigraphClient(OxigraphConfig(base_url="http://127.0.0.1:1"))
    for env in ({}, {"ASTERISM_EXPOSE_RAW_SPARQL": "0"}):
        mcp = build_server(Settings(env), oxigraph_client=client)
        assert "list_operations" in {t.name for t in await mcp.list_tools()}


async def test_the_four_rows_come_from_the_store(monkeypatch) -> None:
    monkeypatch.delenv("CSV2RDF_REGISTRY_ROOT", raising=False)
    client = _Store()
    await operation_store.seed_builtin(client, at=AT)
    mcp = build_server(Settings({}), oxigraph_client=client)  # type: ignore[arg-type]
    async with Client(mcp) as c:
        body = (await c.call_tool("list_operations", {})).structured_content
    assert body is not None and body["source"] == "store"
    assert set(body) == {"operations", "kinds", "source"}
    assert [o["target_role"] for o in body["operations"]] == ["list", "get", "knowledge", "add"]
    assert body["operations"] == operation_catalog.catalog_to_json()["operations"]


async def test_an_empty_store_answers_from_code(monkeypatch) -> None:
    monkeypatch.delenv("CSV2RDF_REGISTRY_ROOT", raising=False)
    mcp = build_server(Settings({}), oxigraph_client=_Store())  # type: ignore[arg-type]
    async with Client(mcp) as c:
        body = (await c.call_tool("list_operations", {})).structured_content
    assert body["source"] == "code" and len(body["operations"]) == 4


async def test_the_server_offers_no_way_to_run_an_operation(monkeypatch) -> None:
    # 目録は説明だけ。行の名前の道具も、外の道具を呼ぶ道具も、このサーバには無い。
    monkeypatch.delenv("CSV2RDF_REGISTRY_ROOT", raising=False)
    mcp = build_server(Settings({}), oxigraph_client=_Store())  # type: ignore[arg-type]
    names = {t.name for t in await mcp.list_tools()}
    rows = {o["name"] for o in operation_catalog.OPERATIONS}
    assert not names & rows
    assert not {n for n in names if "call" in n or "run_operation" in n}
