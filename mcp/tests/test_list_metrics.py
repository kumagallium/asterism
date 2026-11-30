"""list_metrics — 指標の一覧の道具と、動いている間に足した道具の突き合わせ。"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
from fastmcp import Client

from asterism_mcp.server import Settings, build_server

TOOL = """
  - name: {name}
    title: "{title}"
    description: "種類ごとに数える"
    output_kind: breakdown
    query: |
      SELECT ?kind (COUNT(?s) AS ?n) WHERE {{ ?s a ?kind }} GROUP BY ?kind
    result:
      item:
        kind: {{var: kind, role: category}}
        n: {{var: n, number: true, role: count}}
"""


class _Rows:
    """決まった 1 行を返す偽のストア（呼べることだけを確かめる）。"""

    async def sparql_select(self, query: str) -> dict[str, Any]:
        return {
            "results": {
                "bindings": [
                    {
                        "kind": {"type": "literal", "value": "Shop"},
                        "n": {"type": "literal", "value": "3"},
                    }
                ]
            }
        }


def _write(reg: Path, ds: str, *tools: str) -> Path:
    d = reg / ds
    d.mkdir(parents=True, exist_ok=True)
    path = d / "query_tools.yaml"
    path.write_text("tools:" + "".join(tools), encoding="utf-8")
    return path


@pytest.fixture
def reg(monkeypatch, tmp_path) -> Path:
    monkeypatch.delenv("ASTERISM_BUNDLED_TOOLS", raising=False)
    root = tmp_path / "registry"
    root.mkdir()
    monkeypatch.setenv("CSV2RDF_REGISTRY_ROOT", str(root))
    return root


async def test_tool_is_registered_in_both_exposure_profiles(reg) -> None:
    client = OxigraphClient(OxigraphConfig(base_url="http://127.0.0.1:1"))
    for env in ({}, {"ASTERISM_EXPOSE_RAW_SPARQL": "0"}):
        mcp = build_server(Settings(env), oxigraph_client=client)
        assert "list_metrics" in {t.name for t in await mcp.list_tools()}


async def test_default_server_lists_no_metrics(reg) -> None:
    mcp = build_server(Settings({}), oxigraph_client=_Rows())  # type: ignore[arg-type]
    async with Client(mcp) as c:
        body = (await c.call_tool("list_metrics", {})).structured_content
    assert body == {"metrics": [], "count": 0, "truncated": False}


async def test_bundled_examples_are_listed_on_opt_in(reg, monkeypatch) -> None:
    monkeypatch.setenv("ASTERISM_BUNDLED_TOOLS", "1")
    mcp = build_server(Settings({}), oxigraph_client=_Rows())  # type: ignore[arg-type]
    async with Client(mcp) as c:
        body = (await c.call_tool("list_metrics", {"keywords": ["population"]})).structured_content
        tools = {t.name for t in await c.list_tools()}
    names = {m["name"] for m in body["metrics"]}
    assert "countries_by_population" in names
    assert names <= tools  # 一覧の名前は、そのまま呼べる名前


async def test_a_metric_added_while_running_is_listed_and_callable(reg) -> None:
    mcp = build_server(Settings({}), oxigraph_client=_Rows())  # type: ignore[arg-type]
    async with Client(mcp) as c:
        assert "late_metric" not in {t.name for t in await c.list_tools()}
        _write(reg, "late-11111111", TOOL.format(name="late_metric", title="後から"))
        assert "late_metric" in {t.name for t in await c.list_tools()}
        body = (await c.call_tool("list_metrics", {})).structured_content
        assert [m["name"] for m in body["metrics"]] == ["late_metric"]
        res = (await c.call_tool("late_metric", {})).structured_content
        assert res["count"] == 1 and res["items"][0]["n"] == 3


async def test_a_metric_added_while_running_is_callable_without_listing_first(reg) -> None:
    mcp = build_server(Settings({}), oxigraph_client=_Rows())  # type: ignore[arg-type]
    async with Client(mcp) as c:
        _write(reg, "late-11111111", TOOL.format(name="late_metric", title="後から"))
        res = (await c.call_tool("late_metric", {})).structured_content
        assert res["count"] == 1


async def test_a_removed_metric_is_withdrawn_and_a_changed_one_is_replaced(reg) -> None:
    path = _write(
        reg,
        "shop-11111111",
        TOOL.format(name="keep", title="前"),
        TOOL.format(name="drop", title="消す"),
    )
    mcp = build_server(Settings({}), oxigraph_client=_Rows())  # type: ignore[arg-type]
    async with Client(mcp) as c:
        assert {"keep", "drop"} <= {t.name for t in await c.list_tools()}
        path.write_text("tools:" + TOOL.format(name="keep", title="後の題"), encoding="utf-8")
        st = path.stat()
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        listed = {t.name: t for t in await c.list_tools()}
        assert "drop" not in listed and "keep" in listed
        body = (await c.call_tool("list_metrics", {})).structured_content
        assert [(m["name"], m["title"]) for m in body["metrics"]] == [("keep", "後の題")]
        # サーバ自身の道具は、突き合わせで消えない
        assert {"find_datasets", "list_relations", "list_metrics"} <= set(listed)


async def test_tools_added_by_the_host_app_survive_the_sync(reg) -> None:
    mcp = build_server(Settings({}), oxigraph_client=_Rows())  # type: ignore[arg-type]

    @mcp.tool(name="host_write_tool")
    async def _host() -> dict[str, object]:
        return {"ok": True}

    async with Client(mcp) as c:
        _write(reg, "late-11111111", TOOL.format(name="late_metric", title="後から"))
        names = {t.name for t in await c.list_tools()}
        assert {"host_write_tool", "late_metric"} <= names


async def test_a_failing_sync_does_not_break_listing_or_calls(reg, monkeypatch) -> None:
    mcp = build_server(Settings({}), oxigraph_client=_Rows())  # type: ignore[arg-type]
    _write(reg, "late-11111111", TOOL.format(name="late_metric", title="後から"))

    def boom(*a: Any, **k: Any) -> Any:
        raise RuntimeError("registry unreadable")

    monkeypatch.setattr("asterism_mcp.server.tool_sources", boom)
    async with Client(mcp) as c:
        names = {t.name for t in await c.list_tools()}
        assert "find_datasets" in names and "late_metric" not in names
        assert (await c.call_tool("list_relations", {})).structured_content["source"] == "code"


async def test_write_tool_names_are_reserved(reg) -> None:
    # データセットが書き込みの道具と同じ名前を宣言しても、置き換えない（接頭辞が付く）
    _write(reg, "shop-11111111", TOOL.format(name="append_rows", title="同名"))
    mcp = build_server(Settings({}), oxigraph_client=_Rows())  # type: ignore[arg-type]
    names = {t.name for t in await mcp.list_tools()}
    assert "shop-11111111_append_rows" in names and "append_rows" not in names
