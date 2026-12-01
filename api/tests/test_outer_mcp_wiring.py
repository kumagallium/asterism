# ruff: noqa: E501
"""アプリ内 ``/mcp``（実際の ``attach_mcp`` の配線）が、外側の戸口と同じ読み手だけを読む。

テストが自分で store を組むのでなく、``build_local_app`` が配線した ``/mcp`` を JSON-RPC で呼ぶ。
内側のクライアントには目印つきの下書きを置き、外側（戸口の代役）には公開中の物だけを置く。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from asterism import substrate
from fastapi.testclient import TestClient

from asterism_api.local import build_local_app
from tests.outer_stub import pyoxi_door, scripted_door
from tests.test_export_api import _pyoxi_client
from tests.test_local import _LOCAL_URL, _TEST_TOKEN, _make_dist, _settings
from tests.test_local_mcp import _INITIALIZE, _MCP_HEADERS, _initialize_result

pytest.importorskip("fastmcp", reason="MCP endpoint needs the [local] extra")

EX = "https://example.test/"
KEY = substrate.canonical_graph_iri("lib-datasets")
VG = KEY + "/v1"
DRAFT = "https://kumagallium.github.io/asterism/graph/draft/dataset-dddddddd"
PUB_TTL = f'<{EX}pub> <{EX}name> "public thing" .'
SECRET_TTL = f'<{EX}secret> <{EX}name> "LEAKMARK draft" .'


_LOOPBACK_PEER = ("127.0.0.1", 50000)  # デスクトップの画面・MCP クライアントの相手（loopback）


def _rpc(client: TestClient, session: str, method: str, params: dict, rid: int) -> dict:
    r = client.post(
        "/mcp",
        headers={**_MCP_HEADERS, "mcp-session-id": session},
        json={"jsonrpc": "2.0", "id": rid, "method": method, "params": params},
    )
    return _initialize_result(r)


def _app(tmp_path: Path):  # type: ignore[no-untyped-def]
    inner = _pyoxi_client({VG: PUB_TTL, DRAFT: SECRET_TTL}, promote={"lib-datasets": VG})
    outer = _pyoxi_client({VG: PUB_TTL}, promote={"lib-datasets": VG})
    settings = _settings(tmp_path)
    settings.expose_raw_sparql = True
    app = build_local_app(
        token=_TEST_TOKEN,
        ui_dist=_make_dist(tmp_path),
        settings=settings,
        oxigraph_client=inner,
        start_watcher=False,
        mcp=True,
    )
    app.state.outer_door = pyoxi_door(outer.store_)  # 外側（公開中の物だけ）
    return app


def _call(client: TestClient, name: str, args: dict) -> str:
    r = client.post("/mcp", headers=_MCP_HEADERS, json=_INITIALIZE)
    session = r.headers["mcp-session-id"]
    _initialize_result(r)
    client.post("/mcp", headers={**_MCP_HEADERS, "mcp-session-id": session}, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    res = _rpc(client, session, "tools/call", {"name": name, "arguments": args}, 2)
    return json.dumps(res, ensure_ascii=False)


def test_the_apps_own_mcp_reads_the_outer_store_not_the_inner_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ASTERISM_EXPOSE_RAW_SPARQL", "1")
    with TestClient(_app(tmp_path), base_url=_LOCAL_URL, client=_LOOPBACK_PEER) as c:
        out = _call(c, "sparql_query", {"query": "SELECT ?s ?n WHERE { GRAPH ?g { ?s ?p ?n } }"})
        assert "public thing" in out  # 外側の公開中の物は読める
        assert "LEAKMARK" not in out  # 内側にだけ在る下書きは読めない（内側のクライアントを読まない）
        for q in (
            f"SELECT * WHERE {{ GRAPH <{DRAFT}> {{ ?s ?p ?o }} }}",
            "SELECT * WHERE { ?s ?p ?o }",
        ):
            assert "LEAKMARK" not in _call(c, "sparql_query", {"query": q})


def test_the_apps_own_mcp_says_not_ready_until_the_outer_store_is_built(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ASTERISM_EXPOSE_RAW_SPARQL", "1")
    app = _app(tmp_path)
    app.state.outer_door = scripted_door(lambda r: None, built=False)  # type: ignore[arg-type,return-value]
    with TestClient(app, base_url=_LOCAL_URL, client=_LOOPBACK_PEER) as c:
        for name, args in (
            ("sparql_query", {"query": "SELECT * WHERE { ?s ?p ?o }"}),
            ("find_datasets", {}),
            ("list_sources", {}),
            ("answer_knowledge_question", {"tool_name": "kq_x"}),
        ):
            out = _call(c, name, args)
            assert "準備中" in out and "LEAKMARK" not in out, (name, out[:200])


def test_write_tools_do_not_wait_for_the_outer_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """提案を届ける道具（append_rows・resync_rows）は外側を読まないので、準備中でも「準備中」で止まらない。"""
    monkeypatch.setenv("ASTERISM_EXPOSE_RAW_SPARQL", "1")
    app = _app(tmp_path)
    app.state.outer_door = scripted_door(lambda r: None, built=False)  # type: ignore[arg-type,return-value]
    with TestClient(app, base_url=_LOCAL_URL, client=_LOOPBACK_PEER) as c:
        out = _call(c, "append_rows", {"dataset_id": "nope-00000000", "file_name": "a.json", "rows": [{"a": 1}]})
        assert "準備中" not in out  # 受け口の答え（見つからない 等）が返る
