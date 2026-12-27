"""Tests for asterism_mcp.tools — drive the SPARQL client with httpx.MockTransport.

We test the tool body directly (no FastMCP transport involved) because the
SPARQL parsing logic is the interesting part. ``test_server.py`` covers the
wiring into FastMCP separately.
"""

from __future__ import annotations

import json
from urllib.parse import parse_qs

import httpx
import pytest
from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
from asterism.records_testing import testing_ticket as _testing_ticket
from asterism.starrydata import DEFAULT_ONTOLOGY, DEFAULT_RESOURCE

from asterism_mcp.tools import (
    CurveNotFoundError,
    SparqlNotReadOnlyError,
    _decode_array,
    answer_knowledge_question,
    dataset_descriptions,
    property_ranking,
    provenance_of,
    sample_search,
    schema_summary,
    sparql_query,
    template_curve_fetch,
)

SD = DEFAULT_ONTOLOGY
SDR = DEFAULT_RESOURCE
CURVE_IRI = f"{SDR}curve/1-1-1"
SAMPLE_IRI = f"{SDR}sample/1-1"


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------


def _sparql_response(bindings: list[dict[str, dict[str, str]]]) -> httpx.Response:
    body = {
        "head": {"vars": ["p", "o"]},
        "results": {"bindings": bindings},
    }
    return httpx.Response(
        200,
        text=json.dumps(body),
        headers={"content-type": "application/sparql-results+json"},
    )


def _binding(p: str, o_value: str, datatype: str | None = None) -> dict:
    o: dict[str, str] = {"type": "literal", "value": o_value}
    if datatype is not None:
        o["datatype"] = datatype
    return {"p": {"type": "uri", "value": p}, "o": o}


def _uri_binding(p: str, iri: str) -> dict:
    return {
        "p": {"type": "uri", "value": p},
        "o": {"type": "uri", "value": iri},
    }


def _is_canonical_enum(body: str) -> bool:
    """True for the canonical-graph enumeration that every read tool now issues
    first (#20 FROM-merge). Tests answer it with an empty set so the FROM block is
    empty and the tool query under test is built without any FROM clauses. The
    enumeration now reads the control graph's promoted markers (memory-bounded
    promote), so we match on that instead of the old name-index prefix scan."""
    return "SELECT DISTINCT ?g" in body and '"promoted"' in body


def _make_client(handler, *, canonical_graphs: list[str] | None = None) -> OxigraphClient:
    """Wrap ``handler`` so the canonical-graph enumeration is auto-answered.

    By default the enumeration returns no canonical graphs (FROM block empty);
    pass ``canonical_graphs`` to simulate a populated cross-dataset corpus.
    """
    graphs = canonical_graphs or []

    def wrapped(request: httpx.Request) -> httpx.Response:
        if _is_canonical_enum(request.content.decode()):
            return httpx.Response(
                200,
                text=json.dumps(
                    {
                        "head": {"vars": ["g"]},
                        "results": {
                            "bindings": [{"g": {"type": "uri", "value": g}} for g in graphs]
                        },
                    }
                ),
                headers={"content-type": "application/sparql-results+json"},
            )
        return handler(request)

    inner = httpx.AsyncClient(transport=httpx.MockTransport(wrapped), base_url="http://test")
    return OxigraphClient(OxigraphConfig(base_url="http://test"), client=inner)


# ----------------------------------------------------------------------------
# _decode_array
# ----------------------------------------------------------------------------


def test_decode_array_basic() -> None:
    assert _decode_array("[1, 2.5, 3]") == [1.0, 2.5, 3.0]


def test_decode_array_drops_nan_and_garbage() -> None:
    # NaN, None, non-numeric strings all dropped silently.
    assert _decode_array('[1, null, "x", 2]') == [1.0, 2.0]


def test_decode_array_empty_inputs() -> None:
    assert _decode_array(None) == []
    assert _decode_array("") == []
    assert _decode_array("not-json") == []
    assert _decode_array('{"not": "a list"}') == []


# ----------------------------------------------------------------------------
# template_curve_fetch — happy path
# ----------------------------------------------------------------------------


async def test_template_curve_fetch_returns_full_record() -> None:
    bindings = [
        _binding(f"{SD}propertyX", "Temperature"),
        _binding(f"{SD}propertyY", "Seebeck coefficient"),
        _binding(f"{SD}unitXString", "K"),
        _binding(f"{SD}unitYString", "V/K"),
        _binding(f"{SD}figureName", "Fig. 3a"),
        _binding(f"{SD}xValuesJSON", "[300, 350, 400]"),
        _binding(f"{SD}yValuesJSON", "[0.0001, 0.00025, 0.00035]"),
        _binding(
            f"{SD}xMin",
            "300",
            datatype="http://www.w3.org/2001/XMLSchema#double",
        ),
        _binding(
            f"{SD}xMax",
            "400",
            datatype="http://www.w3.org/2001/XMLSchema#double",
        ),
        _binding(
            f"{SD}yMin",
            "0.0001",
            datatype="http://www.w3.org/2001/XMLSchema#double",
        ),
        _binding(
            f"{SD}yMax",
            "0.00035",
            datatype="http://www.w3.org/2001/XMLSchema#double",
        ),
        _binding(
            f"{SD}pointCount",
            "3",
            datatype="http://www.w3.org/2001/XMLSchema#integer",
        ),
        _uri_binding(f"{SD}ofSample", SAMPLE_IRI),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/query"
        # Sanity check: query embeds the curve IRI
        body = request.content.decode()
        assert CURVE_IRI in body
        return _sparql_response(bindings)

    async with _make_client(handler) as client:
        result = await template_curve_fetch(CURVE_IRI, client)

    assert result["iri"] == CURVE_IRI
    assert result["found"] is True
    assert result["truncated"] is False
    assert result["property_x"] == "Temperature"
    assert result["property_y"] == "Seebeck coefficient"
    assert result["unit_x"] == "K"
    assert result["unit_y"] == "V/K"
    assert result["figure_name"] == "Fig. 3a"
    assert result["of_sample"] == SAMPLE_IRI
    assert result["x"] == [300.0, 350.0, 400.0]
    assert result["y"] == [0.0001, 0.00025, 0.00035]
    assert result["x_min"] == 300.0
    assert result["x_max"] == 400.0
    assert result["point_count"] == 3


async def test_template_curve_fetch_thins_over_the_whole_range_at_max_points() -> None:
    """max_points は先頭から切らない: 両端（300 と 500）が残り、曲線が途中で
    終わっているように見せない（asterism.plot_points）。"""
    bindings = [
        _binding(f"{SD}xValuesJSON", "[300, 350, 400, 450, 500]"),
        _binding(f"{SD}yValuesJSON", "[1, 2, 3, 4, 5]"),
        _binding(
            f"{SD}pointCount",
            "5",
            datatype="http://www.w3.org/2001/XMLSchema#integer",
        ),
    ]

    async with _make_client(lambda r: _sparql_response(bindings)) as client:
        result = await template_curve_fetch(CURVE_IRI, client, max_points=2)

    assert result["x"] == [300.0, 500.0]
    assert result["y"] == [1.0, 5.0]
    assert result["truncated"] is True
    # point_count remains the original (untruncated) total
    assert result["point_count"] == 5


async def test_template_curve_fetch_max_points_zero_returns_empty_arrays() -> None:
    bindings = [
        _binding(f"{SD}xValuesJSON", "[1, 2]"),
        _binding(f"{SD}yValuesJSON", "[3, 4]"),
    ]
    async with _make_client(lambda r: _sparql_response(bindings)) as client:
        result = await template_curve_fetch(CURVE_IRI, client, max_points=0)
    assert result["x"] == []
    assert result["y"] == []
    assert result["truncated"] is True


# ----------------------------------------------------------------------------
# Error cases
# ----------------------------------------------------------------------------


async def test_template_curve_fetch_not_found_raises() -> None:
    async with _make_client(lambda r: _sparql_response([])) as client:
        with pytest.raises(CurveNotFoundError):
            await template_curve_fetch(CURVE_IRI, client)


async def test_template_curve_fetch_rejects_non_http_iri() -> None:
    async with _make_client(lambda r: _sparql_response([])) as client:
        with pytest.raises(ValueError, match="full http"):
            await template_curve_fetch("not-an-iri", client)
        with pytest.raises(ValueError, match="full http"):
            await template_curve_fetch("", client)


async def test_template_curve_fetch_handles_malformed_arrays_gracefully() -> None:
    # If the literal isn't valid JSON, we degrade to empty list (matches the
    # ingester's tolerance, see asterism.starrydata.parse_float_array).
    bindings = [
        _binding(f"{SD}xValuesJSON", "not-json"),
        _binding(f"{SD}yValuesJSON", "[1, 2]"),
    ]
    async with _make_client(lambda r: _sparql_response(bindings)) as client:
        result = await template_curve_fetch(CURVE_IRI, client)
    assert result["x"] == []
    assert result["y"] == [1.0, 2.0]


# ----------------------------------------------------------------------------
# typed query tools: sample_search / property_ranking / provenance_of
# ----------------------------------------------------------------------------


def _rows(rows: list[dict], vars_: list[str]) -> httpx.Response:
    body = {"head": {"vars": vars_}, "results": {"bindings": rows}}
    return httpx.Response(
        200,
        text=json.dumps(body),
        headers={"content-type": "application/sparql-results+json"},
    )


def _u(iri: str) -> dict:
    return {"type": "uri", "value": iri}


def _l(value: str) -> dict:
    return {"type": "literal", "value": value}


async def test_sample_search_composition_filter() -> None:
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["q"] = request.content.decode()
        return _rows(
            [
                {
                    "sample": _u(f"{SDR}sample/1-1"),
                    "comp": _l("Bi2Te3"),
                    "name": _l("sample 1-1"),
                    "paper": _u(f"{SDR}paper/1"),
                    "title": _l("A paper"),
                }
            ],
            ["sample", "comp", "name", "paper", "title"],
        )

    async with _make_client(handler) as client:
        out = await sample_search(client, composition="Bi2Te3", limit=5)

    assert "CONTAINS(LCASE(STR(?comp))" in captured["q"]
    assert "bi2te3" in captured["q"]  # lowercased for the filter
    assert "LIMIT 5" in captured["q"]
    assert out["count"] == 1
    assert out["results"][0]["sample_iri"] == f"{SDR}sample/1-1"
    assert out["results"][0]["composition"] == "Bi2Te3"
    assert out["results"][0]["title"] == "A paper"


async def test_sample_search_injects_from_when_canonical_graphs_exist() -> None:
    # With a populated cross-dataset corpus, the typed query carries FROM clauses
    # so plain patterns join across the merged canonical graphs (#20 FROM-merge).
    from asterism.substrate import canonical_graph_iri

    g_a = canonical_graph_iri("a")
    g_b = canonical_graph_iri("b")
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["q"] = request.content.decode()
        return _rows([], ["sample", "comp", "name", "paper", "title"])

    async with _make_client(handler, canonical_graphs=[g_a, g_b]) as client:
        await sample_search(client, composition="SnSe")

    assert f"FROM <{g_a}>" in captured["q"]
    assert f"FROM <{g_b}>" in captured["q"]
    # Typed tools don't use GRAPH, so no FROM NAMED is emitted for them.
    assert "FROM NAMED" not in captured["q"]


async def test_sparql_query_escape_injects_from_and_from_named() -> None:
    from asterism.substrate import canonical_graph_iri

    g_a = canonical_graph_iri("a")
    captured: dict[str, list[str]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        # 読むだけの口は、範囲を引数でも渡す（form の本文: query + 範囲の引数）
        captured.update(parse_qs(request.content.decode()))
        return httpx.Response(
            200,
            text=json.dumps({"head": {"vars": ["s"]}, "results": {"bindings": []}}),
            headers={"content-type": "application/sparql-results+json"},
        )

    async with _make_client(handler, canonical_graphs=[g_a]) as client:
        out = await sparql_query("SELECT ?s WHERE { ?s ?p ?o }", client)

    (sent,) = captured["query"]
    assert f"FROM <{g_a}>" in sent
    assert f"FROM NAMED <{g_a}>" in sent  # escape supports GRAPH ?g
    assert out["effective_query"] == sent
    assert captured["default-graph-uri"] == [g_a]
    assert captured["named-graph-uri"] == [g_a]


async def test_sample_search_with_property_filter_joins_curve() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        assert 'sd:propertyY "ZT"' in body
        assert "?c sd:ofSample ?sample" in body
        return _rows([], ["sample", "comp", "name", "paper", "title"])

    async with _make_client(handler) as client:
        out = await sample_search(client, composition="SnSe", property_y="ZT")
    assert out["count"] == 0


async def test_property_ranking_excludes_implausible_and_counts() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        if "COUNT(?curve)" in body:
            assert "?ymax > 3.5" in body
            return _rows([{"n": _l("7")}], ["n"])
        assert 'sd:propertyY "ZT"' in body
        assert "?ymax <= 3.5" in body
        assert "ORDER BY DESC(?ymax)" in body
        return _rows(
            [
                {
                    "curve": _u(f"{SDR}curve/1-2-3"),
                    "ymax": _l("2.6"),
                    "s": _u(f"{SDR}sample/1-2"),
                    "comp": _l("SnSe"),
                    "p": _u(f"{SDR}paper/1"),
                    "title": _l("SnSe paper"),
                }
            ],
            ["curve", "ymax", "s", "comp", "p", "title"],
        )

    async with _make_client(handler) as client:
        out = await property_ranking(client, property_y="ZT", top_n=10, max_plausible=3.5)

    assert out["excluded_implausible"] == 7
    assert out["results"][0]["curve_iri"] == f"{SDR}curve/1-2-3"
    assert out["results"][0]["value"] == 2.6
    assert out["results"][0]["composition"] == "SnSe"


async def test_property_ranking_requires_property_y() -> None:
    async with _make_client(lambda r: _rows([], [])) as client:
        with pytest.raises(ValueError):
            await property_ranking(client, property_y="")


async def test_provenance_of_curve_builds_full_chain() -> None:
    curve = f"{SDR}curve/1-2-3"
    sample = f"{SDR}sample/1-2"
    paper = f"{SDR}paper/1"
    dig = f"{SDR}digitization/xyz"
    ing = f"{SDR}ingestion/abc"
    base = {
        "etype": _u(f"{SD}Curve"),
        "fig": _l("Fig.3"),
        "py": _l("ZT"),
        "ymax": _l("2.6"),
        "sample": _u(sample),
        "scomp": _l("SnSe"),
        "sname": _l("SnSe sample"),
        "paper": _u(paper),
        "ptitle": _l("SnSe paper"),
        "pid": _l("10.1/xyz"),
    }
    vars_ = [
        "etype",
        "fig",
        "py",
        "ymax",
        "ecomp",
        "ename",
        "sample",
        "scomp",
        "sname",
        "paper",
        "ptitle",
        "pid",
        "act",
        "atype",
        "atime",
    ]
    row_dig = dict(
        base,
        act=_u(dig),
        atype=_u(f"{SD}DigitizationActivity"),
        atime=_l("2020-01-01T00:00:00Z"),
    )
    row_ing = dict(
        base,
        act=_u(ing),
        atype=_u(f"{SD}IngestionActivity"),
        atime=_l("2026-05-01T00:00:00Z"),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert curve in request.content.decode()
        return _rows([row_dig, row_ing], vars_)

    async with _make_client(handler) as client:
        out = await provenance_of(curve, client)

    assert out["found"] is True
    steps = [s["step"] for s in out["chain"]]
    assert steps == ["curve", "sample", "paper", "digitization", "ingestion"]
    assert out["chain"][1]["iri"] == sample
    assert out["chain"][1]["label"] == "SnSe"
    assert out["chain"][2]["iri"] == paper
    assert out["chain"][3]["iri"] == dig


async def test_provenance_of_rejects_non_http_iri() -> None:
    async with _make_client(lambda r: _rows([], [])) as client:
        with pytest.raises(ValueError, match="full http"):
            await provenance_of("not-an-iri", client)


# ----------------------------------------------------------------------------
# #18 schema_summary — schema-agnostic vocabulary introspection
# ----------------------------------------------------------------------------


async def test_schema_summary_collects_classes_predicates_and_shapes() -> None:
    cls_a = "https://example.org/Widget"
    cls_b = "https://example.org/Gadget"

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        # Per-class shape query: pins the class IRI then groups predicates.
        if f"<{cls_a}> ; ?p ?o" in body:
            return _rows([{"p": _u("https://example.org/name"), "n": _l("5")}], ["p", "n"])
        if f"<{cls_b}> ; ?p ?o" in body:
            return _rows([{"p": _u("https://example.org/size"), "n": _l("2")}], ["p", "n"])
        # Classes query (?s a ?cls).
        if "?s a ?cls" in body:
            assert "ORDER BY DESC(?n)" in body
            return _rows(
                [
                    {"cls": _u(cls_a), "n": _l("5")},
                    {"cls": _u(cls_b), "n": _l("2")},
                ],
                ["cls", "n"],
            )
        # Predicates query (?s ?p ?o).
        return _rows(
            [
                {"p": _u("https://example.org/name"), "n": _l("7")},
                {"p": _u("https://example.org/size"), "n": _l("2")},
            ],
            ["p", "n"],
        )

    async with _make_client(handler) as client:
        out = await schema_summary(client)

    assert [c["iri"] for c in out["classes"]] == [cls_a, cls_b]
    assert out["classes"][0]["count"] == 5
    assert {p["iri"] for p in out["predicates"]} == {
        "https://example.org/name",
        "https://example.org/size",
    }
    shapes = {s["class"]: s["predicates"] for s in out["class_shapes"]}
    assert shapes[cls_a][0]["iri"] == "https://example.org/name"
    assert shapes[cls_b][0]["iri"] == "https://example.org/size"


async def test_schema_summary_rejects_non_canonical_graph() -> None:
    # M2: an explicit DRAFT (non-canonical) graph is rejected. The allowlist is the
    # promoted canonical + ontology graphs only — this tool is always-on, so without
    # it a consumer could probe an unreviewed draft's vocabulary.
    graph = "https://kumagallium.github.io/asterism/graph/draft/d1"

    async with _make_client(lambda r: _rows([], ["cls", "n"])) as client:
        with pytest.raises(ValueError, match="canonical"):
            await schema_summary(client, graph=graph)


async def test_schema_summary_scopes_to_canonical_named_graph() -> None:
    from asterism.substrate import canonical_graph_iri

    graph = canonical_graph_iri("d1")
    captured: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request.content.decode())
        return _rows([], ["cls", "n"])

    async with _make_client(handler, canonical_graphs=[graph]) as client:
        out = await schema_summary(client, graph=graph)

    assert out["graph"] == graph
    # Both the classes and predicates queries must be scoped to the named graph.
    assert any(f"GRAPH <{graph}>" in q for q in captured)
    assert out["classes"] == [] and out["class_shapes"] == []


# ----------------------------------------------------------------------------
# schema_summary — ontology-projected rdfs:label enrichment (#20 step5 readback)
# ----------------------------------------------------------------------------


def _label_handler(label_rows: list[dict], cls_a: str, cls_a_count: str = "3"):
    """Dispatch classes/predicates/shape/label queries for a single class ``cls_a``.

    Honours ``ORDER BY ?t ?l`` on the label query the way a real SPARQL engine
    would, so the test exercises schema_summary's own dedup logic (first row per
    term wins) against a properly ordered result set — the query text itself is
    what pins determinism, not this test double.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        if "rdf-schema#label" in body and "vocab/shared" not in body:
            assert "ORDER BY ?t ?l" in body
            ordered = sorted(label_rows, key=lambda r: (r["t"]["value"], r["l"]["value"]))
            return _rows(ordered, ["t", "l"])
        if f"<{cls_a}> ; ?p ?o" in body:
            return _rows([], ["p", "n"])
        if "?s a ?cls" in body:
            return _rows([{"cls": _u(cls_a), "n": _l(cls_a_count)}], ["cls", "n"])
        return _rows([], ["p", "n"])

    return handler


async def test_schema_summary_attaches_ontology_labels_to_classes_and_predicates() -> None:
    cls_a = "https://example.org/Widget"
    pred_a = "https://example.org/name"

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        if "rdf-schema#label" in body and "vocab/shared" not in body:
            return _rows(
                [
                    {"t": _u(cls_a), "l": _l("ウィジェット")},
                    {"t": _u(pred_a), "l": _l("名前")},
                ],
                ["t", "l"],
            )
        if f"<{cls_a}> ; ?p ?o" in body:
            return _rows([{"p": _u(pred_a), "n": _l("3")}], ["p", "n"])
        if "?s a ?cls" in body:
            return _rows([{"cls": _u(cls_a), "n": _l("3")}], ["cls", "n"])
        return _rows([{"p": _u(pred_a), "n": _l("3")}], ["p", "n"])

    async with _make_client(handler) as client:
        out = await schema_summary(client)

    assert out["classes"][0]["label"] == "ウィジェット"
    assert out["predicates"][0]["label"] == "名前"


async def test_schema_summary_omits_label_key_when_no_label() -> None:
    cls_a = "https://example.org/Widget"

    async with _make_client(_label_handler([], cls_a)) as client:
        out = await schema_summary(client)

    assert out["classes"] == [{"iri": cls_a, "count": 3}]
    assert "label" not in out["classes"][0]


async def test_schema_summary_picks_deterministic_label_when_multiple_exist() -> None:
    # Two designs both project a label for the same shared class IRI. The store's
    # own result order is not guaranteed, so schema_summary's ORDER BY ?t ?l pins
    # the pick to the lexicographically-smallest label ("Alpha" before "Zeta"),
    # regardless of the order the rows come back in.
    cls_a = "https://example.org/Widget"
    label_rows = [
        {"t": _u(cls_a), "l": _l("Zeta")},
        {"t": _u(cls_a), "l": _l("Alpha")},
    ]

    async with _make_client(_label_handler(label_rows, cls_a)) as client:
        out1 = await schema_summary(client)
    async with _make_client(_label_handler(label_rows, cls_a)) as client:
        out2 = await schema_summary(client)

    assert out1["classes"][0]["label"] == "Alpha"
    assert out2["classes"][0]["label"] == "Alpha"


async def test_schema_summary_skips_label_equal_to_local_name() -> None:
    # 投影は名前の無い語にローカル名を rdfs:label として書く。それは名前ではない
    # ので、ローカル名しか無い語には label キーを付けない。
    cls_a = "https://example.org/onto#Widget"
    label_rows = [{"t": _u(cls_a), "l": _l("Widget")}]

    async with _make_client(_label_handler(label_rows, cls_a)) as client:
        out = await schema_summary(client)

    assert "label" not in out["classes"][0]


async def test_schema_summary_display_name_beats_local_name_from_other_graph() -> None:
    # 同じ語に、ある graph はローカル名、別の graph は表示名を付けている。
    # 辞書順では英字が先でも表示名が採られる。
    cls_a = "http://www.w3.org/ns/prov#Activity"
    label_rows = [
        {"t": _u(cls_a), "l": _l("Activity")},
        {"t": _u(cls_a), "l": _l("取り込みの記録")},
    ]

    async with _make_client(_label_handler(label_rows, cls_a)) as client:
        out = await schema_summary(client)

    assert out["classes"][0]["label"] == "取り込みの記録"


async def test_schema_summary_no_ontology_graph_is_no_regression() -> None:
    # No ontology graph exists at all -> label-free output, unchanged from the
    # pre-label behaviour (graph=None still reads a wholly empty label map).
    cls_a = "https://example.org/Widget"

    async with _make_client(_label_handler([], cls_a)) as client:
        out = await schema_summary(client)

    assert out["classes"] == [{"iri": cls_a, "count": 3}]
    assert out["class_shapes"] == [{"class": cls_a, "predicates": []}]


# ----------------------------------------------------------------------------
# schema_summary — datasets (ADR dataset-description-in-the-store.md §6)
# ----------------------------------------------------------------------------


async def test_schema_summary_includes_promoted_dataset_descriptions() -> None:
    from asterism.substrate import canonical_graph_iri, dataset_iri, meta_graph_iri

    canon = canonical_graph_iri("ds1")
    meta_iri = meta_graph_iri("ds1")
    d_iri = dataset_iri("ds1")
    captured: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        captured.append(body)
        if "VALUES ?g" in body:
            return _rows(
                [
                    {
                        "g": _u(meta_iri),
                        "d": _u(d_iri),
                        "title": _l("Demo Title"),
                        "desc": _l("Demo description"),
                    }
                ],
                ["g", "d", "title", "desc"],
            )
        return _rows([], ["cls", "n"])

    async with _make_client(handler, canonical_graphs=[canon]) as client:
        out = await schema_summary(client)

    assert out["datasets"] == [
        {
            "iri": d_iri,
            "dataset_id": "ds1",
            "title": "Demo Title",
            "description": "Demo description",
        }
    ]
    # Limited by an explicit VALUES list ("列挙して許す"), never a STRSTARTS scan
    # of the whole meta-graph base — an unpublished dataset's meta graph must
    # never be swept in just because it shares the prefix (ADR §6).
    assert any(f"VALUES ?g {{ <{meta_iri}> }}" in q for q in captured)


async def test_schema_summary_survives_crosswalk_hub_canonical_graphs() -> None:
    """Regression (observed in prod 2026-09-23): the crosswalk hub's promoted
    graphs ``…/canonical/crosswalk`` and ``…/canonical/crosswalk/alignment``
    are canonical but are NOT datasets. The latter used to be turned into the
    "dataset id" ``crosswalk/alignment``, ``meta_graph_iri`` raised on it, and
    the WHOLE schema_summary call died — Ask lost its vocabulary overview."""
    from asterism.substrate import CANONICAL_GRAPH_BASE, canonical_graph_iri, meta_graph_iri

    canon = [
        CANONICAL_GRAPH_BASE + "crosswalk",
        CANONICAL_GRAPH_BASE + "crosswalk/alignment",
        canonical_graph_iri("ds1") + "/v1",
    ]
    captured: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        captured.append(body)
        if "VALUES ?g" in body:
            return _rows([], ["g", "d", "title", "desc"])
        return _rows([], ["cls", "n"])

    async with _make_client(handler, canonical_graphs=canon) as client:
        out = await schema_summary(client)  # must not raise

    assert out["datasets"] == []
    values = [q for q in captured if "VALUES ?g" in q]
    assert len(values) == 1
    # ds1 (a real dataset) is named; the hub graph with a slash never is.
    assert meta_graph_iri("ds1") in values[0]
    assert "crosswalk/alignment" not in values[0]


async def test_schema_summary_no_promoted_datasets_skips_meta_query() -> None:
    captured: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request.content.decode())
        return _rows([], ["cls", "n"])

    async with _make_client(handler) as client:  # default canonical_graphs=[]
        out = await schema_summary(client)

    assert out["datasets"] == []
    assert not any("VALUES ?g" in q for q in captured)


async def test_schema_summary_dedups_dataset_with_multiple_title_desc_pairs() -> None:
    """``build_metadata_graph`` writes exactly one title/one description per
    dataset, but the two OPTIONALs in ``ds_q`` Cartesian-multiply if a meta graph
    ever holds more than one of either -- ``schema_summary`` must still surface
    exactly one entry per dataset (its own docstring contract: "one entry per
    PROMOTED dataset"), the same as ``dataset_descriptions()`` already does."""
    from asterism.substrate import canonical_graph_iri, dataset_iri, meta_graph_iri

    canon = canonical_graph_iri("ds1")
    meta_iri = meta_graph_iri("ds1")
    d_iri = dataset_iri("ds1")

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        if "VALUES ?g" in body:
            return _rows(
                [
                    {"g": _u(meta_iri), "d": _u(d_iri), "title": _l("T1"), "desc": _l("D1")},
                    {"g": _u(meta_iri), "d": _u(d_iri), "title": _l("T2"), "desc": _l("D1")},
                ],
                ["g", "d", "title", "desc"],
            )
        return _rows([], ["cls", "n"])

    async with _make_client(handler, canonical_graphs=[canon]) as client:
        out = await schema_summary(client)

    assert [d["dataset_id"] for d in out["datasets"]] == ["ds1"]
    # ORDER BY ?d ?title ?desc: the lexicographically smallest title wins, same
    # first-row-wins determinism as dataset_descriptions()/_ontology_labels().
    assert out["datasets"][0]["title"] == "T1"


async def test_schema_summary_drops_dataset_subject_outside_iri_base() -> None:
    """A ``?d`` binding outside ``DATASET_IRI_BASE`` must be dropped entirely, not
    surfaced with an empty ``dataset_id`` -- mirrors ``dataset_descriptions()``'s
    own ``if not subject.startswith(DATASET_IRI_BASE): continue`` guard."""
    from asterism.substrate import canonical_graph_iri, meta_graph_iri

    canon = canonical_graph_iri("ds1")
    meta_iri = meta_graph_iri("ds1")
    off_base = "https://example.com/not-the-dataset-base/ds1"

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        if "VALUES ?g" in body:
            return _rows(
                [{"g": _u(meta_iri), "d": _u(off_base), "title": _l("T"), "desc": _l("D")}],
                ["g", "d", "title", "desc"],
            )
        return _rows([], ["cls", "n"])

    async with _make_client(handler, canonical_graphs=[canon]) as client:
        out = await schema_summary(client)

    assert out["datasets"] == []


async def test_schema_summary_enumerates_canonical_graphs_once_when_graph_is_none() -> None:
    """``graph=None`` used to call ``canonical_graphs()`` twice (once inside
    ``_from_merge`` for the FROM block, once more for the ``datasets`` block) --
    one extra control-graph round trip per call. The promoted list must now be
    fetched once and reused for both."""
    from asterism.substrate import canonical_graph_iri, dataset_iri, meta_graph_iri

    canon = canonical_graph_iri("ds1")
    meta_iri = meta_graph_iri("ds1")
    d_iri = dataset_iri("ds1")
    enum_calls = 0

    def wrapped(request: httpx.Request) -> httpx.Response:
        nonlocal enum_calls
        body = request.content.decode()
        if _is_canonical_enum(body):
            enum_calls += 1
            return httpx.Response(
                200,
                text=json.dumps(
                    {
                        "head": {"vars": ["g"]},
                        "results": {"bindings": [{"g": {"type": "uri", "value": canon}}]},
                    }
                ),
                headers={"content-type": "application/sparql-results+json"},
            )
        if "VALUES ?g" in body:
            return _rows(
                [{"g": _u(meta_iri), "d": _u(d_iri), "title": _l("T"), "desc": _l("D")}],
                ["g", "d", "title", "desc"],
            )
        return _rows([], ["cls", "n"])

    inner = httpx.AsyncClient(transport=httpx.MockTransport(wrapped), base_url="http://test")
    async with OxigraphClient(OxigraphConfig(base_url="http://test"), client=inner) as client:
        out = await schema_summary(client)

    assert out["datasets"][0]["dataset_id"] == "ds1"
    assert enum_calls == 1


async def test_schema_summary_datasets_absent_for_explicit_graph() -> None:
    from asterism.substrate import canonical_graph_iri

    graph = canonical_graph_iri("d1")

    async with _make_client(lambda r: _rows([], ["cls", "n"]), canonical_graphs=[graph]) as client:
        out = await schema_summary(client, graph=graph)

    assert "datasets" not in out


# ----------------------------------------------------------------------------
# dataset_descriptions (ADR dataset-description-in-the-store.md §7.1)
# ----------------------------------------------------------------------------


async def test_dataset_descriptions_maps_bindings_to_ids() -> None:
    from asterism.substrate import dataset_iri

    d1 = dataset_iri("ds1")
    d2 = dataset_iri("ds2")

    async with _make_client(
        lambda r: _rows(
            [
                {"d": _u(d1), "desc": _l("first dataset")},
                {"d": _u(d2), "desc": _l("second dataset")},
            ],
            ["d", "desc"],
        )
    ) as client:
        out = await dataset_descriptions(client)

    assert out == {"ds1": "first dataset", "ds2": "second dataset"}


# ----------------------------------------------------------------------------
# #18 sparql_query — read-only generic SELECT/ASK
# ----------------------------------------------------------------------------


async def test_sparql_query_flattens_select_rows() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _rows(
            [
                {"s": _u("https://example.org/a"), "label": _l("alpha")},
                {"s": _u("https://example.org/b"), "label": _l("beta")},
            ],
            ["s", "label"],
        )

    async with _make_client(handler) as client:
        out = await sparql_query("SELECT ?s ?label WHERE { ?s ?p ?label }", client)

    assert out["columns"] == ["s", "label"]
    assert out["count"] == 2
    assert out["truncated"] is False
    assert out["rows"][0]["s"]["value"] == "https://example.org/a"
    assert out["rows"][0]["s"]["type"] == "uri"
    assert out["rows"][1]["label"]["value"] == "beta"


async def test_sparql_query_truncates_at_max_rows() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _rows([{"s": _u(f"https://example.org/{i}")} for i in range(5)], ["s"])

    async with _make_client(handler) as client:
        out = await sparql_query("SELECT ?s WHERE { ?s ?p ?o }", client, max_rows=2)

    assert out["count"] == 2
    assert out["truncated"] is True


async def test_sparql_query_handles_ask() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = {"head": {}, "boolean": True}
        return httpx.Response(
            200,
            text=json.dumps(body),
            headers={"content-type": "application/sparql-results+json"},
        )

    async with _make_client(handler) as client:
        out = await sparql_query("ASK { ?s ?p ?o }", client)

    assert out["boolean"] is True
    assert out["rows"] == []


async def test_sparql_query_rejects_update_forms() -> None:
    async with _make_client(lambda r: _rows([], [])) as client:
        with pytest.raises(SparqlNotReadOnlyError):
            await sparql_query("DELETE WHERE { ?s ?p ?o }", client)
        # Comment-smuggling must not slip an update past the guard.
        with pytest.raises(SparqlNotReadOnlyError):
            await sparql_query("# harmless\nINSERT DATA { <a> <b> <c> }", client)


async def test_sparql_query_rejects_empty() -> None:
    async with _make_client(lambda r: _rows([], [])) as client:
        with pytest.raises(ValueError):
            await sparql_query("   ", client)


# ---------------------------------------------------------------------------
# ADR numeric-literal-typing: the last line of defence in the Ask path
# ---------------------------------------------------------------------------


def _untyped(v: str) -> dict:
    return {"value": v, "type": "literal"}


def test_untyped_numeric_warning_fires_on_the_real_wrong_answer_shape() -> None:
    """Live: "which angle has the highest intensity?" — ORDER BY over untyped
    literals returned 9.4 as the max (text sort). The tool must say so."""
    from asterism_mcp.tools import untyped_numeric_warnings

    q = (
        "SELECT ?intensity ?twoTheta FROM <https://k/g/v1> WHERE { "
        "?s <https://asterism.invalid/d/ontology#intensity> ?intensity . "
        "?s <https://asterism.invalid/d/ontology#twoTheta> ?twoTheta } "
        "ORDER BY DESC(?intensity) LIMIT 1"
    )
    rows = [{"intensity": _untyped("9.4"), "twoTheta": _untyped("77.47")}]
    out = untyped_numeric_warnings(q, ["intensity", "twoTheta"], rows)
    assert [w["variable"] for w in out] == ["intensity"]  # twoTheta is not compared
    assert out[0]["kind"] == "untyped-numeric-compare"
    assert "xsd:double(?intensity)" in out[0]["message"]


def test_untyped_numeric_warning_stays_silent_when_typed_or_uncompared() -> None:
    from asterism_mcp.tools import untyped_numeric_warnings

    q = "SELECT ?i WHERE { ?s ?p ?i } ORDER BY DESC(?i)"
    xsd_double = "http://www.w3.org/2001/XMLSchema#double"
    typed = [{"i": {"value": "9.4", "type": "literal", "datatype": xsd_double}}]
    assert untyped_numeric_warnings(q, ["i"], typed) == []
    # No comparing construct at all — a plain projection is fine as text.
    plain = "SELECT ?i WHERE { ?s ?p ?i }"
    assert untyped_numeric_warnings(plain, ["i"], [{"i": _untyped("9.4")}]) == []
    # Non-numeric text is not the failure this guards against.
    assert untyped_numeric_warnings(q, ["i"], [{"i": _untyped("high")}]) == []
    # An IRI containing `#` must not swallow the ORDER BY (the real query shape).
    q_iri = "SELECT ?i WHERE { ?s <https://x/ontology#i> ?i } ORDER BY DESC(?i)"
    hits = untyped_numeric_warnings(q_iri, ["i"], [{"i": _untyped("9.4")}])
    assert [w["variable"] for w in hits] == ["i"]


def test_untyped_numeric_warning_covers_filter_and_aggregate_alias() -> None:
    from asterism_mcp.tools import untyped_numeric_warnings

    fil = "SELECT ?v WHERE { ?s ?p ?v FILTER(?v > 10) }"
    hits = untyped_numeric_warnings(fil, ["v"], [{"v": _untyped("100.0")}])
    assert [w["variable"] for w in hits] == ["v"]
    agg = "SELECT (MAX(?i) AS ?m) WHERE { ?s ?p ?i }"
    hits = untyped_numeric_warnings(agg, ["m"], [{"m": _untyped("9.4")}])
    assert [w["variable"] for w in hits] == ["m"]


# ----------------------------------------------------------------------------
# schema_summary — shared_terms / lines (ADR upper-structure-shared-terms.md §2.4)
# ----------------------------------------------------------------------------

_RDF_NS = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
_RDFS_NS = "http://www.w3.org/2000/01/rdf-schema#"
_OWL_NS = "http://www.w3.org/2002/07/owl#"
_SV = "https://kumagallium.github.io/asterism/vocab/shared#"
_NS_A = "https://example.org/xrd-a#"
_NS_B = "https://example.org/xrd-b#"
_A_REC, _B_REC = _NS_A + "Record", _NS_B + "Record"
_A_PROP = _NS_A + "intensity"
_QK = "http://qudt.org/vocab/quantitykind/Temperature"


class _StoreClient:
    """OxigraphClient stand-in over a real rdflib Dataset (read + control writes)."""

    def __init__(self) -> None:
        import rdflib

        self.ds = rdflib.Dataset(default_union=True)

    async def sparql_select(self, query: str) -> dict:
        raw = self.ds.query(query).serialize(format="json")
        return json.loads(raw.decode() if isinstance(raw, bytes) else raw)

    async def sparql_update(self, update: str) -> None:
        self.ds.update(update)


async def _seed_shared_store(*, answering: bool = True) -> _StoreClient:
    """xrd-a / xrd-b data + ontology; shared words diffraction_point (class, answered),
    intensity (property, answered by xrd-a), orphan_term (class nobody answers);
    alignment lines tie them up, plus one dataset <-> dataset line."""
    import rdflib
    from asterism import substrate
    from asterism.crosswalk_runtime import ALIGNMENT_GRAPH

    u = rdflib.URIRef
    c = _StoreClient()

    async def publish(did: str, rows: list[tuple[str, str, str]]) -> None:
        key = substrate.canonical_graph_iri(did)
        data = substrate.versioned_graph_iri(did, 1)
        g = c.ds.graph(u(data))
        for s, p, o in rows:
            g.add((u(s), u(p), u(o) if o.startswith("http") else rdflib.Literal(o)))
        await substrate.mark_graph_promoted(c, key, live_graph=data, ticket=_testing_ticket())

    if answering:
        await publish("xrd-a", [("urn:a1", _RDF_NS + "type", _A_REC), ("urn:a1", _A_PROP, "12")])
        await publish("xrd-b", [("urn:b1", _RDF_NS + "type", _B_REC)])

    for did, terms in (
        ("xrd-a", [(_A_REC, "Class", "回折点A"), (_A_PROP, "Property", "強度")]),
        ("xrd-b", [(_B_REC, "Class", "回折点B")]),
    ):
        og = c.ds.graph(u(substrate.ontology_graph_iri(did)))
        for iri, kind, label in terms:
            og.add(
                (u(iri), u(_RDF_NS + "type"), u((_RDFS_NS if kind == "Class" else _RDF_NS) + kind))
            )
            og.add((u(iri), u(_RDFS_NS + "label"), rdflib.Literal(label, lang="ja")))

    sg = c.ds.graph(u(substrate.SHARED_VOCAB_GRAPH))
    for slug, kind, label, comment in (
        ("diffraction_point", "Class", "回折点", "回折で得た 1 点"),
        ("intensity", "Property", "強度", None),
        ("orphan_term", "Class", "孤立語", None),
    ):
        t = u(_SV + slug)
        sg.add((t, u(_RDF_NS + "type"), u((_RDFS_NS if kind == "Class" else _RDF_NS) + kind)))
        sg.add((t, u(_RDFS_NS + "label"), rdflib.Literal(label, lang="ja")))
        sg.add((t, u(_RDFS_NS + "label"), rdflib.Literal(slug, lang="en")))
        if comment:
            sg.add((t, u(_RDFS_NS + "comment"), rdflib.Literal(comment)))

    ag = c.ds.graph(u(ALIGNMENT_GRAPH))
    for s, p, o in (
        (_A_REC, _RDFS_NS + "subClassOf", _SV + "diffraction_point"),
        (_B_REC, _OWL_NS + "equivalentClass", _SV + "diffraction_point"),
        (_A_PROP, _RDFS_NS + "subPropertyOf", _SV + "intensity"),
        (_SV + "intensity", _RDFS_NS + "subPropertyOf", _QK),
        (_B_REC, _OWL_NS + "equivalentClass", _A_REC),
    ):
        ag.add((u(s), u(p), u(o)))
    await substrate.mark_graph_promoted(c, ALIGNMENT_GRAPH, ticket=_testing_ticket())
    return c


async def test_schema_summary_shared_terms_and_lines_shape() -> None:
    client = await _seed_shared_store()

    out = await schema_summary(client)

    by_iri = {t["iri"]: t for t in out["shared_terms"]}
    # an orphan (nothing answers it) is not shown; the answered two are, sorted by IRI
    assert [t["iri"] for t in out["shared_terms"]] == [_SV + "diffraction_point", _SV + "intensity"]
    assert _SV + "orphan_term" not in by_iri
    dp = by_iri[_SV + "diffraction_point"]
    assert set(dp) == {
        "iri",
        "label",
        "comment",
        "kind",
        "narrower",
        "standards",
        "cqs",
        "knowledge_lines",
    }
    assert dp["knowledge_lines"] == 0
    assert (dp["label"], dp["comment"], dp["kind"]) == ("回折点", "回折で得た 1 点", "class")
    assert dp["narrower"] == [
        {"iri": _A_REC, "dataset_id": "xrd-a", "label": "回折点A"},
        {"iri": _B_REC, "dataset_id": "xrd-b", "label": "回折点B"},
    ]
    assert dp["standards"] == [] and dp["cqs"] == []
    it = by_iri[_SV + "intensity"]
    assert (it["kind"], it["comment"]) == ("property", None)
    assert it["narrower"] == [{"iri": _A_PROP, "dataset_id": "xrd-a", "label": "強度"}]
    assert it["standards"] == [_QK]
    # lines: only dataset <-> dataset ones (a line to a shared word / standard is not one)
    assert out["lines"] == [{"source": _B_REC, "relation": "equivalentClass", "target": _A_REC}]


async def test_schema_summary_keeps_a_term_with_knowledge_lines_though_no_dataset_answers() -> None:
    """孤立の定義の改訂（利用者裁定 2026-10-20）: 確定した知識の関係が 1 本以上ある語は、
    答えるデータセットが 0 でも残り、``knowledge_lines`` に本数が出る。"""
    import rdflib
    from asterism.crosswalk_runtime import ALIGN_RELATIONS, ALIGNMENT_GRAPH

    client = await _seed_shared_store()
    u = rdflib.URIRef
    ag = client.ds.graph(u(ALIGNMENT_GRAPH))
    # 孤立語 lowers 強度、強度 isPartOf 回折点（知識の線。データの線ではない）
    ag.add((u(_SV + "orphan_term"), u(ALIGN_RELATIONS["lowers"]), u(_SV + "intensity")))
    ag.add((u(_SV + "intensity"), u(ALIGN_RELATIONS["isPartOf"]), u(_SV + "diffraction_point")))

    out = await schema_summary(client)

    by_iri = {t["iri"]: t for t in out["shared_terms"]}
    assert sorted(by_iri) == [
        _SV + "diffraction_point",
        _SV + "intensity",
        _SV + "orphan_term",
    ]
    assert by_iri[_SV + "orphan_term"]["knowledge_lines"] == 1
    assert by_iri[_SV + "intensity"]["knowledge_lines"] == 2
    assert by_iri[_SV + "diffraction_point"]["knowledge_lines"] == 1
    # 知識の線は narrower にも lines にも入らない（データの線ではない）
    assert by_iri[_SV + "orphan_term"]["narrower"] == []
    assert out["lines"] == [{"source": _B_REC, "relation": "equivalentClass", "target": _A_REC}]


async def test_schema_summary_knowledge_only_term_with_no_dataset_at_all() -> None:
    import rdflib
    from asterism.crosswalk_runtime import ALIGN_RELATIONS, ALIGNMENT_GRAPH

    client = await _seed_shared_store(answering=False)
    client.ds.graph(rdflib.URIRef(ALIGNMENT_GRAPH)).add(
        (
            rdflib.URIRef(_SV + "orphan_term"),
            rdflib.URIRef(ALIGN_RELATIONS["raises"]),
            rdflib.URIRef(_SV + "intensity"),
        )
    )

    out = await schema_summary(client)

    assert [t["iri"] for t in out["shared_terms"]] == [_SV + "intensity", _SV + "orphan_term"]
    assert [t["knowledge_lines"] for t in out["shared_terms"]] == [1, 1]


def test_mcp_reads_all_fifteen_relations() -> None:
    from asterism.crosswalk_runtime import ALIGN_RELATIONS

    assert len(ALIGN_RELATIONS) == 15  # tools.py の rel_by_iri はこれを読む


async def test_schema_summary_shared_narrower_is_capped_by_max_classes() -> None:
    client = await _seed_shared_store()

    out = await schema_summary(client, max_classes=1)

    dp = next(t for t in out["shared_terms"] if t["iri"] == _SV + "diffraction_point")
    assert len(dp["narrower"]) == 1
    # the term list itself has no cap
    assert len(out["shared_terms"]) == 2


async def test_schema_summary_all_orphans_leaves_no_terms_but_keeps_lines() -> None:
    client = await _seed_shared_store(answering=False)

    out = await schema_summary(client)

    assert out["shared_terms"] == []
    assert out["lines"] == [{"source": _B_REC, "relation": "equivalentClass", "target": _A_REC}]


async def test_schema_summary_shared_keys_are_empty_lists_when_nothing_minted() -> None:
    async with _make_client(lambda r: _rows([], ["cls", "n"])) as client:
        out = await schema_summary(client)

    assert out["shared_terms"] == []
    assert out["lines"] == []


async def test_schema_summary_explicit_graph_has_no_shared_keys() -> None:
    from asterism.substrate import canonical_graph_iri

    graph = canonical_graph_iri("ds1")
    async with _make_client(lambda r: _rows([], ["cls", "n"]), canonical_graphs=[graph]) as client:
        out = await schema_summary(client, graph=graph)

    assert "shared_terms" not in out and "lines" not in out


async def test_schema_summary_cqs_come_from_vocab_shared_tools(tmp_path) -> None:
    client = await _seed_shared_store()
    d = tmp_path / "vocab-shared"
    d.mkdir()
    (d / "query_tools.yaml").write_text(
        "tools:\n"
        "  - name: by_point\n"
        "    title: t\n"
        "    description: d\n"
        f"    for_terms: ['{_SV}diffraction_point']\n"
        "    parameters: []\n"
        "    query: 'SELECT ?s WHERE { ?s a ?c } LIMIT 1'\n",
        encoding="utf-8",
    )

    # Without wired.json the server prunes every for_terms tool (safe side), so the
    # name must NOT be advertised: Ask would otherwise call a tool that is not served.
    out = await schema_summary(client, registry_root=tmp_path)
    by_iri = {t["iri"]: t for t in out["shared_terms"]}
    assert by_iri[_SV + "diffraction_point"]["cqs"] == []

    (d / "wired.json").write_text(
        json.dumps({"terms": {_SV + "diffraction_point": 1}, "at": "2026-10-09T00:00:00Z"}),
        encoding="utf-8",
    )

    out = await schema_summary(client, registry_root=tmp_path)

    by_iri = {t["iri"]: t for t in out["shared_terms"]}
    assert by_iri[_SV + "diffraction_point"]["cqs"] == ["by_point"]
    assert by_iri[_SV + "intensity"]["cqs"] == []


async def test_schema_summary_cqs_empty_without_registry_root() -> None:
    client = await _seed_shared_store()

    out = await schema_summary(client)

    assert all(t["cqs"] == [] for t in out["shared_terms"])


# ----------------------------------------------------------------------------
# answer_knowledge_question (themes.json selections -> the closed knowledge runner)
# ----------------------------------------------------------------------------


def _write_themes(root, selections: dict) -> None:
    from asterism import shared_vocab as sv

    path = sv._dir(root) / "themes.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {"themes": [{"id": "t1", "selections": selections}], "migrated": True}
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")


_LOWERS = "http://purl.obolibrary.org/obo/RO_0002212"


def _kq_client(captured: list[str]) -> OxigraphClient:
    from asterism import shared_vocab as sv

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request.content.decode("utf-8", "ignore") + str(request.url))
        lattice = sv.term_iri("lattice_tc")
        row = {
            "from": {"type": "uri", "value": sv.term_iri("grain_boundary")},
            "rel": {"type": "uri", "value": _LOWERS},
            "via": {"type": "uri", "value": lattice},
            "lbl": {"type": "literal", "value": "粒界散乱", "xml:lang": "ja"},
            "vlbl": {"type": "literal", "value": "格子熱伝導率", "xml:lang": "ja"},
            "who": {"type": "literal", "value": "ai"},
            "reason": {"type": "literal", "value": "粒界でフォノンが散乱"},
            "at": {"type": "literal", "value": "2026-10-20T00:00:00+00:00"},
        }
        body = {
            "head": {"vars": list(row)},
            "results": {"bindings": [row]},
        }
        return httpx.Response(
            200, text=json.dumps(body), headers={"content-type": "application/sparql-results+json"}
        )

    inner = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://test")
    return OxigraphClient(OxigraphConfig(base_url="http://test"), client=inner)


async def test_answer_knowledge_question_reads_the_theme_and_runs_the_closed_template(
    tmp_path,
) -> None:
    _write_themes(
        tmp_path,
        {
            "kq_thermal_conductivity_factors_lowers": {
                "mode": "knowledge", "op": "factors", "target_slug": "thermal_conductivity",
                "target": "熱伝導率", "title": "熱伝導率を下げるものは何か", "direction": "lowers",
            },
            "cq_sample_count": {"op": "count", "kind_slug": "sample"},  # データの問い
        },
    )  # fmt: skip
    seen: list[str] = []
    out = await answer_knowledge_question(
        "kq_thermal_conductivity_factors_lowers", _kq_client(seen), registry_root=tmp_path
    )
    assert out["found"] is True
    assert out["question"] == "熱伝導率を下げるものは何か"
    assert (out["op"], out["target"], out["direction"], out["count"]) == (
        "factors", "熱伝導率", "lowers", 1,
    )  # fmt: skip
    assert "target_position" not in out  # 既存の型の返り値の形は変えない
    assert out["items"] == [
        {
            "label": "粒界散乱", "relation": "lowers", "via_label": "格子熱伝導率",
            "reason": "粒界でフォノンが散乱", "drafted_by": "ai", "at": "2026-10-20T00:00:00+00:00",
            "evidence": [],  # 根拠の無い線は空（12c）
        }
    ]  # fmt: skip
    # the runner reads the alignment graph only (a confirmed line), over the closed template
    from asterism.crosswalk_runtime import ALIGNMENT_GRAPH

    assert seen and ALIGNMENT_GRAPH in seen[0]


def _canned_client(rows: list[dict]) -> OxigraphClient:
    def handler(request: httpx.Request) -> httpx.Response:
        body = {"head": {"vars": list(rows[0]) if rows else []}, "results": {"bindings": rows}}
        return httpx.Response(
            200, text=json.dumps(body), headers={"content-type": "application/sparql-results+json"}
        )

    inner = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://test")
    return OxigraphClient(OxigraphConfig(base_url="http://test"), client=inner)


def _lit(v: str) -> dict:
    return {"type": "literal", "value": v, "xml:lang": "ja"}


async def test_answer_knowledge_question_answers_makers_from_the_confirmed_makes_lines(
    tmp_path,
) -> None:
    from asterism import shared_vocab as sv
    from asterism.crosswalk_runtime import ALIGN_RELATIONS

    _write_themes(
        tmp_path,
        {"kq_mg2si_makers": {"mode": "knowledge", "op": "makers", "target_slug": "mg2si",
                             "target": "Mg2Si", "title": "Mg2Si を作る手法は"}},
    )  # fmt: skip
    row = {
        "from": {"type": "uri", "value": sv.term_iri("arc_melting")},
        "rel": {"type": "uri", "value": ALIGN_RELATIONS["makes"]},
        "via": {"type": "uri", "value": sv.term_iri("mg2si")},
        "lbl": _lit("アーク溶解"), "vlbl": _lit("Mg2Si"),
        "who": {"type": "literal", "value": "human"},
        "at": {"type": "literal", "value": "2026-11-17T00:00:00+00:00"},
    }  # fmt: skip
    out = await answer_knowledge_question(
        "kq_mg2si_makers", _canned_client([row]), registry_root=tmp_path
    )
    assert out["found"] is True and out["op"] == "makers" and out["count"] == 1
    assert out["direction"] is None
    (item,) = out["items"]
    assert (item["label"], item["relation"], item["via_label"]) == (
        "アーク溶解", "makes", "Mg2Si",
    )  # fmt: skip
    assert item["drafted_by"] == "human" and item["evidence"] == []
    assert "others" not in item and "others_count" not in item


async def test_answer_knowledge_question_sentence_follows_the_line_and_target_position(
    tmp_path,
) -> None:
    from asterism import shared_vocab as sv
    from asterism.crosswalk_runtime import ALIGN_RELATIONS

    _write_themes(
        tmp_path,
        {
            "kq_arc_products": {"mode": "knowledge", "op": "products",
                                "target_slug": "arc_melting", "target": "アーク溶解"},
            "kq_mg2si_makers": {"mode": "knowledge", "op": "makers",
                                "target_slug": "mg2si", "target": "Mg2Si"},
        },
    )  # fmt: skip
    row = {
        "from": {"type": "uri", "value": sv.term_iri("arc_melting")},
        "rel": {"type": "uri", "value": ALIGN_RELATIONS["makes"]},
        "via": {"type": "uri", "value": sv.term_iri("mg2si")},
        "lbl": _lit("Mg2Si"), "vlbl": _lit("アーク溶解"),
        "who": {"type": "literal", "value": "human"},
    }  # fmt: skip
    prow = {**{k: v for k, v in row.items() if k != "from"},
            "other": {"type": "uri", "value": sv.term_iri("mg2si")}}  # fmt: skip
    out = await answer_knowledge_question(
        "kq_arc_products", _canned_client([prow]), registry_root=tmp_path
    )
    assert out["target_position"] == "from"
    assert out["items"][0]["sentence"] == "アーク溶解 で Mg2Si を作る"  # 主語は X
    row2 = {**row, "lbl": _lit("アーク溶解"), "vlbl": _lit("Mg2Si")}
    out = await answer_knowledge_question(
        "kq_mg2si_makers", _canned_client([row2]), registry_root=tmp_path
    )
    assert out["target_position"] == "to"
    assert out["items"][0]["sentence"] == "アーク溶解 で Mg2Si を作る"


async def test_answer_knowledge_question_returns_others_for_missing(tmp_path) -> None:
    from asterism import shared_vocab as sv

    _write_themes(
        tmp_path,
        {"kq_mg2si_missing": {
            "mode": "knowledge", "op": "missing", "target_slug": "mg2si",
            "target": "Mg2Si", "title": "Mg2Si でまだ無い物性は"}},
    )  # fmt: skip
    seebeck = sv.term_iri("seebeck")
    rows = [
        {"from": {"type": "uri", "value": sv.term_iri(s)}, "p": {"type": "uri", "value": seebeck},
         "fl": _lit(lbl), "pl": _lit("ゼーベック係数")}
        for s, lbl in (("mg2sn", "Mg2Sn"), ("mg2ge", "Mg2Ge"))
    ]  # fmt: skip
    out = await answer_knowledge_question(
        "kq_mg2si_missing", _canned_client(rows), registry_root=tmp_path
    )
    assert out["found"] is True and out["op"] == "missing" and out["count"] == 1
    (item,) = out["items"]
    assert (item["label"], item["relation"]) == ("ゼーベック係数", "hasProperty")
    assert item["reason"] is None and item["drafted_by"] is None and item["at"] is None
    assert item["evidence"] == [] and item["others_count"] == 2
    assert [o["label"] for o in item["others"]] == ["Mg2Ge", "Mg2Sn"]
    assert item["others"][0]["iri"] == sv.term_iri("mg2ge")


async def test_answer_knowledge_question_items_carry_evidence_sentences_up_to_three(
    tmp_path,
) -> None:
    """論文の根拠の文（12c）— 項目に {iri, text, section, dataset_label}・3 件まで。"""
    from asterism import shared_vocab as sv

    _write_themes(
        tmp_path,
        {
            "kq_x": {
                "mode": "knowledge", "op": "factors", "target_slug": "thermal_conductivity",
                "target": "熱伝導率", "title": "q", "direction": "lowers",
            }
        },
    )  # fmt: skip
    graph = "https://ex/paper/v1"
    (tmp_path / "paper-x").mkdir()
    (tmp_path / "paper-x" / "meta.json").write_text(
        json.dumps(
            {"id": "paper-x", "name": "論文X", "promoted": True, "source_kind": "xml",
             "live_graph": graph}
        ),
        encoding="utf-8",
    )  # fmt: skip
    sent = "https://ex/paper/sent/"

    def uri(v: str) -> dict:
        return {"type": "uri", "value": v}

    def lit(v: str) -> dict:
        return {"type": "literal", "value": v}

    def handler(request: httpx.Request) -> httpx.Response:
        if b"SELECT ?e ?g" in request.content or "SELECT+%3Fe+%3Fg" in str(request.url):
            rows = [
                {"e": uri(sent + str(i)), "g": uri(graph), "t": lit(f"sentence {i}"),
                 "title": lit("Results")}
                for i in (1, 2, 3, 4)  # 4 件とも引ける（上限の 3 件で止まることを確かめる）
            ]  # fmt: skip
        else:
            base = {
                "from": uri(sv.term_iri("a")), "rel": uri(_LOWERS),
                "via": uri(sv.term_iri("b")), "lbl": lit("A"), "vlbl": lit("B"),
            }  # fmt: skip
            rows = [{**base, "ev": uri(sent + str(i))} for i in (1, 2, 3, 4)]
        body = {"head": {"vars": []}, "results": {"bindings": rows}}
        return httpx.Response(
            200, text=json.dumps(body), headers={"content-type": "application/sparql-results+json"}
        )

    inner = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://test")
    client = OxigraphClient(OxigraphConfig(base_url="http://test"), client=inner)
    out = await answer_knowledge_question("kq_x", client, registry_root=tmp_path)
    assert [e["iri"] for e in out["items"][0]["evidence"]] == [sent + "1", sent + "2", sent + "3"]
    assert out["items"][0]["evidence"][0] == {
        "iri": sent + "1", "text": "sentence 1", "section": "Results", "dataset_label": "論文X",
    }  # fmt: skip


async def test_answer_knowledge_question_picks_the_three_evidence_from_different_papers(
    tmp_path,
) -> None:
    """13a — 論文ごとに 1 件ずつ先に（論文名の順）・残りはそのあと。3 件の上限でも別の論文から。"""
    from asterism import shared_vocab as sv

    _write_themes(
        tmp_path,
        {
            "kq_x": {
                "mode": "knowledge", "op": "factors", "target_slug": "thermal_conductivity",
                "target": "熱伝導率", "title": "q", "direction": "lowers",
            }
        },
    )  # fmt: skip
    graphs = {"paper-x": "https://ex/px/v1", "paper-y": "https://ex/py/v1"}
    for did, name in (("paper-x", "論文X"), ("paper-y", "論文Y")):
        (tmp_path / did).mkdir()
        (tmp_path / did / "meta.json").write_text(
            json.dumps(
                {"id": did, "name": name, "promoted": True, "source_kind": "xml",
                 "live_graph": graphs[did]}
            ),
            encoding="utf-8",
        )  # fmt: skip
    sent = "https://ex/paper/sent/"
    home = {1: "paper-x", 2: "paper-x", 3: "paper-x", 4: "paper-y"}  # 先頭 3 件は全部 X

    def uri(v: str) -> dict:
        return {"type": "uri", "value": v}

    def lit(v: str) -> dict:
        return {"type": "literal", "value": v}

    def handler(request: httpx.Request) -> httpx.Response:
        if b"SELECT ?e ?g" in request.content or "SELECT+%3Fe+%3Fg" in str(request.url):
            rows = [
                {"e": uri(sent + str(i)), "g": uri(graphs[home[i]]), "t": lit(f"sentence {i}")}
                for i in (1, 2, 3, 4)
            ]  # fmt: skip
        else:
            base = {
                "from": uri(sv.term_iri("a")), "rel": uri(_LOWERS),
                "via": uri(sv.term_iri("b")), "lbl": lit("A"), "vlbl": lit("B"),
            }  # fmt: skip
            rows = [{**base, "ev": uri(sent + str(i))} for i in (1, 2, 3, 4)]
        body = {"head": {"vars": []}, "results": {"bindings": rows}}
        return httpx.Response(
            200, text=json.dumps(body), headers={"content-type": "application/sparql-results+json"}
        )

    inner = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://test")
    client = OxigraphClient(OxigraphConfig(base_url="http://test"), client=inner)
    out = await answer_knowledge_question("kq_x", client, registry_root=tmp_path)
    ev = out["items"][0]["evidence"]
    assert [e["iri"] for e in ev] == [sent + "1", sent + "4", sent + "2"]
    assert [e["dataset_label"] for e in ev] == ["論文X", "論文Y", "論文X"]


async def test_answer_knowledge_question_refuses_what_is_not_a_knowledge_question(
    tmp_path,
) -> None:
    _write_themes(tmp_path, {"cq_sample_count": {"op": "count", "kind_slug": "sample"}})
    seen: list[str] = []
    for name in ("cq_sample_count", "kq_nothing", ""):
        out = await answer_knowledge_question(name, _kq_client(seen), registry_root=tmp_path)
        assert out["found"] is False and "error" in out
    none = await answer_knowledge_question("kq_x", _kq_client(seen))  # no registry root
    assert none["found"] is False
    assert seen == []  # the store was never asked


async def test_answer_knowledge_question_answers_a_question_kept_for_an_import_source(
    tmp_path,
) -> None:
    """取り込み元の問い（``knowledge_sources.json``・14e-1b）。話（``themes.json``）に無い名前を
    そこから引き、返りの形は話の問いと同じ。話に同じ名前が在れば話が先。"""
    from asterism import shared_vocab as sv
    from asterism.crosswalk_runtime import ALIGN_RELATIONS
    from asterism.knowledge_sources import save_sources

    sel = {"mode": "knowledge", "op": "makers", "target_slug": "kt_aaaaaaaaaaaa",
           "target": "合金A", "title": "合金A を作る手法"}  # fmt: skip
    save_sources(tmp_path, {"version": 1, "sources": {"lab": {
        "title": "作り物の束", "updated_at": "2026-11-18T00:00:00+00:00", "minted": [],
        "uses": [], "relations": [], "selections": {"kq_kt_aaaaaaaaaaaa_makers": sel},
    }}})  # fmt: skip
    row = {
        "from": {"type": "uri", "value": sv.term_iri("kt_bbbbbbbbbbbb")},
        "rel": {"type": "uri", "value": ALIGN_RELATIONS["makes"]},
        "via": {"type": "uri", "value": sv.term_iri("kt_aaaaaaaaaaaa")},
        "lbl": _lit("焼成"), "vlbl": _lit("合金A"),
        "who": {"type": "literal", "value": "ai"},
        "at": {"type": "literal", "value": "2026-11-18T00:00:00+00:00"},
    }  # fmt: skip
    out = await answer_knowledge_question(
        "kq_kt_aaaaaaaaaaaa_makers", _canned_client([row]), registry_root=tmp_path
    )
    assert out["found"] is True and out["op"] == "makers" and out["count"] == 1
    assert out["question"] == "合金A を作る手法" and out["target"] == "合金A"
    assert out["items"][0]["label"] == "焼成" and out["items"][0]["drafted_by"] == "ai"
    miss = await answer_knowledge_question(
        "kq_nothing_makers", _canned_client([row]), registry_root=tmp_path
    )
    assert miss["found"] is False
