# ruff: noqa: E501, RUF001
"""外側の確かめのグラフ（Step 6a）が、読み範囲に入り・``/describe`` に出る事の検査。本物の Oxigraph 2 つ。

内側に、線（確かめた記録つき）・確認済みでない知識の行・確認済みの知識の行を置き、起動の合わせで外側に
確かめのグラフが出来る事を確かめる。名前つきの範囲で SPARQL で読める・既定のグラフには入らない・
``/describe`` の HTML に 1 行の文・Turtle に行が添う・返事の順（404）は変わらない。
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from asterism import crosswalk_runtime as cw
from asterism import record_ticket as rt
from asterism import records as rec
from asterism import substrate
from asterism import verification_graph as vg
from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
from asterism.records_testing import RecordBuilder
from fastapi.testclient import TestClient

from asterism_api.main import build_app
from tests.outer_real import Proc
from tests.test_outer_startup import _seed, _settings, _ticket, _wait_outer_built

EX = "https://example.org/t/"
KN = "https://kumagallium.github.io/asterism/knowledge/"
KN_REVIEW_STATE = "https://kumagallium.github.io/asterism/vocab/knowledge#reviewState"
XW = "https://kumagallium.github.io/asterism/crosswalk/vocab#"
A, B = "https://standard.example/qk/A", "https://standard.example/qk/B"


def _wait_verification(outer: Proc, subject: str, timeout: float = 60.0) -> None:
    """確かめのグラフは裏で作る。条件（その主語の行が出る）を、上限つきで待つ。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if outer.select(f"SELECT ?o WHERE {{ GRAPH <{vg.GRAPH}> {{ <{subject}> <{vg.KIND}> ?o }} }}"):
            return
        time.sleep(0.1)
    raise AssertionError("verification graph was not built")


def _seed_verification(inner: Proc, vgraph: str) -> str:
    """線のノード 1 つ（人が見て確かめた）・確認済みでない知識の行・確認済みの知識の行を内側へ置く。"""
    node = cw._alignment_iri(A, "subClassOf", B)

    async def go() -> None:
        c = OxigraphClient(OxigraphConfig(base_url=inner.url))
        try:
            await c.sparql_update(
                f"INSERT DATA {{ GRAPH <{vgraph}> {{ "
                f'<{KN}c1> <{KN_REVIEW_STATE}> "candidate" . <{KN}c2> <{KN_REVIEW_STATE}> "verified" }} '
                f"GRAPH <{substrate.ALIGNMENT_GRAPH}> {{ <{node}> a <{XW}Alignment> ; "
                f'<{XW}alignSource> <{A}> ; <{XW}alignTarget> <{B}> ; <{XW}alignRelation> "subClassOf" }} }}'
            )
            await substrate.mark_graph_promoted(c, substrate.ALIGNMENT_GRAPH, ticket=_ticket())
            rb = RecordBuilder()
            line = rt.line_fact(A, "subClassOf", B)
            rb.confirm(line, at="2026-12-01T09:00:00Z")
            rb.placement(line)
            await rb.write(c)
        finally:
            await c.aclose()

    asyncio.run(go())
    return node


def test_verification_graph_is_readable_by_name_and_described(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    inner, outer = real_pair
    _did, _key, vgraph = _seed(tmp_path, inner, store="promoted")
    node = _seed_verification(inner, vgraph)
    s = _settings(tmp_path, inner, outer)
    s.api_token = "test-token"
    s.expose_raw_sparql = True
    with TestClient(build_app(s, start_watcher=False)) as c:
        _wait_outer_built(outer)
        assert c.get("/health").json()["outer_store"] == "ok"
        _wait_verification(outer, node)
        # 遅れが /health に出る（数と語だけ。作り終えれば世代の差は 0）
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            ov = c.get("/health").json().get("outer_verification", {})
            if ov.get("state") == "ok":
                break
            time.sleep(0.1)
        assert ov["state"] == "ok" and ov["generation_gap"] == 0 and ov["lag_seconds"] == 0
        assert ov["as_of"] >= "2026-12-01T09:00:00Z"  # 読んだ記録の最も新しい時刻（起動の置いた記録を含む）
        # 外側に確かめのグラフが出来ている（内側には別に置かない）
        assert outer.select(f"SELECT ?o WHERE {{ GRAPH <{vg.GRAPH}> {{ <{node}> <{vg.KIND}> ?o }} }}")
        assert not inner.select(f"SELECT ?o WHERE {{ GRAPH <{vg.GRAPH}> {{ ?s ?p ?o }} }} LIMIT 1")
        # 名前つきの範囲で、鍵なしの戸口から SPARQL で読める
        q = (
            f"SELECT ?k ?b WHERE {{ GRAPH <{vg.GRAPH}> {{ <{node}> <{vg.KIND}> ?k }} "
            f"OPTIONAL {{ GRAPH <{vg.GRAPH}> {{ <{node}> <{vg.BASIS}> ?b }} }} }}"
        )
        r = c.post("/outer/query", content=q, headers={"Content-Type": "application/sparql-query"})
        rows = r.json()["results"]["bindings"]
        assert r.status_code == 200 and rows[0]["k"]["value"] == vg.value_iri("seenByPerson")
        # 値の label も同じグラフから読める（語を外から読める）
        r = c.post(
            "/outer/query",
            content=f"SELECT ?l WHERE {{ GRAPH <{vg.GRAPH}> {{ <{vg.value_iri('seenByPerson')}> <{vg.RDFS_LABEL}> ?l }} }}",
            headers={"Content-Type": "application/sparql-query"},
        )
        assert {b["l"]["value"] for b in r.json()["results"]["bindings"]} == {
            "人が見て確かめた",
            "Confirmed by a person who saw it",
        }
        # 既定のグラフには入らない（GRAPH を書かない問いでは出てこない）
        r = c.post(
            "/outer/query",
            content=f"SELECT ?s WHERE {{ ?s <{vg.KIND}> ?k }}",
            headers={"Content-Type": "application/sparql-query"},
        )
        assert r.json()["results"]["bindings"] == []
        # /describe（HTML）: 1 行の文。label を使う
        r = c.get("/describe", params={"iri": node})
        assert r.status_code == 200
        assert "人が見て確かめた（2026-12-01）" in r.text
        assert "（UTC）の時点の記録から" in r.text
        r = c.get("/describe", params={"iri": node, "lang": "en"})
        assert "Confirmed by a person who saw it (2026-12-01)" in r.text
        # 確認済みでない知識の行: 確かめなし・人の確認なしで入った
        r = c.get("/describe", params={"iri": f"{KN}c1"})
        assert r.status_code == 200 and "確かめなし（人の確認なしで入った）" in r.text
        # 確認済みの知識の行には何も添わない（P3 の「家から来た」で埋める）・確かめのグラフに無い物にも添わない
        for iri in (f"{KN}c2", f"{EX}p/1"):
            r = c.get("/describe", params={"iri": iri})
            assert r.status_code == 200 and "verification" not in r.text.replace("vocab/verification", "")
        # /describe（Turtle）: そのグラフの行を添える
        r = c.get("/describe", params={"iri": node}, headers={"Accept": "text/turtle"})
        assert r.status_code == 200
        assert f"{vg.NS}kind" in r.text and "seenByPerson" in r.text and "2026-12-01T09:00:00Z" in r.text
        assert f"{vg.NS}asOf" in r.text and f"{vg.NS}recordGeneration" in r.text  # 遅れを機械にも読めるように
        r = c.get("/describe", params={"iri": f"{KN}c2"}, headers={"Accept": "text/turtle"})
        assert r.status_code == 200 and vg.NS not in r.text
        # 返事の順は変わらない（知らない ID は 404。確かめのグラフが在っても）
        for hdr in ({}, {"Accept": "text/turtle"}):
            assert c.get("/describe", params={"iri": f"{EX}nowhere"}, headers=hdr).status_code == 404
        # 確かめのグラフの語の IRI 自体は、公開データの ID ではない（404）
        assert c.get("/describe", params={"iri": vg.value_iri("seenByPerson")}).status_code == 404


def test_a_published_version_without_a_confirmation_is_marked_unverified(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    """人の確かめの記録が無い版（札を通さずに公開した物＝起動の最初の写しが、型の前から在る物として
    置いた）は、外側で「確かめなし・分からない」。人が見て確かめた、とは読めない。記録の内側のグラフ自体は
    外側へ出ない。"""
    inner, outer = real_pair
    _did, _key, vgraph = _seed(tmp_path, inner, store="promoted")
    s = _settings(tmp_path, inner, outer)
    with TestClient(build_app(s, start_watcher=False)):
        _wait_outer_built(outer)
        _wait_verification(outer, vgraph)
        rows = outer.select(
            f"SELECT ?p ?o WHERE {{ GRAPH <{vg.GRAPH}> {{ <{vgraph}> ?p ?o }} }}"
        )
        got = {b["p"]["value"]: b["o"]["value"] for b in rows}
        assert got == {
            vg.KIND: vg.value_iri("unverified"),
            vg.BASIS: vg.value_iri("unknown"),
        }
    assert rec.RECORDS_GRAPH not in {
        b["g"]["value"] for b in outer.select("SELECT DISTINCT ?g WHERE { GRAPH ?g {} }")
    }
