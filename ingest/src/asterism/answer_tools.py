"""Tool implementations exposed by the asterism self-built server.

Each tool here is a regular async function that takes simple inputs and
returns a JSON-serializable dict. The :mod:`asterism_mcp.server` module
wraps these with FastMCP's ``@mcp.tool`` decorator and adds the network
plumbing.

Keeping the tool body separate from the FastMCP wiring lets us unit-test
it in-process against a mocked Oxigraph (see ``mcp/tests/test_tools.py``),
without spinning up a transport.

Currently exposed:

- :func:`template_curve_fetch` — given a curve IRI, returns the raw x/y
  arrays plus contextual properties (units, sample, figure name, etc.).
  Phase 1 stores curves as ``sd:xValuesJSON``/``sd:yValuesJSON`` literals
  containing JSON arrays plus the aggregate ``xMin/xMax/yMin/yMax/pointCount``
  values; this tool parses them back into typed lists so AI clients can do
  point-level reasoning (e.g. "what's the Seebeck value at 300 K?") without
  re-implementing the JSON parsing themselves.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Final

from asterism import shared_vocab as _sv
from asterism.catalog import resolve_tool_names, tool_sources
from asterism.crosswalk_runtime import ALIGN_RELATIONS, ALIGNMENT_GRAPH
from asterism.datasets import load_dataset
from asterism.plot_points import thin_xy
from asterism.query_tools import load_query_tools
from asterism.store_role import ReadableStore
from asterism.substrate import (
    DATASET_IRI_BASE,
    META_GRAPH_BASE,
    ONTOLOGY_GRAPH_BASE,
    canonical_from_clauses,
    canonical_graphs,
    canonical_merge_query,
    dataset_id_of_canonical_graph,
    meta_graph_iri,
    ontology_graphs,
    without_alignment_graph,
)

_RDFS: Final[str] = "http://www.w3.org/2000/01/rdf-schema#"
_RDF: Final[str] = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
_RDFS_LABEL: Final[str] = _RDFS + "label"

# ----------------------------------------------------------------------------
# Predicate -> output-key mapping for template_curve_fetch
# ----------------------------------------------------------------------------

# #20 P2-2b: the typed curve tool speaks starrydata's `sd:` vocabulary, whose IRI
# is content declared in datasets/starrydata/dataset.toml and read via the
# generic dataset loader — no import of starrydata constants. The descriptor is
# the source of truth (live in prod via the bundled datasets/ tree); the literal
# is a defensive fallback for a wheel-only install. Per-dataset generalization of
# the typed tools themselves is P4.
_SD = load_dataset("starrydata")
SD: Final[str] = (
    _SD.ontology_iri if _SD else "https://kumagallium.github.io/asterism/starrydata/ontology#"
)
SCHEMA: Final[str] = "https://schema.org/"
DCTERMS: Final[str] = "http://purl.org/dc/terms/"
DCAT: Final[str] = "http://www.w3.org/ns/dcat#"

# Predicates we extract as scalars (single value per curve). Anything not in
# this map is ignored in the response (prov:wasGeneratedBy etc. are
# observable via SPARQL DESCRIBE if needed, but not part of the AI-facing
# curve summary).
_SCALAR_MAP: Final[dict[str, str]] = {
    f"{SD}propertyX": "property_x",
    f"{SD}propertyY": "property_y",
    f"{SD}unitXString": "unit_x",
    f"{SD}unitYString": "unit_y",
    f"{SD}figureName": "figure_name",
    f"{SD}comments": "comments",
    f"{SD}rawFigureId": "raw_figure_id",
    f"{SD}ofSample": "of_sample",
    f"{SD}xMin": "x_min",
    f"{SD}xMax": "x_max",
    f"{SD}yMin": "y_min",
    f"{SD}yMax": "y_max",
    f"{SD}pointCount": "point_count",
    f"{DCTERMS}identifier": "identifier",
}

# Numeric scalars: cast Oxigraph's string-formatted literal to int/float.
_NUMERIC_INT: Final[frozenset[str]] = frozenset({"point_count"})
_NUMERIC_FLOAT: Final[frozenset[str]] = frozenset({"x_min", "x_max", "y_min", "y_max"})


class CurveNotFoundError(Exception):
    """Raised when the requested curve IRI has no triples in the store."""


# ----------------------------------------------------------------------------
# Internal helpers
# ----------------------------------------------------------------------------


def _parse_value(key: str, raw: str) -> Any:
    if key in _NUMERIC_INT:
        return int(raw)
    if key in _NUMERIC_FLOAT:
        return float(raw)
    return raw


# ----------------------------------------------------------------------------
# Canonical read scope = cross-dataset FROM-merge (#20 P3)
# ----------------------------------------------------------------------------
#
# Every Ask read spans the **canonical scope**: every non-retracted per-dataset
# canonical named graph (.../asterism/graph/canonical/{id}), merged into the
# query's default graph via ``FROM`` clauses. Merging (rather than the earlier
# GRAPH-union) is what lets a single join span TWO datasets — the whole point of
# "link various data through a shared ontology and query across it". Draft /
# control / ontology graphs are never in the FROM list, so unreviewed drafts
# never leak into Ask. Legacy / seed data lives in ``canonical/legacy`` (writers
# relocated + a one-time startup migration), so it is covered too.
#
# When no canonical graph exists yet the FROM block is empty and the query reads
# the real default graph — the safe pre-migration behaviour.


async def _from_merge(client: ReadableStore) -> str:
    """The ``FROM <canonical/*>`` block scoping a read to the cross-dataset corpus.

    One round-trip enumerates the canonical graphs (excluding retracted); the
    cost is accepted per read (cache later if it shows up). Empty string when no
    canonical graphs exist (reads the real default graph).
    """
    return canonical_from_clauses(await canonical_graphs(client))


def _scoped_select(projection: str, body: str, from_block: str, tail: str = "") -> str:
    """Assemble ``<projection>\\n<FROM block>WHERE { <body> }<tail>``.

    ``projection`` carries any PREFIX decls + the SELECT clause; ``from_block`` is
    the canonical FROM-merge (possibly empty); ``tail`` carries GROUP BY / ORDER
    BY / LIMIT. The body is a plain GRAPH-less pattern read over the merged
    canonical default graph.
    """
    return f"{projection}\n{from_block}WHERE {{ {body} }}{tail}"


def _build_query(curve_iri: str, from_block: str) -> str:
    # Read the curve from the canonical FROM-merge; draft graphs are not in the
    # merge so an unreviewed curve never surfaces.
    safe = curve_iri.replace("<", "").replace(">", "")
    return _scoped_select("SELECT ?p ?o", f"<{safe}> ?p ?o", from_block)


# ----------------------------------------------------------------------------
# Public tool implementation
# ----------------------------------------------------------------------------


async def template_curve_fetch(
    curve_iri: str,
    client: ReadableStore,
    *,
    max_points: int | None = None,
) -> dict[str, Any]:
    """Return the raw x/y arrays + summary metadata for one curve.

    Args:
        curve_iri: Full IRI of the curve, e.g.
            ``https://kumagallium.github.io/asterism/starrydata/resource/curve/1-1-1``.
        client: :class:`ReadableStore` used to issue the SPARQL query.
        max_points: If provided, the returned ``x``/``y`` are reduced to at
            most this many points **spread over the whole x range** — both
            ends kept, and the min/max-y real point of each bucket kept so
            peaks survive (:func:`asterism.plot_points.thin_xy`). Never the
            leading points only: a head cut would make the curve look like it
            ends early. ``None`` (default) returns the full arrays.

    Returns:
        A dict with keys:

        - ``iri``: echo of the input curve IRI
        - ``property_x``, ``property_y``, ``unit_x``, ``unit_y``: strings
        - ``figure_name``, ``comments``, ``raw_figure_id``, ``identifier``
        - ``of_sample``: sample IRI string (resolvable in the same store)
        - ``x_min``, ``x_max``, ``y_min``, ``y_max``: float
        - ``point_count``: int (total points before truncation)
        - ``x``, ``y``: list[float] (possibly thinned)
        - ``truncated``: bool — True iff max_points reduced the arrays
        - ``found``: True (the false case raises instead)

    Raises:
        CurveNotFoundError: If no triples are returned for ``curve_iri``.
    """
    if not curve_iri or not curve_iri.startswith(("http://", "https://")):
        raise ValueError(f"curve_iri must be a full http(s) IRI, got {curve_iri!r}")

    query = _build_query(curve_iri, await _from_merge(client))
    raw = await client.sparql_select(query)

    # Oxigraph returns bindings as a list of dicts mapping varname -> value dict.
    bindings = raw.get("results", {}).get("bindings", [])
    if not bindings:
        raise CurveNotFoundError(curve_iri)

    out: dict[str, Any] = {
        "iri": curve_iri,
        "found": True,
        "truncated": False,
    }
    x_json: str | None = None
    y_json: str | None = None

    for row in bindings:
        p = row.get("p", {}).get("value")
        o = row.get("o", {}).get("value")
        if p is None or o is None:
            continue
        if p == f"{SD}xValuesJSON":
            x_json = o
            continue
        if p == f"{SD}yValuesJSON":
            y_json = o
            continue
        if p in _SCALAR_MAP:
            key = _SCALAR_MAP[p]
            try:
                out[key] = _parse_value(key, o)
            except (TypeError, ValueError):
                # Numeric cast failed — keep raw string rather than dropping.
                out[key] = o

    out["x"] = _decode_array(x_json)
    out["y"] = _decode_array(y_json)

    if (
        max_points is not None
        and max_points >= 0
        and (len(out["x"]) > max_points or len(out["y"]) > max_points)
    ):
        out["truncated"] = True
        if max_points == 0:
            out["x"], out["y"] = [], []
        else:
            out["x"], out["y"] = thin_xy(out["x"], out["y"], max_points=max_points)

    return out


def _decode_array(raw: str | None) -> list[float]:
    """Parse a JSON-literal array into list[float], silently dropping garbage.

    Mirrors :func:`asterism.starrydata.parse_float_array` so the round-trip
    (CSV -> Turtle literal -> Oxigraph -> back to Python list) is
    consistent. We re-implement here rather than re-export to keep
    mcp/tools.py honest about its inputs (Oxigraph string literals, not raw
    CSV cells).
    """
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    out: list[float] = []
    for v in data:
        try:
            if v is None:
                continue
            fv = float(v)
            if fv != fv:  # NaN
                continue
            out.append(fv)
        except (TypeError, ValueError):
            continue
    return out


# ============================================================================
# Phase 4 / ARiSE demo: typed query tools (Claude-free SPARQL wrappers)
# ============================================================================
# These follow the same contract as template_curve_fetch: plain async funcs
# taking simple inputs + an ReadableStore, returning JSON-serializable dicts.
# They wrap the MIE sparql_query_examples as *typed* MCP tools so AI agents
# call a named, parameterized operation instead of writing raw SPARQL — see
# docs/architecture/ontology-mapping-boundary-and-provenance.md §5. They stay
# in core (no LLM / no Anthropic), so the runtime query path is Claude-free.

PROV: Final[str] = "http://www.w3.org/ns/prov#"

_PREFIXES: Final[str] = (
    f"PREFIX sd: <{SD}>\n"
    f"PREFIX schema: <{SCHEMA}>\n"
    f"PREFIX dcterms: <{DCTERMS}>\n"
    f"PREFIX prov: <{PROV}>\n"
)


def _sparql_escape_literal(value: str) -> str:
    """Escape a user string for safe embedding in a double-quoted SPARQL literal."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "")


def _cell(row: dict[str, Any], var: str) -> Any:
    """Return the ``.value`` of a SPARQL binding cell, or None if unbound."""
    node = row.get(var)
    if not node:
        return None
    return node.get("value")


def _bindings(raw: dict[str, Any]) -> list[dict[str, Any]]:
    results = raw.get("results", {}) if isinstance(raw, dict) else {}
    return results.get("bindings", []) if isinstance(results, dict) else []


def _dataset_id_from_subject(subject: object) -> str | None:
    """Strip ``DATASET_IRI_BASE`` off a meta-graph ``?d`` binding, or ``None``
    if it is not a dataset subject at all (unbound, or some other prefix).

    Shared guard for :func:`schema_summary` and :func:`dataset_descriptions`:
    both scan a meta graph via generic ``?d a dcat:Dataset`` and must drop a
    subject outside ``DATASET_IRI_BASE`` rather than surface it with a mangled
    ``dataset_id``.
    """
    if not subject:
        return None
    subject = str(subject)
    if not subject.startswith(DATASET_IRI_BASE):
        return None
    return subject[len(DATASET_IRI_BASE) :]


def _to_float(raw: str | None) -> float | None:
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


async def sample_search(
    client: ReadableStore,
    *,
    composition: str | None = None,
    property_y: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Find samples by composition substring and/or a measured property.

    Args:
        composition: case-insensitive substring matched against
            ``sd:compositionString`` (e.g. ``"Bi2Te3"``). None = no filter.
        property_y: if given, restrict to samples that have at least one Curve
            whose ``sd:propertyY`` equals this label (e.g. ``"ZT"``).
        limit: max samples returned (clamped to 1..200).

    Returns ``{query, count, results}`` where each result is
    ``{sample_iri, composition, name, paper_iri, title}``.
    """
    limit = max(1, min(int(limit), 200))
    where: list[str] = ["?sample a sd:Sample ."]
    if composition:
        esc = _sparql_escape_literal(composition.lower())
        where.append("?sample sd:compositionString ?comp .")
        where.append(f'FILTER(CONTAINS(LCASE(STR(?comp)), "{esc}"))')
    else:
        where.append("OPTIONAL { ?sample sd:compositionString ?comp }")
    if property_y:
        esc_py = _sparql_escape_literal(property_y)
        where.append(f'?c sd:ofSample ?sample ; sd:propertyY "{esc_py}" .')
    where.append("OPTIONAL { ?sample schema:name ?name }")
    where.append(
        "OPTIONAL { ?sample sd:fromPaper ?paper . OPTIONAL { ?paper schema:name ?title } }"
    )
    query = _scoped_select(
        _PREFIXES + "SELECT DISTINCT ?sample ?comp ?name ?paper ?title",
        "\n  ".join(where),
        await _from_merge(client),
        tail=" LIMIT " + str(limit),
    )
    raw = await client.sparql_select(query)
    results = [
        {
            "sample_iri": _cell(r, "sample"),
            "composition": _cell(r, "comp"),
            "name": _cell(r, "name"),
            "paper_iri": _cell(r, "paper"),
            "title": _cell(r, "title"),
        }
        for r in _bindings(raw)
    ]
    return {
        "query": {
            "composition": composition,
            "property_y": property_y,
            "limit": limit,
        },
        "count": len(results),
        "results": results,
    }


async def property_ranking(
    client: ReadableStore,
    *,
    property_y: str,
    top_n: int = 10,
    max_plausible: float | None = None,
) -> dict[str, Any]:
    """Rank curves by per-curve peak value (``sd:yMax``) for a property label.

    Generalizes the MIE "Highest ZT" example. ``max_plausible`` excludes
    digitization/labeling outliers (e.g. ZT > 3.5); the number of excluded
    curves is returned so the agent can stay honest about data quality instead
    of fabricating a record value.

    Args:
        property_y: the ``sd:propertyY`` label, e.g. ``"ZT"`` or
            ``"Seebeck coefficient"``.
        top_n: number of top curves to return (clamped to 1..100).
        max_plausible: if set, only curves with ``yMax <= max_plausible`` rank;
            curves above it are counted into ``excluded_implausible``.

    Returns ``{property_y, top_n, max_plausible, excluded_implausible, results}``
    where each result is ``{curve_iri, value, sample_iri, composition,
    paper_iri, title}``.
    """
    if not property_y:
        raise ValueError("property_y is required")
    top_n = max(1, min(int(top_n), 100))
    esc_py = _sparql_escape_literal(property_y)
    plausible_filter = (
        f"  FILTER(?ymax <= {float(max_plausible)})\n" if max_plausible is not None else ""
    )
    rank_body = (
        f'  ?curve a sd:Curve ; sd:propertyY "{esc_py}" ;'
        + " sd:yMax ?ymax ; sd:ofSample ?s .\n"
        + "  ?s sd:fromPaper ?p .\n"
        + "  OPTIONAL { ?s sd:compositionString ?comp }\n"
        + "  OPTIONAL { ?p schema:name ?title }\n"
        + plausible_filter
    )
    from_block = await _from_merge(client)
    query = _scoped_select(
        _PREFIXES + "SELECT ?curve ?ymax ?s ?comp ?p ?title",
        rank_body,
        from_block,
        tail=" ORDER BY DESC(?ymax) LIMIT " + str(top_n),
    )
    raw = await client.sparql_select(query)
    results = [
        {
            "curve_iri": _cell(r, "curve"),
            "value": _to_float(_cell(r, "ymax")),
            "sample_iri": _cell(r, "s"),
            "composition": _cell(r, "comp"),
            "paper_iri": _cell(r, "p"),
            "title": _cell(r, "title"),
        }
        for r in _bindings(raw)
    ]
    excluded = 0
    if max_plausible is not None:
        count_body = (
            f'  ?curve a sd:Curve ; sd:propertyY "{esc_py}" ; sd:yMax ?ymax .\n'
            + f"  FILTER(?ymax > {float(max_plausible)})\n"
        )
        count_q = _scoped_select(_PREFIXES + "SELECT (COUNT(?curve) AS ?n)", count_body, from_block)
        cb = _bindings(await client.sparql_select(count_q))
        if cb:
            excluded = int(float(_cell(cb[0], "n") or 0))
    return {
        "property_y": property_y,
        "top_n": top_n,
        "max_plausible": max_plausible,
        "excluded_implausible": excluded,
        "results": results,
    }


# Map sd: activity classes to a human-friendly chain step label.
_PROV_STEP_LABEL: Final[dict[str, str]] = {
    f"{SD}IngestionActivity": "ingestion",
    f"{SD}DigitizationActivity": "digitization",
}


async def provenance_of(
    iri: str,
    client: ReadableStore,
) -> dict[str, Any]:
    """Return the PROV chain behind a starrydata entity (curve-centric).

    Walks Curve -> Sample (``sd:ofSample``) -> Paper (``sd:fromPaper``) and the
    activities the entity ``prov:wasGeneratedBy`` (Digitization + Ingestion), so
    the demo UI can render "where did this number come from?". Sample / Paper
    IRIs degrade gracefully to the resolvable portion.

    Returns ``{iri, found, chain}`` where chain is an ordered list of
    ``{step, iri, label, detail}`` (curve -> sample -> paper -> digitization ->
    ingestion).
    """
    if not iri or not iri.startswith(("http://", "https://")):
        raise ValueError(f"iri must be a full http(s) IRI, got {iri!r}")
    safe = iri.replace("<", "").replace(">", "")
    # The body is an all-OPTIONAL walk off ?e. A required anchor (?e has at least
    # one triple) makes a non-existent IRI yield zero rows -> found=False; without
    # it the BIND alone would always emit one row (#20 P3).
    prov_body = (
        f"  BIND(<{safe}> AS ?e)\n"
        + "  ?e ?__anchor_p ?__anchor_o .\n"
        + f'  OPTIONAL {{ ?e a ?etype . FILTER(STRSTARTS(STR(?etype), "{SD}")) }}\n'
        + "  OPTIONAL { ?e sd:figureName ?fig }\n"
        + "  OPTIONAL { ?e sd:propertyY ?py }\n"
        + "  OPTIONAL { ?e sd:yMax ?ymax }\n"
        + "  OPTIONAL { ?e sd:compositionString ?ecomp }\n"
        + "  OPTIONAL { ?e schema:name ?ename }\n"
        + "  OPTIONAL {\n"
        + "    ?e sd:ofSample ?sample .\n"
        + "    OPTIONAL { ?sample sd:compositionString ?scomp }\n"
        + "    OPTIONAL { ?sample schema:name ?sname }\n"
        + "    OPTIONAL { ?sample sd:fromPaper ?paper .\n"
        + "      OPTIONAL { ?paper schema:name ?ptitle }\n"
        + "      OPTIONAL { ?paper dcterms:identifier ?pid } }\n"
        + "  }\n"
        + "  OPTIONAL { ?e sd:fromPaper ?paper .\n"
        + "    OPTIONAL { ?paper schema:name ?ptitle }\n"
        + "    OPTIONAL { ?paper dcterms:identifier ?pid } }\n"
        + "  OPTIONAL {\n"
        + "    ?e prov:wasGeneratedBy ?act .\n"
        + f'    OPTIONAL {{ ?act a ?atype . FILTER(STRSTARTS(STR(?atype), "{SD}")) }}\n'
        + "    OPTIONAL { ?act prov:atTime ?atime }\n"
        + "  }\n"
    )
    query = _scoped_select(
        _PREFIXES
        + "SELECT ?etype ?fig ?py ?ymax ?ecomp ?ename ?sample ?scomp ?sname "
        + "?paper ?ptitle ?pid ?act ?atype ?atime",
        prov_body,
        await _from_merge(client),
    )
    rows = _bindings(await client.sparql_select(query))
    if not rows:
        return {"iri": iri, "found": False, "chain": []}

    first = rows[0]
    etype = _cell(first, "etype") or ""
    chain: list[dict[str, Any]] = []

    # Curve step (the entity itself, when it is a Curve).
    if etype == f"{SD}Curve" or _cell(first, "fig") or _cell(first, "py"):
        detail_bits = []
        if _cell(first, "py"):
            detail_bits.append(str(_cell(first, "py")))
        if _cell(first, "ymax"):
            detail_bits.append(f"yMax={_cell(first, 'ymax')}")
        chain.append(
            {
                "step": "curve",
                "iri": iri,
                "label": _cell(first, "fig") or "curve",
                "detail": "; ".join(detail_bits),
            }
        )

    # Sample step (via ofSample, or the entity itself if it is a Sample).
    is_sample = etype == f"{SD}Sample"
    sample_iri = _cell(first, "sample") or (iri if is_sample else None)
    sample_comp = _cell(first, "scomp") or (_cell(first, "ecomp") if is_sample else None)
    sample_name = _cell(first, "sname") or (_cell(first, "ename") if is_sample else None)
    if sample_iri:
        chain.append(
            {
                "step": "sample",
                "iri": sample_iri,
                "label": sample_comp or sample_name or "sample",
                "detail": f"composition={sample_comp}" if sample_comp else "",
            }
        )

    # Paper step.
    paper_iri = _cell(first, "paper") or (iri if etype == f"{SD}Paper" else None)
    if paper_iri:
        chain.append(
            {
                "step": "paper",
                "iri": paper_iri,
                "label": _cell(first, "ptitle") or "paper",
                "detail": f"id={_cell(first, 'pid')}" if _cell(first, "pid") else "",
            }
        )

    # Activity steps, deduped across rows, digitization before ingestion.
    seen: set[str] = set()
    acts: list[dict[str, Any]] = []
    for r in rows:
        act = _cell(r, "act")
        if not act or act in seen:
            continue
        seen.add(act)
        atype = _cell(r, "atype") or ""
        acts.append(
            {
                "step": _PROV_STEP_LABEL.get(atype, "activity"),
                "iri": act,
                "label": atype.rsplit("#", 1)[-1] if atype else "Activity",
                "detail": f"atTime={_cell(r, 'atime')}" if _cell(r, "atime") else "",
            }
        )
    order = {"digitization": 0, "ingestion": 1, "activity": 2}
    acts.sort(key=lambda a: order.get(a["step"], 3))
    chain.extend(acts)
    await _attach_verification(client, chain)

    return {"iri": iri, "found": True, "chain": chain}


async def _attach_verification(client: ReadableStore, chain: list[dict[str, Any]]) -> None:
    """鎖の各段の主語が外側の確かめのグラフに在れば、その段に ``verification`` を足す。

    足すだけの欄。``verification`` は ``{kind, basis?, role?, at?, via?}``。``kind``・``basis``・
    ``role`` は値の短い名前（例 ``seenByPerson``・``unreviewedSource``・``person``）。
    確かめのグラフが無い・読めない（範囲に入っていない配備など）ときは何も足さず、今までの返事のまま。
    """
    from asterism import verification_graph as vg

    iris = sorted({str(step["iri"]) for step in chain if step.get("iri")})
    iris = [
        i for i in iris if i.startswith(("http://", "https://")) and "<" not in i and ">" not in i
    ]
    if not iris:
        return
    values = " ".join(f"<{i}>" for i in iris)
    try:
        raw = await client.sparql_select(
            f"SELECT ?s ?p ?o WHERE {{ VALUES ?s {{ {values} }} "
            f"GRAPH <{vg.GRAPH}> {{ ?s ?p ?o }} }}"
        )
    except Exception:
        return
    found: dict[str, dict[str, str]] = {}
    for r in _bindings(raw):
        p = _cell(r, "p") or ""
        if not p.startswith(vg.NS):
            continue
        o = _cell(r, "o") or ""
        short = o.removeprefix(vg.NS) if p != vg.VIA and p != vg.AT else o
        found.setdefault(_cell(r, "s") or "", {})[p.removeprefix(vg.NS)] = short
    for step in chain:
        v = found.get(str(step.get("iri")))
        if v and "kind" in v:
            step["verification"] = v


# ============================================================================
# #18 generic Ask layer — schema-independent foundation (LLM-free)
# ============================================================================
# Everything above is starrydata-shaped (sd:Curve, sd:propertyY, ...). When a
# user designs their OWN schema in step0 and promotes data, those typed tools
# cannot see it. The two tools below are deliberately schema-AGNOSTIC: they
# introspect whatever vocabulary actually lives in the store and run arbitrary
# read-only SELECT/ASK, so an agent can answer questions over a graph it was
# never specialized for. Per docs/architecture/.../§5 these stay in core, fully
# deterministic and Claude-free; the LLM NL->SPARQL escape is layered ON TOP of
# them in a later increment (the schema_summary output is exactly the context
# that escape will ground on).

async def answer_knowledge_question(
    tool_name: str,
    client: ReadableStore,
    *,
    registry_root: Path | str | None = None,
) -> dict[str, Any]:
    """Answer a theme's KNOWLEDGE question (``kq_…``) from the confirmed lines.

    The question is read from the registry's ``themes.json`` (``selections[tool_name]``,
    ``mode == "knowledge"``) and answered by the closed runner
    :func:`asterism.knowledge.knowledge_answer` — a fixed template over the alignment graph
    only, so only lines a person CONFIRMED can appear (a draft never reaches the store).
    No SPARQL is taken from the caller. ``op`` is one of ``factors`` (with ``direction``) /
    ``parts`` / ``kinds`` / ``makers`` / ``products`` / ``measurers`` / ``measured`` /
    ``sources`` / ``outcomes`` / ``competitors`` / ``properties`` / ``bearers`` /
    ``missing``.

    Returns ``{found: True, tool_name, question, op, target, target_iri, direction, count,
    items}`` where ``items`` is ``[{label, relation, via_label, reason, drafted_by, at}]``
    (``drafted_by`` = ``ai`` / ``human``; ``reason`` / ``at`` may be ``None``). For
    ``missing`` a row is a property recorded for other terms but not for the target
    (``reason`` / ``drafted_by`` / ``at`` are ``None``, ``evidence`` is empty) and it also carries
    ``others`` (``[{iri, label}]``, up to 5 terms that have it) and ``others_count``. The new types'
    rows (not ``factors`` / ``parts`` / ``kinds``) also carry ``sentence`` (the confirmed line in
    words, in line direction — use it as is), and the top level carries
    ``target_position`` (``"to"`` /
    ``"from"`` / ``"either"``: where the target sits on the line; absent for the old types and
    ``missing``); or
    ``{found: False, tool_name, error}`` when the registry has no such knowledge question.
    """
    from asterism.knowledge import LINE_OPS, item_sentence, knowledge_answer
    from asterism.themes import load_themes_file

    if registry_root is None:
        return {"tool_name": tool_name, "found": False, "error": "no registry root is configured"}
    data = load_themes_file(registry_root)
    sel: dict[str, Any] | None = None
    for theme in (data or {}).get("themes") or []:
        cand = (theme.get("selections") or {}).get(tool_name)
        if isinstance(cand, dict) and cand.get("mode") == "knowledge":
            sel = cand
            break
    if sel is None:  # 取り込み元の問い（確認済みでストアに置けた関係。14e-1b）
        from asterism.knowledge_sources import selections as _source_selections

        sel = next((c for _t, n, c in _source_selections(registry_root) if n == tool_name), None)
    if sel is None or not sel.get("target_slug"):
        return {
            "tool_name": tool_name,
            "found": False,
            "error": "no knowledge question with this name (see the themes of this registry)",
        }
    target_iri = _sv.term_iri(str(sel["target_slug"]))
    answer = await knowledge_answer(
        client,
        {"op": sel.get("op"), "target": target_iri, "direction": sel.get("direction")},
    )
    # 根拠の文（12c）— 項目ごとに 3 件まで。ストアから 1 回で引く（引けない IRI は黙って省く）
    from asterism.evidence import order_by_paper, resolve_evidence

    # 13a: 3 件の上限でも、なるべく別の論文から選ぶ（論文ごとに 1 件ずつ先・論文名の順）
    cited = await resolve_evidence(
        client,
        [e for it in answer["items"] for e in it.get("evidence", [])],
        registry_root=registry_root,
    )

    def _three(it: dict) -> list[dict]:
        return order_by_paper([cited[e] for e in it.get("evidence", []) if e in cited], 3)

    op = answer["op"]

    def _row(it: dict) -> dict:
        text = item_sentence(op, it, "ja")
        return {**({"sentence": text} if text is not None else {})}

    return {
        "found": True,
        "tool_name": tool_name,
        "question": sel.get("title") or tool_name,
        "op": answer["op"],
        "target": sel.get("target") or target_iri,
        "target_iri": target_iri,
        "direction": answer["direction"],
        "count": answer["count"],
        **({"target_position": LINE_OPS[op][1]} if op in LINE_OPS else {}),
        "items": [
            {
                "label": it["label"],
                "relation": it["relation"],
                "via_label": it["via_label"],
                "reason": it["reason"],
                "drafted_by": it["drafted_by"],
                "at": it["at"],
                "evidence": [
                    {
                        "iri": e["iri"],
                        "text": e["text"],
                        "section": e["section"],
                        "dataset_label": e["dataset_label"],
                    }
                    for e in _three(it)
                ],
                **_row(it),
                **({"others": it["others"]} if "others" in it else {}),
                **({"others_count": it["others_count"]} if "others_count" in it else {}),
            }
            for it in answer["items"]
        ],
    }



class SparqlNotReadOnlyError(Exception):
    """Raised when ``sparql_query`` is handed an update-form query."""


# Update-form keywords. Oxigraph's /query endpoint is read-only regardless, but
# we reject these up front (mirroring api ``POST /api/sparql``) so a generic
# tool can never be mistaken for write access and the caller gets a clear error.
_SPARQL_UPDATE: Final = re.compile(
    r"\b(insert|delete|load|clear|drop|create|add|move|copy)\b", re.IGNORECASE
)


def _strip_comments(query: str) -> str:
    """Drop ``#`` line comments so the read-only check can't be smuggled past."""
    return re.sub(r"#.*", "", query)


def _graph_pattern(graph: str | None, body: str) -> str:
    """The WHERE-inner pattern for ``body``.

    ``graph=<iri>`` inspects exactly that named graph (e.g. a draft graph), so the
    body is GRAPH-wrapped. ``graph=None`` reads the **canonical scope**, where the
    cross-dataset FROM-merge is added at the query level (see ``_from_merge``) and
    the body stays a plain GRAPH-less pattern.
    """
    if not graph:
        return body
    safe = graph.replace("<", "").replace(">", "")
    return f"GRAPH <{safe}> {{ {body} }}"


async def schema_summary(
    client: ReadableStore,
    *,
    graph: str | None = None,
    max_classes: int = 50,
    max_predicates: int = 100,
    predicates_per_class: int = 25,
    registry_root: Path | str | None = None,
) -> dict[str, Any]:
    """Introspect the vocabulary actually present in the store (schema-agnostic).

    Surfaces the classes, predicates, and per-class predicate "shapes" of
    whatever data is loaded — no starrydata assumptions — so an agent (or a
    later NL->SPARQL step) can write correct queries against a user-designed
    schema it has never seen. Counts come straight from the triples, so they
    double as a coarse data-quality signal (e.g. a predicate used 3 times vs
    30 000).

    Args:
        graph: named graph IRI to inspect, or None for the default (canonical)
            graph. Promotion MOVEs drafts into the default graph, so None is
            the right target for asking about canonical data.
        max_classes: cap on returned classes (clamped 1..500), by instance count.
        max_predicates: cap on returned predicates (clamped 1..500), by usage.
        predicates_per_class: cap on predicates listed per class (clamped 1..200).
        registry_root: workbench registry root (``CSV2RDF_REGISTRY_ROOT``). Only used
            to fill ``shared_terms[].cqs`` from ``vocab-shared``'s ``query_tools.yaml``;
            ``None`` leaves every ``cqs`` as ``[]``.

    Returns ``{graph, classes, predicates, class_shapes}`` — plus, when
    ``graph`` is ``None`` (the canonical scope), a ``datasets`` list (ADR
    dataset-description-in-the-store.md §6):

    - ``classes``: ``[{iri, count}]`` — ``?s a ?cls`` instance counts, desc.
    - ``predicates``: ``[{iri, count}]`` — all predicate usages, desc.
    - ``class_shapes``: ``[{class, predicates: [{iri, count}]}]`` — for each
      class, the predicates used on its instances (the implicit shape).
    - ``datasets``: ``[{iri, dataset_id, title, description}]`` — one entry
      per PROMOTED dataset that has a description graph; empty list when none
      do. Never present when ``graph`` names one specific graph.
    - ``shared_terms`` (canonical scope only; ``[]`` when none): the minted shared
      words (ADR upper-structure-shared-terms.md) that at least one published
      dataset answers — ``[{iri, label, comment, kind: "class"|"property",
      narrower: [{iri, dataset_id, label}], standards: [iri], cqs: [tool_name]}]``.
      A word nothing answers (an orphan) is left out. ``cqs`` lists the
      served names of ``vocab-shared`` CQ tools whose ``for_terms`` include the word;
      ``[]`` when ``registry_root`` is not given or no tool names it.
      ``narrower`` is capped at ``max_classes`` and ``dataset_id`` is ``None`` for a
      perspective (``xw:``) word.
    - ``lines`` (canonical scope only; ``[]`` when none): ``[{source, relation,
      target}]`` — the alignment lines between two DATASET words (a line to a shared
      word or a standard is carried by ``shared_terms``).
    """
    max_classes = max(1, min(int(max_classes), 500))
    max_predicates = max(1, min(int(max_predicates), 500))
    predicates_per_class = max(1, min(int(predicates_per_class), 200))

    # Security (M2): an explicit graph must be a PROMOTED canonical or ontology
    # graph. This tool is always-on (it runs even in the typed-only topology-B
    # profile), so without this an arbitrary `graph=<draft IRI>` would leak the
    # vocabulary / usage counts of unreviewed data. graph=None (canonical scope)
    # is always allowed.
    if graph is not None:
        allowed = set(await canonical_graphs(client)) | set(await ontology_graphs(client))
        if graph not in allowed:
            raise ValueError(
                "graph must be a promoted canonical or ontology graph; "
                "draft / control graphs are not exposed via schema_summary"
            )

    # graph=None reads the cross-dataset canonical FROM-merge; an explicit graph
    # reads that one named graph directly (no FROM). The promoted-graph list is
    # fetched at most once per call (not via `_from_merge`, which would hide it
    # from the `datasets` block below) so graph=None costs one control-graph
    # round trip, not two.
    promoted_graphs: list[str] = []
    if graph is None:
        promoted_graphs = await canonical_graphs(client)
        # 線の graph は数え上げから除く（線の意味は lines/shared_terms で別に出す）。
        from_block = canonical_from_clauses(without_alignment_graph(promoted_graphs))
    else:
        from_block = ""
    classes_q = _scoped_select(
        "SELECT ?cls (COUNT(DISTINCT ?s) AS ?n)",
        _graph_pattern(graph, "?s a ?cls ."),
        from_block,
        tail=" GROUP BY ?cls ORDER BY DESC(?n) LIMIT " + str(max_classes),
    )
    preds_q = _scoped_select(
        "SELECT ?p (COUNT(*) AS ?n)",
        _graph_pattern(graph, "?s ?p ?o ."),
        from_block,
        tail=" GROUP BY ?p ORDER BY DESC(?n) LIMIT " + str(max_predicates),
    )

    classes = [
        {"iri": _cell(r, "cls"), "count": int(float(_cell(r, "n") or 0))}
        for r in _bindings(await client.sparql_select(classes_q))
        if _cell(r, "cls")
    ]
    predicates = [
        {"iri": _cell(r, "p"), "count": int(float(_cell(r, "n") or 0))}
        for r in _bindings(await client.sparql_select(preds_q))
        if _cell(r, "p")
    ]

    # Per-class shapes: one bounded query per class keeps each result small and
    # avoids a single giant GROUP BY that the store may truncate unpredictably.
    class_shapes: list[dict[str, Any]] = []
    for cls in classes:
        cls_iri = str(cls["iri"]).replace("<", "").replace(">", "")
        shape_q = _scoped_select(
            "SELECT ?p (COUNT(*) AS ?n)",
            _graph_pattern(graph, f"?s a <{cls_iri}> ; ?p ?o ."),
            from_block,
            tail=" GROUP BY ?p ORDER BY DESC(?n) LIMIT " + str(predicates_per_class),
        )
        shape = [
            {"iri": _cell(r, "p"), "count": int(float(_cell(r, "n") or 0))}
            for r in _bindings(await client.sparql_select(shape_q))
            if _cell(r, "p")
        ]
        class_shapes.append({"class": cls["iri"], "predicates": shape})

    # #20 step5: enrich ABox-derived vocabulary with TBox labels from the
    # projected ontology graph(s). Only for the canonical scope (graph=None); an
    # explicit graph is inspected as-is. Invariant: no ontology graph -> no labels,
    # so schema_summary still works purely from ABox introspection (ADR §2).
    result: dict[str, Any] = {
        "graph": graph,
        "classes": classes,
        "predicates": predicates,
        "class_shapes": class_shapes,
    }
    if graph is None:
        labels = await _ontology_labels(client)
        if labels:
            _attach_labels(classes, labels)
            _attach_labels(predicates, labels)
            for shape in class_shapes:
                _attach_label_value(shape, "class", labels)
                _attach_labels(shape["predicates"], labels)

        # ADR dataset-description-in-the-store.md §6: attach each PROMOTED
        # dataset's title/description. The meta graph base is NOT added to the
        # `graph=<iri>` allow-list above and is never STRSTARTS-scanned here —
        # a meta graph exists for unpublished datasets too (§4), so scanning by
        # prefix would leak an unpublished title/description into the canonical
        # response. Instead: enumerate PROMOTED dataset ids from the control
        # graph (`canonical_graphs`, already the source of truth for citability
        # elsewhere in this module — reusing the list fetched above so this
        # branch costs zero extra control-graph round trips) and query only
        # those datasets' meta graphs by explicit `VALUES ?g { … }` —
        # "列挙して許す", the same discipline the graph= allow-list above uses.
        dataset_ids = sorted(
            {
                did
                for iri in promoted_graphs
                if (did := dataset_id_of_canonical_graph(iri)) is not None
            }
        )
        datasets: list[dict[str, Any]] = []
        if dataset_ids:
            meta_iris = [meta_graph_iri(did) for did in dataset_ids]
            values = " ".join(f"<{iri}>" for iri in meta_iris)
            ds_q = (
                "SELECT ?g ?d ?title ?desc WHERE { "
                f"VALUES ?g {{ {values} }} "
                "GRAPH ?g { "
                f"?d a <{DCAT}Dataset> . "
                f"OPTIONAL {{ ?d <{DCTERMS}title> ?title }} "
                f"OPTIONAL {{ ?d <{DCTERMS}description> ?desc }} "
                "} } ORDER BY ?d ?title ?desc"
            )
            # `?d` should carry exactly one title/description (`build_metadata_graph`
            # writes one of each), but the two OPTIONALs above Cartesian-multiply if
            # a meta graph ever holds more than one — dedup by subject the same way
            # `dataset_descriptions()` does (ORDER BY + first-row-wins), via the
            # shared `_dataset_id_from_subject` guard.
            seen_datasets: set[str] = set()
            for r in _bindings(await client.sparql_select(ds_q)):
                subject = _cell(r, "d")
                dataset_id = _dataset_id_from_subject(subject)
                if dataset_id is None:
                    continue
                if dataset_id in seen_datasets:
                    continue
                seen_datasets.add(dataset_id)
                datasets.append(
                    {
                        "iri": str(subject),
                        "dataset_id": dataset_id,
                        "title": str(_cell(r, "title") or ""),
                        "description": str(_cell(r, "desc") or ""),
                    }
                )
        result["datasets"] = datasets
        shared_terms, lines = await _shared_vocab_overview(
            client, max_narrower=max_classes, registry_root=registry_root
        )
        result["shared_terms"] = shared_terms
        result["lines"] = lines

    return result


async def _shared_vocab_overview(
    client: ReadableStore, *, max_narrower: int, registry_root: Path | str | None = None
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """``(shared_terms, lines)`` for :func:`schema_summary`, from the store alone.

    Words come from the shared-vocab graph, lines from the alignment graph, the
    answering-dataset count from :func:`asterism.shared_vocab.answering_datasets`
    and the confirmed-knowledge-line count from
    :func:`asterism.shared_vocab.knowledge_counts` (a word with 0 of BOTH is an orphan
    and is left out — 利用者裁定 2026-10-20). Deterministic: sorted by IRI, no LLM.
    """
    # --- minted words ---------------------------------------------------------
    terms_q = (
        "SELECT ?s ?t ?l ?c WHERE { "
        f"GRAPH <{_sv.SHARED_VOCAB_GRAPH}> {{ ?s a ?t . "
        f"VALUES ?t {{ <{_RDFS}Class> <{_RDF}Property> }} "
        f"OPTIONAL {{ ?s <{_RDFS_LABEL}> ?l }} OPTIONAL {{ ?s <{_RDFS}comment> ?c }} }} "
        "} ORDER BY ?s ?l ?c"
    )
    acc: dict[str, dict[str, Any]] = {}
    for r in _bindings(await client.sparql_select(terms_q)):
        iri, typ = _cell(r, "s"), _cell(r, "t")
        if not iri or not typ or _sv.slug_of(str(iri)) is None:
            continue
        d = acc.setdefault(str(iri), {"kind": None, "labels": set(), "comments": set()})
        if typ == f"{_RDFS}Class":
            d["kind"] = "class"
        elif d["kind"] is None:
            d["kind"] = "property"
        lab = r.get("l")
        if isinstance(lab, dict) and lab.get("value"):
            lang = str(lab.get("xml:lang") or "").lower()
            rank = 0 if lang.startswith("ja") else 1 if not lang else 2
            d["labels"].add((rank, str(lab["value"])))
        com = _cell(r, "c")
        if com:
            d["comments"].add(str(com))

    # --- alignment lines ------------------------------------------------------
    rel_by_iri = {v: k for k, v in ALIGN_RELATIONS.items()}
    values = " ".join(f"<{v}>" for v in ALIGN_RELATIONS.values())
    lines_q = (
        f"SELECT ?s ?r ?t WHERE {{ GRAPH <{ALIGNMENT_GRAPH}> {{ ?s ?r ?t }} "
        f"VALUES ?r {{ {values} }} FILTER(isIRI(?s) && isIRI(?t)) }} ORDER BY ?s ?r ?t"
    )
    raw_lines: list[tuple[str, str, str]] = []
    for r in _bindings(await client.sparql_select(lines_q)):
        s_, r_, t_ = _cell(r, "s"), _cell(r, "r"), _cell(r, "t")
        if s_ and t_ and r_ in rel_by_iri:
            raw_lines.append((str(s_), rel_by_iri[str(r_)], str(t_)))
    if not acc and not raw_lines:
        return [], []

    # --- which kind of word each end is (decided at read time) ----------------
    onto = await _sv.ontology_terms(client)
    shared_iris = set(acc)
    ns = _sv.known_namespaces()
    kinds: dict[str, tuple[str, str | None]] = {}

    def kind_of(iri: str) -> tuple[str, str | None]:
        if iri not in kinds:
            kinds[iri] = _sv.classify_endpoint(
                iri, ontology_terms=onto, shared_iris=shared_iris, known_namespaces=ns
            )
        return kinds[iri]

    lines = [
        {"source": s_, "relation": rel, "target": t_}
        for s_, rel, t_ in raw_lines
        if kind_of(s_)[0] == "dataset" and kind_of(t_)[0] == "dataset"
    ]
    if not acc:
        return [], lines

    # --- orphans out ----------------------------------------------------------
    counts = await _sv.answering_datasets(client, sorted(acc))
    knowledge = await _sv.knowledge_counts(client)
    live = [iri for iri in sorted(acc) if counts.get(iri, 0) >= 1 or knowledge.get(iri, 0) >= 1]
    if not live:
        return [], lines

    narrower: dict[str, dict[str, dict[str, Any]]] = {i: {} for i in live}
    standards: dict[str, set[str]] = {i: set() for i in live}
    for src, rel, tgt in raw_lines:
        sub = rel in ("subClassOf", "subPropertyOf")
        eq = rel in ("equivalentClass", "equivalentProperty")
        pairs: list[tuple[str, str]] = []  # (shared word, the dataset-side word)
        if sub and tgt in narrower:
            pairs.append((tgt, src))
        if eq:
            pairs += [(tgt, src), (src, tgt)]
        for me, other in pairs:
            if me in narrower and kind_of(other)[0] in ("dataset", "perspective"):
                narrower[me][other] = {"iri": other, "dataset_id": kind_of(other)[1]}
        if src in standards and kind_of(tgt)[0] == "standard":
            standards[src].add(tgt)

    cqs_by_term = _cq_tools_by_term(registry_root)
    labels = await _ontology_labels(client)
    shared_terms: list[dict[str, Any]] = []
    for iri in live:
        d = acc[iri]
        nar = [
            {**e, "label": labels.get(e["iri"]) or _iri_local_name(e["iri"])}
            for e in sorted(narrower[iri].values(), key=lambda e: e["iri"])
        ][:max_narrower]
        shared_terms.append(
            {
                "iri": iri,
                "label": min(d["labels"])[1] if d["labels"] else _sv.slug_of(iri),
                "comment": min(d["comments"]) if d["comments"] else None,
                "kind": d["kind"] or "class",
                "narrower": nar,
                "standards": sorted(standards[iri]),
                "cqs": cqs_by_term.get(iri, []),
                "knowledge_lines": knowledge.get(iri, 0),
            }
        )
    return shared_terms, lines


def _cq_tools_by_term(registry_root: Path | str | None) -> dict[str, list[str]]:
    """``{term IRI: [served tool name]}`` from ``vocab-shared``'s ``for_terms`` tools.

    ``[]``-equivalent (empty dict) when there is no registry root or no such tool.
    Names are the ones the server serves (a collision may prefix the declared name);
    a declared tool the server does not serve (pruned by ``wired.json``) is left out.
    """
    if registry_root is None:
        return {}
    try:
        tools = load_query_tools(_sv.REGISTRY_ID, registry_root)
        served = resolve_tool_names(tool_sources(registry_root)).get(_sv.REGISTRY_ID, {})
    except Exception:  # a broken registry must not break schema_summary
        return {}
    out: dict[str, list[str]] = {}
    for t in tools:
        # Only names the server actually serves: ``tool_sources`` already pruned
        # the CQs whose terms are isolated (wired.json), so a declared tool that is
        # absent from ``served`` must not be advertised to Ask (it cannot be called).
        name = served.get(t.name)
        if name is None:
            continue
        for term in t.for_terms:
            names = out.setdefault(term, [])
            if name not in names:
                names.append(name)
    return out


async def dataset_descriptions(client: ReadableStore) -> dict[str, str]:
    """``{dataset_id: description}`` across EVERY dataset with a description
    graph — published or not (ADR dataset-description-in-the-store.md §7.1).

    Unlike :func:`schema_summary`'s ``datasets`` (§6, promoted-only via an
    explicit ``VALUES`` list), this deliberately scans the whole meta-graph
    prefix: it feeds :func:`asterism.catalog.find_datasets`'s discovery
    listing, which has its own ``include_drafts`` gate and is never mistaken
    for "what's citable" — so a draft's description surfacing here is correct,
    not a leak. One round trip, regardless of how many datasets exist.

    Raises whatever the store call raises — this function does NOT catch
    (§7.1: "解決は呼び出し側に置く"); the caller (the MCP tool body) decides how
    a store failure degrades.
    """
    q = (
        "SELECT ?d ?desc WHERE { GRAPH ?g { "
        f"?d a <{DCAT}Dataset> ; <{DCTERMS}description> ?desc "
        '} FILTER(STRSTARTS(STR(?g), "' + META_GRAPH_BASE + '")) '
        "} ORDER BY ?d ?desc"
    )
    out: dict[str, str] = {}
    for r in _bindings(await client.sparql_select(q)):
        subject, desc = _cell(r, "d"), _cell(r, "desc")
        if desc is None:
            continue
        dataset_id = _dataset_id_from_subject(subject)
        if dataset_id is None:
            continue
        # ORDER BY ?d ?desc: bindings for the same ?d arrive lexicographically
        # sorted by description, so `setdefault` keeps the first (smallest) one
        # — deterministic, same pattern as `_ontology_labels`.
        out.setdefault(dataset_id, str(desc))
    return out


def _iri_local_name(iri: str) -> str:
    """IRI の最後の ``:`` ``/`` ``#`` の後ろ（``_local_name`` と同じ切り方）。"""
    for sep in (":", "/", "#"):
        if sep in iri:
            iri = iri.rsplit(sep, 1)[-1]
    return iri


async def _ontology_labels(client: ReadableStore) -> dict[str, str]:
    """``term IRI -> rdfs:label`` from the projected ontology graph(s) (#20 step5).

    Reads named graphs under the ontology prefix directly (these are deliberately
    NOT in the canonical scope — TBox is separate from citable ABox). Empty dict
    when no ontology graph exists, so callers degrade to label-free output.

    語のローカル名（IRI の最後の ``#`` ``/`` ``:`` の後ろ）と同じ文字列の
    ``rdfs:label`` は読み飛ばす。投影は名前の無い語にローカル名を ``rdfs:label``
    として書くので、それは名前ではなく代わりの値であり、拾うと生の識別子を人に
    見せる上に、別の graph が付けた表示名にも辞書順で勝ってしまう。ローカル名
    しか無い語は結果に入れない（api の ``_kind_labels`` の「ローカル名がそのまま
    返ってきた種類は入れない」と同じ線引き）。
    """
    # ORDER BY ?l makes the pick deterministic when the same term has multiple
    # labels across datasets (e.g. two designs both project a label for the same
    # shared predicate IRI): rows come back sorted by label text, and we keep the
    # first one seen per term below — i.e. lexicographically smallest label wins,
    # regardless of the store's internal (unordered) result iteration order.
    q = (
        "SELECT ?t ?l WHERE { GRAPH ?g { ?t <" + _RDFS_LABEL + "> ?l } "
        f'FILTER(STRSTARTS(STR(?g), "{ONTOLOGY_GRAPH_BASE}")) }}'
        " ORDER BY ?t ?l"
    )
    out: dict[str, str] = {}
    for r in _bindings(await client.sparql_select(q)):
        term, label = _cell(r, "t"), _cell(r, "l")
        if term and label and term not in out and label != _iri_local_name(term):
            out[term] = label
    return out


def _attach_labels(items: list[dict[str, Any]], labels: dict[str, str]) -> None:
    for item in items:
        _attach_label_value(item, "iri", labels)


def _attach_label_value(item: dict[str, Any], key: str, labels: dict[str, str]) -> None:
    label = labels.get(str(item.get(key)))
    if label:
        item["label"] = label


# The SPARQL constructs whose result depends on how a value COMPARES: order,
# aggregate, or a numeric relation in FILTER/HAVING. Untyped literals compare as
# text under all of them ("9.4" > "100.0"), and that is the failure this guard
# exists for (ADR numeric-literal-typing.md).
#
# The query is split into words by ``asterism.sparql_canon`` (comments, strings and IRIs
# are separate tokens), NOT by regular expressions over the caller's text: the previous
# regexes stacked ``.*?`` and ``\s+`` and were quadratic on long inputs (CodeQL
# py/polynomial-redos; the caller's query reaches this through the MCP ``sparql_query``).
_QUERY_VAR_NAME = re.compile(r"[?$](\w+)")
_COMPARE_HINT = re.compile(r"[<>]=?|ORDER|MAX|MIN|AVG|SUM|HAVING", re.IGNORECASE)
_AGG_WORDS = frozenset({"max", "min", "avg", "sum"})
#: 助言の関数が読む字句の数の上限（超えたら何も言わない）
_ADVICE_MAX_TOKENS = 50_000
# ``\d+\.?\d*`` は桁の切れ目が曖昧で 2 乗に遅くなりうるので、``\d+(?:\.\d*)?`` に（同じ言語）
_NUMERIC_TEXT = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")


def _advice_tokens(query: str) -> list[tuple[str, str]] | None:
    """問いを ``(kind, text)`` の列にする（空白は除く・IRI は ``<>``）。読めない形は ``None``
    （この関数は助言で守りではない。警告なしで返す）。"""
    from asterism.sparql_canon import CanonError, canonicalize

    try:
        canon = canonicalize(query, max_tokens=_ADVICE_MAX_TOKENS, max_depth=10_000)
    except (CanonError, RecursionError):
        return None
    return [
        ("iri", "<>") if t.kind == "iri" else (t.kind, t.text)
        for t in canon.tokens
        if t.kind != "ws"
    ]


def _word(tok: tuple[str, str], *names: str) -> bool:
    return tok[0] == "word" and ":" not in tok[1] and tok[1].lower() in names


def _has_compare_construct(toks: list[tuple[str, str]]) -> bool:
    """``ORDER BY``・集計の呼び・``HAVING``・``<``／``>``（IRI も ``<>`` として数える）。"""
    for i, tok in enumerate(toks):
        if tok[0] == "iri" or (tok[0] == "punct" and tok[1] in "<>"):
            return True
        if _word(tok, "having"):
            return True
        nxt = toks[i + 1] if i + 1 < len(toks) else ("", "")
        if _word(tok, "order") and _word(nxt, "by"):
            return True
        if _word(tok, *_AGG_WORDS) and nxt == ("punct", "("):
            return True
    return False


def _vars_in(toks: list[tuple[str, str]]) -> set[str]:
    out: set[str] = set()
    for kind, text in toks:
        if kind == "var":
            m = _QUERY_VAR_NAME.fullmatch(text)
            if m:
                out.add(m.group(1))
    return out


def _until(toks: list[tuple[str, str]], start: int, stop_words: tuple[str, ...]) -> int:
    j = start
    while j < len(toks) and not _word(toks[j], *stop_words):
        j += 1
    return j


def _compared_variables(toks: list[tuple[str, str]]) -> set[str]:
    """前の実装（正規表現）と同じ範囲の変数を、字句の上で拾う。

    ``ORDER BY`` から ``LIMIT``／``OFFSET`` まで・集計の ``(...)`` の中（最初の ``)`` まで）・
    ``HAVING`` から ``ORDER``／``LIMIT`` まで・比べる印か語を含む ``FILTER(...)``
    （最初の ``)`` まで）。
    ``(集計(...) AS ?x)`` の別名も。"""
    mentioned: set[str] = set()
    n = len(toks)
    i = 0
    while i < n:  # 前から順に、重ならない範囲を取る（正規表現の finditer と同じ）
        tok = toks[i]
        nxt = toks[i + 1] if i + 1 < n else ("", "")
        if _word(tok, "order") and _word(nxt, "by"):
            end = _until(toks, i + 2, ("limit", "offset"))
            mentioned |= _vars_in(toks[i + 2 : end])
            i = end + 1  # 終わりの語も食う（前の実装の正規表現と同じ）
        elif _word(tok, *_AGG_WORDS) and nxt == ("punct", "("):
            end = i + 2
            while end < n and toks[end] != ("punct", ")"):
                end += 1
            mentioned |= _vars_in(toks[i + 2 : end])
            i = min(end + 1, n)
        elif _word(tok, "having"):
            end = _until(toks, i + 1, ("order", "limit"))
            mentioned |= _vars_in(toks[i + 1 : end])
            # 終わりの語（ORDER・LIMIT）も食う。続く ``BY ?k`` は ORDER BY として拾わない
            i = end + 1
        elif _word(tok, "filter") and nxt == ("punct", "("):
            end = i + 2
            while end < n and toks[end] != ("punct", ")"):
                end += 1
            span = toks[i : min(end + 1, n)]
            if _COMPARE_HINT.search("".join(t[1] for t in span)):
                mentioned |= _vars_in(toks[i + 2 : end])
            i = min(end + 1, n)
        else:
            i += 1
    # `(MAX(?i) AS ?m)`: the aggregate is over ?i, but what comes back is ?m —
    # judge the alias, since that is the value the caller will present.
    for i in range(n - 6):
        if (
            toks[i] == ("punct", "(")
            and _word(toks[i + 1], *_AGG_WORDS)
            and toks[i + 2] == ("punct", "(")
        ):
            j = i + 3
            while j < n and toks[j] != ("punct", ")"):
                j += 1
            if (
                j + 3 < n
                and _word(toks[j + 1], "as")
                and toks[j + 2][0] == "var"
                and toks[j + 3] == ("punct", ")")
            ):
                mentioned |= _vars_in([toks[j + 2]])
    return mentioned


def untyped_numeric_warnings(query: str, columns: list[str], rows: list[dict]) -> list[dict]:
    """The last line of defence against a number stored as a string.

    Design-time typing (staged propose stamps ``xsd:double``; the validator flags
    an untyped numeric column) covers NEW designs. Data ingested before that, or
    through a hand-written mapping, still holds ``"9.4"`` as a plain literal —
    and a query that ORDERs, aggregates or compares it answers WRONGLY with no
    error (live: highest intensity reported as 9.4, not 100.0). This inspects
    what actually came back: a projected variable whose every value is an
    untyped literal that LOOKS numeric, in a query that compares — that is
    exactly the shape of the silent wrong answer, so say so alongside the rows.

    Only variables the query mentions in a comparing construct are judged (a
    ``?label`` that happens to be numeric text is not the problem), and a
    variable is judged only when it is projected (unprojected → no evidence,
    no claim). One warning per variable, machine-readable ``kind`` + the human
    sentence, so both an LLM tool loop and a UI strip can carry it.
    """
    toks = _advice_tokens(query or "")
    if not rows or toks is None or not _has_compare_construct(toks):
        return []
    # Variables that appear anywhere the comparison happens: after ORDER BY,
    # inside an aggregate, in HAVING, or on either side of a relation. Cheap
    # over-approximation: every var in those clauses' text.
    mentioned = _compared_variables(toks)
    if not mentioned:
        return []
    out: list[dict] = []
    for var in columns:
        if var not in mentioned:
            continue
        cells = [r.get(var) for r in rows if r.get(var) is not None]
        if not cells:
            continue
        untyped_numeric = all(
            c.get("type") == "literal"
            and not c.get("datatype")
            and isinstance(c.get("value"), str)
            and _NUMERIC_TEXT.match(c["value"].strip() or "x")
            for c in cells
        )
        if untyped_numeric:
            out.append(
                {
                    "kind": "untyped-numeric-compare",
                    "variable": var,
                    "message": (
                        f"?{var} holds numbers stored WITHOUT a datatype, and this query "
                        f"orders/aggregates/compares it — SPARQL then compares TEXT "
                        f'("9.4" sorts above "100.0"), so the result may be wrong. '
                        f"Re-ingest the dataset with the column typed (xsd:double), or "
                        f"cast in the query: xsd:double(?{var})."
                    ),
                }
            )
    return out


def _flatten_cell(node: dict[str, Any] | None) -> dict[str, Any] | None:
    """Flatten a SPARQL-Results binding cell to ``{value, type, datatype?, lang?}``."""
    if not node:
        return None
    out: dict[str, Any] = {"value": node.get("value"), "type": node.get("type")}
    if "datatype" in node:
        out["datatype"] = node["datatype"]
    if "xml:lang" in node:
        out["lang"] = node["xml:lang"]
    return out


async def sparql_query(
    query: str,
    client: ReadableStore,
    *,
    max_rows: int = 200,
) -> dict[str, Any]:
    """Run an arbitrary read-only SPARQL SELECT/ASK and return flat rows.

    The schema-agnostic escape hatch: once :func:`schema_summary` has revealed
    the vocabulary, this executes any SELECT/ASK against it. Update-form queries
    (INSERT/DELETE/MOVE/...) are rejected — this is read-only by contract, same
    as api ``POST /api/sparql``.

    Cross-dataset scope: the query is rewritten to read the canonical FROM-merge
    (``FROM`` + ``FROM NAMED`` over every non-retracted canonical graph) so plain
    patterns join ACROSS datasets through shared vocabulary, unless it already
    declares its own ``FROM`` (then it is left as-is). When the rewrite changes
    the query, the executed form is returned in ``effective_query`` so the caller
    can disclose exactly what ran.

    Args:
        query: a SPARQL 1.1 SELECT or ASK query string.
        max_rows: cap on returned rows (clamped 1..2000). ``truncated`` reports
            whether the cap cut results so the caller never mistakes a capped
            answer for the whole set.

    Returns ``{columns, rows, count, truncated}`` for SELECT (each row maps a
    var name to ``{value, type, datatype?, lang?}`` or None), or
    ``{boolean, columns: [], rows: [], count: 0, truncated: false}`` for ASK.
    Adds ``effective_query`` when the cross-dataset rewrite changed the query.

    Raises:
        ValueError: empty query.
        SparqlNotReadOnlyError: the query contains an update-form keyword.
    """
    q = (query or "").strip()
    if not q:
        raise ValueError("query is required")
    if _SPARQL_UPDATE.search(_strip_comments(q)):
        raise SparqlNotReadOnlyError(
            "read-only: update-form queries (INSERT/DELETE/...) are not allowed"
        )
    max_rows = max(1, min(int(max_rows), 2000))

    effective = await canonical_merge_query(client, q)
    extra = {"effective_query": effective} if effective != q else {}
    raw = await client.sparql_select(effective)

    # ASK returns {"head": {}, "boolean": true/false} — no bindings.
    if isinstance(raw, dict) and "boolean" in raw:
        return {
            "boolean": bool(raw["boolean"]),
            "columns": [],
            "rows": [],
            "count": 0,
            "truncated": False,
            **extra,
        }

    head = raw.get("head", {}) if isinstance(raw, dict) else {}
    columns = head.get("vars", []) if isinstance(head, dict) else []
    bindings = _bindings(raw)
    truncated = len(bindings) > max_rows
    rows = [{var: _flatten_cell(r.get(var)) for var in columns} for r in bindings[:max_rows]]
    # Untyped numbers under ORDER/aggregate/compare: the silent wrong answer.
    # Reported next to the rows so the caller (an LLM loop, a UI) can qualify
    # what it says instead of presenting a text-sorted "maximum" as a fact.
    warnings = untyped_numeric_warnings(effective, columns, rows)
    if warnings:
        extra["warnings"] = warnings
    return {
        "columns": columns,
        "rows": rows,
        "count": len(rows),
        "truncated": truncated,
        **extra,
    }


# ----------------------------------------------------------------------------
# list_relations — 関係の目録を構造のまま返す（SPARQL を書かせない道）
# ----------------------------------------------------------------------------


def _catalog_is_well_formed(catalog: Any, code: dict[str, Any]) -> bool:
    """読み戻した目録が形の検査に通るか。

    - ``relations``・``predicates`` が空でない配列で、各項目が ``name`` を持つ dict
    - 組み込み（コードの目録）の名前が全部ある（種まきが欠けた・壊れたストアを弾く）
    """
    if not isinstance(catalog, dict):
        return False
    for section in ("relations", "predicates"):
        items = catalog.get(section)
        if not isinstance(items, list) or not items:
            return False
        if not all(isinstance(i, dict) and isinstance(i.get("name"), str) for i in items):
            return False
        have = {i["name"] for i in items}
        if not {i["name"] for i in code[section]} <= have:
            return False
    return True


async def list_relations(client: ReadableStore) -> dict[str, Any]:
    """関係の目録 ``{"relations", "predicates", "source"}``（``GET /api/relations`` と同じ形）。

    正本はストアの目録（``relation_store.read_catalog``）。ストアが読めない・空・形の検査に
    通らないときはコードの目録を返し ``source`` を ``"code"`` にする。"""
    from asterism import relation_catalog, relation_store

    code = relation_catalog.catalog_to_json()
    try:
        stored = await relation_store.read_catalog(client)
    except Exception:
        return {**code, "source": "code"}
    if not _catalog_is_well_formed(stored, code):
        return {**code, "source": "code"}
    return {
        "relations": stored["relations"],
        "predicates": stored["predicates"],
        "source": "store",
    }


# ----------------------------------------------------------------------------
# list_operations — 操作の目録を構造のまま返す（説明だけ。実行の根拠ではない）
# ----------------------------------------------------------------------------


async def list_operations(client: ReadableStore) -> dict[str, Any]:
    """操作の目録 ``{"operations", "kinds", "source"}``（``GET /api/operations`` と同じ形）。

    正本はストア。読めない・空・形が壊れていればコードの目録（``source`` = ``"code"``）。"""
    from asterism import operation_store

    return await operation_store.listing(client)


# ----------------------------------------------------------------------------
# list_sources — 取り込み元の目録を構造のまま返す（起動コマンドは含まない）
# ----------------------------------------------------------------------------


async def list_sources(client: ReadableStore) -> dict[str, Any]:
    """取り込み元の目録 ``{"sources", "count"}``。ストアの写しを読む（空・読めなければ 0 件）。"""
    from asterism import source_store

    return await source_store.listing(client)
