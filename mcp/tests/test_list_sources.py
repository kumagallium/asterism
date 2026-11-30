"""list_sources — 取り込み元の目録を構造のまま返す道具（起動コマンドは含まない）。"""

from __future__ import annotations

from typing import Any

import pyoxigraph
from asterism import source_store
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


ROW = {
    "name": "graphium",
    "enabled": True,
    "transport": "stdio",
    "is_home": True,
    "reading": "copy",
    "roles": [{"role": "knowledge", "tool": "export_knowledge", "operation": "source_knowledge"}],
    "gives": ["knowledge_bundle"],
    "takes": [],
}


async def test_empty_store_lists_nothing(monkeypatch) -> None:
    monkeypatch.delenv("CSV2RDF_REGISTRY_ROOT", raising=False)
    mcp = build_server(Settings({}), oxigraph_client=_Store())  # type: ignore[arg-type]
    async with Client(mcp) as c:
        body = (await c.call_tool("list_sources", {})).structured_content
    assert body == {"sources": [], "count": 0}


async def test_rows_come_from_the_store_with_only_the_descriptive_fields(monkeypatch) -> None:
    monkeypatch.delenv("CSV2RDF_REGISTRY_ROOT", raising=False)
    client = _Store()
    await source_store.replace(client, [ROW], at=AT)
    mcp = build_server(Settings({}), oxigraph_client=client)  # type: ignore[arg-type]
    async with Client(mcp) as c:
        body = (await c.call_tool("list_sources", {})).structured_content
        names = {t.name for t in await c.list_tools()}
    assert body == {"sources": [ROW], "count": 1}
    assert set(body["sources"][0]) == source_store.ALLOWED_FIELDS
    assert {"list_sources", "list_operations", "list_relations", "list_metrics"} <= names
