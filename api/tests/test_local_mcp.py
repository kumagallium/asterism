"""The MCP endpoint the app serves itself (ADR ``mcp-endpoint-on-the-app.md``).

What these pin is the *registration story*, not the tools: an AI client is
handed one URL — ``http://127.0.0.1:<port>/mcp`` — and that URL has to answer
``initialize`` with a session, on the exact spelling the person pasted, even
though a static SPA is mounted over the same prefix space.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from asterism_api.local import build_local_app
from tests.outer_stub import scripted_door

from .test_local import _LOCAL_URL, _TEST_TOKEN, _fake_oxigraph, _make_dist, _settings

pytest.importorskip("fastmcp", reason="MCP endpoint needs the [local] extra")

_INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "pytest", "version": "1"},
    },
}
_MCP_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}


_LOOPBACK_PEER = ("127.0.0.1", 50000)  # デスクトップの画面・MCP クライアントの相手（loopback）


def _app(tmp_path: Path, *, mcp: bool = True, ui: bool = True):
    return build_local_app(
        token=_TEST_TOKEN,
        ui_dist=_make_dist(tmp_path) if ui else None,
        settings=_settings(tmp_path),
        oxigraph_client=_fake_oxigraph(),
        start_watcher=False,
        mcp=mcp,
    )


def _initialize_result(response) -> dict:
    """Pull the JSON-RPC result out of the SSE frame the transport returns."""
    assert response.status_code == 200, response.text
    for line in response.text.splitlines():
        if line.startswith("data: "):
            return json.loads(line[6:])
    raise AssertionError(f"no SSE data frame in: {response.text!r}")


@pytest.mark.parametrize("path", ["/mcp", "/mcp/"])
def test_initialize_over_http(tmp_path: Path, path: str) -> None:
    """Both spellings work: no client is asked to guess the trailing slash."""
    with TestClient(_app(tmp_path), base_url=_LOCAL_URL, client=_LOOPBACK_PEER) as client:
        r = client.post(path, headers=_MCP_HEADERS, json=_INITIALIZE)
        body = _initialize_result(r)
        assert body["result"]["serverInfo"]["name"] == "asterism-mcp-tools"
        assert r.headers.get("mcp-session-id")


def test_mcp_is_not_shadowed_by_the_spa(tmp_path: Path) -> None:
    """The regression this endpoint was born from.

    With only the SPA catch-all mounted, ``GET /mcp`` answered 200 with
    index.html and ``POST /mcp`` answered 405 — the endpoint looked reachable
    to anyone probing with a browser and was not there at all.
    """
    with TestClient(_app(tmp_path), base_url=_LOCAL_URL, client=_LOOPBACK_PEER) as client:
        r = client.post("/mcp", headers=_MCP_HEADERS, json=_INITIALIZE)
        assert "asterism-local-spa" not in r.text
        assert r.headers["content-type"].startswith("text/event-stream")
        # ...and the SPA still owns everything else.
        assert "asterism-local-spa" in client.get("/some/typoed/path").text


def test_mcp_refuses_browser_pages_on_other_origins(tmp_path: Path) -> None:
    """登録した AI クライアントは Origin を付けない（上のテスト）ので通り、
    ブラウザで開いたよそのページ・DNS リバインディングからは届かない
    （MCP 仕様が求める Origin の確認。ADR local-first-distribution.md）。"""
    with TestClient(_app(tmp_path), base_url=_LOCAL_URL, client=_LOOPBACK_PEER) as client:
        r = client.post(
            "/mcp",
            headers={**_MCP_HEADERS, "Origin": "https://evil.example"},
            json=_INITIALIZE,
        )
        assert r.status_code == 403
        r = client.post(
            "/mcp",
            headers={**_MCP_HEADERS, "Host": "rebind.example:8765"},
            json=_INITIALIZE,
        )
        assert r.status_code == 403


def test_mcp_can_be_turned_off(tmp_path: Path) -> None:
    with TestClient(_app(tmp_path, mcp=False), base_url=_LOCAL_URL) as client:
        r = client.post("/mcp", headers=_MCP_HEADERS, json=_INITIALIZE)
        assert r.status_code == 405  # SPA mount: GET-only static files


def test_tools_are_listed(tmp_path: Path) -> None:
    """A registered client sees the typed tools, not an empty server."""
    with TestClient(_app(tmp_path), base_url=_LOCAL_URL, client=_LOOPBACK_PEER) as client:
        r = client.post("/mcp", headers=_MCP_HEADERS, json=_INITIALIZE)
        session = r.headers["mcp-session-id"]
        headers = {**_MCP_HEADERS, "mcp-session-id": session}
        client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        listed = _initialize_result(
            client.post(
                "/mcp",
                headers=headers,
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            )
        )
        names = {t["name"] for t in listed["result"]["tools"]}
        # find_datasets is the entry point an AI with no prior knowledge calls
        # first (#438); without it a fresh client cannot discover anything.
        assert "find_datasets" in names
        assert "schema_summary" in names
        # 関係の目録を構造のまま返す道（SPARQL を書かせない主役の道）
        assert "list_relations" in names


def test_api_routes_survive_the_mount(tmp_path: Path) -> None:
    with TestClient(_app(tmp_path), base_url=_LOCAL_URL) as client:
        assert client.get("/health").status_code == 200
        # TestClient の相手は loopback でなく注入されない。読み口は鍵つきで通る（P0 Step 4c）
        assert client.get("/jobs").status_code == 401
        assert client.get("/jobs", headers={"X-Asterism-Token": _TEST_TOKEN}).status_code == 200


def test_info_reports_the_endpoint_to_register(tmp_path: Path) -> None:
    """The settings screen builds its instructions from what the SERVER says.

    8765 is only a preference — a fallback port must not turn the screen into
    a confident, wrong string — so the UI never composes this URL itself.
    """
    from asterism_api.main import build_app

    settings = _settings(tmp_path)
    settings.single_user = True
    settings.appdata_root = tmp_path / "appdata"
    settings.mcp_url = "http://127.0.0.1:8801/mcp"
    app = build_app(settings, oxigraph_client=_fake_oxigraph(), start_watcher=False)
    with TestClient(
        app, base_url=_LOCAL_URL, headers={"X-Asterism-Token": _TEST_TOKEN}
    ) as client:
        assert client.get("/api/appdata/info").json()["mcp_url"] == (
            "http://127.0.0.1:8801/mcp"
        )


_LATE_TOOL = """tools:
  - name: late_metric
    title: "後から足した指標"
    description: "種類ごとに数える"
    output_kind: breakdown
    query: |
      SELECT ?kind (COUNT(?s) AS ?n) WHERE { ?s a ?kind } GROUP BY ?kind
    result:
      item:
        kind: {var: kind, role: category}
        n: {var: n, number: true, role: count}
"""


def test_a_metric_added_while_the_app_runs_reaches_mcp(tmp_path: Path, monkeypatch) -> None:
    """動いている間に足した指標が、アプリの ``/mcp`` の一覧と ``list_metrics`` に出る（M1）。

    登録が起動の時の 1 回だけだった頃は、``find_datasets`` が名前を言うのに
    ``tools/list`` に無く、呼べなかった。"""
    registry = tmp_path / "registry"
    registry.mkdir()
    monkeypatch.setenv("CSV2RDF_REGISTRY_ROOT", str(registry))
    monkeypatch.delenv("ASTERISM_BUNDLED_TOOLS", raising=False)
    app = _app(tmp_path)
    # 読む道具は、出来ている外側のストアだけを読む（無ければ「準備中」の誤り）。
    # このテストは道具の一覧の突き合わせを見るので、空だが出来ている外側を置く。
    empty = {"head": {"vars": []}, "results": {"bindings": []}}
    app.state.outer_door = scripted_door(lambda r: httpx.Response(200, json=empty))
    with TestClient(app, base_url=_LOCAL_URL, client=_LOOPBACK_PEER) as client:
        r = client.post("/mcp", headers=_MCP_HEADERS, json=_INITIALIZE)
        headers = {**_MCP_HEADERS, "mcp-session-id": r.headers["mcp-session-id"]}
        client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )

        def rpc(n: int, method: str, params: dict | None = None) -> dict:
            body = {"jsonrpc": "2.0", "id": n, "method": method}
            if params is not None:
                body["params"] = params
            return _initialize_result(client.post("/mcp", headers=headers, json=body))["result"]

        before = {t["name"] for t in rpc(2, "tools/list")["tools"]}
        assert "list_metrics" in before and "late_metric" not in before

        late = registry / "late-11111111"
        late.mkdir()
        (late / "query_tools.yaml").write_text(_LATE_TOOL, encoding="utf-8")

        after = {t["name"] for t in rpc(3, "tools/list")["tools"]}
        assert after - before == {"late_metric"}
        # アプリが足した書き込みの道具は、突き合わせで消えない
        assert before <= after
        listed = rpc(4, "tools/call", {"name": "list_metrics", "arguments": {}})
        metrics = listed["structuredContent"]["metrics"]
        assert [m["name"] for m in metrics] == ["late_metric"]
        assert metrics[0]["owner"]["kind"] == "dataset"
