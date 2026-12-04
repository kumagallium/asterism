# ruff: noqa: E501
"""``provenance_of`` が、鎖の各段に外側の確かめのグラフの ``verification`` を足す検査（Step 6a）。

足すだけの欄: 確かめのグラフに在る段だけに付く。無い段・グラフ自体が無い配備は、今までの返事のまま。
"""

from __future__ import annotations

import json

import rdflib
from asterism import verification_graph as vg
from asterism.starrydata import DEFAULT_ONTOLOGY, DEFAULT_RESOURCE

from asterism_mcp.tools import provenance_of

SD = DEFAULT_ONTOLOGY
SDR = DEFAULT_RESOURCE

_TTL = f"""
@prefix sd: <{SD}> .
@prefix schema: <https://schema.org/> .
@prefix prov: <http://www.w3.org/ns/prov#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
<{SDR}paper/1> a sd:Paper ; schema:name "SnSe paper" .
<{SDR}sample/1-1> a sd:Sample ; sd:compositionString "SnSe" ; sd:fromPaper <{SDR}paper/1> .
<{SDR}curve/1-1-1> a sd:Curve ; sd:propertyY "ZT" ; sd:yMax "2.6"^^xsd:double ;
    sd:figureName "Fig.3" ; sd:ofSample <{SDR}sample/1-1> ;
    prov:wasGeneratedBy <{SDR}ingestion/1> .
<{SDR}ingestion/1> a sd:IngestionActivity ; prov:atTime "2026-05-01T00:00:00Z"^^xsd:dateTime .
"""

_VERIFICATION = f"""
@prefix v: <{vg.NS}> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
<{SDR}curve/1-1-1> v:kind v:seenByPerson ; v:role v:person ; v:at "2026-12-01T09:00:00Z"^^xsd:dateTime .
<{SDR}sample/1-1> v:kind v:unverified ; v:basis v:unreviewedSource .
"""


def _client(*, with_verification: bool):  # type: ignore[no-untyped-def]
    g = rdflib.ConjunctiveGraph()
    g.parse(data=_TTL, format="turtle")
    if with_verification:
        g.get_context(rdflib.URIRef(vg.GRAPH)).parse(data=_VERIFICATION, format="turtle")

    class _Local:
        async def sparql_select(self, query: str) -> dict:
            raw = g.query(query).serialize(format="json")
            if isinstance(raw, bytes):
                raw = raw.decode()
            return json.loads(raw)

    return _Local()


async def test_steps_in_the_verification_graph_carry_the_field() -> None:
    out = await provenance_of(f"{SDR}curve/1-1-1", _client(with_verification=True))
    steps = {s["step"]: s for s in out["chain"]}
    cv = dict(steps["curve"]["verification"])
    # 時刻の書き方はエンジンが決める（Z か +00:00）。日時は同じ
    assert cv.pop("at").startswith("2026-12-01T09:00:00")
    assert cv == {"kind": "seenByPerson", "role": "person"}
    assert steps["sample"]["verification"] == {"kind": "unverified", "basis": "unreviewedSource"}
    # 確かめのグラフに無い段には付かない（足すだけの欄）
    assert "verification" not in steps["paper"]
    assert "verification" not in steps["ingestion"]


async def test_without_the_graph_the_answer_is_what_it_was() -> None:
    out = await provenance_of(f"{SDR}curve/1-1-1", _client(with_verification=False))
    assert out["found"] is True
    assert all("verification" not in s for s in out["chain"])
    assert [s["step"] for s in out["chain"]][:3] == ["curve", "sample", "paper"]
