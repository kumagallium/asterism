# ruff: noqa: E501
"""単体の MCP の「準備中」の門（``_ReadyGate``）: つなぎ先が戸口でないときの誤りの文・確認の覚え。"""

from __future__ import annotations

import httpx
import pytest
from asterism.store_outer import OuterStore
from fastmcp.exceptions import ToolError

from asterism_mcp import server as srv
from asterism_mcp.server import Settings, build_server


def _raw_oxigraph_like(url_seen: list[str]) -> httpx.AsyncClient:
    """生の Oxigraph のように答える偽のサーバ（戸口の印 ``X-Asterism-Door`` が無い）。"""

    def handler(request: httpx.Request) -> httpx.Response:
        url_seen.append(str(request.url))
        return httpx.Response(
            200,
            json={"head": {"vars": []}, "results": {"bindings": []}},
            headers={"Content-Type": "application/sparql-results+json"},
        )

    return httpx.AsyncClient(base_url="http://inner-store.example:7878", transport=httpx.MockTransport(handler))


async def test_a_non_door_is_reported_with_its_class_and_how_to_fix_it_without_the_url() -> None:
    seen: list[str] = []
    store = OuterStore.via_door("http://inner-store.example:7878", client=_raw_oxigraph_like(seen))
    mcp = build_server(Settings({}), store=store)
    for name, args in (("list_sources", {}), ("find_datasets", {}), ("schema_summary", {})):
        with pytest.raises(ToolError) as ei:
            await mcp.call_tool(name, args)
        msg = str(ei.value)
        assert "outer_door.not_a_door" in msg and "ASTERISM_OUTER_DOOR_URL" in msg, msg
        assert "準備中" not in msg  # 「準備中」に倒さない（設定の直し方が届く）
        assert "inner-store.example" not in msg and "7878" not in msg  # URL そのものは出さない


async def test_the_readiness_answer_is_remembered_for_a_short_time(monkeypatch: pytest.MonkeyPatch) -> None:
    pings = {"n": 0, "ok": True}

    class _Store:
        async def ping(self) -> bool:
            pings["n"] += 1
            return bool(pings["ok"])

        async def sparql_select(self, q: str) -> dict:
            return {"head": {"vars": []}, "results": {"bindings": []}}

    now = {"t": 1000.0}
    import time

    monkeypatch.setattr(time, "monotonic", lambda: now["t"])
    mcp = build_server(Settings({}), store=_Store())  # type: ignore[arg-type]
    await mcp.call_tool("list_sources", {})
    await mcp.call_tool("list_relations", {})
    await mcp.call_tool("list_operations", {})
    assert pings["n"] == 1  # 道具 1 回ごとに確認の問いを足さない
    now["t"] += srv.READY_MEMORY_S + 0.1
    await mcp.call_tool("list_sources", {})
    assert pings["n"] == 2  # 覚えが切れたら、また確認する
    # 出来た → 準備中: 覚えの間は確認を省くが、次の問い自体が戸口の 503 で誤りになる（空の答えは返らない）。
    # 覚えが切れたあとの呼びは、確認で「準備中」の誤りになる
    pings["ok"] = False
    now["t"] += srv.READY_MEMORY_S + 0.1
    with pytest.raises(ToolError, match="準備中"):
        await mcp.call_tool("list_sources", {})
    # 準備中 → 出来た: 覚えは「準備中」を覚えないので、すぐ答え始める
    pings["ok"] = True
    await mcp.call_tool("list_sources", {})


@pytest.mark.parametrize(
    ("state", "closed"),
    [("building", False), ("net_pending", False), ("down", False), ("net_open", True), ("net_unknown", True), ("unset", True)],
)
async def test_closed_state_gets_a_different_sentence_than_a_waiting_one(state: str, closed: bool) -> None:
    """戸口が返した 503（待てば開く／閉じたまま）で、道具の誤りの文を分ける。閉じたままは待っても変わらない文＋状態の語。"""
    from asterism.outer_errors import CLOSED_BODY_JA, NOT_READY_MESSAGE, refusal_for

    code, message, _waits = refusal_for(state)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"detail": {"code": code, "message": message}}, headers={"X-Asterism-Door": "1"})

    client = httpx.AsyncClient(base_url="http://door.example/outer", transport=httpx.MockTransport(handler))
    store = OuterStore.via_door("http://door.example/outer", client=client)
    mcp = build_server(Settings({}), store=store)
    with pytest.raises(ToolError) as ei:
        await mcp.call_tool("list_sources", {})
    msg = str(ei.value)
    if closed:
        assert CLOSED_BODY_JA in msg and msg.endswith(state) and "準備中" not in msg
    else:
        assert msg == NOT_READY_MESSAGE
