# ruff: noqa: E501
"""新しい版の本体が写せなかった合わせのあと、版 1 の ID が外側の口から引けたままである事。

本物の Oxigraph 2 つ（内側・外側）。公開し直し（版 2）の写しを途中で止めると、外側の旗は版 1 のまま。
その間、``/describe``・戸口の問い・``/api/outer/check``・``/health`` がどう見えるか。写しを戻して
合わせると、版 2 の答えになる。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from asterism import substrate
from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
from fastapi.testclient import TestClient

from tests.outer_real import Proc
from tests.test_outer_doors_app import _AUTH, _app, _rows
from tests.test_outer_startup import _seed, _ticket, _wait_outer_built

EX = "https://example.org/t/"
_Q = {"Content-Type": "application/sparql-query"}


def _publish_v2(inner: Proc, did: str) -> str:
    key = substrate.canonical_graph_iri(did)
    v2 = substrate.versioned_graph_iri(did, 2)

    async def go() -> None:
        c = OxigraphClient(OxigraphConfig(base_url=inner.url))
        try:
            await c.sparql_update(
                f'INSERT DATA {{ GRAPH <{v2}> {{ <{EX}p/1> <{EX}p/name> "a2" . <{EX}p/3> <{EX}p/name> "c" . <{EX}p/4> <{EX}p/name> "d" }} }}'
            )
            await substrate.promote_to_canonical(c, key, v2, ticket=_ticket())
        finally:
            await c.aclose()

    asyncio.run(go())
    return v2


def _names(c: TestClient) -> set[str]:
    r = c.post("/outer/query", content="SELECT ?n WHERE { ?s <https://example.org/t/p/name> ?n }", headers=_Q)
    return {b["n"]["value"] for b in _rows(r)}


def test_ids_of_the_previous_version_stay_readable_while_the_new_version_is_not_copied(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    inner, outer = real_pair
    did, _key, v1 = _seed(tmp_path, inner, store="promoted")
    with TestClient(_app(tmp_path, inner, outer)) as c:
        _wait_outer_built(outer)
        mirror = c.app.state.outer_mirror  # type: ignore[attr-defined]
        assert _names(c) == {"a", "b"}
        v2 = _publish_v2(inner, did)
        real_page = mirror._page

        async def broken(graph: str, offset: int, limit: int):  # type: ignore[no-untyped-def]
            rows = await real_page(graph, offset, limit)
            return rows[:1] if graph == v2 else rows  # 版 2 だけ、途中で止まる

        mirror._page = broken
        res = c.post("/api/outer/sync", headers=_AUTH)
        assert res.status_code == 200 and res.json()["failed"], res.text
        # 版 1 の ID（内側では版 2 に無い p/2）が、外側から引ける。版 2 だけの p/3 は、まだ無い
        assert c.get("/describe", params={"iri": f"{EX}p/2"}, headers={"Accept": "text/turtle"}).status_code == 200
        assert c.get("/describe", params={"iri": f"{EX}p/3"}, headers={"Accept": "text/turtle"}).status_code == 404
        assert _names(c) == {"a", "b"}  # 戸口の問いは版 1 の答え
        # 遅れ 1・食い違い 0（遅れとして見える）
        rep = c.get("/api/outer/check", headers=_AUTH).json()
        assert rep["mismatch"] == 0 and rep["lag"] == 1 and rep["leaks"] == [], rep["graphs"]
        assert c.get("/health").json().get("outer_sync_error"), "写しの失敗が /health に見える"
        assert {r["graph"] for r in rep["graphs"] if r["state"] == "lag"} == {v2}
        assert v1 in {b["g"]["value"] for b in _rows(c.post("/api/sparql", json={"query": "SELECT DISTINCT ?g WHERE { GRAPH ?g {} }"}, headers=_AUTH))}
        # 写しを戻して、もう一度合わせる → 版 2 の答え
        mirror._page = real_page
        res = c.post("/api/outer/sync", headers=_AUTH)
        assert res.status_code == 200 and not res.json()["failed"], res.text
        assert c.get("/describe", params={"iri": f"{EX}p/3"}, headers={"Accept": "text/turtle"}).status_code == 200
        assert c.get("/describe", params={"iri": f"{EX}p/2"}, headers={"Accept": "text/turtle"}).status_code == 410  # 版 2 に無い ID: 404 ではなく「更新で無くなりました」（Step 5）
        assert _names(c) == {"a2", "c", "d"}
        rep = c.get("/api/outer/check", headers=_AUTH).json()
        assert rep["mismatch"] == 0 and rep["lag"] == 0
