"""Real-mode endpoint tests for the demo-agent.

``scripts/verify_demo.py`` exercises the routing + compose helpers directly;
this hits the actual FastAPI endpoints in **real** mode by injecting an
in-memory SPARQL client (rdflib) into the app, so the ``/demo/ask`` and
``/demo/provenance`` real branches are covered without a live Oxigraph.

Run: pytest demo-agent/test_app.py
"""

from __future__ import annotations

import json
import re
import types

import rdflib
from fastapi.testclient import TestClient

import app as demo
from asterism.starrydata import DEFAULT_ONTOLOGY as SD
from asterism.starrydata import DEFAULT_RESOURCE as SDR

_TTL = f"""
@prefix sd: <{SD}> .
@prefix schema: <https://schema.org/> .
@prefix prov: <http://www.w3.org/ns/prov#> .
@prefix dcterms: <http://purl.org/dc/terms/> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .

<{SDR}paper/1> a sd:Paper ; schema:name "SnSe paper" ; dcterms:identifier "10.1/x" ;
    prov:wasGeneratedBy <{SDR}ingestion/1> .
<{SDR}sample/1-1> a sd:Sample ; sd:compositionString "SnSe" ; schema:name "s" ;
    sd:fromPaper <{SDR}paper/1> ; prov:wasGeneratedBy <{SDR}ingestion/1> .
<{SDR}curve/1-1-1> a sd:Curve ; sd:propertyY "ZT" ; sd:yMax "2.6"^^xsd:double ;
    sd:figureName "Fig.3" ; sd:ofSample <{SDR}sample/1-1> ;
    prov:wasGeneratedBy <{SDR}ingestion/1> , <{SDR}digitization/1> .
<{SDR}curve/1-1-2> a sd:Curve ; sd:propertyY "ZT" ; sd:yMax "13000.0"^^xsd:double ;
    sd:ofSample <{SDR}sample/1-1> ; prov:wasGeneratedBy <{SDR}ingestion/1> .
<{SDR}ingestion/1> a sd:IngestionActivity ;
    prov:atTime "2026-05-01T00:00:00Z"^^xsd:dateTime .
<{SDR}digitization/1> a sd:DigitizationActivity ;
    prov:atTime "2020-01-01T00:00:00Z"^^xsd:dateTime .
"""


class _LocalClient:
    def __init__(self, graph: rdflib.Graph) -> None:
        self._g = graph

    async def sparql_select(self, query: str) -> dict:
        raw = self._g.query(query).serialize(format="json")
        if isinstance(raw, bytes):
            raw = raw.decode()
        return json.loads(raw)


def _real_client(monkeypatch) -> TestClient:
    g = rdflib.ConjunctiveGraph()  # quad store: canonical-scope reads use GRAPH (#20 P3)
    g.parse(data=_TTL, format="turtle")
    demo._state["client"] = _LocalClient(g)
    monkeypatch.setattr(demo, "_REAL", True)
    # The raw-SPARQL escape now defaults CLOSED; the real-mode relay tests need it
    # on. Tests that assert the withheld (topology-B) behaviour override this back
    # to False explicitly.
    monkeypatch.setattr(demo, "_EXPOSE_RAW_SPARQL", True)
    return TestClient(demo.app)


def test_ask_zt_real_endpoint(monkeypatch) -> None:
    monkeypatch.setenv("ASTERISM_BUNDLED_TOOLS", "1")  # exercises the bundled examples
    client = _real_client(monkeypatch)
    body = client.post(
        "/demo/ask", json={"question": "ZTが最も高い熱電材料は？"}
    ).json()
    assert "ZT" in body["answer"]
    assert body["citations"], "expected at least one citation"
    # the 13000 outlier must be excluded and reported honestly
    assert body["notes"], "expected a data-quality note for the excluded outlier"


def test_provenance_real_endpoint(monkeypatch) -> None:
    client = _real_client(monkeypatch)
    body = client.get("/demo/provenance", params={"iri": f"{SDR}curve/1-1-1"}).json()
    steps = [s["step"] for s in body["chain"]]
    assert steps[0] == "curve"
    assert "ingestion" in steps


def test_health_reports_mode() -> None:
    assert TestClient(demo.app).get("/health").json()["mode"] in {"mock", "real"}


# --- #18 schema-agnostic foundation endpoints (real mode) ------------------


def test_schema_endpoint_introspects_vocabulary(monkeypatch) -> None:
    client = _real_client(monkeypatch)
    body = client.get("/demo/schema").json()
    class_names = {re.split(r"[/#]", c["iri"])[-1] for c in body["classes"]}
    # The fixture has Curve / Sample / Paper plus the activity classes.
    assert {"Curve", "Sample", "Paper"} <= class_names
    pred_iris = {p["iri"] for p in body["predicates"]}
    assert f"{SD}propertyY" in pred_iris
    # Every class carries a (possibly empty) predicate shape.
    assert all("predicates" in s for s in body["class_shapes"])


def test_sparql_endpoint_runs_select(monkeypatch) -> None:
    client = _real_client(monkeypatch)
    q = (
        f"SELECT ?c ?y WHERE {{ ?c <{SD}propertyY> \"ZT\" ; "
        f"<{SD}yMax> ?y }} ORDER BY DESC(?y)"
    )
    body = client.post("/demo/sparql", json={"query": q}).json()
    assert body["columns"] == ["c", "y"]
    assert body["count"] == 2  # curve 1-1-1 and the 13000 outlier
    assert body["rows"][0]["y"]["value"].startswith("13000")


def test_sparql_endpoint_rejects_update(monkeypatch) -> None:
    client = _real_client(monkeypatch)
    body = client.post(
        "/demo/sparql", json={"query": "DELETE WHERE { ?s ?p ?o }"}
    ).json()
    assert "error" in body and body["rows"] == []


def test_demo_sparql_disabled_returns_403(monkeypatch) -> None:
    """Exposure profile = typed-only: /demo/sparql is withheld (ADR)."""
    monkeypatch.setattr(demo, "_EXPOSE_RAW_SPARQL", False)
    r = TestClient(demo.app).post(
        "/demo/sparql", json={"query": "SELECT ?s WHERE { ?s ?p ?o } LIMIT 1"}
    )
    assert r.status_code == 403


# --- #18 LLM NL->SPARQL escape (auto-fallback) ------------------------------

_EX = "https://example.org/"
_CUSTOM_TTL = f"""
@prefix ex: <{_EX}> .
ex:w1 a ex:Widget ; ex:name "alpha" .
ex:w2 a ex:Widget ; ex:name "beta" .
"""


def _block(**kw) -> types.SimpleNamespace:
    return types.SimpleNamespace(**kw)


class _FakeMessages:
    def __init__(self, outer: "_FakeAnthropic") -> None:
        self._outer = outer

    def create(self, **kwargs):
        self._outer.calls.append(kwargs)
        resp = self._outer.scripted[self._outer.i]
        self._outer.i += 1
        return resp


class _FakeAnthropic:
    """Scripts a fixed sequence of Messages API responses, records every call."""

    def __init__(self, scripted: list) -> None:
        self.scripted = scripted
        self.i = 0
        self.calls: list[dict] = []
        self.messages = _FakeMessages(self)


def _custom_schema_client(monkeypatch, fake: _FakeAnthropic) -> TestClient:
    g = rdflib.ConjunctiveGraph()  # quad store: canonical-scope reads use GRAPH (#20 P3)
    g.parse(data=_CUSTOM_TTL, format="turtle")
    demo._state["client"] = _LocalClient(g)
    monkeypatch.setattr(demo, "_REAL", True)
    monkeypatch.setitem(demo._state, "anthropic_factory", lambda _key: fake)
    return TestClient(demo.app)


def test_llm_escape_fires_when_typed_path_empty(monkeypatch) -> None:
    # Typed tools look for sd:Sample etc., absent in this custom schema → the
    # escape must engage, run the model's SPARQL on the real graph, and answer.
    select = (
        f"SELECT ?w ?n WHERE {{ ?w a <{_EX}Widget> ; <{_EX}name> ?n }}"
    )
    fake = _FakeAnthropic(
        [
            _block(content=[_block(type="tool_use", id="t1", name="run_sparql", input={"query": select})]),
            _block(
                content=[
                    _block(
                        type="tool_use",
                        id="t2",
                        name="submit_answer",
                        input={
                            "answer": "Widget は 2 件あります（alpha, beta）。",
                            "citations": [{"iri": f"{_EX}w1", "kind": "Widget", "label": "alpha"}],
                        },
                    )
                ]
            ),
        ]
    )
    client = _custom_schema_client(monkeypatch, fake)

    body = client.post(
        "/demo/ask", json={"question": "Widget は何件ありますか？"},
        headers={"X-API-Key": "sk-test"},
    ).json()

    assert "Widget" in body["answer"]
    assert body["citations"][0]["iri"] == f"{_EX}w1"
    # The model's query is disclosed via the dedicated `sparql` field (UI panel),
    # and it was actually executed + fed back to the model.
    assert select in body["sparql"]
    fed_back = json.dumps(fake.calls[1]["messages"], ensure_ascii=False)
    assert "alpha" in fed_back  # the real rows reached the model on turn 2


def test_llm_escape_discloses_from_merged_query(monkeypatch) -> None:
    # When the data lives in a canonical named graph, the escape's SELECT is
    # rewritten to read the cross-dataset FROM-merge (#20); the disclosure must
    # show that effective query (with FROM), not the raw model SELECT.
    from asterism.substrate import (
        CONTROL_GRAPH_IRI,
        LEGACY_DATASET_ID,
        STATUS_PREDICATE,
        STATUS_PROMOTED,
        canonical_graph_iri,
    )

    legacy = canonical_graph_iri(LEGACY_DATASET_ID)
    ds = rdflib.ConjunctiveGraph()
    ds.get_context(rdflib.URIRef(legacy)).parse(data=_CUSTOM_TTL, format="turtle")
    # Flag the canonical graph promoted (as ingest+promote would) so the FROM-merge
    # — which enumerates only promoted canonical graphs — includes it.
    ds.get_context(rdflib.URIRef(CONTROL_GRAPH_IRI)).add(
        (rdflib.URIRef(legacy), rdflib.URIRef(STATUS_PREDICATE), rdflib.Literal(STATUS_PROMOTED))
    )
    demo._state["client"] = _LocalClient(ds)
    monkeypatch.setattr(demo, "_REAL", True)

    select = f"SELECT ?w ?n WHERE {{ ?w a <{_EX}Widget> ; <{_EX}name> ?n }}"
    fake = _FakeAnthropic(
        [
            _block(content=[_block(type="tool_use", id="t1", name="run_sparql", input={"query": select})]),
            _block(
                content=[
                    _block(
                        type="tool_use",
                        id="t2",
                        name="submit_answer",
                        input={"answer": "Widget は 2 件です。", "citations": []},
                    )
                ]
            ),
        ]
    )
    monkeypatch.setitem(demo._state, "anthropic_factory", lambda _key: fake)
    body = TestClient(demo.app).post(
        "/demo/ask", json={"question": "Widget は何件？"}, headers={"X-API-Key": "sk-test"}
    ).json()

    assert "Widget" in body["answer"]
    assert any(f"FROM <{legacy}>" in s for s in body["sparql"])  # effective query disclosed
    assert select not in body["sparql"]  # the raw SELECT was rewritten
    # The FROM-merged query actually returned the rows (fed back to the model).
    fed_back = json.dumps(fake.calls[1]["messages"], ensure_ascii=False)
    assert "alpha" in fed_back


def test_llm_escape_requires_key(monkeypatch) -> None:
    # Same empty-typed-path situation, but no API key → no LLM, just a hint.
    monkeypatch.delenv("ASTERISM_LLM_KEY_ANTHROPIC", raising=False)  # no server fallback
    fake = _FakeAnthropic([])
    client = _custom_schema_client(monkeypatch, fake)
    body = client.post("/demo/ask", json={"question": "Widget は何件？"}).json()
    assert fake.calls == []  # the LLM was never invoked
    assert any("API キー" in n for n in body["notes"])


def test_server_key_fallback_fires_without_header_key(monkeypatch) -> None:
    # Option A: no X-API-Key header, but the operator configured a server-side key
    # (ASTERISM_LLM_KEY_ANTHROPIC) → the escape must fire using that fallback key.
    select = f"SELECT ?w ?n WHERE {{ ?w a <{_EX}Widget> ; <{_EX}name> ?n }}"
    fake = _FakeAnthropic(
        [
            _block(content=[_block(type="tool_use", id="t1", name="run_sparql", input={"query": select})]),
            _block(
                content=[
                    _block(
                        type="tool_use",
                        id="t2",
                        name="submit_answer",
                        input={
                            "answer": "Widget は 2 件あります。",
                            "citations": [{"iri": f"{_EX}w1", "kind": "Widget", "label": "alpha"}],
                        },
                    )
                ]
            ),
        ]
    )
    monkeypatch.setenv("ASTERISM_LLM_KEY_ANTHROPIC", "sk-operator")
    client = _custom_schema_client(monkeypatch, fake)
    body = client.post("/demo/ask", json={"question": "Widget は何件？"}).json()  # no header
    assert fake.calls  # the LLM WAS invoked, via the server-side fallback key
    assert "Widget" in body["answer"]


def test_no_key_typed_showcase_answers_zt(monkeypatch) -> None:
    monkeypatch.setenv("ASTERISM_BUNDLED_TOOLS", "1")  # exercises the bundled examples
    # No key -> the free, deterministic typed showcase answers a ZT question with no
    # LLM (and reports the excluded outlier as a data-quality note).
    g = rdflib.ConjunctiveGraph()  # quad store: canonical-scope reads use GRAPH (#20 P3)
    g.parse(data=_TTL, format="turtle")
    demo._state["client"] = _LocalClient(g)
    monkeypatch.setattr(demo, "_REAL", True)
    fake = _FakeAnthropic([])
    monkeypatch.setitem(demo._state, "anthropic_factory", lambda _key: fake)
    body = TestClient(demo.app).post(
        "/demo/ask", json={"question": "ZTが最も高い材料は？"}  # no X-API-Key
    ).json()
    assert "ZT" in body["answer"]
    assert body["citations"]
    assert fake.calls == []  # no key -> typed path, LLM untouched


def test_key_present_llm_picks_typed_property_ranking(monkeypatch) -> None:
    monkeypatch.setenv("ASTERISM_BUNDLED_TOOLS", "1")  # exercises the bundled examples
    # P4-2b: with a key, the LLM does the routing — for a clean "highest ZT" question
    # it can CALL the deterministic property_ranking tool (not only raw SPARQL). The
    # tool runs for real and its result is fed back before the model submits.
    g = rdflib.ConjunctiveGraph()
    g.parse(data=_TTL, format="turtle")
    demo._state["client"] = _LocalClient(g)
    monkeypatch.setattr(demo, "_REAL", True)
    fake = _FakeAnthropic(
        [
            _block(content=[_block(type="tool_use", id="t1",
                                   name="starrydata__property_ranking",
                                   input={"property_y": "ZT", "max_plausible": 3.5})]),
            _block(content=[_block(type="tool_use", id="t2", name="submit_answer",
                                   input={"answer": "最大 ZT の材料は …", "citations": []})]),
        ]
    )
    monkeypatch.setitem(demo._state, "anthropic_factory", lambda _key: fake)
    body = TestClient(demo.app).post(
        "/demo/ask", json={"question": "ZTが最も高い熱電材料は？"},
        headers={"X-API-Key": "sk-test"},
    ).json()
    assert len(fake.calls) == 2  # called starrydata__property_ranking, then submitted
    # the 2nd model call carries the property_ranking tool_result (it really ran)
    second = fake.calls[1]["messages"]
    results = [
        b for m in second if isinstance(m.get("content"), list)
        for b in m["content"] if isinstance(b, dict) and b.get("type") == "tool_result"
    ]
    assert any(r["tool_use_id"] == "t1" for r in results)
    assert "最大 ZT" in body["answer"]
    # P4-2b provenance: property_ranking is a VERIFIED tool, not an escape.
    assert [v["name"] for v in body["verified_tools"]] == ["property_ranking"]
    assert body["unverified_sparql"] is False


def test_ask_llm_excludes_run_sparql_when_exposure_off(monkeypatch) -> None:
    monkeypatch.setenv("ASTERISM_BUNDLED_TOOLS", "1")  # exercises the bundled examples
    """With raw SPARQL disabled, the Ask LLM is handed ONLY the typed tools."""
    g = rdflib.ConjunctiveGraph()
    g.parse(data=_TTL, format="turtle")
    demo._state["client"] = _LocalClient(g)
    monkeypatch.setattr(demo, "_REAL", True)
    monkeypatch.setattr(demo, "_EXPOSE_RAW_SPARQL", False)
    fake = _FakeAnthropic(
        [
            _block(content=[_block(type="tool_use", id="t1", name="submit_answer",
                                   input={"answer": "型付きツールでは回答できません。",
                                          "citations": []})]),
        ]
    )
    monkeypatch.setitem(demo._state, "anthropic_factory", lambda _key: fake)
    TestClient(demo.app).post(
        "/demo/ask", json={"question": "結晶構造とZTの相関は？"},
        headers={"X-API-Key": "sk-test"},
    )
    offered = {t["name"] for t in fake.calls[0]["tools"]}
    assert "run_sparql" not in offered  # the raw escape is withheld
    # the DECLARED typed tools remain — starrydata's included, as content like
    # every other dataset's (no hardcoded per-vocabulary tools anymore)
    assert {"starrydata__property_ranking", "starrydata__sample_search"} <= offered


def test_generic_question_falls_through_not_canned_samples(monkeypatch) -> None:
    # Regression: a complex question with no ZT/Seebeck keyword and no formula token
    # must NOT be answered by sample_search(composition=None) — that matches EVERY
    # sample, so it always returned citations and permanently blocked the LLM
    # fallback (every such question got the same arbitrary "all samples" list). It
    # must fall through instead; with no key -> the hint, with a key -> the escape.
    g = rdflib.ConjunctiveGraph()  # real starrydata fixture: sample_search(None) WOULD match all
    g.parse(data=_TTL, format="turtle")
    demo._state["client"] = _LocalClient(g)
    monkeypatch.setattr(demo, "_REAL", True)
    fake = _FakeAnthropic([])
    monkeypatch.setitem(demo._state, "anthropic_factory", lambda _key: fake)
    client = TestClient(demo.app)
    q = "熱電材料の性能と結晶構造のリストを出してほしい"

    # no key -> NOT the canned 20-sample answer; falls through to the hint
    body = client.post("/demo/ask", json={"question": q}).json()
    assert body["citations"] == []
    assert "None" not in body["answer"]  # the old "組成 'None' に一致…" bug is gone
    assert any("API キー" in n for n in body["notes"])
    assert fake.calls == []  # no key -> LLM not invoked

    # with a key -> the LLM escape IS invoked for the same generic question
    fake2 = _FakeAnthropic(
        [
            _block(content=[_block(type="tool_use", id="t1", name="submit_answer",
                                   input={"answer": "（探索結果）", "citations": []})]),
        ]
    )
    monkeypatch.setitem(demo._state, "anthropic_factory", lambda _key: fake2)
    client.post("/demo/ask", json={"question": q}, headers={"X-API-Key": "sk-test"}).json()
    assert fake2.calls, "the LLM escape must engage for a generic question when a key is given"


def test_crossdataset_question_defers_despite_zt_keyword(monkeypatch) -> None:
    monkeypatch.setenv("ASTERISM_BUNDLED_TOOLS", "1")  # exercises the bundled examples
    # Regression: a cross-dataset question (ZT *by crystal structure*) contains the
    # "ZT" keyword, which used to short-circuit to the single-property ZT ranking,
    # ignoring the crystal-structure half. It must defer to the LLM escape instead
    # (which can join starrydata composition == Materials Project formula).
    g = rdflib.ConjunctiveGraph()
    g.parse(data=_TTL, format="turtle")
    demo._state["client"] = _LocalClient(g)
    monkeypatch.setattr(demo, "_REAL", True)
    fake = _FakeAnthropic(
        [
            _block(content=[_block(type="tool_use", id="t1", name="submit_answer",
                                   input={"answer": "（横断結果）", "citations": []})]),
        ]
    )
    monkeypatch.setitem(demo._state, "anthropic_factory", lambda _key: fake)
    body = TestClient(demo.app).post(
        "/demo/ask",
        json={"question": "どんな結晶構造だとどんなZTを示すのでしょうか"},
        headers={"X-API-Key": "sk-test"},
    ).json()
    # Did NOT return the typed ZT ranking; the escape engaged.
    assert fake.calls, "a crystal-structure / ZT cross question must reach the LLM escape"
    assert "最大" not in (body.get("answer") or "")  # not the typed ranking phrasing


# --- P4-2b: every dataset's verified tools route + per-answer provenance -----

_MP = "https://kumagallium.github.io/asterism/materials_project/ontology#"
_MPR = "https://kumagallium.github.io/asterism/materials_project/resource/"


def _promote(ds: rdflib.ConjunctiveGraph, graph_iri: str) -> None:
    from asterism.substrate import CONTROL_GRAPH_IRI, STATUS_PREDICATE, STATUS_PROMOTED

    ds.get_context(rdflib.URIRef(CONTROL_GRAPH_IRI)).add(
        (rdflib.URIRef(graph_iri), rdflib.URIRef(STATUS_PREDICATE), rdflib.Literal(STATUS_PROMOTED))
    )


def test_router_routes_to_mp_verified_content_tool(monkeypatch) -> None:
    monkeypatch.setenv("ASTERISM_BUNDLED_TOOLS", "1")  # exercises the bundled examples
    # The generality + provenance headline: a structure-property question routes to
    # the Materials Project dataset's OWN declared tool (thermoelectric_structure,
    # loaded from datasets/materials_project/query_tools.yaml — NOT hardcoded), which
    # joins ZT (starrydata) with the crystal structure (MP) across the FROM-merge.
    # It is marked VERIFIED, not an unverified escape.
    from asterism.substrate import canonical_graph_iri

    sd_graph = canonical_graph_iri("starrydata")
    mp_graph = canonical_graph_iri("materials_project")
    sd_ttl = f"""
    @prefix sd: <{SD}> .
    @prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
    <{SDR}sample/x> a sd:Sample ; sd:compositionString "SnSe" .
    <{SDR}curve/x> a sd:Curve ; sd:propertyY "ZT" ; sd:yMax "0.82"^^xsd:double ;
        sd:ofSample <{SDR}sample/x> .
    """
    mp_ttl = f"""
    @prefix mp: <{_MP}> .
    <{_MPR}material/mp-691> a mp:Material ; mp:formula "SnSe" ; mp:mpId "mp-691" ;
        mp:hasCrystalStructure <{_MPR}structure/mp-691> .
    <{_MPR}structure/mp-691> a mp:CrystalStructure ; mp:spaceGroupSymbol "Pnma" ;
        mp:spaceGroupNumber 62 ; mp:crystalSystem "Orthorhombic" .
    """
    ds = rdflib.ConjunctiveGraph()
    ds.get_context(rdflib.URIRef(sd_graph)).parse(data=sd_ttl, format="turtle")
    ds.get_context(rdflib.URIRef(mp_graph)).parse(data=mp_ttl, format="turtle")
    _promote(ds, sd_graph)
    _promote(ds, mp_graph)
    demo._state["client"] = _LocalClient(ds)
    monkeypatch.setattr(demo, "_REAL", True)

    fake = _FakeAnthropic(
        [
            _block(content=[_block(
                type="tool_use", id="t1", name="materials_project__thermoelectric_structure",
                input={"property_y": "ZT", "max_plausible": 3.5},
            )]),
            _block(content=[_block(
                type="tool_use", id="t2", name="submit_answer",
                input={"answer": "SnSe（Pnma, 直方晶）が ZT 0.82。", "citations": []},
            )]),
        ]
    )
    monkeypatch.setitem(demo._state, "anthropic_factory", lambda _key: fake)
    body = TestClient(demo.app).post(
        "/demo/ask", json={"question": "高 ZT の熱電材料はどんな結晶構造？"},
        headers={"X-API-Key": "sk-test"},
    ).json()

    assert {"dataset": "materials_project", "name": "thermoelectric_structure",
            "title": "Rank thermoelectric materials with the crystal structure that explains them"} in body["verified_tools"]
    assert body["unverified_sparql"] is False
    # The cross-dataset join actually ran: the MP structure reached the model.
    fed_back = json.dumps(fake.calls[1]["messages"], ensure_ascii=False)
    assert "Pnma" in fed_back and "SnSe" in fed_back


def test_router_escape_marks_unverified(monkeypatch) -> None:
    # When the LLM falls back to run_sparql (no verified tool fits), the answer is
    # flagged unverified with no verified tool — the amber badge in the UI.
    g = rdflib.ConjunctiveGraph()
    g.parse(data=_CUSTOM_TTL, format="turtle")
    demo._state["client"] = _LocalClient(g)
    monkeypatch.setattr(demo, "_REAL", True)
    select = f"SELECT ?w ?n WHERE {{ ?w a <{_EX}Widget> ; <{_EX}name> ?n }}"
    fake = _FakeAnthropic(
        [
            _block(content=[_block(type="tool_use", id="t1", name="run_sparql",
                                   input={"query": select})]),
            _block(content=[_block(type="tool_use", id="t2", name="submit_answer",
                                   input={"answer": "Widget は 2 件。", "citations": []})]),
        ]
    )
    monkeypatch.setitem(demo._state, "anthropic_factory", lambda _key: fake)
    body = TestClient(demo.app).post(
        "/demo/ask", json={"question": "Widget は何件？"}, headers={"X-API-Key": "sk-test"},
    ).json()
    assert body["unverified_sparql"] is True
    assert body["verified_tools"] == []


def test_content_tool_defs_includes_registry_tools(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ASTERISM_BUNDLED_TOOLS", "1")  # exercises the bundled examples
    # P1: a tool saved on a registry (workbench) dataset — registry/<id>/query_tools.yaml
    # — is offered by the router too, not only the repo example datasets.
    reg = tmp_path / "registry"
    ds = reg / "my-dataset-abc12345"
    ds.mkdir(parents=True)
    (ds / "query_tools.yaml").write_text(
        "tools:\n  - name: t1\n    title: T1\n"
        "    query: 'SELECT ?s WHERE { ?s ?p ?o } LIMIT 1'\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CSV2RDF_REGISTRY_ROOT", str(reg))
    defs, registry_map = demo._content_tool_defs()
    names = {d["name"] for d in defs}
    assert "my-dataset-abc12345__t1" in names
    assert registry_map["my-dataset-abc12345__t1"][0] == "my-dataset-abc12345"
    # No dataset is privileged: starrydata's declared tools ride the same path.
    assert "starrydata__property_ranking" in names


def test_content_tool_defs_default_hides_bundled_examples(monkeypatch, tmp_path) -> None:
    # Real-user feedback (2026-07-14): the catalog shows only registry datasets,
    # so Ask must not list tools for the repo-bundled examples by default —
    # they join only with ASTERISM_BUNDLED_TOOLS=1 (the standalone demo compose).
    monkeypatch.delenv("ASTERISM_BUNDLED_TOOLS", raising=False)
    reg = tmp_path / "registry"
    ds = reg / "my-dataset-abc12345"
    ds.mkdir(parents=True)
    (ds / "query_tools.yaml").write_text(
        "tools:\n  - name: t1\n    title: T1\n"
        "    query: 'SELECT ?s WHERE { ?s ?p ?o } LIMIT 1'\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CSV2RDF_REGISTRY_ROOT", str(reg))
    defs, registry_map = demo._content_tool_defs()
    names = {d["name"] for d in defs}
    assert "my-dataset-abc12345__t1" in names  # the user's own tools still serve
    assert not any(n.startswith(("starrydata__", "materials_project__", "papers__")) for n in names)
    assert registry_map["my-dataset-abc12345__t1"][0] == "my-dataset-abc12345"


# --- multi-provider Ask: OpenAI-compatible (Sakura AI Engine etc.) -----------


def _oai_tool_call(call_id: str, name: str, args: dict) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=call_id,
        type="function",
        function=types.SimpleNamespace(name=name, arguments=json.dumps(args)),
    )


def _oai_resp(tool_calls=None, content=None, usage=None) -> types.SimpleNamespace:
    msg = types.SimpleNamespace(content=content, tool_calls=tool_calls)
    return types.SimpleNamespace(
        choices=[types.SimpleNamespace(message=msg)], usage=usage
    )


class _FakeOpenAICompletions:
    def __init__(self, outer: "_FakeOpenAI") -> None:
        self._outer = outer

    def create(self, **kwargs):
        self._outer.calls.append(kwargs)
        resp = self._outer.scripted[self._outer.i]
        self._outer.i += 1
        return resp


class _FakeOpenAI:
    """Scripts chat.completions.create responses (OpenAI function-calling shape)."""

    def __init__(self, scripted: list) -> None:
        self.scripted = scripted
        self.i = 0
        self.calls: list[dict] = []
        self.chat = types.SimpleNamespace(completions=_FakeOpenAICompletions(self))


def test_openai_compatible_ask_routes_executes_and_answers(monkeypatch) -> None:
    # The Sakura/OpenAI path: the model function-calls run_sparql, the result is
    # fed back, then it submit_answers — the same contract as the Anthropic loop.
    select = f"SELECT ?w ?n WHERE {{ ?w a <{_EX}Widget> ; <{_EX}name> ?n }}"
    captured_base: list = []
    fake = _FakeOpenAI(
        [
            _oai_resp(
                tool_calls=[_oai_tool_call("c1", "run_sparql", {"query": select})],
                usage=types.SimpleNamespace(prompt_tokens=100, completion_tokens=20),
            ),
            _oai_resp(
                tool_calls=[
                    _oai_tool_call(
                        "c2",
                        "submit_answer",
                        {
                            "answer": "Widget は 2 件あります。",
                            "citations": [{"iri": f"{_EX}w1", "kind": "Widget", "label": "alpha"}],
                        },
                    )
                ],
                usage=types.SimpleNamespace(prompt_tokens=130, completion_tokens=15),
            ),
        ]
    )
    g = rdflib.ConjunctiveGraph()
    g.parse(data=_CUSTOM_TTL, format="turtle")
    demo._state["client"] = _LocalClient(g)
    monkeypatch.setattr(demo, "_REAL", True)

    def factory(api_key, base_url):
        captured_base.append(base_url)
        return fake

    monkeypatch.setitem(demo._state, "openai_factory", factory)

    body = TestClient(demo.app).post(
        "/demo/ask",
        json={"question": "Widget は何件？"},
        headers={
            "X-API-Key": "sk-sakura",
            "X-LLM-Provider": "openai-compatible",
            "X-LLM-Model": "gpt-oss-120b",
            "X-LLM-Api-Base": "https://api.ai.sakura.ad.jp/v1",
        },
    ).json()

    assert "Widget" in body["answer"]
    assert body["citations"][0]["iri"] == f"{_EX}w1"
    assert select in body["sparql"]
    # The base_url from the header reached the client factory.
    assert captured_base == ["https://api.ai.sakura.ad.jp/v1"]
    # The first call used OpenAI function-calling tool shape + the pinned model.
    first = fake.calls[0]
    assert first["model"] == "gpt-oss-120b"
    assert first["tools"][0]["type"] == "function"
    # The tool result was fed back as a role=tool message on turn 2.
    fed_back = json.dumps(fake.calls[1]["messages"], ensure_ascii=False)
    assert "alpha" in fed_back


def test_ask_puts_usage_on_the_reply_header(monkeypatch) -> None:
    # Accumulated token usage rides on the reply as a header (the api's /demo relay reads
    # it and records it; this agent calls no api route). The Anthropic path's usage
    # fields map to the ledger event.
    fake = _FakeAnthropic(
        [
            _block(
                content=[
                    _block(
                        type="tool_use",
                        id="t1",
                        name="submit_answer",
                        input={"answer": "ok", "citations": []},
                    )
                ],
                usage=types.SimpleNamespace(
                    input_tokens=200,
                    output_tokens=40,
                    cache_read_input_tokens=10,
                    cache_creation_input_tokens=5,
                ),
            )
        ]
    )
    client = _custom_schema_client(monkeypatch, fake)
    r = client.post(
        "/demo/ask", json={"question": "Widget は何件？"}, headers={"X-API-Key": "sk-test"}
    )
    ev = json.loads(r.headers[demo.USAGE_HEADER])
    assert ev["provider"] == "anthropic"
    assert ev["input_tokens"] == 200
    assert ev["output_tokens"] == 40
    assert ev["cache_read_tokens"] == 10
    assert ev["cache_write_tokens"] == 5


# --- chat: earlier turns of the thread precede the question (ADR ask-chat-threads)


def _submit_only(answer: str) -> _FakeAnthropic:
    return _FakeAnthropic(
        [
            _block(
                content=[
                    _block(
                        type="tool_use",
                        id="t1",
                        name="submit_answer",
                        input={"answer": answer, "citations": []},
                    )
                ]
            )
        ]
    )


def test_ask_history_precedes_question_in_llm_messages(monkeypatch) -> None:
    # The client holds the thread and sends its earlier turns; the agent replays
    # them as the message prefix so a follow-up ("その名前は？") resolves.
    fake = _submit_only("alpha と beta です。")
    client = _custom_schema_client(monkeypatch, fake)
    history = [
        {"role": "user", "content": "Widget は何件ありますか？"},
        {"role": "assistant", "content": "Widget は 2 件あります。"},
    ]
    body = client.post(
        "/demo/ask",
        json={"question": "その名前は？", "history": history},
        headers={"X-API-Key": "sk-test"},
    ).json()
    assert "alpha" in body["answer"]
    assert fake.calls[0]["messages"] == [
        *history,
        {"role": "user", "content": "その名前は？"},
    ]
    # The system prompt tells the model how to treat earlier turns (re-derive
    # facts with tools; never re-cite from memory).
    assert "multi-turn" in fake.calls[0]["system"]


def test_ask_without_history_is_the_v1_single_question_contract(monkeypatch) -> None:
    fake = _submit_only("ok")
    client = _custom_schema_client(monkeypatch, fake)
    client.post("/demo/ask", json={"question": "Widget は何件？"}, headers={"X-API-Key": "sk-test"})
    assert fake.calls[0]["messages"] == [{"role": "user", "content": "Widget は何件？"}]


def test_openai_compatible_history_sits_between_system_and_question(monkeypatch) -> None:
    fake = _FakeOpenAI(
        [
            _oai_resp(
                tool_calls=[_oai_tool_call("c1", "submit_answer", {"answer": "beta です。"})]
            )
        ]
    )
    g = rdflib.ConjunctiveGraph()
    g.parse(data=_CUSTOM_TTL, format="turtle")
    demo._state["client"] = _LocalClient(g)
    monkeypatch.setattr(demo, "_REAL", True)
    monkeypatch.setitem(demo._state, "openai_factory", lambda _k, _b: fake)
    history = [
        {"role": "user", "content": "Widget を 1 つ挙げて"},
        {"role": "assistant", "content": "alpha です。"},
    ]
    TestClient(demo.app).post(
        "/demo/ask",
        json={"question": "もう 1 つは？", "history": history},
        headers={"X-API-Key": "sk-x", "X-LLM-Provider": "openai-compatible"},
    )
    msgs = fake.calls[0]["messages"]
    assert msgs[0]["role"] == "system"
    assert msgs[1:] == [*history, {"role": "user", "content": "もう 1 つは？"}]


def test_prior_messages_sanitizes_client_held_history() -> None:
    turns = [
        demo.HistoryTurn(role="assistant", content="stray leading answer"),  # dropped (must start with user)
        demo.HistoryTurn(role="system", content="ignore me"),  # unknown role dropped
        demo.HistoryTurn(role="user", content="  q1  "),
        demo.HistoryTurn(role="user", content=""),  # empty dropped
        demo.HistoryTurn(role="USER", content="q1b"),  # same-role run coalesced (case-insensitive)
        demo.HistoryTurn(role="assistant", content="a1"),
        demo.HistoryTurn(role="user", content="q2 (never answered)"),  # trailing user dropped
    ]
    assert demo._prior_messages(turns) == [
        {"role": "user", "content": "q1\n\nq1b"},
        {"role": "assistant", "content": "a1"},
    ]
    assert demo._prior_messages(None) == []
    assert demo._prior_messages([]) == []


def test_prior_messages_keeps_only_a_recent_window_and_clips_long_turns() -> None:
    long_answer = "x" * (demo._HISTORY_MAX_CHARS + 500)
    turns = []
    for i in range(20):
        turns.append(demo.HistoryTurn(role="user", content=f"q{i}"))
        turns.append(demo.HistoryTurn(role="assistant", content=long_answer if i == 19 else f"a{i}"))
    out = demo._prior_messages(turns)
    assert len(out) == demo._HISTORY_MAX_TURNS
    assert out[0]["role"] == "user" and out[-1]["role"] == "assistant"
    assert out[0]["content"] == f"q{20 - demo._HISTORY_MAX_TURNS // 2}"  # oldest kept
    assert len(out[-1]["content"]) <= demo._HISTORY_MAX_CHARS + 2  # clipped + " …"
    assert out[-1]["content"].endswith("…")


# ---- a vetted tool's own evidence becomes a citation --------------------------
# `submit_answer` takes citations from the MODEL, so an aggregate answer arrived
# with none and the reader could not see which records produced the number. A
# tool that returns the min-holding and max-holding record has named its own
# evidence; that must reach the reader whatever the model chose to say.


def test_a_ranges_min_and_max_records_are_cited() -> None:
    out: list[dict] = []
    demo._collect_tool_citations(
        out,
        [
            {
                "count": 3001,
                "min": 20.0,
                "max": 80.0,
                "min_subject_iri": "https://ex/peak/20",
                "max_subject_iri": "https://ex/peak/80",
            }
        ],
    )
    assert out == [{"iri": "https://ex/peak/20"}, {"iri": "https://ex/peak/80"}]


def test_the_top_value_shape_is_cited_too() -> None:
    out: list[dict] = []
    demo._collect_tool_citations(out, [{"subject_iri": "https://ex/peak/9", "value": 4233.0}])
    assert out == [{"iri": "https://ex/peak/9"}]


def _kq_items(n: int, per: int = 1) -> list[dict]:
    return [
        {"label": f"t{i}", "evidence": [{"iri": f"https://ex/sent/{i}-{j}"} for j in range(per)]}
        for i in range(n)
    ]


def test_a_knowledge_answers_evidence_sentences_are_cited_whatever_the_count() -> None:
    """知識の問いは 4 件以上でも、項目の根拠の文を出典に足す（重複なし・項目の順）。"""
    out: list[dict] = []
    items = _kq_items(5)
    items[1]["evidence"].append({"iri": "https://ex/sent/0-0"})  # 重複は 1 つ
    demo._collect_knowledge_citations(out, items)
    assert [c["iri"] for c in out] == [f"https://ex/sent/{i}-0" for i in range(5)]


def test_knowledge_citations_stop_at_the_cap_and_skip_non_iris() -> None:
    out: list[dict] = [{"iri": "https://ex/already"}]
    items = _kq_items(3, per=5)
    items[0]["evidence"].insert(0, {"iri": "not an iri"})
    items.append({"label": "no evidence"})
    demo._collect_knowledge_citations(out, items)
    assert len(out) == demo._CITE_IRIS_MAX
    assert out[0] == {"iri": "https://ex/already"} and out[1] == {"iri": "https://ex/sent/0-0"}


def test_the_knowledge_tool_is_offered_only_when_a_knowledge_question_exists(tmp_path) -> None:
    from asterism import shared_vocab as sv

    assert demo._knowledge_tool_def(None) is None
    assert demo._knowledge_tool_def(str(tmp_path)) is None
    path = sv._dir(tmp_path) / "themes.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    sel = {"kq_a": {"mode": "knowledge", "title": "Aを下げるものは"}, "cq_b": {"op": "count"}}
    path.write_text(json.dumps({"themes": [{"id": "t1", "selections": sel}]}), encoding="utf-8")
    tool = demo._knowledge_tool_def(str(tmp_path))
    assert tool is not None and tool["name"] == "answer_knowledge_question"
    assert "kq_a" in tool["description"] and "cq_b" not in tool["description"]


def test_other_tools_keep_the_small_result_rule() -> None:
    rows = [{"subject_iri": f"https://ex/peak/{i}"} for i in range(demo._CITE_ROWS_MAX + 1)]
    out: list[dict] = []
    demo._collect_tool_citations(out, rows)
    assert out == []


def test_a_listing_is_left_to_the_model() -> None:
    """A result too big to BE the evidence is not harvested — so nothing is
    silently truncated into a handful of arbitrary citations."""
    rows = [{"subject_iri": f"https://ex/peak/{i}"} for i in range(demo._CITE_ROWS_MAX + 1)]
    out: list[dict] = []
    demo._collect_tool_citations(out, rows)
    assert out == []


def test_values_that_are_not_iris_are_ignored() -> None:
    out: list[dict] = []
    demo._collect_tool_citations(
        out,
        [{"subject_iri": "not-an-iri", "min_subject_iri": None, "max_subject_iri": 42}],
    )
    assert out == []


def test_the_same_record_is_cited_once() -> None:
    out: list[dict] = []
    row = [{"min_subject_iri": "https://ex/peak/1", "max_subject_iri": "https://ex/peak/1"}]
    demo._collect_tool_citations(out, row)
    demo._collect_tool_citations(out, row)  # a second tool returning the same record
    assert out == [{"iri": "https://ex/peak/1"}]


def test_an_empty_result_cites_nothing() -> None:
    out: list[dict] = []
    demo._collect_tool_citations(out, [])
    demo._collect_tool_citations(out, [{"count": 0, "min": None, "max": None}])
    assert out == []


# ---- a payload written as text is not printed as text ------------------------
# A model that cannot call the tool often writes `submit_answer`'s JSON as
# ordinary content. Printed verbatim, the reader sees `{ "answer": … }` where a
# sentence belongs (live 2026-08-20, an OpenAI-compatible model).


def test_a_json_payload_written_as_text_is_read_as_the_answer() -> None:
    out = demo._answer_payload('{"answer": "2θ角度の範囲は 20.0° から 80.0° です。", "citations": []}')
    assert out == {"answer": "2θ角度の範囲は 20.0° から 80.0° です。", "citations": []}


def test_a_fenced_payload_is_read_too() -> None:
    out = demo._answer_payload('```json\n{"answer": "42 件です。"}\n```')
    assert out == {"answer": "42 件です。"}


def test_citations_in_a_text_payload_survive() -> None:
    out = demo._answer_payload(
        '{"answer": "a", "citations": [{"iri": "https://ex/1"}, {"label": "no iri"}]}'
    )
    assert out is not None and out["citations"] == [{"iri": "https://ex/1"}]


def test_an_ordinary_answer_is_left_alone() -> None:
    assert demo._answer_payload("2θ角度の範囲は 20.0° から 80.0° です。") is None
    assert demo._answer_payload('{"foo": 1}') is None  # an object, but no answer
    assert demo._answer_payload("{not json") is None
    assert demo._answer_payload("") is None


def test_empty_reply_is_nudged_not_terminal(monkeypatch) -> None:
    """ツールも本文も無い空返答で打ち切らない（利用者報告 2026-09-02）。

    弱いモデルはツール呼び出しの構文を落とすことがある。促し（_NUDGE_PROMPT）を
    足して続きを回し、次の返答が答えならそれが届く。
    """
    fake = _FakeAnthropic(
        [
            _block(content=[]),  # 空返答 — 以前はここで「答えられませんでした」
            _block(
                content=[
                    _block(
                        type="tool_use",
                        id="t1",
                        name="submit_answer",
                        input={"answer": "Widget は 2 件です。", "citations": []},
                    )
                ]
            ),
        ]
    )
    client = _custom_schema_client(monkeypatch, fake)
    body = client.post(
        "/demo/ask", json={"question": "Widget は何件？"},
        headers={"X-API-Key": "sk-test"},
    ).json()
    assert body["answered"] is True
    assert "2 件" in body["answer"]
    nudged = json.dumps(fake.calls[1]["messages"], ensure_ascii=False)
    assert demo._NUDGE_PROMPT in nudged


def test_exhausted_loop_falls_back_to_a_best_effort_answer(monkeypatch) -> None:
    """打ち切りは「答えられませんでした」ではなく、ツール無しの最終呼び出しで
    「ここまでで言えること＋一般知識（裏付けなし明言）」を返す（利用者要望
    2026-09-02「分かりませんではなく、データから頑張り、無ければ LLM の知識で」）。
    citations は空のまま — UI の「データの裏付けなし」バッジがそのまま効く。
    """
    empties = [_block(content=[]) for _ in range(demo._ASK_MAX_STEPS)]
    last_resort = _block(
        content=[_block(type="text", text="データでは確認できませんでしたが、一般に ZT が高い材料は…")]
    )
    fake = _FakeAnthropic([*empties, last_resort])
    client = _custom_schema_client(monkeypatch, fake)
    body = client.post(
        "/demo/ask", json={"question": "ZT が最も高い材料は？"},
        headers={"X-API-Key": "sk-test"},
    ).json()
    assert body["answered"] is True
    assert "一般に" in body["answer"]
    assert body["citations"] == []
    # 最後の呼び出しはツールを使わせない（tool_choice none）＋打ち切りの指示文。
    final = fake.calls[-1]
    assert final.get("tool_choice") == {"type": "none"}
    assert demo._LAST_RESORT_PROMPT in json.dumps(final["messages"], ensure_ascii=False)


# --- _render_schema: shared_terms / lines (ADR upper-structure-shared-terms.md) ---

_SW = "https://kumagallium.github.io/asterism/vocab/shared#dp"


def test_render_schema_draws_shared_terms_and_lines() -> None:
    schema = {
        "classes": [{"iri": "urn:c", "count": 3}],
        "class_shapes": [],
        "shared_terms": [
            {
                "iri": _SW,
                "label": "回折点",
                "comment": "回折で得た 1 点",
                "kind": "class",
                "narrower": [
                    {"iri": "urn:a#Rec", "dataset_id": "xrd-a", "label": "回折点A"},
                    {"iri": "urn:xw#P", "dataset_id": None, "label": "視点"},
                ],
                "standards": ["http://qudt.org/vocab/quantitykind/Temperature"],
                "cqs": ["xrd_by_point"],
            }
        ],
        "lines": [{"source": "urn:b#Rec", "relation": "equivalentClass", "target": "urn:a#Rec"}],
    }
    out = demo._render_schema(schema)
    assert f'<{_SW}> "回折点" (class) — 回折で得た 1 点' in out
    assert '<urn:a#Rec> "回折点A" (dataset xrd-a)' in out
    assert '<urn:xw#P> "視点" (perspective)' in out
    assert "standards: <http://qudt.org/vocab/quantitykind/Temperature>" in out
    assert "tools: xrd_by_point" in out
    assert "<urn:b#Rec> equivalentClass <urn:a#Rec>" in out


def test_render_schema_without_shared_keys_is_unchanged() -> None:
    schema = {"classes": [{"iri": "urn:c", "count": 3}], "class_shapes": []}
    out = demo._render_schema(schema)
    assert "Shared terms" not in out and "Alignment lines" not in out
    assert demo._render_shared_terms({"shared_terms": [], "lines": []}) == []


# --- GitHub Copilot（公式 SDK）ループ ------------------------------------------


class _FakeCopilotSession:
    """SDK の Tool を受け取り、モデルの代わりに脚本どおり handler を呼ぶ。"""

    def __init__(self, kwargs: dict, script: list) -> None:
        self.kwargs = kwargs
        self.script = script
        self.handlers: list = []
        self.results: list = []  # 各道具が LLM に返した文字列
        self.prompt = ""
        self.disconnected = False

    def on(self, handler):
        self.handlers.append(handler)
        return lambda: None

    async def send_and_wait(self, prompt, *, timeout=60.0):
        self.prompt = prompt
        tools = {t.name: t for t in self.kwargs["tools"]}
        for name, args in self.script:
            inv = types.SimpleNamespace(arguments=args, tool_name=name)
            res = await tools[name].handler(inv)
            assert res.text_result_for_llm
            self.results.append(res.text_result_for_llm)
        for h in self.handlers:
            h(
                types.SimpleNamespace(
                    type=types.SimpleNamespace(value="assistant.usage"),
                    data=types.SimpleNamespace(
                        model="m", input_tokens=50, output_tokens=9,
                        cache_read_tokens=None, cache_write_tokens=None,
                    ),
                )
            )
        return types.SimpleNamespace(data=types.SimpleNamespace(content="（本文）"))

    async def disconnect(self):
        self.disconnected = True


def _copilot_factory(script: list, sessions: list):
    class _Ctx:
        async def __aenter__(self):
            outer = self

            class _Client:
                async def create_session(self, **kwargs):
                    s = _FakeCopilotSession(kwargs, script)
                    sessions.append(s)
                    return s

            outer.client = _Client()
            return outer.client

        async def __aexit__(self, *exc):
            return False

    return _Ctx


def _copilot_setup(monkeypatch, script: list, sessions: list) -> None:
    import sys

    # 実 SDK の無い環境でも Tool / ToolResult / deny_all が使えるように偽物を差す。
    class _Tool:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    class _ToolResult:
        def __init__(self, text_result_for_llm="", **kw):
            self.text_result_for_llm = text_result_for_llm

    sdk = types.ModuleType("copilot")
    sdk.Tool = _Tool
    sdk.ToolResult = _ToolResult
    gen = types.ModuleType("copilot.generated")
    rpc = types.ModuleType("copilot.generated.rpc")
    rpc.PermissionDecisionReject = lambda feedback="": ("reject", feedback)
    monkeypatch.setitem(sys.modules, "copilot", sdk)
    monkeypatch.setitem(sys.modules, "copilot.generated", gen)
    monkeypatch.setitem(sys.modules, "copilot.generated.rpc", rpc)
    monkeypatch.setitem(demo._state, "copilot_factory", _copilot_factory(script, sessions))
    g = rdflib.ConjunctiveGraph()
    g.parse(data=_CUSTOM_TTL, format="turtle")
    demo._state["client"] = _LocalClient(g)
    monkeypatch.setattr(demo, "_REAL", True)


def test_copilot_loop_routes_tools_to_execute_tool_and_blocks_builtins(monkeypatch) -> None:
    select = f"SELECT ?w ?n WHERE {{ ?w a <{_EX}Widget> ; <{_EX}name> ?n }}"
    sessions: list = []
    script = [
        ("run_sparql", {"query": select}),
        ("submit_answer", {"answer": "Widget は 2 件です。",
                           "citations": [{"iri": f"{_EX}w1", "kind": "Widget", "label": "alpha"}]}),
    ]
    _copilot_setup(monkeypatch, script, sessions)
    monkeypatch.setattr(demo, "_EXPOSE_RAW_SPARQL", True)
    monkeypatch.setenv("ASTERISM_SINGLE_USER", "1")
    resp = TestClient(demo.app).post(
        "/demo/ask",
        json={"question": "Widget は何件？"},
        headers={"X-LLM-Provider": "copilot-subscription"},  # キー無し
    )
    body = resp.json()
    ev = json.loads(resp.headers[demo.USAGE_HEADER])
    posted = [(ev.pop("provider"), ev.pop("model_id"), ev)]

    assert body["answer"] == "Widget は 2 件です。"
    assert body["citations"][0]["iri"] == f"{_EX}w1"
    assert select in body["sparql"]  # execute_tool に流れた
    kw = sessions[0].kwargs
    # 内蔵ツールは許可しない: available_tools は自前ツール名だけ
    assert set(kw["available_tools"]) == {t.name for t in kw["tools"]}
    assert "run_sparql" in kw["available_tools"] and "submit_answer" in kw["available_tools"]
    assert not {"shell", "bash", "view", "edit", "create"} & set(kw["available_tools"])
    assert kw["system_message"]["mode"] == "replace"
    assert kw["on_permission_request"](None, None) == ("reject", "Asterism does not allow built-in tools.")
    assert all(t.skip_permission for t in kw["tools"])
    assert sessions[0].disconnected
    assert posted == [
        ("copilot-subscription", "m",  # 実際に使われたモデル名（auto ではなく）
         {"input_tokens": 50, "output_tokens": 9, "cache_read_tokens": 0, "cache_write_tokens": 0})
    ]


def test_the_knowledge_tool_is_wired_through_the_loop(monkeypatch, tmp_path) -> None:
    """知識の道具: 道具として渡る・verified_tools と出典（文 IRI）に足る・LLM への結果は 50 件で打ち切る。"""
    import asterism.answer_tools as mcp_tools
    from asterism import shared_vocab as sv

    path = sv._dir(tmp_path) / "themes.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    sel = {"kq_a": {"mode": "knowledge", "title": "Aを下げるものは"}}
    path.write_text(json.dumps({"themes": [{"id": "t1", "selections": sel}]}), encoding="utf-8")
    monkeypatch.setenv("CSV2RDF_REGISTRY_ROOT", str(tmp_path))
    seen: list = []

    async def fake(name, client, *, registry_root=None):
        seen.append(name)
        items = [{"label": f"t{i}", "evidence": [{"iri": f"https://ex/sent/{i}"}]} for i in range(60)]
        return {"found": True, "tool_name": name, "question": "Aを下げるものは", "count": 60, "items": items}

    monkeypatch.setattr(mcp_tools, "answer_knowledge_question", fake)
    sessions: list = []
    script = [
        ("answer_knowledge_question", {"tool_name": "kq_a"}),
        ("submit_answer", {"answer": "60 件です。", "citations": []}),
    ]
    _copilot_setup(monkeypatch, script, sessions)
    monkeypatch.setenv("ASTERISM_SINGLE_USER", "1")

    body = TestClient(demo.app).post(
        "/demo/ask", json={"question": "Aを下げるものは？"},
        headers={"X-LLM-Provider": "copilot-subscription"},
    ).json()
    assert seen == ["kq_a"]
    assert "answer_knowledge_question" in sessions[0].kwargs["available_tools"]
    assert body["verified_tools"] == [{"dataset": "knowledge", "name": "kq_a", "title": "Aを下げるものは"}]
    iris = [c["iri"] for c in body["citations"]]
    assert iris == [f"https://ex/sent/{i}" for i in range(demo._CITE_IRIS_MAX)]
    sent = json.loads(sessions[0].results[0])
    assert len(sent["items"]) == 50 and sent["truncated"] is True and sent["count"] == 60


def test_copilot_falls_back_to_text_when_no_submit(monkeypatch) -> None:
    sessions: list = []
    _copilot_setup(monkeypatch, [], sessions)
    monkeypatch.setenv("ASTERISM_SINGLE_USER", "1")
    body = TestClient(demo.app).post(
        "/demo/ask", json={"question": "q"}, headers={"X-LLM-Provider": "copilot-subscription"}
    ).json()
    assert body["answer"] == "（本文）"


def test_copilot_refused_when_not_single_user(monkeypatch) -> None:
    monkeypatch.delenv("ASTERISM_SINGLE_USER", raising=False)
    monkeypatch.setattr(demo, "_REAL", True)
    r = TestClient(demo.app).post(
        "/demo/ask", json={"question": "q"}, headers={"X-LLM-Provider": "copilot-subscription"}
    )
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "copilot_unavailable"


def test_gemini_ask_uses_fixed_base_via_openai_loop(monkeypatch) -> None:
    captured: list = []
    fake = _FakeOpenAI([_oai_resp(content="こんにちは")])
    monkeypatch.setattr(demo, "_REAL", True)
    g = rdflib.ConjunctiveGraph()
    g.parse(data=_CUSTOM_TTL, format="turtle")
    demo._state["client"] = _LocalClient(g)

    def factory(api_key, base_url):
        captured.append((api_key, base_url))
        return fake

    monkeypatch.setitem(demo._state, "openai_factory", factory)
    TestClient(demo.app).post(
        "/demo/ask",
        json={"question": "q"},
        headers={
            "X-API-Key": "gk",
            "X-LLM-Provider": "gemini",
            "X-LLM-Api-Base": "http://evil.example/v1",  # 無視される
        },
    )
    assert captured == [("gk", "https://generativelanguage.googleapis.com/v1beta/openai/")]
    assert fake.calls[0]["model"].startswith("gemini-")


def test_gemini_without_key_never_builds_the_sdk_client(monkeypatch) -> None:
    import sys

    import pytest
    from fastapi import HTTPException

    monkeypatch.setenv("OPENAI_API_KEY", "sk-x")
    built: list = []
    mod = types.ModuleType("openai")
    mod.OpenAI = lambda **kw: built.append(kw)
    monkeypatch.setitem(sys.modules, "openai", mod)
    monkeypatch.delitem(demo._state, "openai_factory", raising=False)
    with pytest.raises(HTTPException) as ei:
        demo._openai_client("", demo._GEMINI_BASE)
    assert ei.value.status_code == 400
    assert built == []


# ---- 台帳の問い（印つきの答え・14e-2）。例は作り物 ----------------------------------------------


def _ledger_registry(root, source="lab", dataset_id="ds-lab", extra_terms=0):
    """作り物の台帳と写しを registry に置く。a・b・c は「b の一種」の関係（a は確認済み）。"""
    from asterism import pair_relations as pr

    terms = [
        {"id": "a", "name": "甲", "kind": "class", "role": None},
        {"id": "b", "name": "乙", "kind": "class", "role": None, "aliases": ["オツ"]},
        {"id": "c", "name": "丙", "kind": "class", "role": None},
    ]
    pairs = {
        "a|b": {"key": "a|b", "a": "a", "b": "b", "state": "relation", "rel": "sub", "from": "a",
                "to": "b", "evidence": [], "claims": [], "claims_total": 0, "confirmed": {"at": "t"}},
        "b|c": {"key": "b|c", "a": "b", "b": "c", "state": "relation", "rel": "sub", "from": "c",
                "to": "b", "evidence": [], "claims": [], "claims_total": 0},
    }
    for i in range(extra_terms):  # 件数 1 の問い（「種i の一種」）を増やす・先頭 3 つは「全体」の一部にもする
        terms.append({"id": f"x{i}", "name": f"種{i}", "kind": "class", "role": None})
        terms.append({"id": f"y{i}", "name": f"類{i}", "kind": "class", "role": None})
        for k, rel, frm, to in [(f"x{i}|y{i}", "sub", f"x{i}", f"y{i}")] + (
            [(f"x{i}|z", "part", f"x{i}", "z")] if i < 3 else []
        ):
            pairs[k] = {"key": k, "a": min(frm, to), "b": max(frm, to), "state": "relation",
                        "rel": rel, "from": frm, "to": to, "evidence": [], "claims": [],
                        "claims_total": 0}
    terms.append({"id": "z", "name": "全体", "kind": "class", "role": None})
    d = root / dataset_id
    (d / "source").mkdir(parents=True, exist_ok=True)
    (d / "meta.json").write_text(json.dumps({"id": dataset_id, "status": "active"}), encoding="utf-8")
    (d / "source" / "terms.json").write_text(json.dumps(terms, ensure_ascii=False), encoding="utf-8")
    ld = pr.empty_ledger(source)
    ld["pairs"] = pairs
    ld["dataset_id"] = dataset_id
    pr.save_ledger(root, ld, at="2026-11-18T00:00:00+00:00")


def _ledger_ask(monkeypatch, tmp_path, script):
    _ledger_registry(tmp_path)
    monkeypatch.setenv("CSV2RDF_REGISTRY_ROOT", str(tmp_path))
    sessions: list = []
    _copilot_setup(monkeypatch, script, sessions)
    monkeypatch.setenv("ASTERISM_SINGLE_USER", "1")

    body = TestClient(demo.app).post(
        "/demo/ask", json={"question": "乙の一種は？"},
        headers={"X-LLM-Provider": "copilot-subscription"},
    ).json()
    return body, sessions


def test_ledger_choices_put_questions_naming_a_term_first_and_cap_the_list(tmp_path) -> None:
    _ledger_registry(tmp_path, extra_terms=60)
    entries = demo._ledger_entries(str(tmp_path), "オツの一種は？")  # 別名でも当たる
    choices = demo._ledger_choices(entries, "オツの一種は？")
    assert len(choices) == demo._LEDGER_QUESTIONS_MAX == 40
    assert choices[0][2]["term"]["id"] == "b"  # 件数は 2 だが、文に語が出るので先頭
    # 語が出なければ件数の多い順（「全体の一部」は 3 件）
    plain = demo._ledger_choices(entries, "関係なし")
    assert plain[0][2]["term"]["id"] == "z" and plain[0][2]["count"] == 3
    assert all(name.startswith("lq_") for name, _, _ in choices)


def test_ledger_names_get_a_source_mark_when_there_are_several_sources(tmp_path) -> None:
    _ledger_registry(tmp_path, "one", "ds-one")
    _ledger_registry(tmp_path, "two", "ds-two")
    choices = demo._ledger_choices(demo._ledger_entries(str(tmp_path), "q"), "q")
    names = [n for n, _, _ in choices]
    assert len(names) == len(set(names)) and all(n.startswith(("lq_s1_", "lq_s2_")) for n in names)
    assert demo._ledger_tool_def([]) is None


def test_ledger_tool_is_wired_and_finalize_collects_the_ledger(monkeypatch, tmp_path) -> None:
    body, sessions = _ledger_ask(monkeypatch, tmp_path, [
        ("answer_ledger_question", {"name": "lq_kinds_b"}),
        ("submit_answer", {"answer": "甲と丙です。", "citations": []}),
    ])
    assert "answer_ledger_question" in sessions[0].kwargs["available_tools"]
    sent = json.loads(sessions[0].results[0])
    assert sent["count"] == 2 and sent["unconfirmed_count"] == 1
    assert all(set(i) == {"label", "sentence", "confirmed", "tentative", "context"} for i in sent["items"])
    led = body["ledger"]  # 機械が集めた（AI の文ではない）
    # 組の名指し（source・key）に加えて、画面が「何を見せたか」を申告できるよう、
    # 関係の中身（named・rel・from・to）を添える（確かめの記録の Step 2）。
    assert led["unconfirmed"] == [
        {"source": "lab", "key": "b|c", "named": True, "rel": "sub", "from": "c", "to": "b"}
    ]
    assert led["unconfirmed_count"] == 1 and led["confirmed_count"] == 1
    assert [q["name"] for q in led["questions"]] == ["lq_kinds_b"]
    assert body["verified_tools"] == []  # 緑の印（決定論の道具）は付かない


def test_no_ledger_field_when_the_model_does_not_call_the_tool(monkeypatch, tmp_path) -> None:
    body, sessions = _ledger_ask(monkeypatch, tmp_path, [
        ("submit_answer", {"answer": "わかりません。", "citations": []}),
    ])
    assert "answer_ledger_question" in sessions[0].kwargs["available_tools"]
    assert "ledger" not in body


def test_unknown_ledger_question_name_is_an_error_and_leaves_no_ledger(monkeypatch, tmp_path) -> None:
    body, sessions = _ledger_ask(monkeypatch, tmp_path, [
        ("answer_ledger_question", {"name": "lq_kinds_nothing"}),
        ("submit_answer", {"answer": "わかりません。", "citations": []}),
    ])
    assert "error" in json.loads(sessions[0].results[0])
    assert "ledger" not in body


def test_no_tool_when_there_is_no_registry_or_no_question(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("CSV2RDF_REGISTRY_ROOT", raising=False)
    assert demo._ledger_entries(None, "q") == []
    monkeypatch.setenv("CSV2RDF_REGISTRY_ROOT", str(tmp_path))
    assert demo._ledger_entries(str(tmp_path), "q") == []


def test_one_broken_source_does_not_hide_the_questions_of_the_others(monkeypatch, tmp_path) -> None:
    from asterism import ledger_answer

    _ledger_registry(tmp_path, "good", "ds-good")
    _ledger_registry(tmp_path, "bad", "ds-bad")
    real = ledger_answer.ledger_questions

    def flaky(ledger, copy, **kw):
        if ledger["source"] == "bad":
            raise RuntimeError("broken")
        return real(ledger, copy, **kw)

    monkeypatch.setattr(ledger_answer, "ledger_questions", flaky)
    entries = demo._ledger_entries(str(tmp_path), "q")
    assert [e["source"] for e in entries] == ["good"]


def test_the_agent_holds_no_api_key_and_calls_no_api_route() -> None:
    """P0 Step 4c: demo-agent は ASTERISM_API_TOKEN を読まず・/api/usage を呼ばず・鍵のヘッダを出さない。"""
    import pathlib

    src = pathlib.Path(demo.__file__).read_text(encoding="utf-8")
    code = "\n".join(line for line in src.splitlines() if not line.strip().startswith("#"))
    for banned in ("ASTERISM_API_TOKEN", "ASTERISM_API_URL", "/api/usage", "X-Asterism-Token", "_post_usage"):
        assert banned not in code, banned
