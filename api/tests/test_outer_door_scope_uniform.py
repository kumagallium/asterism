# ruff: noqa: E501
"""範囲の外の名前は、種類によらず同じ返事（取り下げた・未公開・下書き・控え・もともと無い名前を区別させない）。

* ``FROM``／``FROM NAMED`` に書くと、状態コード・本文・ヘッダが完全に同じ 400 ``outside_scope``
* ``GRAPH <名前>`` で名指しすると、どれも同じ空の答え
* 取り下げの直後に古い名前を持つ MCP の呼び手・togomcp の例の問いには、何が起きたかと次の一手が分かる文
"""

from __future__ import annotations

import asyncio
import json
import statistics
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from asterism import substrate
from asterism.store_outer import OuterStore
from fastapi.testclient import TestClient

from asterism_api.outer_door import (
    OUTSIDE_SCOPE_MESSAGE,
    DoorSettings,
    DoorTransport,
    OuterDoor,
)
from tests.outer_real import Proc, oxigraph_binary
from tests.test_outer_door import (
    BUILT,
    DRAFT,
    EX,
    KEY,
    OLD_VG,
    RECORDS,
    RETRACTED_VG,
    SYNCED,
    TMP,
    UNPUB_ID,
    VG,
    make_app,
    seed_outer,
)

_HDR = {"Content-Type": "application/sparql-query"}


def _names() -> dict[str, str]:
    return {
        "retracted-version": RETRACTED_VG,
        "retracted-ontology": substrate.ontology_graph_iri("dataset-bbbbbbbb"),
        "superseded-version": OLD_VG,
        "unpublished-meta": substrate.meta_graph_iri(UNPUB_ID),
        "draft": DRAFT,
        "records": RECORDS,
        "synced-bookkeeping": SYNCED,
        "built-mark": BUILT,
        "tmp": TMP,
        "control": substrate.CONTROL_GRAPH_IRI,
        "never-existed": "https://example.test/graph/never-existed-9f3a",
    }


@pytest.fixture
def outer(tmp_path: Path) -> Iterator[Proc]:
    if oxigraph_binary() is None:
        pytest.skip("no oxigraph binary")
    p = Proc(tmp_path / "outer", ["--timeout-s", "60"])
    seed_outer(p)
    try:
        yield p
    finally:
        p.stop()


def _shape(r: httpx.Response) -> tuple[int, str, tuple[tuple[str, str], ...]]:
    headers = tuple(sorted((k.lower(), v) for k, v in r.headers.items() if k.lower() not in ("date", "content-length")))
    return r.status_code, r.text, headers


def test_every_kind_of_outside_name_gets_the_same_answer(outer: Proc) -> None:
    with TestClient(make_app(outer.url)) as c:
        for tmpl in (
            "SELECT * FROM <{n}> WHERE {{ ?s ?p ?o }}",
            "SELECT * FROM <{v}> FROM NAMED <{n}> WHERE {{ GRAPH ?g {{ ?s ?p ?o }} }}",
            "ASK FROM <{n}> {{ ?s ?p ?o }}",
            "DESCRIBE <{e}> FROM <{n}>",
            "CONSTRUCT {{ ?s ?p ?o }} FROM <{n}> WHERE {{ ?s ?p ?o }}",
        ):
            shapes = {}
            for kind, n in _names().items():
                text = tmpl.format(n=n, v=VG, e=EX + "public/1")
                shapes[kind] = _shape(c.post("/outer/query", content=text, headers=_HDR))
            first = next(iter(shapes.values()))
            assert first[0] == 400
            body = json.loads(first[1])["detail"]
            assert body["code"] == "outer_door.outside_scope" and body["message"] == OUTSIDE_SCOPE_MESSAGE
            for kind, sh in shapes.items():
                assert sh == first, (tmpl, kind)  # 状態・本文・ヘッダが完全に同じ
        # GRAPH <名前> で名指し: どれも同じ空の答え（400 ではない）
        empties = {}
        for kind, n in _names().items():
            empties[kind] = _shape(c.post("/outer/query", content=f"SELECT * WHERE {{ GRAPH <{n}> {{ ?s ?p ?o }} }}", headers=_HDR))
        first = next(iter(empties.values()))
        assert first[0] == 200 and json.loads(first[1])["results"]["bindings"] == []
        assert all(v == first for v in empties.values()), {k: v for k, v in empties.items() if v != first}


def test_the_time_to_answer_does_not_depend_on_the_kind_of_name(outer: Proc) -> None:
    with TestClient(make_app(outer.url)) as c:
        med: dict[str, float] = {}
        for kind, n in _names().items():
            xs = []
            for _ in range(12):
                t0 = time.perf_counter()
                c.post("/outer/query", content=f"SELECT * FROM <{n}> WHERE {{ ?s ?p ?o }}", headers=_HDR)
                xs.append(time.perf_counter() - t0)
            med[kind] = statistics.median(xs)
        # 上流の問いに入る前に断る（同じ道）ので、時間に目立つ差は無い（共有の機械の揺れを許して 50 ms）
        assert max(med.values()) - min(med.values()) < 0.05, med


def _gone_flag(outer: Proc) -> None:
    """取り下げ（旗を外す）。"""
    outer.update(f"DELETE WHERE {{ GRAPH <{substrate.CONTROL_GRAPH_IRI}> {{ <{KEY}> ?p ?o }} }}")


def test_an_mcp_caller_with_a_stale_list_gets_a_message_that_says_what_to_do(outer: Proc) -> None:
    fastmcp = pytest.importorskip("fastmcp")
    from asterism_mcp.server import OUTSIDE_SCOPE_MESSAGE as MCP_MESSAGE
    from asterism_mcp.server import Settings, build_server

    assert MCP_MESSAGE == OUTSIDE_SCOPE_MESSAGE  # 戸口の文と同じ文

    async def go() -> None:
        door = OuterDoor(DoorSettings(outer_url=outer.url))
        store = OuterStore.over(DoorTransport(door))
        server = build_server(Settings({"ASTERISM_EXPOSE_RAW_SPARQL": "1"}), store=store)
        try:
            async with fastmcp.Client(server) as client:
                q = f"SELECT ?s WHERE {{ ?s <{EX}name> ?n }}"
                ok = await client.call_tool("sparql_query", {"query": f"SELECT ?s FROM <{VG}> WHERE {{ ?s <{EX}name> ?n }}"}, raise_on_error=False)
                assert not ok.is_error  # 取り下げる前は、一覧の名前で読める
                await asyncio.to_thread(_gone_flag, outer)  # 取り下げ
                stale = await client.call_tool("sparql_query", {"query": f"SELECT ?s FROM <{VG}> WHERE {{ ?s <{EX}name> ?n }}"}, raise_on_error=False)
                never = await client.call_tool("sparql_query", {"query": f"SELECT ?s FROM <https://example.test/graph/never-existed> WHERE {{ ?s <{EX}name> ?n }}"}, raise_on_error=False)
                del q
                # sparql_query は、自分の前検査の誤りを {error, columns, rows, count} で返す（今までの形）。
                # 取り下げた名前でも、もともと無い名前でも、同じ文（次の一手＝一覧の取り直し）
                for res in (stale, never):
                    assert not res.is_error and res.data is not None
                    text = res.data["error"]
                    assert OUTSIDE_SCOPE_MESSAGE in text and "一覧を取り直して" in text
                    assert "取り下げ" not in text and "存在" not in text
                    assert res.data["rows"] == [] and res.data["count"] == 0
                # 在った名前と無かった名前で、文は（呼び手が書いた名前の所を除いて）完全に同じ
                a = stale.data["error"].replace(VG, "<N>")
                b = never.data["error"].replace("https://example.test/graph/never-existed", "<N>")
                assert a == b
        finally:
            await store.aclose()
            await door.aclose()

    asyncio.run(go())


def test_togomcp_example_queries_after_a_withdrawal_get_the_same_400(outer: Proc) -> None:
    """togomcp の例の問い（``FROM <公開中の版>`` を足した物）は、取り下げの直後に同じ 400 になる。"""
    from asterism_api import togomcp_sync

    mie = "schema_info:\n  title: x\nsparql_query_examples:\n  - title: plain\n    query: |\n      SELECT ?s WHERE { ?s ?p ?o } LIMIT 5\n"
    import yaml

    doc = yaml.safe_load(togomcp_sync.project_mie(mie, endpoint_url="http://oxigraph:7878/query", live_graph=VG))
    example = doc["sparql_query_examples"][0]["query"]
    assert f"FROM <{VG}>" in example
    with TestClient(make_app(outer.url)) as c:
        before = c.post("/outer/query", content=example, headers=_HDR)
        assert before.status_code == 200
        _gone_flag(outer)
        after = c.post("/outer/query", content=example, headers=_HDR)
        assert after.status_code == 400
        d = after.json()["detail"]
        assert d["code"] == "outer_door.outside_scope" and d["message"] == OUTSIDE_SCOPE_MESSAGE
        # もともと無い名前の例と、完全に同じ
        other = example.replace(VG, "https://example.test/graph/never-existed")
        assert _shape(c.post("/outer/query", content=other, headers=_HDR)) == _shape(after)


# --- 中継（nginx）の設定: 準備中と同じ形の 503 の JSON ------------------------------------------

ROOT = Path(__file__).resolve().parents[2]


def test_the_relay_answers_a_json_503_when_the_door_is_down() -> None:
    import re

    conf = (ROOT / "infra/outer-relay/default.conf.template").read_text(encoding="utf-8")
    assert "error_page 502 503 504 = @not_ready;" in conf
    assert "location @not_ready" in conf and "default_type application/json;" in conf
    code_lines = [ln for ln in conf.splitlines() if not ln.strip().startswith("#")]
    assert not [ln for ln in code_lines if "proxy_intercept_errors" in ln]  # 戸口が返した 503／504 の JSON はそのまま通す
    m = re.search(r"return 503 '(\{.*\})';", conf)
    assert m, "return 503 の JSON が無い"
    body = json.loads(m.group(1))
    from asterism_api.outer_door import OuterNotReady

    ref = OuterNotReady("building")
    assert body == {"detail": {"code": ref.code, "message": ref.message}}  # 戸口の準備中の本文と同じ
    assert "Retry-After" in conf and "nosniff" in conf
    # /query 以外の 404・メソッドの拒否は今までどおり
    assert "location / {\n        return 404;" in conf and "limit_except GET POST { deny all; }" in conf
    # 開発の compose も本番の compose も、同じ設定（テンプレート）の中継
    import yaml

    for name in ("compose.yaml", "compose.prod.yaml"):
        svc = yaml.safe_load((ROOT / name).read_text())["services"]["oxigraph"]
        assert any("outer-relay/default.conf.template" in str(v) for v in svc["volumes"]), name


def test_a_door_refusal_in_the_middle_of_a_tool_call_is_an_error_with_the_next_step() -> None:
    """一覧を取ったあとの取り下げで、戸口が ``outside_scope`` を返したときの道具の誤り（``isError``・文）。"""
    fastmcp = pytest.importorskip("fastmcp")
    from asterism.store_outer import OuterReadError
    from asterism_mcp.server import Settings, build_server

    class _Store:
        async def ping(self) -> bool:
            return True

        async def sparql_select(self, q: str) -> dict:
            raise OuterReadError(400, "outer_door.outside_scope", OUTSIDE_SCOPE_MESSAGE)

    async def go() -> None:
        server = build_server(Settings({}), store=_Store())  # type: ignore[arg-type]
        async with fastmcp.Client(server) as client:
            for name, args in (("schema_summary", {}), ("provenance_of", {"iri": "https://x/a"})):
                res = await client.call_tool(name, args, raise_on_error=False)
                assert res.is_error, name
                text = res.content[0].text  # type: ignore[union-attr]
                assert OUTSIDE_SCOPE_MESSAGE in text and "一覧を取り直して" in text, (name, text)
                assert "取り下げ" not in text and "存在" not in text

    asyncio.run(go())
