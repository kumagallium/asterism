# ruff: noqa: E501
"""Tests for asterism.substrate (declarative-substrate ingestion, #15).

Most tests cover the parts that do not depend on Morph-KGC: the draft graph IRI
scheme, thread-safe rml:source absolutization (CSV and JSON, #19), and loading a
graph into Oxigraph (via a fake client). One test (``test_materialize_to_graph_
json_source``) runs the real Morph-KGC JSON path when the optional ``substrate``
extra is installed (skipped otherwise); the CSV Morph-KGC path is proven by the
``experiments/phase5-morph-kgc-spike`` e2e.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest
import rdflib

from asterism import substrate
from asterism.records_testing import testing_ticket as _testing_ticket
from asterism.rml_validate import RmlValidationError
from asterism.substrate import (
    CANONICAL_GRAPH_BASE,
    GRAPH_BASE,
    ONTOLOGY_GRAPH_BASE,
    absolutize_rml_sources,
    alignment_report,
    batch_fingerprint,
    canonical_graph_iri,
    classify_alignment,
    count_nt_lines,
    dataset_id_of_canonical_graph,
    draft_graph_iri,
    ingest_graph_to_oxigraph,
    materialize_to_graph,
    materialize_to_nt_file,
    normalize_dialect_sources,
    ontology_graph_iri,
    rml_source_names,
    run_append_ingest,
    run_id_for_batch,
    run_substrate_ingest,
    stream_nt_file_to_oxigraph,
    versioned_graph_iri,
)

# ---- draft graph IRI scheme -------------------------------------------------


def test_draft_graph_iri_scheme() -> None:
    assert draft_graph_iri("starrydata-1700000000") == GRAPH_BASE + "draft/starrydata-1700000000"


def test_draft_graph_iri_rejects_unsafe_id() -> None:
    for bad in ("../escape", "a b", "x/y", "", "<inject>"):
        with pytest.raises(ValueError, match="unsafe dataset_id"):
            draft_graph_iri(bad)


# ---- #20 P3 lifecycle graph IRIs (dataset-neutral namespace) ----------------


def test_canonical_graph_iri_scheme() -> None:
    assert canonical_graph_iri("ds1") == CANONICAL_GRAPH_BASE + "ds1"
    # Lifecycle graphs are dataset-neutral, NOT under the starrydata GRAPH_BASE.
    assert "/starrydata/" not in canonical_graph_iri("ds1")


def test_ontology_graph_iri_scheme() -> None:
    assert ontology_graph_iri("ds1") == ONTOLOGY_GRAPH_BASE + "ds1"


def test_lifecycle_graph_iris_reject_unsafe_id() -> None:
    for fn in (canonical_graph_iri, ontology_graph_iri):
        for bad in ("../escape", "a b", "x/y", "", "<inject>"):
            with pytest.raises(ValueError, match="unsafe dataset_id"):
                fn(bad)


def test_canonical_and_draft_graphs_are_distinguishable_by_prefix() -> None:
    # The read-model flip (P3 step 2) relies on filtering canonical graphs by
    # prefix to exclude draft graphs from Ask.
    assert canonical_graph_iri("ds1").startswith(CANONICAL_GRAPH_BASE)
    assert not draft_graph_iri("ds1").startswith(CANONICAL_GRAPH_BASE)


def test_dataset_id_of_canonical_graph_key_graph() -> None:
    assert dataset_id_of_canonical_graph(CANONICAL_GRAPH_BASE + "x-1") == "x-1"


def test_dataset_id_of_canonical_graph_versioned_graph() -> None:
    # part5: a promoted dataset's liveGraph is a versioned data graph — the
    # version suffix must not leak into the id.
    assert dataset_id_of_canonical_graph(CANONICAL_GRAPH_BASE + "x-1/v12") == "x-1"


def test_dataset_id_of_canonical_graph_crosswalk_hub_graphs_are_none() -> None:
    """The crosswalk hub's canonical graphs are promoted but are not datasets:
    ``crosswalk/alignment`` keeps a slash after the version strip, and feeding
    it to ``meta_graph_iri`` raised — which took schema_summary down in prod."""
    assert dataset_id_of_canonical_graph(CANONICAL_GRAPH_BASE + "crosswalk/alignment") is None
    # The bare hub graph IS a syntactically valid id; nothing breaks if it is
    # named — its meta graph simply does not exist and the VALUES row is empty.
    assert dataset_id_of_canonical_graph(CANONICAL_GRAPH_BASE + "crosswalk") == "crosswalk"
    assert dataset_id_of_canonical_graph(CANONICAL_GRAPH_BASE + "bad id/v1") is None


def test_dataset_id_of_canonical_graph_other_base_is_none() -> None:
    for iri in (
        ONTOLOGY_GRAPH_BASE + "x-1",
        "https://example.com/graph/canonical/x-1",  # right shape, wrong host
        "",
    ):
        assert dataset_id_of_canonical_graph(iri) is None


# ---- rml:source absolutization (thread-safe alternative to chdir) -----------


def test_absolutize_rewrites_relative_sources() -> None:
    rml = (
        'rml:logicalSource [ rml:source "papers.csv" ; rml:referenceFormulation ql:CSV ] .\n'
        'rml:logicalSource [ rml:source "samples.csv" ] .\n'
    )
    out = absolutize_rml_sources(rml, "/data/ds1")
    assert 'rml:source "/data/ds1/papers.csv"' in out
    assert 'rml:source "/data/ds1/samples.csv"' in out


def test_absolutize_leaves_absolute_sources_untouched() -> None:
    rml = 'rml:source "/already/abs/papers.csv"'
    assert absolutize_rml_sources(rml, "/data/ds1") == rml


def test_absolutize_only_touches_rml_source() -> None:
    rml = 'rr:template "https://ex/{id}" ; rml:source "c.csv"'
    out = absolutize_rml_sources(rml, "/data/ds1")
    assert 'rr:template "https://ex/{id}"' in out  # template untouched
    assert 'rml:source "/data/ds1/c.csv"' in out


def test_absolutize_rewrites_json_source() -> None:
    """#19: source rewriting is format-agnostic — a JSON rml:source resolves too."""
    rml = (
        'rml:logicalSource [ rml:source "mp.json" ; '
        'rml:referenceFormulation ql:JSONPath ; rml:iterator "$[*]" ] .\n'
    )
    out = absolutize_rml_sources(rml, "/data/ds1")
    assert 'rml:source "/data/ds1/mp.json"' in out


# ---- Oxigraph load (fake client) --------------------------------------------


class _FakeOxi:
    """Records the payload + graph passed to post_turtle_bytes."""

    def __init__(self) -> None:
        self.calls: list[tuple[bytes, str | None]] = []

    async def post_turtle_bytes(self, payload: bytes, graph_iri: str | None = None) -> int:
        self.calls.append((payload, graph_iri))
        return len(payload)


async def test_ingest_graph_to_oxigraph_posts_to_named_graph() -> None:
    g = rdflib.Graph()
    s = rdflib.URIRef("https://ex/curve/1")
    g.add((s, rdflib.URIRef("https://ex/yMax"), rdflib.Literal(1.45)))
    g.add((s, rdflib.URIRef("https://ex/name"), rdflib.Literal("c1")))
    fake = _FakeOxi()

    n = await ingest_graph_to_oxigraph(g, fake, "https://ex/graph/draft/ds1")

    assert n == 2  # triple count returned
    assert len(fake.calls) == 1
    payload, graph_iri = fake.calls[0]
    assert graph_iri == "https://ex/graph/draft/ds1"
    assert isinstance(payload, bytes)
    assert b"yMax" in payload  # the triple made it into the serialized turtle


# ---- Morph-KGC dependency guard ---------------------------------------------


def _morph_kgc_installed() -> bool:
    try:
        import morph_kgc  # noqa: F401
        return True
    except ImportError:
        return False


def _re2_installed() -> bool:
    """google-re2 backs the fn:regex_extract primitive (mirrors test_primitives.py).

    It ships in the SAME ``substrate`` extra as morph-kgc, but the two can drift
    apart in a hand-assembled venv — so a test that exercises fn:regex_extract has
    to gate on both. Gating on morph-kgc alone turned a partial install into a
    baffling assertion failure (lookup and template emitted, regex_extract emitted
    nothing) instead of an honest skip.
    """
    try:
        import re2  # noqa: F401  # google-re2
        return True
    except ImportError:
        return False


def test_materialize_to_graph_requires_morph_kgc(tmp_path: Path) -> None:
    if _morph_kgc_installed():
        pytest.skip("morph-kgc installed; cannot exercise the missing-dependency path")
    with pytest.raises(RuntimeError, match="morph-kgc"):
        materialize_to_graph('rml:source "p.csv"', tmp_path)


def test_materialize_to_nt_file_requires_morph_kgc(tmp_path: Path) -> None:
    if _morph_kgc_installed():
        pytest.skip("morph-kgc installed; cannot exercise the missing-dependency path")
    with pytest.raises(RuntimeError, match="morph-kgc"):
        materialize_to_nt_file('rml:source "p.csv"', tmp_path)


def test_materialize_to_graph_runs_morph_kgc_in_one_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Morph-KGC は library として呼ばれると Linux でだけ並列にし（既定 CPU 数の 2 倍）、
    mp.Pool を fork で作る。スレッドを持つ親から fork すると子が固まりうる（CI で 70 分固まった）
    ので、流し込みの経路と同じく number_of_processes: 1 を渡す。本物の Morph-KGC が無くても
    確かめられるよう、偽物の materialize で設定を受ける。"""
    import sys
    import types

    seen: list[str] = []
    fake = types.ModuleType("morph_kgc")
    fake.materialize = lambda config: seen.append(config) or "graph"  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "morph_kgc", fake)
    (tmp_path / "p.csv").write_text("id,name\n1,a\n", encoding="utf-8")
    rml = (
        "@prefix rr:  <http://www.w3.org/ns/r2rml#> .\n"
        "@prefix rml: <http://semweb.mmlab.be/ns/rml#> .\n"
        "@prefix ql:  <http://semweb.mmlab.be/ns/ql#> .\n"
        "<#M> a rr:TriplesMap ;\n"
        '  rml:logicalSource [ rml:source "p.csv" ; rml:referenceFormulation ql:CSV ] ;\n'
        '  rr:subjectMap [ rr:template "https://ex/p/{id}" ] .\n'
    )
    assert materialize_to_graph(rml, tmp_path) == "graph"
    assert len(seen) == 1
    assert "number_of_processes: 1" in seen[0].splitlines()


def test_materialize_to_graph_json_source(tmp_path: Path) -> None:
    """#19: Morph-KGC reads a JSON source via ql:JSONPath + rml:iterator + dot-path
    references (incl. nested objects). Gated on the optional morph-kgc extra."""
    if not _morph_kgc_installed():
        pytest.skip("morph-kgc not installed; this exercises the real JSON materialize")
    (tmp_path / "mp.json").write_text(
        '[{"mp_id": "mp-1", "formula": "PbTe", "structure": {"spacegroup": "Fm-3m"}},'
        ' {"mp_id": "mp-2", "formula": "SnSe", "structure": {"spacegroup": "Pnma"}}]',
        encoding="utf-8",
    )
    rml = (
        "@prefix rr:  <http://www.w3.org/ns/r2rml#> .\n"
        "@prefix rml: <http://semweb.mmlab.be/ns/rml#> .\n"
        "@prefix ql:  <http://semweb.mmlab.be/ns/ql#> .\n"
        "@prefix ex:  <https://ex/> .\n"
        "<#M> a rr:TriplesMap ;\n"
        '  rml:logicalSource [ rml:source "mp.json" ;\n'
        "                      rml:referenceFormulation ql:JSONPath ;\n"
        '                      rml:iterator "$[*]" ] ;\n'
        '  rr:subjectMap [ rr:template "https://ex/mat/{mp_id}" ] ;\n'
        "  rr:predicateObjectMap [ rr:predicate ex:formula ;\n"
        '      rr:objectMap [ rml:reference "formula" ] ] ;\n'
        "  rr:predicateObjectMap [ rr:predicate ex:spaceGroup ;\n"
        '      rr:objectMap [ rml:reference "structure.spacegroup" ] ] .\n'
    )
    graph = materialize_to_graph(rml, tmp_path)
    triples = {(str(s), str(p), str(o)) for s, p, o in graph}
    assert ("https://ex/mat/mp-1", "https://ex/formula", "PbTe") in triples
    # nested object flattened to a dot-path reference resolves
    assert ("https://ex/mat/mp-1", "https://ex/spaceGroup", "Fm-3m") in triples
    assert ("https://ex/mat/mp-2", "https://ex/spaceGroup", "Pnma") in triples


def test_materialize_with_parameterized_primitives(tmp_path: Path) -> None:
    """Tier 0 parameterized primitives materialize end-to-end through Morph-KGC.

    This is the load-bearing proof for the *constant-argument* convention: a
    function input whose value map is ``rmlf:constant "…"`` (a table name, a regex
    pattern, a template string) flows through Morph-KGC's FnML executer and reaches
    the Python function alongside the column-reference ``rmlf:reference`` input. It
    exercises all three primitives — fn:lookup, fn:regex_extract, fn:template —
    with mixed reference + constant inputs. Gated on the optional morph-kgc extra.
    """
    if not _morph_kgc_installed():
        pytest.skip("morph-kgc not installed; this exercises the real materialize")
    if not _re2_installed():
        pytest.skip("google-re2 not installed; fn:regex_extract cannot be exercised")
    (tmp_path / "d.csv").write_text(
        "id,flag,raw,a,b\n1,Yes,sample-300,foo,bar\n2,No,none,baz,qux\n",
        encoding="utf-8",
    )
    # NOTE: constant inputs use the NEW RML namespace (rmlf:constant =
    # http://w3id.org/rml/constant); the legacy rml: namespace has no `constant`.
    # Turtle ignores line breaks, so each FnO input is split across lines to stay
    # within the line-length limit while keeping the structure readable.
    rml = """
@prefix rr:   <http://www.w3.org/ns/r2rml#> .
@prefix rml:  <http://semweb.mmlab.be/ns/rml#> .
@prefix ql:   <http://semweb.mmlab.be/ns/ql#> .
@prefix rmlf: <http://w3id.org/rml/> .
@prefix fn:   <https://kumagallium.github.io/asterism/fn/> .
@prefix ex:   <https://ex/> .
<#M> a rr:TriplesMap ;
  rml:logicalSource [ rml:source "d.csv" ; rml:referenceFormulation ql:CSV ] ;
  rr:subjectMap [ rr:template "https://ex/r/{id}" ] ;
  rr:predicateObjectMap [ rr:predicate ex:flag ; rr:objectMap [
    rmlf:functionExecution [ rmlf:function fn:lookup ;
      rmlf:input [ rmlf:parameter fn:p_value ;
        rmlf:inputValueMap [ rml:reference "flag" ] ] ;
      rmlf:input [ rmlf:parameter fn:p_table ;
        rmlf:inputValueMap [ rmlf:constant "bool" ] ] ] ] ] ;
  rr:predicateObjectMap [ rr:predicate ex:num ; rr:objectMap [
    rmlf:functionExecution [ rmlf:function fn:regex_extract ;
      rmlf:input [ rmlf:parameter fn:p_value ;
        rmlf:inputValueMap [ rml:reference "raw" ] ] ;
      rmlf:input [ rmlf:parameter fn:p_pattern ;
        rmlf:inputValueMap [ rmlf:constant "(?P<v>[0-9]+)" ] ] ] ] ] ;
  rr:predicateObjectMap [ rr:predicate ex:joined ; rr:objectMap [
    rmlf:functionExecution [ rmlf:function fn:template ;
      rmlf:input [ rmlf:parameter fn:p_template ;
        rmlf:inputValueMap [ rmlf:constant "{1}::{2}" ] ] ;
      rmlf:input [ rmlf:parameter fn:p_field1 ;
        rmlf:inputValueMap [ rml:reference "a" ] ] ;
      rmlf:input [ rmlf:parameter fn:p_field2 ;
        rmlf:inputValueMap [ rml:reference "b" ] ] ] ] ] .
"""
    graph = materialize_to_graph(rml, tmp_path)
    triples = {(str(s), str(p), str(o)) for s, p, o in graph}
    # lookup: constant table "bool" normalizes Yes→true, No→false
    assert ("https://ex/r/1", "https://ex/flag", "true") in triples
    assert ("https://ex/r/2", "https://ex/flag", "false") in triples
    # regex_extract: constant pattern's named group v pulls the digits from row 1;
    # row 2 ("none") has no match → empty objectMap dropped (no num triple)
    assert ("https://ex/r/1", "https://ex/num", "300") in triples
    assert not any(s == "https://ex/r/2" and p == "https://ex/num" for s, p, _ in triples)
    # template: constant template + two reference fields
    assert ("https://ex/r/1", "https://ex/joined", "foo::bar") in triples
    assert ("https://ex/r/2", "https://ex/joined", "baz::qux") in triples


def test_materialize_rejects_unknown_lookup_table(tmp_path: Path) -> None:
    """An unshipped seed table must ABORT, never materialize a column-less graph.

    Sibling of the ``regex_extract`` engine-missing case: a lookup table name is a
    *constant*, so if it cannot be loaded every row loses its value. The old
    best-effort loader answered ``""`` for all of them, and Morph-KGC dropped the
    empty objectMaps — a run that reported success while the column was simply
    gone. The design validator now stops it before Morph-KGC with a message that
    names the tables that DO exist; :class:`LookupTableUnavailableError` in
    ``asterism.primitives`` is the runtime backstop. Gated on morph-kgc so this
    exercises the real materialize entry point, not just the validator.
    """
    if not _morph_kgc_installed():
        pytest.skip("morph-kgc not installed; this exercises the real materialize")
    (tmp_path / "d.csv").write_text("id,flag\n1,Yes\n2,No\n", encoding="utf-8")
    rml = """
@prefix rr:   <http://www.w3.org/ns/r2rml#> .
@prefix rml:  <http://semweb.mmlab.be/ns/rml#> .
@prefix ql:   <http://semweb.mmlab.be/ns/ql#> .
@prefix rmlf: <http://w3id.org/rml/> .
@prefix fn:   <https://kumagallium.github.io/asterism/fn/> .
@prefix ex:   <https://ex/> .
<#M> a rr:TriplesMap ;
  rml:logicalSource [ rml:source "d.csv" ; rml:referenceFormulation ql:CSV ] ;
  rr:subjectMap [ rr:template "https://ex/r/{id}" ] ;
  rr:predicateObjectMap [ rr:predicate ex:flag ; rr:objectMap [
    rmlf:functionExecution [ rmlf:function fn:lookup ;
      rmlf:input [ rmlf:parameter fn:p_value ;
        rmlf:inputValueMap [ rml:reference "flag" ] ] ;
      rmlf:input [ rmlf:parameter fn:p_table ;
        rmlf:inputValueMap [ rmlf:constant "booleans" ] ] ] ] ] .
"""
    with pytest.raises(RmlValidationError) as exc:
        materialize_to_graph(rml, tmp_path)
    assert any("booleans" in m and "bool" in m for m in exc.value.issues)


def test_materialize_with_core_functions(tmp_path: Path) -> None:
    """Track A core functions run end-to-end through Morph-KGC (registration +
    execution), covering a few representative categories: number cleaning, epoch
    datetime, boolean normalization, and value/unit splitting. Gated on morph-kgc.
    """
    if not _morph_kgc_installed():
        pytest.skip("morph-kgc not installed; this exercises the real materialize")
    (tmp_path / "d.csv").write_text(
        'id,price,ts,flag,meas\n1,"$1,234.50",1609459200000,Yes,300 K\n',
        encoding="utf-8",
    )
    rml = """
@prefix rr:   <http://www.w3.org/ns/r2rml#> .
@prefix rml:  <http://semweb.mmlab.be/ns/rml#> .
@prefix ql:   <http://semweb.mmlab.be/ns/ql#> .
@prefix rmlf: <http://w3id.org/rml/> .
@prefix fn:   <https://kumagallium.github.io/asterism/fn/> .
@prefix ex:   <https://ex/> .
<#M> a rr:TriplesMap ;
  rml:logicalSource [ rml:source "d.csv" ; rml:referenceFormulation ql:CSV ] ;
  rr:subjectMap [ rr:template "https://ex/r/{id}" ] ;
  rr:predicateObjectMap [ rr:predicate ex:price ; rr:objectMap [
    rmlf:functionExecution [ rmlf:function fn:number_clean ;
      rmlf:input [ rmlf:parameter fn:p_value ;
        rmlf:inputValueMap [ rml:reference "price" ] ] ] ] ] ;
  rr:predicateObjectMap [ rr:predicate ex:when ; rr:objectMap [
    rmlf:functionExecution [ rmlf:function fn:datetime_iso ;
      rmlf:input [ rmlf:parameter fn:p_value ;
        rmlf:inputValueMap [ rml:reference "ts" ] ] ] ] ] ;
  rr:predicateObjectMap [ rr:predicate ex:flag ; rr:objectMap [
    rmlf:functionExecution [ rmlf:function fn:bool_norm ;
      rmlf:input [ rmlf:parameter fn:p_value ;
        rmlf:inputValueMap [ rml:reference "flag" ] ] ] ] ] ;
  rr:predicateObjectMap [ rr:predicate ex:val ; rr:objectMap [
    rmlf:functionExecution [ rmlf:function fn:value_of ;
      rmlf:input [ rmlf:parameter fn:p_value ;
        rmlf:inputValueMap [ rml:reference "meas" ] ] ] ] ] ;
  rr:predicateObjectMap [ rr:predicate ex:unit ; rr:objectMap [
    rmlf:functionExecution [ rmlf:function fn:unit_of ;
      rmlf:input [ rmlf:parameter fn:p_value ;
        rmlf:inputValueMap [ rml:reference "meas" ] ] ] ] ] .
"""
    graph = materialize_to_graph(rml, tmp_path)
    triples = {(str(s), str(p), str(o)) for s, p, o in graph}
    assert ("https://ex/r/1", "https://ex/price", "1234.50") in triples
    assert ("https://ex/r/1", "https://ex/when", "2021-01-01T00:00:00Z") in triples
    assert ("https://ex/r/1", "https://ex/flag", "true") in triples
    assert ("https://ex/r/1", "https://ex/val", "300") in triples
    assert ("https://ex/r/1", "https://ex/unit", "K") in triples


def test_materialize_with_multivalue_functions(tmp_path: Path) -> None:
    """The multi-value "easy wins" run end-to-end: json_array_single unwraps a
    one-element array, array_at pulls a fixed index, and split returns a list that
    Morph-KGC EXPLODES into one triple per element. Gated on the optional extra.
    """
    if not _morph_kgc_installed():
        pytest.skip("morph-kgc not installed; this exercises the real materialize")
    (tmp_path / "d.csv").write_text(
        'id,title,coords,tags\n1,"[""Soliton""]","[-118,34,26]",",ci,us,"\n',
        encoding="utf-8",
    )
    rml = """
@prefix rr:   <http://www.w3.org/ns/r2rml#> .
@prefix rml:  <http://semweb.mmlab.be/ns/rml#> .
@prefix ql:   <http://semweb.mmlab.be/ns/ql#> .
@prefix rmlf: <http://w3id.org/rml/> .
@prefix fn:   <https://kumagallium.github.io/asterism/fn/> .
@prefix ex:   <https://ex/> .
<#M> a rr:TriplesMap ;
  rml:logicalSource [ rml:source "d.csv" ; rml:referenceFormulation ql:CSV ] ;
  rr:subjectMap [ rr:template "https://ex/r/{id}" ] ;
  rr:predicateObjectMap [ rr:predicate ex:title ; rr:objectMap [
    rmlf:functionExecution [ rmlf:function fn:json_array_single ;
      rmlf:input [ rmlf:parameter fn:p_value ;
        rmlf:inputValueMap [ rml:reference "title" ] ] ] ] ] ;
  rr:predicateObjectMap [ rr:predicate ex:lat ; rr:objectMap [
    rmlf:functionExecution [ rmlf:function fn:array_at ;
      rmlf:input [ rmlf:parameter fn:p_value ;
        rmlf:inputValueMap [ rml:reference "coords" ] ] ;
      rmlf:input [ rmlf:parameter fn:p_index ;
        rmlf:inputValueMap [ rmlf:constant "1" ] ] ] ] ] ;
  rr:predicateObjectMap [ rr:predicate ex:tag ; rr:objectMap [
    rmlf:functionExecution [ rmlf:function fn:split ;
      rmlf:input [ rmlf:parameter fn:p_value ;
        rmlf:inputValueMap [ rml:reference "tags" ] ] ;
      rmlf:input [ rmlf:parameter fn:p_delimiter ;
        rmlf:inputValueMap [ rmlf:constant "," ] ] ] ] ] .
"""
    graph = materialize_to_graph(rml, tmp_path)
    triples = {(str(s), str(p), str(o)) for s, p, o in graph}
    # json_array_single: ["Soliton"] → Soliton
    assert ("https://ex/r/1", "https://ex/title", "Soliton") in triples
    # array_at index 1 of [-118, 34, 26] → 34
    assert ("https://ex/r/1", "https://ex/lat", "34") in triples
    # split ",ci,us," → TWO tag triples (the list is exploded)
    assert ("https://ex/r/1", "https://ex/tag", "ci") in triples
    assert ("https://ex/r/1", "https://ex/tag", "us") in triples
    tags = {o for s, p, o in triples if p == "https://ex/tag"}
    assert tags == {"ci", "us"}


def test_materialize_json_array_and_pluck_from_string_cells(tmp_path: Path) -> None:
    """A CSV cell that holds a JSON array (as a string) is exploded into multiple
    triples *linked to the parent row*: json_array for a scalar array, json_pluck
    for the sub-field of each object in an object array (the starrydata authors /
    project_names shape). Gated on the optional morph-kgc extra.
    """
    if not _morph_kgc_installed():
        pytest.skip("morph-kgc not installed; this exercises the real materialize")
    (tmp_path / "d.csv").write_text(
        'id,author,projects\n'
        'w1,"[{""family"":""Adams""},{""family"":""Brown""}]","[""P1"",""P2""]"\n'
        'w2,"[{""family"":""Clark""}]","[]"\n',
        encoding="utf-8",
    )
    rml = """
@prefix rr:   <http://www.w3.org/ns/r2rml#> .
@prefix rml:  <http://semweb.mmlab.be/ns/rml#> .
@prefix ql:   <http://semweb.mmlab.be/ns/ql#> .
@prefix rmlf: <http://w3id.org/rml/> .
@prefix fn:   <https://kumagallium.github.io/asterism/fn/> .
@prefix ex:   <https://ex/> .
<#W> a rr:TriplesMap ;
  rml:logicalSource [ rml:source "d.csv" ; rml:referenceFormulation ql:CSV ] ;
  rr:subjectMap [ rr:template "https://ex/w/{id}" ] ;
  rr:predicateObjectMap [ rr:predicate ex:authorFamily ; rr:objectMap [
    rmlf:functionExecution [ rmlf:function fn:json_pluck ;
      rmlf:input [ rmlf:parameter fn:p_value ;
        rmlf:inputValueMap [ rml:reference "author" ] ] ;
      rmlf:input [ rmlf:parameter fn:p_field ;
        rmlf:inputValueMap [ rmlf:constant "family" ] ] ] ] ] ;
  rr:predicateObjectMap [ rr:predicate ex:project ; rr:objectMap [
    rmlf:functionExecution [ rmlf:function fn:json_array ;
      rmlf:input [ rmlf:parameter fn:p_value ;
        rmlf:inputValueMap [ rml:reference "projects" ] ] ] ] ] .
"""
    graph = materialize_to_graph(rml, tmp_path)
    triples = {(str(s), str(p), str(o)) for s, p, o in graph}
    # json_pluck: each author's family → its own triple, linked to the work
    assert ("https://ex/w/w1", "https://ex/authorFamily", "Adams") in triples
    assert ("https://ex/w/w1", "https://ex/authorFamily", "Brown") in triples
    assert ("https://ex/w/w2", "https://ex/authorFamily", "Clark") in triples
    # json_array: scalar array exploded; an empty array yields no triple
    assert ("https://ex/w/w1", "https://ex/project", "P1") in triples
    assert ("https://ex/w/w1", "https://ex/project", "P2") in triples
    assert not any(s == "https://ex/w/w2" and p == "https://ex/project" for s, p, _ in triples)


# ---- incremental append (ADR incremental-ingest.md) -------------------------


def test_rml_source_names_extracts_basenames() -> None:
    rml = (
        'rml:source "papers.csv" ;\n'
        'rml:source "/abs/path/samples.csv" ;\n'
        'rml:source "sub/dir/curves.json"'
    )
    assert rml_source_names(rml) == {"papers.csv", "samples.csv", "curves.json"}
    assert rml_source_names("no sources here") == set()


class _NTStore:
    """A minimal Graph Store with real set semantics: ``post_turtle_bytes`` parses
    the payload (N-Triples is a Turtle subset) into the named graph of an rdflib
    Dataset, so re-posting an identical triple is deduped — exactly Oxigraph's
    Graph Store POST-merge behaviour the append path relies on for idempotency.
    """

    def __init__(self) -> None:
        self.ds = rdflib.Dataset()

    async def post_turtle_bytes(self, payload: bytes, graph_iri: str | None = None) -> int:
        g = self.ds.graph(rdflib.URIRef(graph_iri)) if graph_iri else self.ds.default_context
        g.parse(data=payload, format="turtle")
        return len(payload)

    def count(self, graph_iri: str) -> int:
        return len(self.ds.graph(rdflib.URIRef(graph_iri)))


async def test_run_append_ingest_merges_idempotently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Appending the SAME materialized batch twice does not grow the graph: the
    Graph Store POST merges with set semantics, so deterministic IRIs dedupe (a
    device re-emitting an already-ingested row). A fixed materializer stands in for
    deterministic IRIs, so this runs without morph-kgc."""
    nt = b'<https://ex/r/3> <https://ex/name> "c" .\n'

    def _fixed_materialize(rml_ttl, csv_dir, *, udfs_path=None, work_dir=None, run_id=None):
        out = Path(work_dir) / "out.nt"
        out.write_bytes(nt)
        return out

    monkeypatch.setattr("asterism.substrate.materialize_to_nt_file", _fixed_materialize)
    store = _NTStore()
    live = "https://kumagallium.github.io/asterism/graph/canonical/feed/v1"

    r1 = await run_append_ingest("<rml>", tmp_path, store, live)
    assert r1 == {"graph_iri": live, "triples_in_batch": 1}
    assert store.count(live) == 1
    # Re-append the identical batch -> POST-merge dedupes -> no growth (idempotent).
    await run_append_ingest("<rml>", tmp_path, store, live)
    assert store.count(live) == 1


async def test_run_append_ingest_real_morph_kgc_grows_and_dedupes(tmp_path: Path) -> None:
    """End-to-end with real Morph-KGC + a set-semantics store: a base materialize then
    an append of NEW rows grows the live graph, while re-appending the SAME batch is a
    no-op (deterministic key→IRI templates make re-emitted rows dedupe). Existing rows
    are never touched. Gated on the optional morph-kgc extra."""
    if not _morph_kgc_installed():
        pytest.skip("morph-kgc not installed; this exercises the real append path")
    rml = """
@prefix rr:   <http://www.w3.org/ns/r2rml#> .
@prefix rml:  <http://semweb.mmlab.be/ns/rml#> .
@prefix ql:   <http://semweb.mmlab.be/ns/ql#> .
@prefix ex:   <https://ex/> .
<#M> a rr:TriplesMap ;
  rml:logicalSource [ rml:source "d.csv" ; rml:referenceFormulation ql:CSV ] ;
  rr:subjectMap [ rr:template "https://ex/r/{id}" ] ;
  rr:predicateObjectMap [ rr:predicate ex:name ; rr:objectMap [ rml:reference "name" ] ] .
"""
    base = tmp_path / "base"
    base.mkdir()
    (base / "d.csv").write_text("id,name\n1,a\n2,b\n", encoding="utf-8")
    batch = tmp_path / "batch"
    batch.mkdir()
    (batch / "d.csv").write_text("id,name\n3,c\n", encoding="utf-8")  # ONLY the new row

    store = _NTStore()
    live = "https://kumagallium.github.io/asterism/graph/canonical/feed/v1"

    await run_append_ingest(rml, base, store, live)
    n_base = store.count(live)
    assert n_base == 2  # rows 1, 2

    appended = await run_append_ingest(rml, batch, store, live)
    assert appended["triples_in_batch"] == 1  # only the new row materialized (O(new))
    assert store.count(live) == 3  # the live graph grew by exactly the new row

    # The base triples are untouched (their IRIs are stable, append only adds).
    g = store.ds.graph(rdflib.URIRef(live))
    assert (
        rdflib.URIRef("https://ex/r/1"),
        rdflib.URIRef("https://ex/name"),
        rdflib.Literal("a"),
    ) in g
    # Re-append the identical batch -> idempotent (deterministic IRI dedupes).
    await run_append_ingest(rml, batch, store, live)
    assert store.count(live) == 3


async def test_run_append_ingest_threads_run_id_into_materialize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller-supplied ``run_id`` reaches ``substitute_run_id`` via
    ``materialize_to_nt_file`` — the seam that pins the {__run_id__} provenance
    activity to a content-derived (attempt-independent) id. A fake materializer
    records the run_id it was handed."""
    seen: list[str | None] = []

    def _spy_materialize(rml_ttl, csv_dir, *, udfs_path=None, work_dir=None, run_id=None):
        seen.append(run_id)
        out = Path(work_dir) / "out.nt"
        out.write_bytes(b'<https://ex/r/1> <https://ex/name> "a" .\n')
        return out

    monkeypatch.setattr("asterism.substrate.materialize_to_nt_file", _spy_materialize)
    store = _NTStore()
    live = "https://kumagallium.github.io/asterism/graph/canonical/feed/v1"
    await run_append_ingest("<rml>", tmp_path, store, live, run_id="run-deadbeef")
    assert seen == ["run-deadbeef"]


async def test_run_append_ingest_deterministic_run_id_no_orphan_activity(
    tmp_path: Path,
) -> None:
    """The orphan-provenance fix (incremental-ingest §3 / A8): an RML that mints a
    per-run ingestion activity via {__run_id__} appended TWICE with a content-derived
    run-id leaves exactly ONE activity IRI in the live graph — the retried activity
    dedupes instead of orphaning the prior attempt's subtree. Gated on morph-kgc."""
    if not _morph_kgc_installed():
        pytest.skip("morph-kgc not installed; this exercises the real run-id path")
    rml = """
@prefix rr:   <http://www.w3.org/ns/r2rml#> .
@prefix rml:  <http://semweb.mmlab.be/ns/rml#> .
@prefix ql:   <http://semweb.mmlab.be/ns/ql#> .
@prefix prov: <http://www.w3.org/ns/prov#> .
@prefix ex:   <https://ex/> .
<#M> a rr:TriplesMap ;
  rml:logicalSource [ rml:source "d.csv" ; rml:referenceFormulation ql:CSV ] ;
  rr:subjectMap [ rr:template "https://ex/r/{id}" ] ;
  rr:predicateObjectMap [ rr:predicate prov:wasGeneratedBy ;
    rr:objectMap [ rr:template "https://ex/activity/ingest/{__run_id__}" ] ] .
"""
    batch = tmp_path / "batch"
    batch.mkdir()
    (batch / "d.csv").write_text("id\n1\n2\n", encoding="utf-8")

    store = _NTStore()
    live = "https://kumagallium.github.io/asterism/graph/canonical/feed/v1"

    run_id = run_id_for_batch(batch_fingerprint([("d.csv", (batch / "d.csv").read_bytes())]))
    await run_append_ingest(rml, batch, store, live, run_id=run_id)
    await run_append_ingest(rml, batch, store, live, run_id=run_id)  # retry, same run-id

    g = store.ds.graph(rdflib.URIRef(live))
    activities = set(g.objects(predicate=rdflib.URIRef("http://www.w3.org/ns/prov#wasGeneratedBy")))
    # Exactly one ingestion-activity IRI (both appends minted the same one -> dedupe),
    # NOT one-per-attempt. Contrast: a fresh timestamp run-id would leave two.
    assert len(activities) == 1
    assert str(next(iter(activities))) == f"https://ex/activity/ingest/{run_id}"


# ---- streaming N-Triples load (scalable path) -------------------------------


def test_count_nt_lines(tmp_path: Path) -> None:
    f = tmp_path / "a.nt"
    f.write_bytes(b"<s1> <p> <o> .\n<s2> <p> <o> .\n<s3> <p> <o> .\n")
    assert count_nt_lines(f) == 3
    assert count_nt_lines(tmp_path / "missing.nt") == 0  # absent -> 0


async def test_stream_nt_file_chunks_appends_and_reports_progress(tmp_path: Path) -> None:
    # 5 triples, 2 per chunk -> 3 POSTs (2+2+1), all to the draft graph.
    lines = [f"<https://ex/s{i}> <https://ex/p> <https://ex/o> .".encode() for i in range(5)]
    f = tmp_path / "out.nt"
    f.write_bytes(b"\n".join(lines) + b"\n")
    fake = _FakeOxi()
    progress: list[tuple[int, int]] = []

    n = await stream_nt_file_to_oxigraph(
        f, fake, "https://ex/graph/draft/ds1", chunk_lines=2,
        on_progress=lambda done, total: progress.append((done, total)),
    )

    assert n == 5  # total triples loaded
    assert len(fake.calls) == 3  # 2 + 2 + 1
    assert all(g == "https://ex/graph/draft/ds1" for _, g in fake.calls)
    # chunks reassemble to the whole file (append semantics)
    assert b"".join(p for p, _ in fake.calls) == f.read_bytes()
    # progress is monotonic and ends at total
    assert progress == [(2, 5), (4, 5), (5, 5)]


async def test_stream_nt_file_cancel_stops_before_next_chunk(tmp_path: Path) -> None:
    """A pending cancel is honoured at the chunk boundary: the next POST never
    happens and IngestCancelledError surfaces (the caller reclaims the partial)."""
    lines = [f"<https://ex/s{i}> <https://ex/p> <https://ex/o> .".encode() for i in range(5)]
    f = tmp_path / "out.nt"
    f.write_bytes(b"\n".join(lines) + b"\n")
    fake = _FakeOxi()
    # The cancel arrives once the first chunk has been flushed.
    cancelled = {"flag": False}

    def on_progress(done: int, total: int) -> None:
        cancelled["flag"] = True

    with pytest.raises(substrate.IngestCancelledError):
        await stream_nt_file_to_oxigraph(
            f,
            fake,
            "https://ex/graph/draft/ds1",
            chunk_lines=2,
            on_progress=on_progress,
            should_cancel=lambda: cancelled["flag"],
        )
    assert len(fake.calls) == 1  # first chunk only — nothing posted after cancel


def test_run_cli_cancellable_completes_normally(tmp_path: Path) -> None:
    rc, stderr = substrate._run_cli_cancellable(
        [sys.executable, "-c", "import sys; sys.stderr.write('warn\\n')"],
        work_dir=tmp_path,
    )
    assert rc == 0
    assert "warn" in stderr


def test_run_cli_cancellable_kills_on_cancel(tmp_path: Path) -> None:
    """A cancel mid-run terminates the subprocess promptly instead of waiting for
    it — this is what makes a minutes-long Morph-KGC materialization interruptible."""
    t0 = time.monotonic()
    with pytest.raises(substrate.IngestCancelledError):
        substrate._run_cli_cancellable(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            work_dir=tmp_path,
            should_cancel=lambda: True,
            poll_seconds=0.05,
        )
    assert time.monotonic() - t0 < 30  # nowhere near the 60s sleep


async def test_stream_nt_file_empty_is_zero(tmp_path: Path) -> None:
    f = tmp_path / "empty.nt"
    f.touch()
    fake = _FakeOxi()
    progress: list[tuple[int, int]] = []
    n = await stream_nt_file_to_oxigraph(
        f, fake, "https://ex/graph/draft/ds1",
        on_progress=lambda done, total: progress.append((done, total)),
    )
    assert n == 0
    assert fake.calls == []  # nothing posted
    assert progress == [(0, 0)]


async def test_run_substrate_ingest_validates_id_before_work() -> None:
    # An unsafe id must fail fast (ValueError) before touching Morph-KGC/Oxigraph.
    fake = _FakeOxi()
    with pytest.raises(ValueError, match="unsafe dataset_id"):
        await run_substrate_ingest("rml...", "/data", fake, "../escape")
    assert fake.calls == []  # nothing was posted


# ---- promotion: draft -> canonical (#15 S4) ---------------------------------


def test_classify_alignment_splits_reuse_and_new() -> None:
    draft = {"https://schema.org/name", "https://ex/asterism#customProp"}
    canonical = {"https://schema.org/name", "http://purl.org/dc/terms/identifier"}
    out = classify_alignment(draft, canonical)
    assert out["reuse"] == ["https://schema.org/name"]  # already in canonical
    assert out["new"] == ["https://ex/asterism#customProp"]  # not yet


class _FakeSparql:
    """Fake OxigraphClient: canned predicate/class sets + records updates."""

    def __init__(self, draft_preds, canon_preds, draft_classes, canon_classes, draft_n=0):
        self._sets = {
            ("graph", "p"): draft_preds,
            ("default", "p"): canon_preds,
            ("graph", "c"): draft_classes,
            ("default", "c"): canon_classes,
        }
        self._draft_n = draft_n
        self.updates: list[str] = []

    async def sparql_select(self, query: str) -> dict:
        if "COUNT" in query:
            return {"results": {"bindings": [{"c": {"value": str(self._draft_n)}}]}}
        # The canonical-scope side binds ``?__cg`` (UNION over canonical graphs,
        # incl. a control-graph EXISTS promoted); the staged side names a graph literally.
        scope = "default" if "?__cg" in query else "graph"
        kind = "c" if "?s a ?x" in query else "p"
        vals = self._sets[(scope, kind)]
        return {"results": {"bindings": [{"x": {"type": "uri", "value": v}} for v in vals]}}

    async def sparql_update(self, update: str) -> None:
        self.updates.append(update)


class _RWClient:
    """A SupportsSparql backed by a real rdflib Dataset (SELECT + UPDATE).

    Exercises the surgical control writes + versioned-graph swap + sweep against a
    real SPARQL 1.1 engine, not just recorded query strings.
    """

    def __init__(self, ds: rdflib.Dataset) -> None:
        self.ds = ds

    async def sparql_select(self, query: str) -> dict:
        raw = self.ds.query(query).serialize(format="json")
        return json.loads(raw.decode() if isinstance(raw, bytes) else raw)

    async def sparql_update(self, update: str) -> None:
        self.ds.update(update)


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
async def test_alignment_report_classifies_predicates_and_classes() -> None:
    # The canonical side is the FROM-merge over the *promoted* graphs (same scope as
    # Ask); the staged graph is not promoted, so it is never on the side it is
    # compared against.
    from asterism.substrate import (
        CONTROL_GRAPH_IRI,
        STATUS_PREDICATE,
        STATUS_PROMOTED,
        set_staged_graph,
    )

    ds = rdflib.Dataset()
    schema = rdflib.Namespace("https://schema.org/")
    ex = rdflib.Namespace("https://ex#")
    canon_g = rdflib.URIRef(canonical_graph_iri("other"))
    staged_g = rdflib.URIRef(versioned_graph_iri("ds1", 1))
    # canonical (promoted) side: reuses schema:name
    ds.graph(canon_g).add((ex.s, schema.name, rdflib.Literal("x")))
    ds.graph(rdflib.URIRef(CONTROL_GRAPH_IRI)).add(
        (canon_g, rdflib.URIRef(STATUS_PREDICATE), rdflib.Literal(STATUS_PROMOTED))
    )
    # staged side: schema:name (reuse) + ex#new (new) + class ex#Curve (new)
    ds.graph(staged_g).add((ex.a, schema.name, rdflib.Literal("y")))
    ds.graph(staged_g).add((ex.a, ex.new, rdflib.Literal("z")))
    ds.graph(staged_g).add((ex.a, rdflib.RDF.type, ex.Curve))
    client = _RWClient(ds)
    await set_staged_graph(client, canonical_graph_iri("ds1"), str(staged_g))

    rep = await alignment_report(client, str(staged_g))
    assert rep["predicates"]["reuse"] == ["https://schema.org/name"]
    assert "https://ex#new" in rep["predicates"]["new"]
    assert rep["classes"]["new"] == ["https://ex#Curve"]  # canonical has no classes


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
async def test_versioned_promote_swaps_pointer_and_orphans_prior() -> None:
    # part5: promote points liveGraph at the staged version (no MOVE/DROP); a
    # re-promote supersedes the prior version, which is enqueued for a background
    # drop and reclaimed by the sweeper — the live version stays untouched.
    from asterism.substrate import (
        canonical_graphs,
        live_graph_of,
        pending_drops,
        promote_to_canonical,
        set_staged_graph,
        sweep_pending_drops,
    )

    ds = rdflib.Dataset()
    ex = rdflib.Namespace("https://ex#")
    key = canonical_graph_iri("ds1")
    v1, v2 = versioned_graph_iri("ds1", 1), versioned_graph_iri("ds1", 2)
    ds.graph(rdflib.URIRef(v1)).add((ex.a, ex.p, rdflib.Literal("v1")))
    ds.graph(rdflib.URIRef(v2)).add((ex.b, ex.p, rdflib.Literal("v2")))
    client = _RWClient(ds)

    # ingest v1 -> stage -> promote
    await set_staged_graph(client, key, v1)
    assert await canonical_graphs(client) == []  # staged, not citable
    orphan = await promote_to_canonical(client, key, v1, ticket=_testing_ticket())
    assert orphan is None
    assert await canonical_graphs(client) == [v1]  # live version is citable
    assert await live_graph_of(client, key) == v1

    # re-ingest v2 -> v1 stays citable during the (separate) re-stream
    await set_staged_graph(client, key, v2)
    assert await canonical_graphs(client) == [v1]  # gap-free: still v1
    # re-promote -> live swaps to v2, v1 superseded + enqueued
    orphan2 = await promote_to_canonical(client, key, v2, ticket=_testing_ticket())
    assert orphan2 == v1
    assert await canonical_graphs(client) == [v2]
    assert await pending_drops(client) == [v1]

    # the sweeper drops only the superseded v1; v2 (live) is untouched
    assert await sweep_pending_drops(client) == [v1]
    assert len(ds.graph(rdflib.URIRef(v1))) == 0
    assert len(ds.graph(rdflib.URIRef(v2))) == 1
    assert await pending_drops(client) == []


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
async def test_chunked_drop_graph_empties_in_batches() -> None:
    # Memory-safe reclaim: a large graph is emptied in bounded DELETE…LIMIT batches
    # (a single DROP would materialize the whole graph and OOM Oxigraph). Here a
    # 5-triple graph with chunk=2 takes 3 batches and ends empty; a sibling graph is
    # untouched.
    from asterism.substrate import chunked_drop_graph

    ds = rdflib.Dataset()
    ex = rdflib.Namespace("https://ex#")
    g = rdflib.URIRef(versioned_graph_iri("ds1", 1))
    other = rdflib.URIRef(versioned_graph_iri("ds1", 2))
    for i in range(5):
        ds.graph(g).add((ex[f"s{i}"], ex.p, rdflib.Literal(i)))
    ds.graph(other).add((ex.keep, ex.p, rdflib.Literal("keep")))
    client = _RWClient(ds)

    batches = await chunked_drop_graph(client, str(g), chunk=2)
    assert batches == 3  # 2 + 2 + 1
    assert len(ds.graph(g)) == 0  # emptied
    assert len(ds.graph(other)) == 1  # sibling untouched
    # idempotent: a second call deletes nothing (0 batches); its DROP SILENT of the
    # already-dropped name does not fail
    assert await chunked_drop_graph(client, str(g), chunk=2) == 0


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
async def test_repromote_legacy_dataset_orphans_key_graph() -> None:
    # Backward-compat: a dataset promoted BEFORE part5 has its data in the key graph
    # (no liveGraph). Re-ingesting it streams a version graph; re-promote must orphan
    # the legacy key graph so the old version is reclaimed (no leak).
    from asterism.substrate import (
        CONTROL_GRAPH_IRI,
        STATUS_PREDICATE,
        STATUS_PROMOTED,
        canonical_graphs,
        mark_graph_promoted,
        promote_to_canonical,
        set_staged_graph,
        sweep_pending_drops,
    )

    ds = rdflib.Dataset()
    ex = rdflib.Namespace("https://ex#")
    key = canonical_graph_iri("legacyds")
    v1 = versioned_graph_iri("legacyds", 1)
    # legacy state: data in the key graph, promoted, NO liveGraph (pre-part5)
    ds.graph(rdflib.URIRef(key)).add((ex.old, ex.p, rdflib.Literal("legacy")))
    ds.graph(rdflib.URIRef(v1)).add((ex.new, ex.p, rdflib.Literal("v1")))
    ds.graph(rdflib.URIRef(CONTROL_GRAPH_IRI)).add(
        (rdflib.URIRef(key), rdflib.URIRef(STATUS_PREDICATE), rdflib.Literal(STATUS_PROMOTED))
    )
    client = _RWClient(ds)
    assert await canonical_graphs(client) == [key]  # legacy data citable via the key

    # mark_graph_promoted backfill restores the pre-part5 state too (no live_graph)
    await mark_graph_promoted(client, key, ticket=_testing_ticket())
    assert await canonical_graphs(client) == [key]

    # re-ingest v1 -> re-promote: the legacy key graph is orphaned + reclaimed
    await set_staged_graph(client, key, v1)
    orphan = await promote_to_canonical(client, key, v1, ticket=_testing_ticket())
    assert orphan == key
    assert await canonical_graphs(client) == [v1]
    await sweep_pending_drops(client)
    assert len(ds.graph(rdflib.URIRef(key))) == 0  # legacy data reclaimed
    assert len(ds.graph(rdflib.URIRef(v1))) == 1


# ---- orphan version-graph reclamation (part5 storage-leak fix) --------------


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
async def test_set_staged_graph_orphans_superseded_staged() -> None:
    # ①: a re-ingest BEFORE promotion overwrites the staged pointer; the superseded
    # staged version (never promoted → no liveGraph ever named it) is enqueued for a
    # background drop, so a re-ingest after a misread SSE disconnect no longer leaks
    # version graphs. Re-recording the SAME version is a no-op enqueue.
    from asterism.substrate import (
        pending_drops,
        set_staged_graph,
        sweep_pending_drops,
    )

    ds = rdflib.Dataset()
    ex = rdflib.Namespace("https://ex#")
    key = canonical_graph_iri("ds1")
    v1, v2 = versioned_graph_iri("ds1", 1), versioned_graph_iri("ds1", 2)
    ds.graph(rdflib.URIRef(v1)).add((ex.a, ex.p, rdflib.Literal("v1")))
    ds.graph(rdflib.URIRef(v2)).add((ex.b, ex.p, rdflib.Literal("v2")))
    client = _RWClient(ds)

    # first ingest -> stage v1 (nothing superseded)
    assert await set_staged_graph(client, key, v1) is None
    assert await pending_drops(client) == []
    # re-ingest before promoting -> stage v2, v1 superseded + enqueued
    assert await set_staged_graph(client, key, v2) == v1
    assert await pending_drops(client) == [v1]
    # re-recording the SAME staged version never drops the graph it points at
    assert await set_staged_graph(client, key, v2) is None
    assert await pending_drops(client) == [v1]
    # the sweeper reclaims only the orphaned v1; v2 (still staged) is untouched
    assert await sweep_pending_drops(client) == [v1]
    assert len(ds.graph(rdflib.URIRef(v1))) == 0
    assert len(ds.graph(rdflib.URIRef(v2))) == 1


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
async def test_staged_graph_of_reads_the_pointer_without_writing() -> None:
    # staged_graph_of は live_graph_of の読み専用の対。stagedGraph だけを引き、liveGraph とは
    # 混ざらない。promote が staged を消したあとは None に戻る。
    from asterism.substrate import (
        live_graph_of,
        promote_to_canonical,
        set_staged_graph,
        staged_graph_of,
    )

    ds = rdflib.Dataset()
    key = canonical_graph_iri("ds1")
    v1 = versioned_graph_iri("ds1", 1)
    client = _RWClient(ds)
    assert await staged_graph_of(client, key) is None
    await set_staged_graph(client, key, v1)
    assert await staged_graph_of(client, key) == v1
    assert await live_graph_of(client, key) is None
    await promote_to_canonical(client, key, v1, ticket=_testing_ticket())
    assert await staged_graph_of(client, key) is None
    assert await live_graph_of(client, key) == v1


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
async def test_all_version_graphs_scoped_and_global() -> None:
    # ④/②: version-graph enumeration matches only …/v{n} (never the per-dataset key
    # graph or the legacy graph), and the dataset-scoped form returns just that
    # dataset's versions — with a prefix-collision guard (alpha must not match alphabet).
    from asterism.substrate import all_version_graphs

    ds = rdflib.Dataset()
    ex = rdflib.Namespace("https://ex#")
    a1, a2 = versioned_graph_iri("alpha", 1), versioned_graph_iri("alpha", 2)
    b1 = versioned_graph_iri("beta", 1)
    ab1 = versioned_graph_iri("alphabet", 1)  # collision guard: alpha/v vs alphabet/v
    key = canonical_graph_iri("alpha")  # no /v suffix -> excluded
    legacy = canonical_graph_iri("legacy")  # no /v suffix -> excluded
    for g in (a1, a2, b1, ab1, key, legacy):
        ds.graph(rdflib.URIRef(g)).add((ex.s, ex.p, rdflib.Literal(g)))
    client = _RWClient(ds)

    assert await all_version_graphs(client) == sorted([a1, a2, ab1, b1])
    assert await all_version_graphs(client, dataset_id="alpha") == [a1, a2]  # not ab1
    assert await all_version_graphs(client, dataset_id="beta") == [b1]


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
async def test_reconcile_orphan_versions_enqueues_only_unreferenced() -> None:
    # ②: startup reconciliation enqueues every version graph that no liveGraph/
    # stagedGraph pointer names (a re-ingest orphan, a crash partial, a deleted
    # dataset's leftover), while a live version and a staged-awaiting-promote version
    # are kept. The key graph and legacy graph (no /v) are ignored. Idempotent.
    from asterism.substrate import (
        CONTROL_GRAPH_IRI,
        LIVE_GRAPH_PREDICATE,
        STAGED_GRAPH_PREDICATE,
        pending_drops,
        reconcile_orphan_versions,
    )

    ds = rdflib.Dataset()
    ex = rdflib.Namespace("https://ex#")
    live = versioned_graph_iri("ds1", 3)  # liveGraph names it -> keep
    staged = versioned_graph_iri("ds2", 1)  # stagedGraph names it -> keep
    orphan_a = versioned_graph_iri("ds1", 2)  # superseded re-ingest -> drop
    orphan_b = versioned_graph_iri("gone", 5)  # deleted dataset leftover -> drop
    key = canonical_graph_iri("ds1")  # key graph (no /v) with data -> ignore
    legacy = canonical_graph_iri("legacy")  # legacy graph (no /v) -> ignore
    for g in (live, staged, orphan_a, orphan_b, key, legacy):
        ds.graph(rdflib.URIRef(g)).add((ex.s, ex.p, rdflib.Literal(g)))
    control = ds.graph(rdflib.URIRef(CONTROL_GRAPH_IRI))
    control.add(
        (
            rdflib.URIRef(canonical_graph_iri("ds1")),
            rdflib.URIRef(LIVE_GRAPH_PREDICATE),
            rdflib.URIRef(live),
        )
    )
    control.add(
        (
            rdflib.URIRef(canonical_graph_iri("ds2")),
            rdflib.URIRef(STAGED_GRAPH_PREDICATE),
            rdflib.URIRef(staged),
        )
    )
    client = _RWClient(ds)

    want = sorted([orphan_a, orphan_b])
    assert await reconcile_orphan_versions(client) == want
    assert await pending_drops(client) == want
    # live + staged versions are never enqueued
    assert live not in await pending_drops(client)
    assert staged not in await pending_drops(client)
    # idempotent: a second pass re-marks the same orphans, no error
    assert await reconcile_orphan_versions(client) == want


# ---- retract / reinstate (#20 P3 step3) -------------------------------------


async def test_retract_canonical_writes_tombstone() -> None:
    from asterism.substrate import (
        CONTROL_GRAPH_IRI,
        STATUS_PREDICATE,
        retract_canonical,
    )

    fake = _FakeSparql(set(), set(), set(), set())
    canon = canonical_graph_iri("ds1")
    await retract_canonical(fake, canon, invalidated_at="2026-06-04T00:00:00", ticket=_testing_ticket())
    assert len(fake.updates) == 1
    u = fake.updates[0]
    # clears any prior control triples, then inserts the retracted status marker
    assert "DELETE WHERE" in u and "INSERT DATA" in u
    assert CONTROL_GRAPH_IRI in u and canon in u
    assert STATUS_PREDICATE in u and '"retracted"' in u


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
async def test_retract_reinstate_preserve_live_graph() -> None:
    # part5: retract/reinstate flip the status surgically, keeping the liveGraph
    # pointer, so reinstate brings back the SAME version graph.
    from asterism.substrate import (
        canonical_graphs,
        live_graph_of,
        promote_to_canonical,
        reinstate_canonical,
        retract_canonical,
        set_staged_graph,
    )

    ds = rdflib.Dataset()
    ex = rdflib.Namespace("https://ex#")
    key = canonical_graph_iri("ds1")
    v1 = versioned_graph_iri("ds1", 1)
    ds.graph(rdflib.URIRef(v1)).add((ex.a, ex.p, rdflib.Literal("v1")))
    client = _RWClient(ds)
    await set_staged_graph(client, key, v1)
    await promote_to_canonical(client, key, v1, ticket=_testing_ticket())

    await retract_canonical(client, key, invalidated_at="2026-06-08T00:00:00", ticket=_testing_ticket())
    assert await canonical_graphs(client) == []  # withdrawn from the citable scope
    assert await live_graph_of(client, key) == v1  # pointer preserved

    await reinstate_canonical(client, key, ticket=_testing_ticket())
    assert await canonical_graphs(client) == [v1]  # same version back, citable


# ---- delete (#20 P3 step4) --------------------------------------------------


async def test_drop_graph_issues_drop_silent() -> None:
    from asterism.substrate import drop_graph

    fake = _FakeSparql(set(), set(), set(), set())
    canon = canonical_graph_iri("ds1")
    await drop_graph(fake, canon)
    assert fake.updates == [f"DROP SILENT GRAPH <{canon}>"]


async def test_tombstone_deleted_marks_control() -> None:
    from asterism.substrate import CONTROL_GRAPH_IRI, STATUS_PREDICATE, tombstone_deleted

    fake = _FakeSparql(set(), set(), set(), set())
    canon = canonical_graph_iri("ds1")
    await tombstone_deleted(fake, canon, deleted_at="2026-06-04T00:00:00", ticket=_testing_ticket())
    u = fake.updates[0]
    assert "DELETE WHERE" in u and "INSERT DATA" in u
    assert CONTROL_GRAPH_IRI in u and canon in u
    assert STATUS_PREDICATE in u and '"deleted"' in u


# ---- FROM-merge cross-dataset read (#20 P3) ---------------------------------


def test_canonical_from_clauses_builds_from_block() -> None:
    from asterism.substrate import canonical_from_clauses

    assert canonical_from_clauses([]) == ""
    out = canonical_from_clauses(["https://ex/a", "https://ex/b"])
    assert out == "FROM <https://ex/a>\nFROM <https://ex/b>\n"


def test_canonical_from_clauses_named_adds_from_named() -> None:
    # The escape path also emits FROM NAMED so a `GRAPH ?g {}` query resolves over
    # the canonical graphs (and ONLY those — never draft/control/ontology).
    from asterism.substrate import canonical_from_clauses

    assert canonical_from_clauses([], named=True) == ""
    out = canonical_from_clauses(["https://ex/a", "https://ex/b"], named=True)
    assert out == (
        "FROM <https://ex/a>\nFROM <https://ex/b>\n"
        "FROM NAMED <https://ex/a>\nFROM NAMED <https://ex/b>\n"
    )


async def test_canonical_graphs_lists_sorted_promoted_only() -> None:
    from asterism.substrate import CONTROL_GRAPH_IRI, canonical_graphs

    g_a = canonical_graph_iri("a")
    g_b = canonical_graph_iri("b")

    class _Fake:
        async def sparql_select(self, query: str) -> dict:
            # The enumeration reads the control graph's promoted markers (no triple
            # scan); we just return a fixed promoted set to check parsing/shape.
            assert CONTROL_GRAPH_IRI in query and '"promoted"' in query
            return {
                "results": {
                    "bindings": [
                        {"g": {"type": "uri", "value": g_a}},
                        {"g": {"type": "uri", "value": g_b}},
                    ]
                }
            }

    assert await canonical_graphs(_Fake()) == [g_a, g_b]


def _rdflib_client(ds: rdflib.Dataset) -> object:
    """A SupportsSparql adapter that actually executes SPARQL on an rdflib Dataset.

    Used to exercise the real enumeration query (empty-pattern ``GRAPH ?g {}``)
    end-to-end, not just its string shape.
    """

    class _C:
        async def sparql_select(self, query: str) -> dict:
            return json.loads(ds.query(query).serialize(format="json"))

    return _C()


async def test_canonical_graphs_reads_promoted_flags_only() -> None:
    # Real-store enumeration: canonical_graphs reads the control graph's promoted
    # markers (NOT a triple scan), so a graph with data but no promoted flag (a
    # staged/un-promoted ingest) is excluded, and a large draft graph never leaks
    # in regardless of its size. ontology_graphs still enumerates ontology/* by name.
    from asterism.substrate import (
        CONTROL_GRAPH_IRI,
        STATUS_PREDICATE,
        STATUS_PROMOTED,
        canonical_graph_iri,
        canonical_graphs,
        draft_graph_iri,
        ontology_graph_iri,
        ontology_graphs,
    )

    ds = rdflib.Dataset()
    ex = rdflib.Namespace("https://ex/")
    g_a = rdflib.URIRef(canonical_graph_iri("a"))
    g_b = rdflib.URIRef(canonical_graph_iri("b"))
    g_staged = rdflib.URIRef(canonical_graph_iri("staged"))  # data but no flag
    g_onto = rdflib.URIRef(ontology_graph_iri("a"))
    g_draft = rdflib.URIRef(draft_graph_iri("d"))
    ds.graph(g_a).add((ex.s, ex.p, ex.o))
    ds.graph(g_b).add((ex.s2, ex.p, ex.o2))
    ds.graph(g_staged).add((ex.s3, ex.p, ex.o3))
    ds.graph(g_onto).add((ex.c, rdflib.RDFS.label, rdflib.Literal("C")))
    for i in range(500):  # a "large" draft graph that must not leak in
        ds.graph(g_draft).add((ex[f"x{i}"], ex.p, rdflib.Literal(i)))
    # Only g_a and g_b are flagged promoted in the control graph.
    control = ds.graph(rdflib.URIRef(CONTROL_GRAPH_IRI))
    pred = rdflib.URIRef(STATUS_PREDICATE)
    control.add((g_a, pred, rdflib.Literal(STATUS_PROMOTED)))
    control.add((g_b, pred, rdflib.Literal(STATUS_PROMOTED)))

    client = _rdflib_client(ds)
    assert await canonical_graphs(client) == [str(g_a), str(g_b)]  # g_staged excluded
    assert await ontology_graphs(client) == [str(g_onto)]


async def test_canonical_graphs_excludes_retracted_status() -> None:
    # A graph whose control status is retracted (not promoted) is excluded — the
    # promoted requirement subsumes the old retracted filter.
    from asterism.substrate import (
        CONTROL_GRAPH_IRI,
        STATUS_PREDICATE,
        STATUS_PROMOTED,
        STATUS_RETRACTED,
        canonical_graph_iri,
        canonical_graphs,
    )

    ds = rdflib.Dataset()
    ex = rdflib.Namespace("https://ex/")
    g_a = rdflib.URIRef(canonical_graph_iri("a"))
    g_b = rdflib.URIRef(canonical_graph_iri("b"))
    ds.graph(g_a).add((ex.s, ex.p, ex.o))
    ds.graph(g_b).add((ex.s2, ex.p, ex.o2))
    control = ds.graph(rdflib.URIRef(CONTROL_GRAPH_IRI))
    pred = rdflib.URIRef(STATUS_PREDICATE)
    control.add((g_a, pred, rdflib.Literal(STATUS_PROMOTED)))
    control.add((g_b, pred, rdflib.Literal(STATUS_RETRACTED)))

    assert await canonical_graphs(_rdflib_client(ds)) == [str(g_a)]


async def test_migrate_default_to_canonical_merges_then_clears() -> None:
    # Merge-safe + idempotent: ADD (never replaces the target) then CLEAR DEFAULT.
    from asterism.substrate import migrate_default_to_canonical

    fake = _FakeSparql(set(), set(), set(), set(), draft_n=76)
    target = canonical_graph_iri("legacy")
    moved = await migrate_default_to_canonical(fake, target)
    assert moved == 76
    # 変わった印（書く前と後）の更新が挟まる。印以外は ADD → CLEAR
    assert [u for u in fake.updates if "outer-marks" not in u] == [
        f"ADD DEFAULT TO GRAPH <{target}>",
        "CLEAR DEFAULT",
    ]


async def test_migrate_default_to_canonical_is_noop_when_default_empty() -> None:
    from asterism.substrate import migrate_default_to_canonical

    fake = _FakeSparql(set(), set(), set(), set(), draft_n=0)
    moved = await migrate_default_to_canonical(fake, canonical_graph_iri("legacy"))
    assert moved == 0
    assert fake.updates == []  # nothing written -> safe to run on every startup


def test_insert_dataset_clause_before_where_keyword() -> None:
    from asterism.substrate import insert_dataset_clause

    out = insert_dataset_clause("SELECT ?s WHERE { ?s ?p ?o }", "FROM <https://ex/a>\n")
    assert out == "SELECT ?s FROM <https://ex/a>\nWHERE { ?s ?p ?o }"


def test_insert_dataset_clause_before_brace_when_no_where_keyword() -> None:
    from asterism.substrate import insert_dataset_clause

    out = insert_dataset_clause("SELECT ?s { ?s ?p ?o }", "FROM <https://ex/a>\n")
    assert out == "SELECT ?s FROM <https://ex/a>\n{ ?s ?p ?o }"


def test_insert_dataset_clause_uses_outer_where_not_subquery() -> None:
    # The first `{` precedes a nested sub-SELECT's WHERE, so we must insert before
    # the brace (the outer group), not before the subquery's WHERE keyword.
    from asterism.substrate import insert_dataset_clause

    q = "SELECT ?s { { SELECT ?s WHERE { ?s ?p ?o } } }"
    out = insert_dataset_clause(q, "FROM <https://ex/a>\n")
    assert out == "SELECT ?s FROM <https://ex/a>\n{ { SELECT ?s WHERE { ?s ?p ?o } } }"


def test_insert_dataset_clause_ignores_from_brace_where_in_literals() -> None:
    # A literal containing '{' / the word WHERE must NOT be mistaken for the
    # group pattern; insertion still lands before the real WHERE.
    from asterism.substrate import insert_dataset_clause

    body = '{ ?s ?p ?o FILTER(CONTAINS(?o, "a { WHERE b")) }'
    out = insert_dataset_clause(f"SELECT ?s WHERE {body}", "FROM <https://ex/a>\n")
    assert out == f"SELECT ?s FROM <https://ex/a>\nWHERE {body}"


async def test_canonical_merge_query_respects_from_only_outside_literals() -> None:
    # "from" inside a string literal is NOT a dataset clause -> still injected.
    from asterism.substrate import canonical_graph_iri, canonical_merge_query

    g = canonical_graph_iri("a")

    class _Fake:
        async def sparql_select(self, query: str) -> dict:
            return {"results": {"bindings": [{"g": {"type": "uri", "value": g}}]}}

    q = 'SELECT ?s WHERE { ?s ?p ?o FILTER(CONTAINS(?o, "from")) }'
    out = await canonical_merge_query(_Fake(), q)
    assert f"FROM <{g}>" in out  # injected despite the "from" literal


async def test_canonical_merge_query_injects_from_and_from_named() -> None:
    from asterism.substrate import canonical_graph_iri, canonical_merge_query

    g = canonical_graph_iri("a")

    class _Fake:
        async def sparql_select(self, query: str) -> dict:
            return {"results": {"bindings": [{"g": {"type": "uri", "value": g}}]}}

    out = await canonical_merge_query(_Fake(), "SELECT ?s WHERE { ?s ?p ?o }")
    assert out == f"SELECT ?s FROM <{g}>\nFROM NAMED <{g}>\nWHERE {{ ?s ?p ?o }}"


async def test_canonical_merge_query_rejects_from_outside_canonical() -> None:
    # A caller-supplied FROM that names a non-canonical (e.g. draft) graph is
    # REJECTED — the read escape must not let the caller pick an unreviewed graph.
    from asterism.substrate import canonical_merge_query

    class _Fake:
        async def sparql_select(self, query: str) -> dict:
            return {"results": {"bindings": []}}  # no canonical / ontology graphs

    q = "SELECT ?s FROM <https://ex/x> WHERE { ?s ?p ?o }"
    with pytest.raises(ValueError, match="canonical"):
        await canonical_merge_query(_Fake(), q)


async def test_canonical_merge_query_allows_from_canonical_graph() -> None:
    # A caller FROM naming a PROMOTED canonical graph is allowed (power-user scope).
    from asterism.substrate import canonical_graph_iri, canonical_merge_query

    g = canonical_graph_iri("a")

    class _Fake:
        async def sparql_select(self, query: str) -> dict:
            return {"results": {"bindings": [{"g": {"type": "uri", "value": g}}]}}

    q = f"SELECT ?s FROM <{g}> WHERE {{ ?s ?p ?o }}"
    assert await canonical_merge_query(_Fake(), q) == q


async def test_canonical_merge_query_rejects_service_federation() -> None:
    # SERVICE federation is an SSRF / exfiltration vector — rejected outright.
    from asterism.substrate import canonical_merge_query

    class _Fake:
        async def sparql_select(self, query: str) -> dict:
            return {"results": {"bindings": []}}

    q = "SELECT ?s WHERE { SERVICE <http://evil/sparql> { ?s ?p ?o } }"
    with pytest.raises(ValueError, match="SERVICE"):
        await canonical_merge_query(_Fake(), q)


async def test_canonical_merge_query_rejects_graph_when_no_canonical() -> None:
    # With nothing promoted, a GRAPH pattern would range over EVERY named graph
    # (drafts included), so it is disabled until a promote.
    from asterism.substrate import canonical_merge_query

    class _Empty:
        async def sparql_select(self, query: str) -> dict:
            return {"results": {"bindings": []}}

    q = "SELECT ?s WHERE { GRAPH ?g { ?s ?p ?o } }"
    with pytest.raises(ValueError, match="GRAPH"):
        await canonical_merge_query(_Empty(), q)


async def test_canonical_merge_query_noop_without_canonical_graphs() -> None:
    # No canonical graphs yet -> no FROM injected -> reads the real default graph.
    from asterism.substrate import canonical_merge_query

    class _Empty:
        async def sparql_select(self, query: str) -> dict:
            return {"results": {"bindings": []}}

    q = "SELECT ?s WHERE { ?s ?p ?o }"
    assert await canonical_merge_query(_Empty(), q) == q


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_from_merge_enables_cross_dataset_join() -> None:
    """The point of FROM-merge: a join whose two facts live in DIFFERENT canonical
    graphs resolves once the graphs are merged via FROM (cross-dataset linking)."""
    from asterism.substrate import canonical_from_clauses, canonical_graph_iri

    ds = rdflib.Dataset()
    ex = rdflib.Namespace("https://ex/")
    g_a = rdflib.URIRef(canonical_graph_iri("a"))
    g_b = rdflib.URIRef(canonical_graph_iri("b"))
    ds.graph(g_a).add((ex.sample1, ex.madeOf, ex.bismuth))  # dataset A
    ds.graph(g_b).add((ex.bismuth, rdflib.RDFS.label, rdflib.Literal("Bismuth")))  # dataset B

    body = "WHERE { ?s <https://ex/madeOf> ?e . ?e rdfs:label ?l }"
    prefix = "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>\n"

    # Without FROM (default graph only), the cross-graph join finds nothing.
    none = list(ds.query(prefix + "SELECT ?l " + body))
    assert none == []

    # With FROM over both canonical graphs, the join across A and B resolves.
    frm = canonical_from_clauses([str(g_a), str(g_b)])
    rows = list(ds.query(prefix + "SELECT ?l " + frm + body))
    assert len(rows) == 1 and str(rows[0][0]) == "Bismuth"


# ---- FnO namespace normalization (#15 ingest robustness) ---------------------


def test_normalize_fno_namespace_rewrites_old_to_new() -> None:
    from asterism.substrate import normalize_fno_namespace
    old = '@prefix rmlf: <http://semweb.mmlab.be/ns/fnml#> .\n<#M> rmlf:function fn:x .'
    out = normalize_fno_namespace(old)
    assert "http://w3id.org/rml/" in out
    assert "semweb.mmlab.be/ns/fnml" not in out


def test_normalize_fno_namespace_noop_for_new() -> None:
    from asterism.substrate import normalize_fno_namespace
    rml = '@prefix rmlf: <http://w3id.org/rml/> .'
    assert normalize_fno_namespace(rml) == rml


# ---- UTF-8 BOM stripping on direct CSV sources (ingest robustness) -----------


def test_strip_bom_sources_rewrites_bom_csv_to_clean_copy(tmp_path: Path) -> None:
    from asterism.substrate import strip_bom_sources

    work = tmp_path / "work"
    work.mkdir()
    # A CSV whose bytes begin with the UTF-8 BOM (EF BB BF) then a normal header.
    (tmp_path / "curves.csv").write_bytes("﻿SID,DOI\n1,d\n".encode())
    out = strip_bom_sources('rml:source "curves.csv"', tmp_path, work)

    # The source is rewritten to the work-dir copy ...
    assert f'rml:source "{work / "curves.csv"}"' in out
    # ... and that copy has the BOM stripped, so pandas reads "SID" not "﻿SID".
    copied = (work / "curves.csv").read_bytes()
    assert not copied.startswith(b"\xef\xbb\xbf")
    assert copied.decode("utf-8").splitlines()[0] == "SID,DOI"


def test_strip_bom_sources_noop_without_bom(tmp_path: Path) -> None:
    from asterism.substrate import strip_bom_sources

    work = tmp_path / "work"
    work.mkdir()
    (tmp_path / "curves.csv").write_text("SID,DOI\n1,d\n", encoding="utf-8")
    rml = 'rml:source "curves.csv"'
    # No BOM -> source unchanged (read in place), no copy written.
    assert strip_bom_sources(rml, tmp_path, work) == rml
    assert not (work / "curves.csv").exists()


def test_strip_bom_sources_leaves_absolute_and_absent_sources(tmp_path: Path) -> None:
    from asterism.substrate import strip_bom_sources

    work = tmp_path / "work"
    work.mkdir()
    abs_rml = 'rml:source "/already/abs/curves.csv"'
    assert strip_bom_sources(abs_rml, tmp_path, work) == abs_rml  # absolute untouched
    absent_rml = 'rml:source "missing.csv"'
    assert strip_bom_sources(absent_rml, tmp_path, work) == absent_rml  # absent untouched


# ---- {__run_id__} template substitution (ingest robustness) ------------------


def test_substitute_run_id_reference_free_template_becomes_iri_constant() -> None:
    # A template whose ONLY reference was {__run_id__} is constant after
    # substitution; it must become rr:constant <IRI> (Morph-KGC rejects an empty
    # template, and an IRI node keeps the activity a URIRef).
    from asterism.substrate import substitute_run_id

    rml = (
        'rr:template "https://kumagallium.github.io/asterism/resource/'
        'starrydata/activity/ingest/{__run_id__}"'
    )
    out = substitute_run_id(rml, "run-20260625T021500Z")
    assert "{__run_id__}" not in out
    assert "rr:template" not in out  # rewritten away
    assert (
        "rr:constant <https://kumagallium.github.io/asterism/resource/"
        "starrydata/activity/ingest/run-20260625T021500Z>"
    ) in out


def test_substitute_run_id_keeps_template_when_real_column_remains() -> None:
    # A template that ALSO references a real {column} still has a reference after
    # substitution, so it stays a valid rr:template (only the placeholder changes).
    from asterism.substrate import substitute_run_id

    rml = 'rr:template "https://ex/{SID}/ingest/{__run_id__}"'
    out = substitute_run_id(rml, "run-X")
    assert out == 'rr:template "https://ex/{SID}/ingest/run-X"'  # {SID} preserved
    assert "{__run_id__}" not in out


def test_substitute_run_id_resolves_inside_constants_and_iris() -> None:
    # The live failure: an AI wrote the placeholder inside rr:constant (after
    # being told {__run_id__} is the one runtime placeholder). Morph-KGC
    # template-evaluates braces even in constants, so the token must resolve
    # EVERYWHERE — constant literals, IRIs, anywhere — not only rr:template.
    from asterism.substrate import substitute_run_id

    rml = (
        'rr:objectMap [ rr:constant "sdr:activity/{__run_id__}" ] .\n'
        'rr:objectMap [ rr:constant <https://ex/ingest/{__run_id__}> ] .'
    )
    out = substitute_run_id(rml, "run-X")
    assert "{__run_id__}" not in out
    assert 'rr:constant "sdr:activity/run-X"' in out
    assert "rr:constant <https://ex/ingest/run-X>" in out


def test_substitute_run_id_noop_without_placeholder() -> None:
    from asterism.substrate import substitute_run_id

    rml = 'rr:template "https://ex/{SID}"'
    assert substitute_run_id(rml, "run-X") == rml  # unchanged, no placeholder


def test_generate_run_id_format() -> None:
    import re as _re

    from asterism.substrate import generate_run_id

    # Mirrors asterism.starrydata's run-<UTC compact timestamp> shape.
    assert _re.fullmatch(r"run-\d{8}T\d{6}Z", generate_run_id())


# ---- content-derived batch identity (append idempotency, incremental-ingest A3) --


def test_batch_fingerprint_is_deterministic_and_order_independent() -> None:
    a = [("d.csv", b"id,name\n3,c\n"), ("e.csv", b"x\n1\n")]
    # Same files in a different order -> same fingerprint (a batch is a set of files).
    assert batch_fingerprint(a) == batch_fingerprint(list(reversed(a)))
    # Stable across calls (a retry re-derives the same id).
    assert batch_fingerprint(a) == batch_fingerprint(a)


def test_batch_fingerprint_distinguishes_content_and_is_unambiguous() -> None:
    base = [("d.csv", b"id,name\n3,c\n")]
    assert batch_fingerprint(base) != batch_fingerprint([("d.csv", b"id,name\n4,d\n")])
    # A different filename with the same bytes is a different batch.
    assert batch_fingerprint(base) != batch_fingerprint([("e.csv", b"id,name\n3,c\n")])
    # Length-delimited fields: ("ab","c") and ("a","bc") must not collide.
    assert batch_fingerprint([("ab", b"c")]) != batch_fingerprint([("a", b"bc")])


def test_run_id_for_batch_shape_and_determinism() -> None:
    import re as _re

    fp = batch_fingerprint([("d.csv", b"id\n1\n")])
    rid = run_id_for_batch(fp)
    # IRI-safe, shares the run- shape the {__run_id__} substitution expects.
    assert _re.fullmatch(r"run-[0-9a-f]{16}", rid)
    # A retry of the same batch mints the SAME activity run-id (no orphan provenance).
    assert run_id_for_batch(fp) == rid
    # A different batch mints a different run-id.
    assert run_id_for_batch(batch_fingerprint([("d.csv", b"id\n2\n")])) != rid


# ---- Morph-KGC end-to-end: BOM + {__run_id__} (gated on the extra) -----------


def test_materialize_strips_bom_so_first_column_resolves(tmp_path: Path) -> None:
    """Bug 1: a source CSV with a UTF-8 BOM materializes correctly — the RML
    references the clean first column ``SID`` and Morph-KGC finds it (no
    "columns expected but not found: ['SID']"). Gated on the optional extra."""
    if not _morph_kgc_installed():
        pytest.skip("morph-kgc not installed; this exercises the real BOM-strip path")
    # The header starts with the BOM, exactly the starrydata curves.csv failure.
    (tmp_path / "curves.csv").write_bytes(
        "﻿SID,DOI\n1,10.1/x\n2,10.1/y\n".encode()
    )
    rml = """
@prefix rr:   <http://www.w3.org/ns/r2rml#> .
@prefix rml:  <http://semweb.mmlab.be/ns/rml#> .
@prefix ql:   <http://semweb.mmlab.be/ns/ql#> .
@prefix ex:   <https://ex/> .
<#M> a rr:TriplesMap ;
  rml:logicalSource [ rml:source "curves.csv" ; rml:referenceFormulation ql:CSV ] ;
  rr:subjectMap [ rr:template "https://ex/c/{SID}" ] ;
  rr:predicateObjectMap [ rr:predicate ex:doi ; rr:objectMap [ rml:reference "DOI" ] ] .
"""
    graph = materialize_to_graph(rml, tmp_path)
    triples = {(str(s), str(p), str(o)) for s, p, o in graph}
    # The first column (SID) resolved despite the BOM -> subjects + the DOI triple.
    assert ("https://ex/c/1", "https://ex/doi", "10.1/x") in triples
    assert ("https://ex/c/2", "https://ex/doi", "10.1/y") in triples


def test_materialize_substitutes_run_id_template(tmp_path: Path) -> None:
    """Bug 2: RML minting an activity IRI with ``{__run_id__}`` (a runtime-only,
    non-column placeholder) materializes — the placeholder is substituted with a
    constant run-id before Morph-KGC runs, so it is not added to pandas' usecols
    (no "columns expected but not found: ['__run_id__']"). Gated on the extra."""
    if not _morph_kgc_installed():
        pytest.skip("morph-kgc not installed; this exercises the real run-id path")
    (tmp_path / "curves.csv").write_text("SID,DOI\n1,10.1/x\n2,10.1/y\n", encoding="utf-8")
    rml = """
@prefix rr:   <http://www.w3.org/ns/r2rml#> .
@prefix rml:  <http://semweb.mmlab.be/ns/rml#> .
@prefix ql:   <http://semweb.mmlab.be/ns/ql#> .
@prefix prov: <http://www.w3.org/ns/prov#> .
@prefix ex:   <https://ex/> .
<#M> a rr:TriplesMap ;
  rml:logicalSource [ rml:source "curves.csv" ; rml:referenceFormulation ql:CSV ] ;
  rr:subjectMap [ rr:template "https://ex/c/{SID}" ] ;
  rr:predicateObjectMap [ rr:predicate prov:wasGeneratedBy ; rr:objectMap [
    rr:template "https://ex/activity/ingest/{__run_id__}" ] ] .
"""
    graph = materialize_to_graph(rml, tmp_path)
    triples = {(str(s), str(p), str(o)) for s, p, o in graph}
    gen = "http://www.w3.org/ns/prov#wasGeneratedBy"
    # Every row mints the SAME activity IRI (one activity per ingest run).
    activities = {o for s, p, o in triples if p == gen}
    assert len(activities) == 1
    activity = activities.pop()
    assert activity.startswith("https://ex/activity/ingest/run-")
    assert "{__run_id__}" not in activity
    assert ("https://ex/c/1", gen, activity) in triples
    assert ("https://ex/c/2", gen, activity) in triples


def test_materialize_bom_and_run_id_together(tmp_path: Path) -> None:
    """Both bugs at once — the real starrydata failure shape: a BOM'd CSV whose RML
    also mints an activity IRI via ``{__run_id__}``. Gated on the optional extra."""
    if not _morph_kgc_installed():
        pytest.skip("morph-kgc not installed; this exercises both real fixes together")
    (tmp_path / "curves.csv").write_bytes("﻿SID,DOI\n1,10.1/x\n".encode())
    rml = """
@prefix rr:   <http://www.w3.org/ns/r2rml#> .
@prefix rml:  <http://semweb.mmlab.be/ns/rml#> .
@prefix ql:   <http://semweb.mmlab.be/ns/ql#> .
@prefix prov: <http://www.w3.org/ns/prov#> .
@prefix ex:   <https://ex/> .
<#M> a rr:TriplesMap ;
  rml:logicalSource [ rml:source "curves.csv" ; rml:referenceFormulation ql:CSV ] ;
  rr:subjectMap [ rr:template "https://ex/c/{SID}" ] ;
  rr:predicateObjectMap [ rr:predicate ex:doi ; rr:objectMap [ rml:reference "DOI" ] ] ;
  rr:predicateObjectMap [ rr:predicate prov:wasGeneratedBy ; rr:objectMap [
    rr:template "https://ex/activity/ingest/{__run_id__}" ] ] .
"""
    graph = materialize_to_graph(rml, tmp_path)
    triples = {(str(s), str(p), str(o)) for s, p, o in graph}
    assert ("https://ex/c/1", "https://ex/doi", "10.1/x") in triples
    gen = "http://www.w3.org/ns/prov#wasGeneratedBy"
    assert any(
        s == "https://ex/c/1" and p == gen and o.startswith("https://ex/activity/ingest/run-")
        for s, p, o in triples
    )


# ---- source-dialect normalization (ADR source-dialect.md) --------------------


_DIALECT_RML = """
@prefix rr:  <http://www.w3.org/ns/r2rml#> .
@prefix rml: <http://semweb.mmlab.be/ns/rml#> .
@prefix ql:  <http://semweb.mmlab.be/ns/ql#> .
@prefix ast: <https://kumagallium.github.io/asterism/vocab#> .
@prefix ex:  <https://ex/> .
<#M> a rr:TriplesMap ;
  rml:logicalSource [ rml:source "xrd_measurement.txt" ;
                      rml:referenceFormulation ql:CSV ;
                      ast:sourceEncoding "cp932" ;
                      ast:sourceDelimiter "\\t" ;
                      ast:sourceSkipRows 1 ] ;
  rr:subjectMap [ rr:template "https://ex/m/{angle}" ] ;
  rr:predicateObjectMap [ rr:predicate ex:sample ;
    rr:objectMap [ rml:reference "sample" ] ] .
"""


def _write_cp932_xrd(dir_: Path) -> Path:
    # The audited legacy shape: CP932, CRLF, tab-separated, one preamble line.
    src = dir_ / "xrd_measurement.txt"
    lines = ["サンプル名: 試料A", "angle\tsample", "10.5\t試料A", "20.1\t試料B"]
    src.write_bytes("\r\n".join(lines).encode("cp932") + b"\r\n")
    return src


def test_normalize_dialect_sources_passthrough_without_annotations(tmp_path: Path) -> None:
    # The all-defaults gate: a mapping with no ast: annotations must come back
    # BYTE-IDENTICAL (no reserialization, no work files) — current behavior.
    rml = (
        "@prefix rml: <http://w3id.org/rml/> .\n"
        '<#M> rml:logicalSource [ rml:source "papers.csv" ] .\n'
    )
    work = tmp_path / "work"
    assert normalize_dialect_sources(rml, tmp_path, work) == rml
    assert not work.exists()  # no work files written either


def test_normalize_dialect_sources_rewrites_and_strips(tmp_path: Path) -> None:
    from asterism.dialect import dialects_from_mapping

    _write_cp932_xrd(tmp_path)
    work = tmp_path / "work"

    out = normalize_dialect_sources(_DIALECT_RML, tmp_path, work)

    g = rdflib.Graph()
    g.parse(data=out, format="turtle")
    # annotations stripped -> Morph-KGC sees exactly what it sees today
    assert dialects_from_mapping(g) == {}
    # the source now points at the normalized work-dir CSV (absolute)
    dest = work / "xrd_measurement.txt.csv"
    srcs = {str(o) for o in g.objects(None, rdflib.URIRef("http://semweb.mmlab.be/ns/rml#source"))}
    assert srcs == {str(dest)}
    # ... which holds the preamble-free, UTF-8, comma-separated table
    assert dest.read_text(encoding="utf-8").splitlines() == [
        "angle,sample",
        "10.5,試料A",
        "20.1,試料B",
    ]


def test_normalize_dialect_sources_repairs_a_pin_that_cannot_read_the_file(
    tmp_path: Path,
) -> None:
    # A pinned encoding that does not decode the file is repaired here rather than
    # stopping the ingest: the candidates are tried in order and the one that reads
    # the whole file wins. (A file NO candidate reads is still a structured
    # RmlValidationError — see the "no encoding can read" test below.)
    from asterism.substrate import normalize_dialect_sources

    _write_cp932_xrd(tmp_path)
    bad = _DIALECT_RML.replace('"cp932"', '"ascii"')
    out = normalize_dialect_sources(bad, tmp_path, tmp_path / "work")
    normalized = tmp_path / "work" / "xrd_measurement.txt.csv"
    assert normalized.is_file() and "試料A" in normalized.read_text(encoding="utf-8")
    assert str(normalized) in out


def test_materialize_to_graph_dialected_source(tmp_path: Path) -> None:
    """End-to-end: a CP932 tab-separated instrument .txt with a preamble line
    materializes through the real Morph-KGC via the dialect normalization step —
    the engine only ever sees the normalized UTF-8 comma CSV. Gated on the
    optional morph-kgc extra."""
    if not _morph_kgc_installed():
        pytest.skip("morph-kgc not installed; this exercises the real dialect ingest")
    _write_cp932_xrd(tmp_path)
    graph = materialize_to_graph(_DIALECT_RML, tmp_path)
    triples = {(str(s), str(p), str(o)) for s, p, o in graph}
    assert ("https://ex/m/10.5", "https://ex/sample", "試料A") in triples
    assert ("https://ex/m/20.1", "https://ex/sample", "試料B") in triples


_CLEAN_TXT_RML = """
@prefix rr:  <http://www.w3.org/ns/r2rml#> .
@prefix rml: <http://semweb.mmlab.be/ns/rml#> .
@prefix ql:  <http://semweb.mmlab.be/ns/ql#> .
@prefix ex:  <https://ex/> .
<#M> a rr:TriplesMap ;
  rml:logicalSource [ rml:source "clean.txt" ; rml:referenceFormulation ql:CSV ] ;
  rr:subjectMap [ rr:template "https://ex/m/{angle}" ] ;
  rr:predicateObjectMap [ rr:predicate ex:sample ;
    rr:objectMap [ rml:reference "sample" ] ] .
"""


def test_normalize_dialect_sources_legacy_suffix_without_annotations(tmp_path: Path) -> None:
    """C2/C13: Morph-KGC cannot resolve a .txt/.dat/.asc source type at all
    (UnboundLocalError deep in the engine), so a legacy-suffix source is
    normalized to a work-dir CSV even when NO dialect is annotated — the
    extension, not the annotation, decides."""
    (tmp_path / "clean.txt").write_text(
        "angle,sample\n10.5,a\n20.1,b\n", encoding="utf-8"
    )
    work = tmp_path / "work"

    out = normalize_dialect_sources(_CLEAN_TXT_RML, tmp_path, work)

    g = rdflib.Graph()
    g.parse(data=out, format="turtle")
    dest = work / "clean.txt.csv"
    srcs = {str(o) for o in g.objects(None, rdflib.URIRef("http://semweb.mmlab.be/ns/rml#source"))}
    assert srcs == {str(dest)}
    assert dest.read_text(encoding="utf-8").splitlines() == [
        "angle,sample",
        "10.5,a",
        "20.1,b",
    ]


def test_materialize_to_graph_clean_txt_source(tmp_path: Path) -> None:
    """End-to-end C2: a clean comma UTF-8 .txt (no preamble, no annotations)
    materializes through the real Morph-KGC via extension-based normalization."""
    if not _morph_kgc_installed():
        pytest.skip("morph-kgc not installed; this exercises the real .txt ingest")
    (tmp_path / "clean.txt").write_text(
        "angle,sample\n10.5,試料A\n20.1,試料B\n", encoding="utf-8"
    )
    graph = materialize_to_graph(_CLEAN_TXT_RML, tmp_path)
    triples = {(str(s), str(p), str(o)) for s, p, o in graph}
    assert ("https://ex/m/10.5", "https://ex/sample", "試料A") in triples
    assert ("https://ex/m/20.1", "https://ex/sample", "試料B") in triples


def test_normalize_dialect_sources_bad_annotation_is_structured(tmp_path: Path) -> None:
    # G-D at the ingest boundary: a user-authored annotation with a bytes codec
    # (or any out-of-contract value) surfaces as RmlValidationError (422), not 500.
    from asterism.substrate import RmlValidationError

    (tmp_path / "xrd_measurement.txt").write_text("a\tb\n1\t2\n", encoding="utf-8")
    bad = _DIALECT_RML.replace('"cp932"', '"zip"')
    with pytest.raises(RmlValidationError) as exc:
        normalize_dialect_sources(bad, tmp_path, tmp_path / "work")
    assert any("text codec" in m for m in exc.value.issues)


def test_normalize_dialect_sources_default_annotation_strips_only(tmp_path: Path) -> None:
    # is_default gate: annotations that resolve to all-defaults mean "read as
    # today" — they are stripped (Morph-KGC never sees them) but the source is
    # NOT rewritten/normalized (the rest of the chain handles the file as today).
    from asterism.dialect import dialects_from_mapping

    (tmp_path / "papers.csv").write_text("SID,title\n1,x\n", encoding="utf-8")
    rml = (
        "@prefix rml: <http://w3id.org/rml/> .\n"
        "@prefix ast: <https://kumagallium.github.io/asterism/vocab#> .\n"
        '<#M> rml:logicalSource [ rml:source "papers.csv" ;\n'
        '  ast:sourceEncoding "utf-8-sig" ; ast:sourceSkipRows 0 ] .\n'
    )
    work = tmp_path / "work"

    out = normalize_dialect_sources(rml, tmp_path, work)

    g = rdflib.Graph()
    g.parse(data=out, format="turtle")
    assert dialects_from_mapping(g) == {}  # stripped
    src = next(g.objects(None, rdflib.URIRef("http://w3id.org/rml/source")))
    assert str(src) == "papers.csv"  # still relative: not normalized
    assert not (work / "papers.csv").exists()


async def test_run_append_ingest_dialected_source(tmp_path: Path) -> None:
    """The append path shares materialize_to_nt_file, so a dialected batch flows
    through the same normalization chain (append of a dialected source is now
    supported end-to-end, ADR "Append" plan B). Gated on the optional morph-kgc extra."""
    if not _morph_kgc_installed():
        pytest.skip("morph-kgc not installed; this exercises the real dialect append")
    batch = tmp_path / "batch"
    batch.mkdir()
    _write_cp932_xrd(batch)
    store = _NTStore()
    live = "https://kumagallium.github.io/asterism/graph/canonical/feed/v1"

    appended = await run_append_ingest(_DIALECT_RML, batch, store, live)

    assert appended["triples_in_batch"] == 2  # one ex:sample triple per data row
    g = store.ds.graph(rdflib.URIRef(live))
    assert (
        rdflib.URIRef("https://ex/m/10.5"),
        rdflib.URIRef("https://ex/sample"),
        rdflib.Literal("試料A"),
    ) in g


def test_snapshot_reingest_of_native_accumulated_dialect_source(tmp_path: Path) -> None:
    """ADR "Append" plan B, end-to-end: a dialected source accumulated in its NATIVE
    dialect (initial batch as-is + a later batch with its preamble+header sliced off
    via ``strip_preamble_and_header``) re-materializes through the real Morph-KGC
    exactly ONCE — the pinned dialect (skip_rows=1) skips the single surviving
    preamble, and every data row from BOTH batches becomes a triple. Gated on the
    optional morph-kgc extra."""
    if not _morph_kgc_installed():
        pytest.skip("morph-kgc not installed; this exercises the real dialect re-ingest")
    from asterism.dialect import SourceDialect, strip_preamble_and_header

    dialect = SourceDialect(encoding="cp932", delimiter="\t", skip_rows=1)
    # Batch 1 = the design-time source (preamble + header + 2 rows).
    batch1 = (
        "\r\n".join(["サンプル名: 試料A", "angle\tsample", "10.5\t試料A", "20.1\t試料B"]).encode(
            "cp932"
        )
        + b"\r\n"
    )
    # Batch 2 = the SAME preamble+header, 2 NEW rows (a second device export).
    batch2 = (
        "\r\n".join(["サンプル名: 試料A", "angle\tsample", "30.0\t試料C", "40.0\t試料D"]).encode(
            "cp932"
        )
        + b"\r\n"
    )
    # Plan B accumulation: first batch as-is, later batch stripped, native bytes joined.
    accumulated = batch1 + strip_preamble_and_header(batch2, dialect)
    (tmp_path / "xrd_measurement.txt").write_bytes(accumulated)

    graph = materialize_to_graph(_DIALECT_RML, tmp_path)

    triples = {(str(s), str(p), str(o)) for s, p, o in graph}
    assert triples == {
        ("https://ex/m/10.5", "https://ex/sample", "試料A"),
        ("https://ex/m/20.1", "https://ex/sample", "試料B"),
        ("https://ex/m/30.0", "https://ex/sample", "試料C"),
        ("https://ex/m/40.0", "https://ex/sample", "試料D"),
    }


# ----------------------------------------------------------------------------
# Header-metadata broadcast dogfood (ADR source-dialect.md, real morph-kgc)
# ----------------------------------------------------------------------------

RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"

# The audited 23-line ICDD reference-card preamble (synthesized, not the real file):
# key:value pairs, section headings, a double-colon value, a 6-value Cell cell, a
# wrapped comment (continuation), and a value that itself contains commas.
_CARD_PREAMBLE_23 = [
    "No: 03-065-2664 ",
    "CSD: N AL1935    (NIST)",
    "Name: Aluminum Vanadium",
    "Chemical Formula: Al3 V",
    "Formula: Al3 V",
    "Z value: 2",
    "Space Group: I4/mmm(139)",
    "Cell:  3.7790  3.7790  8.3220  90.000  90.000  90.000",
    "Volume:  118.845",
    "Crystal System: Tetragonal",
    "Quality: I",
    "RIR(I/Ic):    5.05",
    "Subfile: Inorganic, Alloy&Metal, NIST Pattern",
    "---------------- Experiment",
    "Radiation: CuKa1  lambda: 1.54060",
    "Reference: O.N.Carlson,D.J.Kenney & H.A.Wilhelm Met.47(1955)520.",
    "---------------- Physical",
    "Dcalc:  3.686",
    "---------------- Comment",
    "Additional Patterns: See PDF 03-065-5860.",
    "No e.s.d reported on the cell dimension.",
    "---------------- d-I list (2theta calc w=1.54056)",
    "2theta range:   21.34 -  147.24",
]


def _write_card_fixture(path: Path, peaks: int = 47) -> None:
    """A UTF-8 ICDD card: 23-line preamble + a whitespace d-I table (No is constant
    across every peak — the JOIN-free link key the preamble broadcasts)."""
    header = "   2theta     d        I      (hkl)"
    table = [
        f"  {21.34 + i * 2.6:.2f}   {4.161 - i * 0.03:.3f}   {5.0 + i:.1f}  (1,0,{i})"
        for i in range(peaks)
    ]
    path.write_text("\r\n".join([*_CARD_PREAMBLE_23, header, *table]) + "\r\n", encoding="utf-8")


_CARD_DIALECT_TTL = (
    '                      ast:sourceDelimiter "whitespace" ;\n'
    "                      ast:sourceSkipRows 23 ;\n"
    '                      ast:sourcePreamble "keyvalue" ] ;\n'
)


def test_dogfood_card_broadcast_dedupes_card_and_links_peaks(tmp_path: Path) -> None:
    """The ICDD card broadcast, end-to-end through real morph-kgc: the constant
    preamble No collapses to ONE Card (set semantics), the 47 d-I rows become 47
    Peaks, and the shared No links every Peak to the Card (JOIN-free)."""
    if not _morph_kgc_installed():
        pytest.skip("morph-kgc not installed; this exercises the real broadcast materialize")
    _write_card_fixture(tmp_path / "xrd_reference.txt", peaks=47)
    rml = (
        "@prefix rr:  <http://www.w3.org/ns/r2rml#> .\n"
        "@prefix rml: <http://semweb.mmlab.be/ns/rml#> .\n"
        "@prefix ql:  <http://semweb.mmlab.be/ns/ql#> .\n"
        "@prefix ast: <https://kumagallium.github.io/asterism/vocab#> .\n"
        "@prefix ex:  <https://ex/> .\n"
        "<#Card> a rr:TriplesMap ;\n"
        '  rml:logicalSource [ rml:source "xrd_reference.txt" ;\n'
        "                      rml:referenceFormulation ql:CSV ;\n" + _CARD_DIALECT_TTL +
        '  rr:subjectMap [ rr:template "https://ex/card/{No}" ; rr:class ex:Card ] ;\n'
        "  rr:predicateObjectMap [ rr:predicate ex:name ;\n"
        '      rr:objectMap [ rml:reference "Name" ] ] ;\n'
        "  rr:predicateObjectMap [ rr:predicate ex:cell ;\n"
        '      rr:objectMap [ rml:reference "Cell" ] ] .\n'
        "<#Peak> a rr:TriplesMap ;\n"
        '  rml:logicalSource [ rml:source "xrd_reference.txt" ;\n'
        "                      rml:referenceFormulation ql:CSV ;\n" + _CARD_DIALECT_TTL +
        '  rr:subjectMap [ rr:template "https://ex/peak/{No}_{2theta}" ; rr:class ex:Peak ] ;\n'
        "  rr:predicateObjectMap [ rr:predicate ex:d ;\n"
        '      rr:objectMap [ rml:reference "d" ] ] ;\n'
        "  rr:predicateObjectMap [ rr:predicate ex:ofCard ;\n"
        '      rr:objectMap [ rr:template "https://ex/card/{No}" ] ] .\n'
    )
    graph = materialize_to_graph(rml, tmp_path)
    cards = set(graph.subjects(rdflib.URIRef(RDF_TYPE), rdflib.URIRef("https://ex/Card")))
    peaks = set(graph.subjects(rdflib.URIRef(RDF_TYPE), rdflib.URIRef("https://ex/Peak")))
    links = list(graph.subject_objects(rdflib.URIRef("https://ex/ofCard")))
    assert len(cards) == 1  # 47 identical (No, Name, Cell) rows dedupe to ONE Card
    assert str(next(iter(cards))) == "https://ex/card/03-065-2664"
    assert len(peaks) == 47
    assert len(links) == 47  # every peak links to the card (shared No, no JOIN)
    assert {str(o) for _, o in links} == {"https://ex/card/03-065-2664"}
    # The broadcast carried the metadata: the Card has its name and cell.
    assert (
        rdflib.URIRef("https://ex/card/03-065-2664"),
        rdflib.URIRef("https://ex/name"),
        rdflib.Literal("Aluminum Vanadium"),
    ) in graph


def test_dogfood_measurement_broadcast_sample_and_points(tmp_path: Path) -> None:
    """The CP932 tab measurement file (lines preamble): the bare sample-name line
    broadcasts onto all 3001 rows → ONE Sample + 3001 DiffractionPoints."""
    if not _morph_kgc_installed():
        pytest.skip("morph-kgc not installed; this exercises the real broadcast materialize")
    n = 3001
    lines = ["Al3V_bulk", "2theta\tintensity"]
    lines += [f"{20.0 + i * 0.02:.6f}\t{3600 - i}" for i in range(n)]
    (tmp_path / "xrd_measurement.txt").write_bytes("\r\n".join(lines).encode("cp932") + b"\r\n")
    rml = (
        "@prefix rr:  <http://www.w3.org/ns/r2rml#> .\n"
        "@prefix rml: <http://semweb.mmlab.be/ns/rml#> .\n"
        "@prefix ql:  <http://semweb.mmlab.be/ns/ql#> .\n"
        "@prefix ast: <https://kumagallium.github.io/asterism/vocab#> .\n"
        "@prefix ex:  <https://ex/> .\n"
        "<#Sample> a rr:TriplesMap ;\n"
        '  rml:logicalSource [ rml:source "xrd_measurement.txt" ;\n'
        "                      rml:referenceFormulation ql:CSV ;\n"
        '                      ast:sourceEncoding "cp932" ;\n'
        '                      ast:sourceDelimiter "\\t" ;\n'
        "                      ast:sourceSkipRows 1 ;\n"
        '                      ast:sourcePreamble "lines" ] ;\n'
        '  rr:subjectMap [ rr:template "https://ex/sample/{preamble_1}" ; rr:class ex:Sample ] ;\n'
        "  rr:predicateObjectMap [ rr:predicate ex:label ;\n"
        '      rr:objectMap [ rml:reference "preamble_1" ] ] .\n'
        "<#Point> a rr:TriplesMap ;\n"
        '  rml:logicalSource [ rml:source "xrd_measurement.txt" ;\n'
        "                      rml:referenceFormulation ql:CSV ;\n"
        '                      ast:sourceEncoding "cp932" ;\n'
        '                      ast:sourceDelimiter "\\t" ;\n'
        "                      ast:sourceSkipRows 1 ;\n"
        '                      ast:sourcePreamble "lines" ] ;\n'
        '  rr:subjectMap [ rr:template "https://ex/point/{preamble_1}_{2theta}" ;\n'
        "                  rr:class ex:Point ] ;\n"
        "  rr:predicateObjectMap [ rr:predicate ex:ofSample ;\n"
        '      rr:objectMap [ rr:template "https://ex/sample/{preamble_1}" ] ] .\n'
    )
    graph = materialize_to_graph(rml, tmp_path)
    samples = set(graph.subjects(rdflib.URIRef(RDF_TYPE), rdflib.URIRef("https://ex/Sample")))
    points = set(graph.subjects(rdflib.URIRef(RDF_TYPE), rdflib.URIRef("https://ex/Point")))
    assert len(samples) == 1
    assert str(next(iter(samples))) == "https://ex/sample/Al3V_bulk"
    assert len(points) == n


def test_dogfood_drop_is_not_degraded(tmp_path: Path) -> None:
    """Non-degrade: the SAME card fixture read under the default (drop) dialect
    normalizes to the today-shape 4-column body CSV — the broadcast is purely
    additive and the drop path is byte-identical to before this change."""
    from asterism.dialect import SourceDialect, normalize_source

    _write_card_fixture(tmp_path / "xrd_reference.txt", peaks=47)
    dest = normalize_source(
        tmp_path / "xrd_reference.txt",
        SourceDialect(delimiter="whitespace", skip_rows=23),  # preamble defaults to "drop"
        tmp_path / "drop.csv",
    )
    rows = dest.read_text(encoding="utf-8").splitlines()
    assert rows[0] == "2theta,d,I,(hkl)"  # only the body columns — no metadata
    assert len(rows) == 1 + 47


def test_scope_query_to_graph_injects_from_and_from_named() -> None:
    from asterism.substrate import scope_query_to_graph

    out = scope_query_to_graph(
        "SELECT ?s WHERE { ?s ?p ?o }", "https://ex/graph/canonical/d/v1"
    )
    assert "FROM <https://ex/graph/canonical/d/v1>" in out
    assert "FROM NAMED <https://ex/graph/canonical/d/v1>" in out
    assert out.index("FROM") < out.index("WHERE")


def test_scope_query_to_graph_respects_author_dataset_clause() -> None:
    from asterism.substrate import scope_query_to_graph

    query = "SELECT ?s FROM <https://ex/other> WHERE { ?s ?p ?o }"
    assert scope_query_to_graph(query, "https://ex/live") == query


def test_scope_query_to_graph_pins_graph_patterns_via_from_named() -> None:
    from asterism.substrate import scope_query_to_graph

    out = scope_query_to_graph(
        "SELECT ?s WHERE { GRAPH ?g { ?s ?p ?o } }", "https://ex/live"
    )
    # GRAPH ?g now ranges over exactly the injected FROM NAMED graph.
    assert "FROM NAMED <https://ex/live>" in out


# ---- a pin that does not match the bytes is repaired here, not sent back --------


def test_normalize_repairs_a_stale_pinned_encoding(tmp_path: Path, caplog) -> None:
    """Live 2026-08-26: a cp932 XRD export reached ingest pinned as utf-8-sig (a
    legacy suffix with no annotation gets the DEFAULT dialect) and the whole ingest
    stopped with "save it again as CSV UTF-8" — work the machine can do itself.
    Which encoding opens a file is decided by trying them, so ingest tries."""
    _write_cp932_xrd(tmp_path)
    rml = (
        "@prefix rml: <http://semweb.mmlab.be/ns/rml#> .\n"
        "@prefix ql: <http://semweb.mmlab.be/ns/ql#> .\n"
        "@prefix rr: <http://www.w3.org/ns/r2rml#> .\n"
        '<#M> a rr:TriplesMap ; rml:logicalSource [ rml:source "xrd_measurement.txt" ;\n'
        "  rml:referenceFormulation ql:CSV ] .\n"
    )
    work = tmp_path / "work"
    with caplog.at_level("WARNING"):
        out = normalize_dialect_sources(rml, tmp_path, work)

    normalized = work / "xrd_measurement.txt.csv"
    assert normalized.is_file()
    # Read with the encoding that actually works → the Japanese cells survive intact.
    assert "試料A" in normalized.read_text(encoding="utf-8")
    assert str(normalized) in out  # the mapping now points at the normalized copy
    assert "cp932" in caplog.text  # and it says which reading it fell back to


def test_normalize_still_refuses_bytes_no_encoding_can_read(tmp_path: Path) -> None:
    """The repair tries a closed list, not every codec: a file none of them decodes
    is still a structured 422 — and the message no longer blames the person for
    changing a file they never touched."""
    src = tmp_path / "broken.txt"
    # A lead byte with no continuation: invalid as utf-8 AND as cp932.
    src.write_bytes(b"angle\tsample\r\n10.5\t\x83\r\n")
    rml = (
        "@prefix rml: <http://semweb.mmlab.be/ns/rml#> .\n"
        "@prefix ql: <http://semweb.mmlab.be/ns/ql#> .\n"
        "@prefix rr: <http://www.w3.org/ns/r2rml#> .\n"
        "@prefix ast: <https://kumagallium.github.io/asterism/vocab#> .\n"
        '<#M> a rr:TriplesMap ; rml:logicalSource [ rml:source "broken.txt" ;\n'
        '  rml:referenceFormulation ql:CSV ; ast:sourceEncoding "utf-8" ] .\n'
    )
    with pytest.raises(RmlValidationError) as exc:
        normalize_dialect_sources(rml, tmp_path, tmp_path / "work")
    assert "No known text encoding" in str(exc.value.issues[0])
    assert "changed since design time" not in str(exc.value.issues[0])


def test_alignment_graph_helpers_and_pin() -> None:
    from asterism import crosswalk_runtime

    assert crosswalk_runtime.ALIGNMENT_GRAPH == substrate.ALIGNMENT_GRAPH
    assert substrate.ALIGNMENT_GRAPH == CANONICAL_GRAPH_BASE + "crosswalk/alignment"
    assert substrate.is_alignment_graph(substrate.ALIGNMENT_GRAPH)
    assert not substrate.is_alignment_graph(canonical_graph_iri("ds1") + "/v1")
    assert not substrate.is_alignment_graph(CANONICAL_GRAPH_BASE + "crosswalk/composition")
    a, b = canonical_graph_iri("b"), canonical_graph_iri("a")
    assert substrate.without_alignment_graph([a, substrate.ALIGNMENT_GRAPH, b]) == [a, b]
    assert substrate.without_alignment_graph([]) == []


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
async def test_alignment_report_ignores_alignment_graph_terms() -> None:
    # 線の graph（promoted）にしか無い語は、下書きが使っても reuse にならず new に残る。
    from asterism.crosswalk_runtime import XW, assert_alignment
    from asterism.substrate import (
        CONTROL_GRAPH_IRI,
        STATUS_PREDICATE,
        STATUS_PROMOTED,
    )

    prov_end = "http://www.w3.org/ns/prov#endedAtTime"
    qk = "http://qudt.org/schema/qudt/hasQuantityKind"
    ds = rdflib.Dataset()
    ex = rdflib.Namespace("https://ex#")
    canon_g = rdflib.URIRef(canonical_graph_iri("other"))
    staged_g = rdflib.URIRef(versioned_graph_iri("ds1", 1))
    ds.graph(canon_g).add((ex.s, ex.p, rdflib.Literal("x")))
    ds.graph(rdflib.URIRef(CONTROL_GRAPH_IRI)).add(
        (canon_g, rdflib.URIRef(STATUS_PREDICATE), rdflib.Literal(STATUS_PROMOTED))
    )
    g = ds.graph(staged_g)
    g.add((ex.a, rdflib.RDF.type, rdflib.URIRef(XW + "Alignment")))
    g.add((ex.a, rdflib.URIRef(XW + "alignSource"), ex.b))
    g.add((ex.a, rdflib.URIRef(prov_end), rdflib.Literal("2026-01-01")))
    g.add((ex.a, rdflib.URIRef(qk), ex.q))
    client = _RWClient(ds)
    await assert_alignment(
        client, "https://ex/a#C", "https://ex/b#D", "subClassOf", at="2026-10-13T00:00:00+00:00", ticket=_testing_ticket()
    )
    assert substrate.ALIGNMENT_GRAPH in set(await substrate.canonical_graphs(client))

    rep = await alignment_report(client, str(staged_g))
    assert XW + "Alignment" in rep["classes"]["new"]
    assert rep["classes"]["reuse"] == []
    for term in (XW + "alignSource", prov_end, qk):
        assert term in rep["predicates"]["new"]
    assert rep["predicates"]["reuse"] == []
