"""Crosswalk HUB runtime — read the live store, build the hub, write it back.

The Turtle is built by the PURE, tested library :mod:`asterism.crosswalk`; this
module is the I/O half (ADR ``docs/architecture/crosswalk-hub.md`` productize ②):

- a **persisted participation config** (``crosswalk-bridge/crosswalk.yaml`` in the
  registry) replaces the spike's hardcoded rules — adding a dataset = adding a
  participant, authored once and re-read on every rebuild;
- :func:`build_hub` reads each participating dataset's composition values from its
  **exact promoted canonical graph** (no draft leakage, no substring matching),
  normalizes the join key 100% in Python (single source of truth =
  ``asterism.crosswalk.NORMALIZERS``), bounds the read to **shared** values, delegates
  the Turtle to ``build_turtle``, and writes the hub graph + control ``promoted``
  flag so the FROM-merge unions it — **engine unchanged**;
- registry helpers persist the config + the ``crosswalk-bridge`` dataset scaffold so
  the catalog lists the hub and the auto-rebuild hook can re-read the participants.

The trust model is the Tier-0 one: the normalization (the join key) is a vetted,
named function; nothing is generated at runtime. The hub is a *derived dated claim*.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import yaml

from asterism import outer_marks, relation_catalog, substrate
from asterism import record_ticket as _rt
from asterism.crosswalk import (
    RECIPE_PRIMITIVES,
    XW,
    Concept,
    CrosswalkConfig,
    KeyPart,
    Rule,
    build_turtle,
    resolve_normalizer,
    shared_keys,
)

logger = logging.getLogger(__name__)

# Multi-perspective crosswalk (ADR crosswalk-multi-perspective.md): the upper ontology
# is a SET of independent PERSPECTIVES, each its own crosswalk (own graph + config +
# registry entry), the FROM-merge unioning every promoted one. A perspective is keyed by
# a slug id; the legacy ``composition`` perspective keeps its historical registry id
# (``crosswalk-bridge``) + graph (``…/graph/canonical/crosswalk``) for back-compat, while
# new perspectives live at ``…/graph/canonical/crosswalk/<id>``.
DEFAULT_PERSPECTIVE_ID = "composition"
LEGACY_DATASET_ID = "crosswalk-bridge"
# Back-compat module constants = the default (composition) perspective.
DATASET_ID = LEGACY_DATASET_ID
HUB_GRAPH = substrate.canonical_graph_iri("crosswalk")
ACTIVITY_IRI = "https://kumagallium.github.io/asterism/crosswalk/resource/build/latest"

_PERSPECTIVE_ID = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def _check_perspective_id(perspective_id: str) -> None:
    if perspective_id != DEFAULT_PERSPECTIVE_ID and not _PERSPECTIVE_ID.match(perspective_id):
        raise ValueError(f"unsafe crosswalk perspective id: {perspective_id!r}")


def crosswalk_registry_id(perspective_id: str = DEFAULT_PERSPECTIVE_ID) -> str:
    """The registry dataset id for a perspective. The legacy composition perspective
    keeps its historical id; new perspectives are ``crosswalk-<id>``."""
    _check_perspective_id(perspective_id)
    if perspective_id == DEFAULT_PERSPECTIVE_ID:
        return LEGACY_DATASET_ID
    return f"crosswalk-{perspective_id}"


def crosswalk_graph_iri(perspective_id: str = DEFAULT_PERSPECTIVE_ID) -> str:
    """The canonical named graph for a perspective. The legacy composition perspective
    keeps ``…/graph/canonical/crosswalk``; new ones use ``…/canonical/crosswalk/<id>``."""
    _check_perspective_id(perspective_id)
    if perspective_id == DEFAULT_PERSPECTIVE_ID:
        return HUB_GRAPH
    return f"{substrate.CANONICAL_GRAPH_BASE}crosswalk/{perspective_id}"


def perspective_activity_iri(perspective_id: str = DEFAULT_PERSPECTIVE_ID) -> str:
    """The build-provenance Activity IRI for a perspective (legacy = ``…/build/latest``)."""
    _check_perspective_id(perspective_id)
    if perspective_id == DEFAULT_PERSPECTIVE_ID:
        return ACTIVITY_IRI
    return f"https://kumagallium.github.io/asterism/crosswalk/resource/build/{perspective_id}"


# Default composition concept (the proven one). The config is multi-concept-ready;
# the authoring UI starts with composition.
DEFAULT_CONCEPT_NAME = "composition"
DEFAULT_CLASS_IRI = f"{XW}Composition"
DEFAULT_LINK_PREDICATE = f"{XW}hasComposition"
DEFAULT_NORMALIZER = "composition"

# The name a perspective gets when nobody named it. It is shown verbatim on the
# shared screens (the tab strip, the overview, the catalog), so it says what the
# thing IS in the reader's words — never "crosswalk hub" / "crosswalk: <id>", which
# put an implementation word and a raw id in front of people who never chose either
# (kantan-mode ADR §6). Japanese because the product is Japanese-first; a name the
# user typed always wins over these.
DEFAULT_PERSPECTIVE_NAME = "共通の値でつなぐ"
UNNAMED_PERSPECTIVE_NAME = "名前のないつながり"

_CONFIG_FILE = "crosswalk.yaml"
_META_FILE = "meta.json"


# ---------------------------------------------------------------------------
# Config (yaml <-> dataclass). The persisted participation rules.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RuntimeParticipant:
    """One dataset's participation in a concept: its registry id (resolves the exact
    promoted graph), a human label (used in provenance + link stats), and the
    predicate that carries the concept's value (the human-vetted mapping claim).

    For a COMPOUND-key concept (``key_parts``), ``predicates`` carries one predicate per
    part (aligned with the concept's key-part order); ``predicate`` stays the single-part
    case (crosswalk-compound-keys.md).

    ``subject_class`` (crosswalk-kind-scoped-fields.md) narrows the claim to the
    entities of ONE kind: "my ``Composition`` entities carry the value under
    ``rdfs:label``". Every value catalog stores its value under the same generic
    predicate, so a predicate alone names DOIs, compositions and units at once; the
    kind is what makes the field a field. ``None`` keeps the legacy any-subject
    reading (configs written before the field exists)."""

    dataset_id: str
    label: str
    predicate: str
    predicates: tuple[str, ...] = ()
    subject_class: str | None = None


@dataclass(frozen=True)
class RuntimeKeyPart:
    """One part of a compound join key: a name + its normalizer (named or a recipe).
    A concept's join key is the tuple of its parts (crosswalk-compound-keys.md)."""

    name: str
    normalizer: str = "identity"
    normalizer_recipe: tuple[str, ...] = ()


@dataclass(frozen=True)
class RuntimeConcept:
    """A shared hub concept: a class + link predicate + named normalizer (the join
    key) + the per-dataset participants that map into it."""

    name: str
    class_iri: str
    link_predicate: str
    normalizer: str
    participants: tuple[RuntimeParticipant, ...]
    # Optional declarative recipe (ordered closed-primitive ids). When non-empty it IS
    # the join key (resolve_normalizer prefers it). normalizer-recipes ADR (tier 3).
    normalizer_recipe: tuple[str, ...] = ()
    # Compound key: ordered parts whose normalized tuple is the join key. Empty = a
    # single value from ``normalizer`` (back-compat). crosswalk-compound-keys.md.
    key_parts: tuple[RuntimeKeyPart, ...] = ()


@dataclass(frozen=True)
class RuntimeCrosswalkConfig:
    """The whole growing hub as persisted config: a set of shared concepts."""

    concepts: tuple[RuntimeConcept, ...]
    min_datasets: int = 2

    def dataset_ids(self) -> set[str]:
        """Every registry id that participates in any concept (for the auto-rebuild
        hook: is THIS just-promoted/appended dataset part of the crosswalk?)."""
        return {p.dataset_id for c in self.concepts for p in c.participants}


def _parse_recipe(raw: object) -> tuple[str, ...]:
    """Validate a declarative normalizer recipe (a list of CLOSED primitive ids) — the
    safety gate so no arbitrary op reaches the build. Raises ``ValueError`` on an unknown
    primitive. ``None`` / empty -> empty tuple."""
    raw = raw or []
    if not isinstance(raw, list):
        raise ValueError("normalizer_recipe must be a list of primitive ids")
    out: list[str] = []
    for step in raw:
        s = str(step).strip()
        if s not in RECIPE_PRIMITIVES:
            raise ValueError(
                f"unknown recipe primitive {s!r}; allowed: {sorted(RECIPE_PRIMITIVES)}"
            )
        out.append(s)
    return tuple(out)


def parse_config(data: dict) -> RuntimeCrosswalkConfig:
    """Build a :class:`RuntimeCrosswalkConfig` from a plain dict (yaml / request body).

    A bare ``{"name": ..., "participants": [...]}`` (single concept) is accepted as a
    convenience and wrapped. Raises ``ValueError`` on a structurally invalid config.
    """
    if not isinstance(data, dict):
        raise ValueError("crosswalk config must be a mapping")
    raw_concepts = data.get("concepts")
    if raw_concepts is None and "participants" in data:
        raw_concepts = [data]  # single-concept shorthand
    if not isinstance(raw_concepts, list) or not raw_concepts:
        raise ValueError("crosswalk config needs a non-empty 'concepts' list")
    concepts: list[RuntimeConcept] = []
    for c in raw_concepts:
        if not isinstance(c, dict):
            raise ValueError("each concept must be a mapping")
        name = str(c.get("name") or DEFAULT_CONCEPT_NAME)
        parts_raw = c.get("participants") or []
        if not isinstance(parts_raw, list) or not parts_raw:
            raise ValueError(f"concept {name!r} needs a non-empty 'participants' list")
        # Optional COMPOUND key: ordered parts (name + normalizer/recipe). When present,
        # each participant maps EACH part to a predicate (crosswalk-compound-keys.md).
        key_parts_raw = c.get("key_parts") or []
        if not isinstance(key_parts_raw, list):
            raise ValueError("key_parts must be a list")
        key_parts: list[RuntimeKeyPart] = []
        for kp in key_parts_raw:
            if not isinstance(kp, dict):
                raise ValueError("each key part must be a mapping")
            kp_name = str(kp.get("name") or "").strip()
            if not kp_name:
                raise ValueError("each key part needs a name")
            key_parts.append(
                RuntimeKeyPart(
                    name=kp_name,
                    normalizer=str(kp.get("normalizer") or "identity"),
                    normalizer_recipe=_parse_recipe(kp.get("normalizer_recipe")),
                )
            )
        part_names = [kp.name for kp in key_parts]

        participants: list[RuntimeParticipant] = []
        for p in parts_raw:
            if not isinstance(p, dict):
                raise ValueError("each participant must be a mapping")
            dsid = str(p.get("dataset_id") or "").strip()
            if not dsid:
                raise ValueError("each participant needs a dataset_id")
            if key_parts:
                preds_raw = p.get("predicates") or {}
                if not isinstance(preds_raw, dict):
                    raise ValueError("a compound participant needs a 'predicates' mapping")
                predicates = tuple(str(preds_raw.get(n) or "").strip() for n in part_names)
                if not all(predicates):
                    raise ValueError(
                        f"participant {dsid!r} needs a predicate for every key part {part_names}"
                    )
                single_pred = predicates[0]
            else:
                single_pred = str(p.get("predicate") or "").strip()
                if not single_pred:
                    raise ValueError("each participant needs dataset_id and predicate")
                predicates = ()
            participants.append(
                RuntimeParticipant(
                    dataset_id=dsid,
                    label=str(p.get("label") or dsid),
                    predicate=single_pred,
                    predicates=predicates,
                    subject_class=str(p.get("subject_class") or "").strip() or None,
                )
            )
        concepts.append(
            RuntimeConcept(
                name=name,
                class_iri=str(c.get("class_iri") or DEFAULT_CLASS_IRI),
                link_predicate=str(c.get("link_predicate") or DEFAULT_LINK_PREDICATE),
                normalizer=str(c.get("normalizer") or DEFAULT_NORMALIZER),
                participants=tuple(participants),
                normalizer_recipe=_parse_recipe(c.get("normalizer_recipe")),
                key_parts=tuple(key_parts),
            )
        )
    min_datasets = int(data.get("min_datasets", 2) or 2)
    return RuntimeCrosswalkConfig(concepts=tuple(concepts), min_datasets=max(2, min_datasets))


def _concept_to_dict(c: RuntimeConcept) -> dict:
    d: dict = {
        "name": c.name,
        "class_iri": c.class_iri,
        "link_predicate": c.link_predicate,
        "normalizer": c.normalizer,
    }
    # Only emit a recipe / key_parts when present (keeps existing configs unchanged).
    if c.normalizer_recipe:
        d["normalizer_recipe"] = list(c.normalizer_recipe)
    if c.key_parts:
        part_names = [kp.name for kp in c.key_parts]
        d["key_parts"] = [
            {
                "name": kp.name,
                "normalizer": kp.normalizer,
                **(
                    {"normalizer_recipe": list(kp.normalizer_recipe)}
                    if kp.normalizer_recipe
                    else {}
                ),
            }
            for kp in c.key_parts
        ]
        d["participants"] = [
            _participant_to_dict(
                p, {"predicates": {n: p.predicates[i] for i, n in enumerate(part_names)}}
            )
            for p in c.participants
        ]
    else:
        d["participants"] = [
            _participant_to_dict(p, {"predicate": p.predicate}) for p in c.participants
        ]
    return d


def _participant_to_dict(p: RuntimeParticipant, fields: dict) -> dict:
    """``subject_class`` rides along only when set — a legacy config round-trips
    byte-identically, and a reader that predates the field sees nothing new."""
    d = {"dataset_id": p.dataset_id, "label": p.label, **fields}
    if p.subject_class:
        d["subject_class"] = p.subject_class
    return d


def config_to_dict(config: RuntimeCrosswalkConfig) -> dict:
    """Serialize a config back to a plain dict (for yaml persistence / API response)."""
    return {
        "min_datasets": config.min_datasets,
        "concepts": [_concept_to_dict(c) for c in config.concepts],
    }


# ---------------------------------------------------------------------------
# Build outcome
# ---------------------------------------------------------------------------


@dataclass
class BuildOutcome:
    """Result of a hub rebuild: per-concept shared keys + link counts, and which
    participants were used vs skipped (skipped = not promoted -> not in the FROM
    scope, so excluded — never silently)."""

    built_at: str
    hub_graph: str
    triple_count: int
    shared: dict[str, list[str]]
    links: dict[str, dict[str, int]]
    participants_used: list[dict]
    participants_skipped: list[dict]

    @property
    def shared_total(self) -> int:
        return sum(len(v) for v in self.shared.values())


# ---------------------------------------------------------------------------
# SPARQL helpers
# ---------------------------------------------------------------------------


def _sparql_str(s: str) -> str:
    """A SPARQL double-quoted string literal body (escape \\, ", and controls)."""
    return (
        s.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )


_XSD_STRING = "http://www.w3.org/2001/XMLSchema#string"
# A SPARQL LANGTAG (``@ja``, ``@en-US``): the only shape a tag from the store may take
# before it is written back into a query.
_LANGTAG_RE = re.compile(r"^[A-Za-z]+(-[A-Za-z0-9]+)*$")


@dataclass(frozen=True)
class _LiteralTerm:
    """One literal exactly as the store holds it: the string, plus the language tag
    or datatype that makes it a distinct RDF term.

    The join compares the STRING (``lexical``) — the same rule discovery applies —
    so ``"日本"@ja``, ``"日本"`` and ``"42"^^xsd:integer`` vs ``"42"`` each count as
    one value. Pass 2 re-reads the store with ``VALUES``, which matches TERMS, not
    strings: it must ask for the term as stored, or a tagged/typed value that pass 1
    counted as shared comes back with no entities (and the build says 0 shared).
    """

    lexical: str
    lang: str | None = None
    datatype: str | None = None

    def sparql(self) -> str | None:
        """The term as a SPARQL literal, or None when it cannot be written safely."""
        body = f'"{_sparql_str(self.lexical)}"'
        if self.lang:
            if not _writable(self.lang, _LANGTAG_RE):
                return None
            return f"{body}@{self.lang}"
        if self.datatype:
            if not _writable(self.datatype, _IRI_RE):
                return None
            return f"{body}^^<{self.datatype}>"
        return body


def _writable(s: str, pattern: re.Pattern[str]) -> bool:
    """``s`` matches ``pattern`` as a WHOLE (``$`` alone would let a trailing newline
    through) and carries no control character — the only shapes a tag / datatype IRI
    may take before they are written into a query unquoted."""
    return bool(pattern.fullmatch(s)) and not any(ord(c) < 0x20 or c == "\x7f" for c in s)


def _literal_term(binding: dict) -> _LiteralTerm | None:
    # Discovery reads literals only (``FILTER(isLiteral(?v))``); a non-literal value
    # (an IRI, a blank node) is never a join value here either.
    if binding.get("type") not in ("literal", "typed-literal") or "value" not in binding:
        return None
    lang = binding.get("xml:lang") or None
    datatype = binding.get("datatype") or None
    if datatype == _XSD_STRING:
        datatype = None  # a simple literal (RDF 1.1); never written back typed
    return _LiteralTerm(lexical=binding["value"], lang=lang, datatype=datatype)


def _literal_terms(rows: list[dict], var: str) -> list[_LiteralTerm]:
    out: list[_LiteralTerm] = []
    for b in rows:
        t = _literal_term(b.get(var, {}))
        if t is not None:
            out.append(t)
    return out


async def _select_bindings(client, query: str) -> list[dict]:
    data = await client.sparql_select(query)
    results = data.get("results", {}) if isinstance(data, dict) else {}
    return results.get("bindings", []) if isinstance(results, dict) else []


def _kind_scope(subject_class: str | None) -> str:
    """The triple pattern that pins ``?e`` to one kind, or nothing (any subject)."""
    return f"?e a <{subject_class}> . " if subject_class else ""


async def _distinct_terms(
    client, graph: str, predicate: str, subject_class: str | None = None
) -> list[_LiteralTerm]:
    """Pass 1: every distinct raw value of ``?e <predicate> ?v`` in ``graph`` (bounded
    by the number of distinct values, not entities), for entities of ``subject_class``
    when given. Each comes back as the TERM the store holds (see :class:`_LiteralTerm`)
    so pass 2 can ask for exactly it."""
    rows = await _select_bindings(
        client,
        f"SELECT DISTINCT ?v WHERE {{ GRAPH <{graph}> {{ "
        f"{_kind_scope(subject_class)}?e <{predicate}> ?v FILTER(isLiteral(?v)) }} }}",
    )
    return _literal_terms(rows, "v")


async def _entities_for_terms(
    client,
    graph: str,
    predicate: str,
    terms: list[_LiteralTerm],
    subject_class: str | None = None,
) -> list[tuple[str, str]]:
    """Pass 2: ``(entity, raw)`` pairs whose value is one of ``terms`` — bounded to
    the SHARED set, so the read is O(#shared-entities), not O(#entities).

    ``VALUES`` matches terms, so the terms are written back exactly as pass 1 read them
    (tag / datatype included). The result is de-duplicated per ``(entity, string)``:
    the same string held under two terms by one entity (``"日本"@ja`` and ``"日本"``)
    is one observation, never two links.
    """
    written: dict[str, None] = {}
    for t in terms:
        sparql = t.sparql()
        if sparql is None:
            logger.warning("crosswalk pass 2 skipped a literal it cannot write back: %r", t)
            continue
        written.setdefault(sparql, None)
    if not written:
        return []
    rows = await _select_bindings(
        client,
        f"SELECT ?e ?v WHERE {{ GRAPH <{graph}> {{ "
        f"{_kind_scope(subject_class)}?e <{predicate}> ?v }} "
        f"VALUES ?v {{ {' '.join(written)} }} }}",
    )
    seen: set[tuple[str, str]] = set()
    out: list[tuple[str, str]] = []
    for b in rows:
        e = b.get("e", {})
        v = b.get("v", {})
        if e.get("type") != "uri" or "value" not in v:
            continue
        pair = (e["value"], v["value"])
        if pair in seen:
            continue
        seen.add(pair)
        out.append(pair)
    return out


# Max tuples kept per entity in a compound gather — bounds the cross-product explosion
# when several parts are multi-valued. Trimming is logged, never silent.
_COMPOUND_TUPLE_CAP = 256


async def _entity_tuples(
    client, graph: str, predicates: tuple[str, ...], subject_class: str | None = None
) -> list[tuple[str, tuple[str, ...]]]:
    """Compound gather (crosswalk-compound-keys.md): ``(entity, raw_tuple)`` for entities
    that have a value for EVERY part predicate — an inner join over the part predicates,
    so an entity missing any part never enters (no half-join). Multi-valued parts produce
    the cross product (SPARQL natural join); per-entity tuples are capped (logged).

    Parts compare as strings, like the single-key passes: the same strings held under two
    terms (a language tag, a datatype) by one entity are ONE tuple, never two links."""
    sel = " ".join(f"?v{i}" for i in range(len(predicates)))
    where = _kind_scope(subject_class) + " ".join(
        f"?e <{p}> ?v{i} ." for i, p in enumerate(predicates)
    )
    rows = await _select_bindings(
        client, f"SELECT ?e {sel} WHERE {{ GRAPH <{graph}> {{ {where} }} }}"
    )
    per_entity: dict[str, list[tuple[str, ...]]] = {}
    seen: set[tuple[str, tuple[str, ...]]] = set()
    capped = 0
    for b in rows:
        e = b.get("e", {})
        if e.get("type") != "uri":
            continue
        cells = [b.get(f"v{i}") for i in range(len(predicates))]
        if any(c is None or "value" not in c for c in cells):
            continue  # a part is unbound -> not a complete tuple
        raw_tuple = tuple(c["value"] for c in cells)
        if (e["value"], raw_tuple) in seen:
            continue  # the same strings under other terms -> already one tuple
        seen.add((e["value"], raw_tuple))
        bucket = per_entity.setdefault(e["value"], [])
        if len(bucket) >= _COMPOUND_TUPLE_CAP:
            capped += 1
            continue
        bucket.append(raw_tuple)
    if capped:
        logger.warning(
            "crosswalk compound gather trimmed %d tuple(s) over the %d/entity cap in %s",
            capped,
            _COMPOUND_TUPLE_CAP,
            graph,
        )
    return [(e, t) for e, ts in per_entity.items() for t in ts]


def _norm_tuple(part_norms: list, raw_tuple: tuple[str, ...]) -> tuple[str, ...]:
    """Apply each part's normalizer to its raw value -> the normalized tuple key."""
    return tuple(part_norms[i](raw_tuple[i]) for i in range(len(part_norms)))


# ---------------------------------------------------------------------------
# Build / remove
# ---------------------------------------------------------------------------


async def build_hub(
    client,
    config: RuntimeCrosswalkConfig,
    *,
    built_at: str,
    perspective_id: str = DEFAULT_PERSPECTIVE_ID,
    concept_labels: Mapping[str, str] | None = None,
    ticket: _rt.RecordTicket,
) -> BuildOutcome:
    """Rebuild ONE crosswalk perspective from the live store (read FROM the promoted
    canonical graphs, write the perspective's graph + control flag). Idempotent (drop +
    replace).

    ``ticket`` (必須) — 記録の札。旗は版の事実ではないので、置かれているかの写しには入らない。

    ``perspective_id`` selects which perspective (its own graph) to (re)build — the
    default is the legacy ``composition`` perspective. ``client`` is an
    :class:`asterism.oxigraph_client.OxigraphClient`. The read is bounded to shared
    values; normalization happens in Python via the concept's named normalizer.

    ``concept_labels`` (契約メモ contract_b2_hub_names.md B2-3): concept name →
    human-readable display name, forwarded as-is to :func:`asterism.crosswalk.
    build_turtle` — see there for the fallback when absent/empty.
    """
    ticket = _rt.require_ticket(ticket, "build_hub")
    hub_graph = crosswalk_graph_iri(perspective_id)
    activity_iri = perspective_activity_iri(perspective_id)
    promoted = set(await substrate.canonical_graphs(client))
    observations: dict[tuple[str, str], list[tuple[str, str]]] = {}
    used_rules: dict[str, list[Rule]] = {}
    used: list[dict] = []
    skipped: list[dict] = []
    seen_used: set[str] = set()

    for concept in config.concepts:
        # Resolve each participant to its EXACT promoted live graph (skip if not
        # citable — draft / retracted / absent never enters the hub).
        live: dict[str, str] = {}
        for p in concept.participants:
            key_graph = substrate.canonical_graph_iri(p.dataset_id)
            live_graph = await substrate.live_graph_of(client, key_graph) or key_graph
            if live_graph not in promoted:
                skipped.append(
                    {
                        "dataset_id": p.dataset_id,
                        "label": p.label,
                        "concept": concept.name,
                        "reason": "not promoted (excluded from the citable FROM-merge)",
                    }
                )
                continue
            live[p.label] = live_graph
            used_rules.setdefault(concept.name, []).append(Rule(p.label, p.predicate))
            if p.dataset_id not in seen_used:
                seen_used.add(p.dataset_id)
                used.append({"dataset_id": p.dataset_id, "label": p.label})

        active = [p for p in concept.participants if p.label in live]
        if len(active) < config.min_datasets:
            continue  # nothing can be shared by >= min_datasets participants

        if concept.key_parts:
            # COMPOUND key: gather per-entity TUPLES (one value per part) and bucket by
            # the normalized tuple — two entities coincide iff every part matches.
            part_norms = [
                resolve_normalizer(kp.normalizer, kp.normalizer_recipe) for kp in concept.key_parts
            ]
            rows_by_label: dict[str, list[tuple[str, tuple[str, ...]]]] = {}
            key_sets_t: list[set[tuple[str, ...]]] = []
            for p in active:
                rows = await _entity_tuples(
                    client, live[p.label], p.predicates, subject_class=p.subject_class
                )
                rows_by_label[p.label] = rows
                key_sets_t.append({_norm_tuple(part_norms, rt) for _, rt in rows})
            shared_t = shared_keys(key_sets_t, min_datasets=config.min_datasets)
            if not shared_t:
                continue
            for p in active:
                observations[(concept.name, p.label)] = [
                    (e, rt)
                    for e, rt in rows_by_label[p.label]
                    if _norm_tuple(part_norms, rt) in shared_t
                ]
            continue

        normalize = resolve_normalizer(concept.normalizer, concept.normalizer_recipe)
        # Pass 1: distinct raw values per participant -> the shared normalized keys.
        # The key is made from the STRING of each term (a language tag or a datatype
        # never separates two values that read the same — the rule discovery counts
        # ``matched`` by), so what discovery promised is what the build produces.
        per_label_terms: dict[str, list[_LiteralTerm]] = {}
        key_sets: list[set[str]] = []
        for p in active:
            terms = await _distinct_terms(
                client, live[p.label], p.predicate, subject_class=p.subject_class
            )
            per_label_terms[p.label] = terms
            key_sets.append({normalize(t.lexical) for t in terms})
        shared = shared_keys(key_sets, min_datasets=config.min_datasets)
        if not shared:
            continue

        # Pass 2: bounded read of (entity, raw) for the terms whose key is shared.
        for p in active:
            shared_terms = [t for t in per_label_terms[p.label] if normalize(t.lexical) in shared]
            observations[(concept.name, p.label)] = await _entities_for_terms(
                client, live[p.label], p.predicate, shared_terms, subject_class=p.subject_class
            )

    # Delegate Turtle construction to the tested pure library (multi-concept,
    # per-link provenance). Only concepts with >= min_datasets used participants
    # are passed (so build provenance reflects what actually entered the hub).
    lib_concepts = tuple(
        Concept(
            name=c.name,
            class_iri=c.class_iri,
            link_predicate=c.link_predicate,
            normalizer=c.normalizer,
            normalizer_recipe=c.normalizer_recipe,
            rules=tuple(used_rules.get(c.name, ())),
            key_parts=tuple(
                KeyPart(kp.name, kp.normalizer, kp.normalizer_recipe) for kp in c.key_parts
            ),
        )
        for c in config.concepts
        if used_rules.get(c.name)
    )
    result = build_turtle(
        CrosswalkConfig(lib_concepts, min_datasets=config.min_datasets),
        observations,
        activity_iri=activity_iri,
        built_at=built_at,
        concept_labels=concept_labels,
    )
    triple_count = _count_triples(result.turtle)

    # Write: replace the perspective's graph (idempotent), flag it promoted so the
    # FROM-merge unions it. drop_graph is safe here — the hub is small (bounded to shared).
    await substrate.drop_graph(client, hub_graph)
    await client.post_turtle_bytes(result.turtle.encode("utf-8"), graph_iri=hub_graph)
    await substrate.mark_graph_promoted(client, hub_graph, ticket=ticket)
    ticket.touch(outer_marks.MIRROR_HUB)  # 外側のハブも作り直す（札を閉じるとき）

    return BuildOutcome(
        built_at=built_at,
        hub_graph=hub_graph,
        triple_count=triple_count,
        shared=result.shared,
        links=result.links,
        participants_used=used,
        participants_skipped=skipped,
    )


async def remove_hub(client, perspective_id: str = DEFAULT_PERSPECTIVE_ID) -> None:
    """Tear down a perspective: drop its graph and clear its control ``promoted`` flag."""
    hub_graph = crosswalk_graph_iri(perspective_id)
    mirror = outer_marks.mirror_of(client)

    async def _inner() -> None:
        await substrate.drop_graph(client, hub_graph)
        await client.sparql_update(
            f"DELETE WHERE {{ GRAPH <{substrate.CONTROL_GRAPH_IRI}> {{ "
            f"<{hub_graph}> <{substrate.STATUS_PREDICATE}> ?o }} }}"
        )

    if mirror is not None:
        # 外す向き: 外側のハブを先に外す（外せなければ操作も失敗）。引けなくなる ID の回を
        # 内側の正を書くまで書きかけで置く
        async with mirror.detaching(
            f"DELETE WHERE {{ GRAPH <{substrate.CONTROL_GRAPH_IRI}> {{ <{hub_graph}> ?p ?o }} }} ; "
            f"DROP SILENT GRAPH <{hub_graph}>",
            [hub_graph],
        ):
            await _inner()
    else:
        await _inner()
    await outer_marks.after_write(client, [hub_graph])


# ---------------------------------------------------------------------------
# Schema alignment between perspectives (multi-perspective ADR §Phase 2)
# ---------------------------------------------------------------------------
# Perspectives are kept DISTINCT; they are connected LATER by ADDITIVELY asserting a
# schema relationship between their concept terms (classes / link predicates), stored
# in a dedicated, promoted alignment graph the FROM-merge unions. The relation comes
# from a CLOSED, vetted set (no arbitrary predicate) and every assertion is a dated,
# reversible, citable claim. Oxigraph does no OWL reasoning, so an alignment does NOT
# auto-rewrite queries — it is a human-vetted, queryable FACT that a tool can follow
# (consistent with the deterministic / citable product direction).

#: 自前の関係の述語の名前空間（関係の述語だけ・利用者裁定 2026-11-17）。
REL = relation_catalog.REL_NS

ALIGNMENT_GRAPH = substrate.ALIGNMENT_GRAPH
_ALIGN_RESOURCE = "https://kumagallium.github.io/asterism/crosswalk/resource/alignment/"
_PROV = "http://www.w3.org/ns/prov#"
_XSD = "http://www.w3.org/2001/XMLSchema#"

# Closed set of schema-level relations a human may assert between perspective terms.
#
# `hasQuantityKind` is the odd one out and deliberately so. A QUDT QuantityKind
# (quantitykind:Temperature) is an INDIVIDUAL, not a class or a property, so none of the
# owl:/rdfs: relations above can carry "this column measures temperature" — asserting
# `owl:equivalentProperty` between a property and an individual would be plainly wrong.
# QUDT's own predicate says exactly the intended thing, and putting it on the property
# (rather than on each value, which is where QUDT itself uses it) is a deliberate trade:
# the alternative is a qudt:QuantityValue node per measurement, which the additive
# unit decision (external-standard-alignment.md §9) already ruled out. The reading is
# "the values this predicate carries are of this quantity kind" — enough for a tool to
# ask "who else measured thermal conductivity?" across datasets, which is the question
# the grounding exists to answer.
#: 値は目録（:mod:`asterism.relation_catalog`）から導く。
ALIGN_RELATIONS: dict[str, str] = relation_catalog.align_relations()


def _sync_align_relations() -> None:
    """足した関係が入れ替わったら、同じ dict を作り直す（``from … import ALIGN_RELATIONS`` で
    束ねた読み手にも届くように、実体は入れ替えず中身だけ）。"""
    new = relation_catalog.align_relations()
    for key in [k for k in ALIGN_RELATIONS if k not in new]:
        del ALIGN_RELATIONS[key]  # 差分で足す・消す（空の辞書が見える窓を作らない）
    ALIGN_RELATIONS.update(new)


relation_catalog.on_change(_sync_align_relations)

#: 人が確定する「知識の関係」。データの宣言（``wired.json``）には数えず、``knowledge.json``
#: に数える（孤立の定義の改訂・利用者裁定 2026-10-20）。
KNOWLEDGE_RELATIONS: tuple[str, ...] = relation_catalog.knowledge_relations()

#: 向きの無い関係。A→B と B→A は同じ 1 本（:func:`canonical_ends` が IRI の文字列順に並べる）。
SYMMETRIC_RELATIONS = relation_catalog.symmetric_predicates()

#: 自分自身に結ぶのを拒む関係（実験の記録の 6 つ）。
NO_SELF_RELATIONS = relation_catalog.no_self_predicates()

#: 語（種類）に付ける役割の札の閉じた値。
ROLES = ("material", "method", "concept", "other")
ROLES_JA = {"material": "材料", "method": "手法", "concept": "概念", "other": "そのほか"}
#: 確定側の関係名 → ``(from の許す役割, to の許す役割)``。表に無い関係（既存の 9 つ）は検査しない。
ROLE_RULES: Mapping[str, tuple[frozenset[str], frozenset[str]]] = relation_catalog.LiveMap(
    relation_catalog.role_rules
)

#: 自前の述語の記録（ADR relations-for-experiments.md §3）。自前にするのは、標準を探して
#: 無かったものだけ。``searched`` = 探した語彙（ラベル・定義とも該当なし）、``date`` = 探した日。
#: 後で標準が見つかれば ``owl:equivalentProperty`` で結ぶ（IRI は変えない）。
OWN_RELATIONS: Mapping[str, dict] = relation_catalog.LiveMap(relation_catalog.own_relations)


def canonical_ends(relation: str, source: str, target: str) -> tuple[str, str]:
    """向きの無い関係（:data:`SYMMETRIC_RELATIONS`）は IRI の文字列順に並べ替える。
    それ以外はそのまま返す。"""
    if relation in relation_catalog.symmetric_predicates() and target < source:
        return target, source
    return source, target


def check_roles(relation: str, from_role: str | None, to_role: str | None) -> None:
    """役割の札が合わなければ ``ValueError``。札の無い端（``None``）と、表で「—」の端は検査しない。
    :data:`ROLE_RULES` に無い関係は何もしない。"""
    rule = relation_catalog.role_rules().get(relation)
    if rule is None:
        return
    for end, role, allowed in (("from", from_role, rule[0]), ("to", to_role, rule[1])):
        if role is not None and allowed and role not in allowed:
            raise ValueError(f"role mismatch: {relation} cannot join a {role} ({end})")

# An absolute IRI safe to inject into a SPARQL ``<...>`` (scheme + no delimiters).
_IRI_RE = re.compile(r'^[a-z][a-z0-9+.\-]*://[^\s<>"{}|\\^`]+$', re.IGNORECASE)


def _check_iri(iri: str) -> None:
    if not _IRI_RE.match(iri):
        raise ValueError(f"not an absolute IRI: {iri!r}")


def _alignment_iri(source: str, relation: str, target: str) -> str:
    import hashlib

    source, target = canonical_ends(relation, source, target)
    h = hashlib.sha1(f"{source}|{relation}|{target}".encode()).hexdigest()[:16]
    return f"{_ALIGN_RESOURCE}{h}"


#: 循環を拒む述語（上へ辿って自分に戻る線）。``lowers`` / ``raises`` / ``affects`` は含めない —
#: フィードバック（A が B を下げ、B が A を下げる）は正当なので循環を許す。
_SUBSUMPTION = relation_catalog.subsumption_predicates()
_RDFS_NS = "http://www.w3.org/2000/01/rdf-schema#"
_RDF_NS = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"

#: 来歴の ``drafted_by`` の閉じた値（``machine`` = 公開のあとの名前の完全一致を機械が計算した
#: 候補を、人が「まとめて確定」したもの。AI は呼んでいない）。``reason`` / ``batch`` の長さの上限。
DRAFTED_BY = ("ai", "human", "machine")
REASON_MAX = 200
BATCH_MAX = 100

ALIGN_SCOPES = ("perspective", "standard", "shared", "dataset")


async def _endpoint_context(client) -> tuple[dict[str, str], set[str], list[str]]:
    """What :func:`shared_vocab.classify_endpoint` needs, read once from the store:
    the datasets' ontology terms, the minted shared terms, the known standards.
    (``shared_vocab`` imports this module, so it is imported lazily here.)"""
    from asterism import shared_vocab

    return (
        await shared_vocab.ontology_terms(client),
        set(await shared_vocab.minted_iris(client)),
        shared_vocab.known_namespaces(),
    )


def _kind_of(iri: str, ctx: tuple[dict[str, str], set[str], list[str]]) -> tuple[str, str | None]:
    from asterism import shared_vocab

    ontology, shared, namespaces = ctx
    return shared_vocab.classify_endpoint(
        iri, ontology_terms=ontology, shared_iris=shared, known_namespaces=namespaces
    )


async def _declared_shapes(client, iris: list[str]) -> dict[str, set[str]]:
    """``{iri: {"class", "property"}}`` as DECLARED in a dataset's ontology graph or
    the shared-vocab graph. An IRI declared nowhere is absent (kind undecidable)."""
    from asterism import shared_vocab

    safe = sorted({i for i in iris if _IRI_RE.match(i)})
    if not safe:
        return {}
    values = " ".join(f"<{i}>" for i in safe)
    q = (
        "SELECT DISTINCT ?s ?t WHERE { GRAPH ?g { ?s a ?t } "
        f"VALUES ?s {{ {values} }} "
        f"VALUES ?t {{ <{_RDFS_NS}Class> <{_RDF_NS}Property> }} "
        f"FILTER(?g = <{shared_vocab.SHARED_VOCAB_GRAPH}> || "
        f'STRSTARTS(STR(?g), "{substrate.ONTOLOGY_GRAPH_BASE}")) }}'
    )
    out: dict[str, set[str]] = {}
    for b in await _select_bindings(client, q):
        shape = "class" if b["t"]["value"] == f"{_RDFS_NS}Class" else "property"
        out.setdefault(b["s"]["value"], set()).add(shape)
    return out


#: 述語ごとの「端の許す種別」``(from, to)``。端の宣言が決まるとき（データセットの ontology
#: graph か共有語彙 graph に ``rdfs:Class`` / ``rdf:Property`` として宣言があるとき）だけ検査し、
#: 宣言が無い端・両方で宣言された端は通す。``isPartOf`` は表に加えて「両端が同じ種別」
#: （:data:`SAME_SHAPE_RELATIONS`）も求める。``hasQuantityKind`` の to は QUDT の量の種類
#: （個体）なので検査しない。
#: 並びは従来の公開名と同じ（目録の並びとは違う）。
_SHAPES_ORDER = (
    "subClassOf",
    "equivalentClass",
    "subPropertyOf",
    "equivalentProperty",
    "hasQuantityKind",
    "isPartOf",
    "lowers",
    "raises",
    "affects",
    "makes",
    "measuresProperty",
    "measuresMaterial",
    "becomes",
    "competesWith",
    "hasProperty",
)
RELATION_SHAPES = relation_catalog.LiveMap(
    lambda: relation_catalog.relation_shapes(order=_SHAPES_ORDER)
)
SAME_SHAPE_RELATIONS = relation_catalog.same_shape_predicates()
assert set(RELATION_SHAPES) == set(ALIGN_RELATIONS)  # 述語を足したら表も足す


def _check_same_shape(relation: str, source: str, target: str, shapes: dict[str, set[str]]) -> None:
    """Refuse a line whose ends do not fit :data:`RELATION_SHAPES`, as far as decidable.

    An end whose declared shapes (``shapes``) have NO overlap with what the relation
    allows is refused; an end declared as both, or nowhere, passes (undecidable).
    ``isPartOf`` additionally refuses a class joined to a property when both ends are
    declared."""
    allowed_from, allowed_to = relation_catalog.relation_shapes()[relation]
    for iri, allowed in ((source, allowed_from), (target, allowed_to)):
        declared = shapes.get(iri)
        if allowed and declared and not (declared & allowed):
            kind = "/".join(sorted(declared))
            raise ValueError(f"kind mismatch: {relation} cannot join {iri} (a {kind})")
    if relation in relation_catalog.same_shape_predicates():
        s_decl, t_decl = shapes.get(source), shapes.get(target)
        if s_decl and t_decl and not (s_decl & t_decl):
            raise ValueError(f"kind mismatch: {relation} joins a class to a property")


async def _declared_roles(client, iris: list[str]) -> dict[str, str]:
    """``{iri: role}`` — 共有語彙 graph の ``xw:role``（札のある語だけ）。"""
    from asterism import shared_vocab

    safe = sorted({i for i in iris if _IRI_RE.match(i)})
    if not safe:
        return {}
    values = " ".join(f"<{i}>" for i in safe)
    q = (
        f"SELECT ?s ?r WHERE {{ GRAPH <{shared_vocab.SHARED_VOCAB_GRAPH}> "
        f"{{ ?s <{XW}role> ?r }} VALUES ?s {{ {values} }} }}"
    )
    out: dict[str, str] = {}
    for b in await _select_bindings(client, q):
        if b["r"]["value"] in ROLES:
            out[b["s"]["value"]] = b["r"]["value"]
    return out


async def _upper_path_reaches(client, relation: str, start: str, goal: str) -> bool:
    """``start`` reaches ``goal`` going UP over the alignment lines alone: ⊑ / ≡ for
    ``subClassOf`` / ``subPropertyOf``, ``isPartOf`` hops alone for ``isPartOf``."""
    from asterism import shared_vocab

    if relation == "isPartOf":
        path = shared_vocab.PART_OF_PATH
    elif relation == "subClassOf":
        path = shared_vocab.UPPER_PATH_CLASS
    else:
        path = shared_vocab.UPPER_PATH_PROPERTY
    data = await client.sparql_select(
        f"ASK {{ GRAPH <{ALIGNMENT_GRAPH}> {{ <{start}> {path} <{goal}> }} }}"
    )
    return bool(data.get("boolean")) if isinstance(data, dict) else False


async def assert_alignment(
    client,
    source: str,
    target: str,
    relation: str,
    *,
    at: str,
    from_perspective: str = "",
    to_perspective: str = "",
    cq: str | None = None,
    drafted_by: str = "human",
    batch: str | None = None,
    reason: str | None = None,
    evidence: list[str] | None = None,
    ticket: _rt.RecordTicket,
) -> dict:
    """Assert a schema relationship (``relation`` from :data:`ALIGN_RELATIONS`) between
    two terms (``source`` -> ``target``, both absolute IRIs). Additive, idempotent
    (deterministic alignment node), reversible. Records a dated provenance node so it
    can be listed + removed. Raises ``ValueError`` on:

    - a bad relation / IRI;
    - ``"unminted shared term"`` — an end is in the ``sv:`` namespace but was never
      minted;
    - ``"kind mismatch"`` — the ends do not fit :data:`RELATION_SHAPES` (as far as decidable);
    - ``"self relation"`` — :data:`NO_SELF_RELATIONS` の関係で両端が同じ;
    - ``"role mismatch"`` — :data:`ROLE_RULES` の関係で、語の役割の札が合わない（札の無い端は通す）;
    - ``"cycle"`` — ``subClassOf`` / ``subPropertyOf`` / ``isPartOf`` whose target already
      reaches the source going up (``≡`` included for the first two), or a term under
      itself. ``lowers`` / ``raises`` / ``affects`` allow cycles (feedback is legitimate).

    The provenance node also records what each end was at assertion time
    (``xw:alignSourceKind`` / ``alignTargetKind``, plus ``…Dataset`` for a dataset
    end) and the optional competency question the line answers (``xw:answersCq``).

    Who decided it, in which batch, and why (design.md §15.2 来歴): ``drafted_by``
    (``"ai"`` = an AI draft a person confirmed, ``"machine"`` = a deterministic exact-name
    candidate a person confirmed, ``"human"``) is always written as
    ``xw:draftedBy``; ``batch`` (the id of the "decide these together" operation) as
    ``xw:batch``; ``reason`` (one line, at most :data:`REASON_MAX` characters, line breaks
    folded to spaces) as ``xw:reason``. The date is ``prov:endedAtTime`` (``at``).

    ``evidence`` (12b) = absolute IRIs of the sentences (``doco:Sentence``) the line was read from;
    each is written on the provenance node as ``prov:wasDerivedFrom`` (a paper's quoted
    sentence, drawn from the store by the machine — never a string the model wrote).

    ``ticket`` (必須) — 記録の札。何も書く前に確かめ、置いた事実を札に知らせる。"""
    ticket = _rt.require_ticket(ticket, "assert_alignment")
    if relation not in relation_catalog.align_relations():
        names = sorted(relation_catalog.align_relations())
        raise ValueError(f"relation must be one of {names}, got {relation!r}")
    if relation not in relation_catalog.assignable_predicates():
        raise ValueError(f"retired relation: {relation}")  # やめた関係は新しく置かない
    source, target = canonical_ends(relation, source, target)
    if drafted_by not in DRAFTED_BY:
        raise ValueError(f"drafted_by must be one of {DRAFTED_BY}, got {drafted_by!r}")
    batch_text = (batch or "").strip()
    if len(batch_text) > BATCH_MAX or any(ord(c) < 32 for c in batch_text):
        raise ValueError(f"batch must be a single line of at most {BATCH_MAX} characters")
    reason_text = " ".join((reason or "").split())
    if len(reason_text) > REASON_MAX:
        raise ValueError(f"reason must be at most {REASON_MAX} characters")
    _check_iri(source)
    _check_iri(target)
    evidence_iris = list(dict.fromkeys(evidence or []))
    for e in evidence_iris:
        _check_iri(e)
    ctx = await _endpoint_context(client)
    s_kind, s_dataset = _kind_of(source, ctx)
    t_kind, t_dataset = _kind_of(target, ctx)
    if "shared_unminted" in (s_kind, t_kind):
        raise ValueError("unminted shared term")
    if relation in relation_catalog.no_self_predicates() and source == target:
        raise ValueError("self relation")
    _check_same_shape(relation, source, target, await _declared_shapes(client, [source, target]))
    if relation in relation_catalog.role_rules():
        roles = await _declared_roles(client, [source, target])
        check_roles(relation, roles.get(source), roles.get(target))
    if relation in relation_catalog.subsumption_predicates() and (
        source == target or await _upper_path_reaches(client, relation, target, source)
    ):
        raise ValueError("cycle")
    rel_iri = relation_catalog.align_relations()[relation]
    align_iri = _alignment_iri(source, relation, target)
    extra = f'<{XW}alignSourceKind> "{s_kind}" ; <{XW}alignTargetKind> "{t_kind}" ; '
    if s_dataset:
        extra += f'<{XW}alignSourceDataset> "{_sparql_str(s_dataset)}" ; '
    if t_dataset:
        extra += f'<{XW}alignTargetDataset> "{_sparql_str(t_dataset)}" ; '
    cq_text = (cq or "").strip()
    if cq_text:
        extra += f'<{XW}answersCq> "{_sparql_str(cq_text)}" ; '
    extra += f'<{XW}draftedBy> "{drafted_by}" ; '
    if batch_text:
        extra += f'<{XW}batch> "{_sparql_str(batch_text)}" ; '
    if reason_text:
        extra += f'<{XW}reason> "{_sparql_str(reason_text)}" ; '
    for e in evidence_iris:
        extra += f"<{_PROV}wasDerivedFrom> <{e}> ; "
    ticket.touch(_rt.KIND_LINES)  # 最初の書き込みの前に（書いたあとの更新が落ちても写しが拾う）
    await outer_marks.write_update(
        client,
        # 来歴は作り直すが、既にある根拠の文（別の論文が束ねたもの）は残す（13a）
        f"DELETE {{ GRAPH <{ALIGNMENT_GRAPH}> {{ <{align_iri}> ?p ?o }} }} "
        f"WHERE {{ GRAPH <{ALIGNMENT_GRAPH}> {{ <{align_iri}> ?p ?o }} "
        f"FILTER(?p != <{_PROV}wasDerivedFrom>) }} ;"
        f"INSERT DATA {{ GRAPH <{ALIGNMENT_GRAPH}> {{ "
        f"<{source}> <{rel_iri}> <{target}> . "
        f"<{align_iri}> a <{XW}Alignment> ; "
        f"<{XW}alignSource> <{source}> ; <{XW}alignTarget> <{target}> ; "
        f'<{XW}alignRelation> "{relation}" ; '
        f"{extra}"
        f'<{XW}fromPerspective> "{_sparql_str(from_perspective)}" ; '
        f'<{XW}toPerspective> "{_sparql_str(to_perspective)}" ; '
        f'<{_PROV}endedAtTime> "{at}"^^<{_XSD}dateTime> }} }}',
        [ALIGNMENT_GRAPH],
    )
    await substrate.mark_graph_promoted(client, ALIGNMENT_GRAPH, ticket=ticket)
    ticket.note_placed(_rt.line_fact(source, relation, target), reason_text)
    return {
        "alignment_iri": align_iri,
        "source": source,
        "target": target,
        "relation": relation,
        "relation_iri": rel_iri,
        "from_perspective": from_perspective,
        "to_perspective": to_perspective,
        "source_kind": s_kind,
        "target_kind": t_kind,
        "source_dataset": s_dataset,
        "target_dataset": t_dataset,
        "cq": cq_text or None,
        "drafted_by": drafted_by,
        "batch": batch_text or None,
        "reason": reason_text or None,
        "at": at,
    }


def _perspective_terms(registry_root: Path | str) -> set[str]:
    """Every concept class + link predicate of the perspectives that load — the terms
    a person can actually align on the perspective screen."""
    terms: set[str] = set()
    for meta in list_perspectives(registry_root):
        pid = str(meta.get("crosswalk_perspective_id") or DEFAULT_PERSPECTIVE_ID)
        try:
            config = load_config(registry_root, pid)
        except (OSError, ValueError, yaml.YAMLError):
            continue
        if config is None:
            continue
        for concept in config.concepts:
            terms.add(concept.class_iri)
            terms.add(concept.link_predicate)
    return terms


async def alignment_exists(client, source: str, relation: str, target: str) -> bool:
    """その線（端点は呼び手が並べ済み）が、線のグラフに今あるか。読むだけ。"""
    from asterism import shared_vocab

    pred = relation_catalog.align_relations().get(relation)
    if not pred:
        return False
    return await shared_vocab._ask(
        client, f"ASK {{ GRAPH <{ALIGNMENT_GRAPH}> {{ <{source}> <{pred}> <{target}> }} }}"
    )


async def list_alignments(
    client,
    *,
    scope: str | None = None,
    registry_root: Path | str | None = None,
) -> list[dict]:
    """Every asserted schema alignment (oldest first).

    Each row also carries ``source_kind`` / ``target_kind`` / ``source_dataset`` /
    ``target_dataset`` / ``cq`` / ``broken``, computed AT READ TIME so older rows get
    them too, and the provenance ``drafted_by`` (``human`` when none was recorded) /
    ``batch`` / ``reason``. ``broken`` = an end recorded as ``dataset`` / ``shared`` at assertion
    can no longer be classified (its ontology or term is gone); rows with no record
    (written before kinds were recorded) are never broken.

    ``scope`` narrows the list (``None`` = everything, ``unknown`` ends included):

    - ``"perspective"`` — both ends are ``xw:`` perspective terms; with ``registry_root``
      INSTEAD both ends are terms (class_iri / link_predicate) of a perspective that
      loads, whatever their namespace (the screen's ``alignableIris``);
    - ``"standard"`` — the target is a standard;
    - ``"shared"`` — either end is a shared term;
    - ``"dataset"`` — either end is a dataset term and the target is not a standard.
    """
    if scope is not None and scope not in ALIGN_SCOPES:
        raise ValueError(f"scope must be one of {list(ALIGN_SCOPES)}, got {scope!r}")
    q = (
        f"SELECT ?a ?source ?target ?relation ?from ?to ?at ?sk ?tk ?cq "
        f"?drafter ?batch ?reason WHERE {{ "
        f"GRAPH <{ALIGNMENT_GRAPH}> {{ "
        f"?a a <{XW}Alignment> ; <{XW}alignSource> ?source ; <{XW}alignTarget> ?target ; "
        f"<{XW}alignRelation> ?relation . "
        f"OPTIONAL {{ ?a <{XW}fromPerspective> ?from }} "
        f"OPTIONAL {{ ?a <{XW}toPerspective> ?to }} "
        f"OPTIONAL {{ ?a <{_PROV}endedAtTime> ?at }} "
        f"OPTIONAL {{ ?a <{XW}alignSourceKind> ?sk }} "
        f"OPTIONAL {{ ?a <{XW}alignTargetKind> ?tk }} "
        f"OPTIONAL {{ ?a <{XW}answersCq> ?cq }} "
        f"OPTIONAL {{ ?a <{XW}draftedBy> ?drafter }} "
        f"OPTIONAL {{ ?a <{XW}batch> ?batch }} "
        f"OPTIONAL {{ ?a <{XW}reason> ?reason }} }} }} ORDER BY ?at"
    )
    bindings = await _select_bindings(client, q)
    ctx = await _endpoint_context(client)
    wanted = _perspective_terms(registry_root) if scope == "perspective" and registry_root else None
    # 根拠の文（12b）— 1 本の線に複数あり得るので別に引いて束ねる
    evidence: dict[str, list[str]] = {}
    for e in await _select_bindings(
        client,
        f"SELECT ?a ?e WHERE {{ GRAPH <{ALIGNMENT_GRAPH}> {{ "
        f"?a a <{XW}Alignment> ; <{_PROV}wasDerivedFrom> ?e }} }} ORDER BY ?e",
    ):
        evidence.setdefault(e["a"]["value"], []).append(e["e"]["value"])
    out: list[dict] = []
    for b in bindings:
        source, target = b["source"]["value"], b["target"]["value"]
        s_kind, s_dataset = _kind_of(source, ctx)
        t_kind, t_dataset = _kind_of(target, ctx)
        recorded = (b.get("sk", {}).get("value"), b.get("tk", {}).get("value"))
        broken = any(
            rec in ("dataset", "shared") and now in ("unknown", "shared_unminted")
            for rec, now in zip(recorded, (s_kind, t_kind), strict=True)
        )
        if scope == "perspective":
            if wanted is not None:
                # 読み込めた視点の語だけで絞る（xw: かどうかは見ない。画面の alignableIris と同じ）
                if not ({source, target} <= wanted):
                    continue
            elif (s_kind, t_kind) != ("perspective", "perspective"):
                continue
        elif scope == "standard":
            if t_kind != "standard":
                continue
        elif scope == "shared":
            if "shared" not in (s_kind, t_kind):
                continue
        elif scope == "dataset" and ("dataset" not in (s_kind, t_kind) or t_kind == "standard"):
            continue
        out.append(
            {
                "alignment_iri": b["a"]["value"],
                "source": source,
                "target": target,
                "relation": b["relation"]["value"],
                "from_perspective": b.get("from", {}).get("value", ""),
                "to_perspective": b.get("to", {}).get("value", ""),
                "at": b.get("at", {}).get("value", ""),
                "source_kind": s_kind,
                "target_kind": t_kind,
                "source_dataset": s_dataset,
                "target_dataset": t_dataset,
                "cq": b.get("cq", {}).get("value") or None,
                # 来歴（誰が・どのまとめで・なぜ）。書かれる前の線は human（人が置いた）
                "drafted_by": b.get("drafter", {}).get("value") or "human",
                "batch": b.get("batch", {}).get("value") or None,
                "reason": b.get("reason", {}).get("value") or None,
                "evidence": evidence.get(b["a"]["value"], []),
                "broken": broken,
            }
        )
    # 端の表示名（rdfs:label・日本語優先・無ければ IRI の末尾）。一覧が内部の IRI の末尾
    # （Record_50577d）を出すと、人には何の種類か読めなかった（実機 2026-10-09）。
    if out:
        from asterism import shared_vocab as _sv

        labels = await _sv._display_labels(
            client, [r["source"] for r in out] + [r["target"] for r in out]
        )
        for r in out:
            r["source_label"] = labels.get(r["source"]) or _local_name(r["source"])
            r["target_label"] = labels.get(r["target"]) or _local_name(r["target"])
    return out


async def remove_alignment(
    client, source: str, target: str, relation: str, *, ticket: _rt.RecordTicket
) -> None:
    """Withdraw a previously asserted alignment (the semantic triple + its provenance
    node). Reversible counterpart of :func:`assert_alignment`."""
    ticket = _rt.require_ticket(ticket, "remove_alignment")
    if relation not in relation_catalog.align_relations():
        names = sorted(relation_catalog.align_relations())
        raise ValueError(f"relation must be one of {names}, got {relation!r}")
    source, target = canonical_ends(relation, source, target)
    _check_iri(source)
    _check_iri(target)
    rel_iri = relation_catalog.align_relations()[relation]
    align_iri = _alignment_iri(source, relation, target)
    ticket.touch(_rt.KIND_LINES)  # 最初の書き込みの前に
    await outer_marks.write_update(
        client,
        f"DELETE DATA {{ GRAPH <{ALIGNMENT_GRAPH}> {{ <{source}> <{rel_iri}> <{target}> }} }} ;"
        f"DELETE WHERE {{ GRAPH <{ALIGNMENT_GRAPH}> {{ <{align_iri}> ?p ?o }} }}",
        [ALIGNMENT_GRAPH],
        outer_first=True,  # 外す向き: 外側が先。外せなければ操作も失敗
    )
    ticket.note_removed(_rt.line_fact(source, relation, target))


_EVIDENCE_IRI_RE = re.compile(r'https?://[^\s<>"{}|\\^`]+')


def _evidence_list(evidence: list[str]) -> list[str]:
    """根拠の文の IRI を検査して重複を除く（SPARQL に入れるのは検査済みの IRI だけ）。"""
    out: list[str] = []
    for e in evidence:
        if not isinstance(e, str) or not _EVIDENCE_IRI_RE.fullmatch(e):
            raise ValueError(f"not an evidence IRI: {e!r}")
        if e not in out:
            out.append(e)
    return out


async def add_evidence(
    client,
    source: str,
    target: str,
    relation: str,
    evidence: list[str],
    *,
    ticket: _rt.RecordTicket,
) -> int:
    """既にある線の来歴ノードに ``prov:wasDerivedFrom`` を **足すだけ**（13a）。
    ``draftedBy`` / ``batch`` / ``at`` / ``reason`` は変えない。既に付いている IRI は数えない。
    返り = 新しく付いた数。来歴ノードが無ければ 0（何も書かない）。"""
    ticket = _rt.require_ticket(ticket, "add_evidence")
    ticket.touch(_rt.KIND_LINES)
    if relation not in relation_catalog.align_relations():
        names = sorted(relation_catalog.align_relations())
        raise ValueError(f"relation must be one of {names}, got {relation!r}")
    source, target = canonical_ends(relation, source, target)
    _check_iri(source)
    _check_iri(target)
    wanted = _evidence_list(evidence)
    if not wanted:
        return 0
    align_iri = _alignment_iri(source, relation, target)
    res = await client.sparql_select(
        f"SELECT ?e WHERE {{ GRAPH <{ALIGNMENT_GRAPH}> {{ <{align_iri}> a <{XW}Alignment> . "
        f"OPTIONAL {{ <{align_iri}> <{_PROV}wasDerivedFrom> ?e }} }} }}"
    )
    rows = res.get("results", {}).get("bindings", []) if isinstance(res, dict) else []
    if not rows:
        return 0
    have = {b["e"]["value"] for b in rows if "e" in b}
    fresh = [e for e in wanted if e not in have]
    if not fresh:
        return 0
    triples = " ".join(f"<{align_iri}> <{_PROV}wasDerivedFrom> <{e}> ." for e in fresh)
    await outer_marks.write_update(
        client,
        f"INSERT DATA {{ GRAPH <{ALIGNMENT_GRAPH}> {{ {triples} }} }}",
        [ALIGNMENT_GRAPH],
    )  # 純粋な足す更新: 外側が先にしない（内側のあとの合わせで届く）
    return len(fresh)


async def remove_evidence(
    client,
    source: str,
    target: str,
    relation: str,
    evidence: list[str],
    *,
    ticket: _rt.RecordTicket,
) -> None:
    """指定の ``prov:wasDerivedFrom`` だけを来歴ノードから外す（線そのものは残す）。"""
    ticket = _rt.require_ticket(ticket, "remove_evidence")
    ticket.touch(_rt.KIND_LINES)
    if relation not in relation_catalog.align_relations():
        names = sorted(relation_catalog.align_relations())
        raise ValueError(f"relation must be one of {names}, got {relation!r}")
    source, target = canonical_ends(relation, source, target)
    _check_iri(source)
    _check_iri(target)
    wanted = _evidence_list(evidence)
    if not wanted:
        return
    align_iri = _alignment_iri(source, relation, target)
    triples = " ".join(f"<{align_iri}> <{_PROV}wasDerivedFrom> <{e}> ." for e in wanted)
    await outer_marks.write_update(
        client,
        f"DELETE DATA {{ GRAPH <{ALIGNMENT_GRAPH}> {{ {triples} }} }}",
        [ALIGNMENT_GRAPH],
        outer_first=True,
    )


async def move_provenance(
    client,
    source: str,
    target: str,
    relation: str,
    *,
    batch: str,
    drafted_by: str | None = None,
    at: str | None = None,
    ticket: _rt.RecordTicket,
) -> bool:
    """既にある線の来歴の meta（``batch`` / ``draftedBy`` / ``endedAtTime``）だけを書き換える
    （13d: 足した手番を取り消すとき、ほかの論文が支える線を残して、来歴をその論文の手番へ移す）。
    ``drafted_by`` / ``at`` が ``None`` なら今の値を変えない。``reason`` は足した手番のものなので
    外す。根拠（``wasDerivedFrom``）・3 つ組・種類の記録はそのまま。来歴ノードが無ければ
    ``False``（何も書かない）。"""
    ticket = _rt.require_ticket(ticket, "move_provenance")
    ticket.touch(_rt.KIND_LINES)
    if relation not in relation_catalog.align_relations():
        names = sorted(relation_catalog.align_relations())
        raise ValueError(f"relation must be one of {names}, got {relation!r}")
    if drafted_by is not None and drafted_by not in DRAFTED_BY:
        raise ValueError(f"drafted_by must be one of {DRAFTED_BY}, got {drafted_by!r}")
    batch_text = (batch or "").strip()
    if len(batch_text) > BATCH_MAX or any(ord(c) < 32 for c in batch_text):
        raise ValueError(f"batch must be a single line of at most {BATCH_MAX} characters")
    source, target = canonical_ends(relation, source, target)
    _check_iri(source)
    _check_iri(target)
    if at is not None and not re.fullmatch(r"[0-9T:.+\-Z]+", at):
        raise ValueError(f"not a dateTime: {at!r}")
    align_iri = _alignment_iri(source, relation, target)
    res = await client.sparql_select(
        f"SELECT ?a WHERE {{ GRAPH <{ALIGNMENT_GRAPH}> {{ ?a a <{XW}Alignment> . "
        f"FILTER(?a = <{align_iri}>) }} }} LIMIT 1"
    )
    rows = res.get("results", {}).get("bindings", []) if isinstance(res, dict) else []
    if not rows:
        return False
    meta = [f"<{XW}batch>", f"<{XW}reason>"]
    ins = []
    if batch_text:
        ins.append(f'<{XW}batch> "{_sparql_str(batch_text)}"')
    if drafted_by is not None:
        meta.append(f"<{XW}draftedBy>")
        ins.append(f'<{XW}draftedBy> "{drafted_by}"')
    if at is not None:
        meta.append(f"<{_PROV}endedAtTime>")
        ins.append(f'<{_PROV}endedAtTime> "{at}"^^<{_XSD}dateTime>')
    update = (
        f"DELETE {{ GRAPH <{ALIGNMENT_GRAPH}> {{ <{align_iri}> ?p ?o }} }} "
        f"WHERE {{ GRAPH <{ALIGNMENT_GRAPH}> {{ <{align_iri}> ?p ?o }} "
        f"VALUES ?p {{ {' '.join(meta)} }} }}"
    )
    removal = update  # 外側へ先に流すのは、消す部分だけ
    if ins:
        joined = " ; ".join(ins)
        update += f" ; INSERT DATA {{ GRAPH <{ALIGNMENT_GRAPH}> {{ <{align_iri}> {joined} }} }}"
    await outer_marks.write_update(
        client, update, [ALIGNMENT_GRAPH], outer_removal=removal
    )
    return True


async def drop_evidence_in_graphs(
    client, graphs: list[str], *, ticket: _rt.RecordTicket
) -> int:
    """指定の graph（論文の版 graph）にある文（``doco:Sentence``）を指す ``prov:wasDerivedFrom``
    を、ALIGNMENT_GRAPH から外す（13a: 論文を消すとき。関係そのものは残す）。graph が消える前に
    呼ぶ。文 IRI を先に引いて VALUES で 1 回の UPDATE にする。返り = 外した文の数。"""
    ticket = _rt.require_ticket(ticket, "drop_evidence_in_graphs")
    ticket.touch(_rt.KIND_LINES)
    gs = [g for g in dict.fromkeys(graphs) if _EVIDENCE_IRI_RE.fullmatch(g)]
    if not gs:
        return 0
    values = " ".join(f"<{g}>" for g in gs)
    res = await client.sparql_select(
        f"SELECT DISTINCT ?e WHERE {{ GRAPH <{ALIGNMENT_GRAPH}> "
        f"{{ ?a <{_PROV}wasDerivedFrom> ?e }} "
        f"VALUES ?g {{ {values} }} GRAPH ?g {{ ?e a <http://purl.org/spar/doco/Sentence> }} }}"
    )
    rows = res.get("results", {}).get("bindings", []) if isinstance(res, dict) else []
    sentences = [b["e"]["value"] for b in rows if _EVIDENCE_IRI_RE.fullmatch(b["e"]["value"])]
    if not sentences:
        return 0
    vals = " ".join(f"<{e}>" for e in sentences)
    await outer_marks.write_update(
        client,
        f"DELETE {{ GRAPH <{ALIGNMENT_GRAPH}> {{ ?a <{_PROV}wasDerivedFrom> ?e }} }} "
        f"WHERE {{ GRAPH <{ALIGNMENT_GRAPH}> {{ ?a <{_PROV}wasDerivedFrom> ?e }} "
        f"VALUES ?e {{ {vals} }} }}",
        [ALIGNMENT_GRAPH],
        outer_first=True,
    )
    return len(sentences)


def _count_triples(turtle: str) -> int:
    """Count the asserted triples in the hub Turtle: every line ending in ``.`` that
    is not a ``@prefix`` directive or a comment (the builder emits one statement per
    line, so this is exact for hub output)."""
    n = 0
    for line in turtle.splitlines():
        s = line.strip()
        if s and not s.startswith("#") and not s.startswith("@prefix") and s.endswith("."):
            n += 1
    return n


# ---------------------------------------------------------------------------
# Registry persistence (filesystem; no asterism_api dependency)
# ---------------------------------------------------------------------------


def _dataset_dir(registry_root: Path | str, perspective_id: str = DEFAULT_PERSPECTIVE_ID) -> Path:
    return Path(registry_root) / crosswalk_registry_id(perspective_id)


def load_config(
    registry_root: Path | str, perspective_id: str = DEFAULT_PERSPECTIVE_ID
) -> RuntimeCrosswalkConfig | None:
    """Read a perspective's persisted config, or ``None`` if it does not exist yet."""
    path = _dataset_dir(registry_root, perspective_id) / _CONFIG_FILE
    if not path.is_file():
        return None
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return parse_config(data)


def save_config(
    registry_root: Path | str,
    config: RuntimeCrosswalkConfig,
    perspective_id: str = DEFAULT_PERSPECTIVE_ID,
) -> Path:
    """Persist a perspective's config to ``<registry-id>/crosswalk.yaml``."""
    d = _dataset_dir(registry_root, perspective_id)
    d.mkdir(parents=True, exist_ok=True)
    path = d / _CONFIG_FILE
    path.write_text(
        yaml.safe_dump(config_to_dict(config), allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return path


def list_perspectives(registry_root: Path | str) -> list[dict]:
    """Every crosswalk perspective's registry meta (newest first). A perspective is any
    registry dataset flagged ``is_crosswalk`` — so discovery does not depend on the id
    naming convention (the legacy ``crosswalk-bridge`` is found the same way)."""
    from asterism.shared_vocab import is_system_entry  # lazy: shared_vocab imports us

    root = Path(registry_root)
    if not root.is_dir():
        return []
    metas: list[dict] = []
    for child in root.iterdir():
        meta_path = child / _META_FILE
        if not meta_path.is_file():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        # a system entry that is not a crosswalk (``vocab-shared``) is not a perspective
        if is_system_entry(meta) and not meta.get("is_crosswalk"):
            continue
        if meta.get("is_crosswalk"):
            metas.append(meta)
    metas.sort(
        key=lambda m: str(m.get("crosswalk_built_at") or m.get("created_at", "")),
        reverse=True,
    )
    return metas


def write_registry_scaffold(
    registry_root: Path | str,
    config: RuntimeCrosswalkConfig,
    outcome: BuildOutcome,
    *,
    perspective_id: str = DEFAULT_PERSPECTIVE_ID,
    name: str = "",
) -> dict:
    """Create/refresh a perspective's registry dataset so the catalog lists it. Updates
    meta stats every build; seeds model.yaml / diagram.md and one generic lookup tool
    **per concept** (:func:`generic_tools_yaml`) **only if absent** (never clobbers
    human-authored tools like ``zt_by_crystal_structure``)."""
    d = _dataset_dir(registry_root, perspective_id)
    d.mkdir(parents=True, exist_ok=True)
    meta_path = d / _META_FILE
    meta: dict = {}
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            meta = {}

    classes = sorted({_local_name(c.class_iri) for c in config.concepts})
    participants = sorted({p.label for c in config.concepts for p in c.participants})
    default_name = (
        DEFAULT_PERSPECTIVE_NAME
        if perspective_id == DEFAULT_PERSPECTIVE_ID
        else UNNAMED_PERSPECTIVE_NAME
    )
    meta.update(
        {
            "id": crosswalk_registry_id(perspective_id),
            "name": name or meta.get("name") or default_name,
            "created_at": meta.get("created_at") or outcome.built_at,
            "complete": True,
            "exit_code": 0,
            "classes": classes,
            "class_count": len(classes),
            "has_ingester": False,
            "has_mie": False,
            "has_rml": False,
            "ingested": True,
            "promoted": True,
            "status": "active",
            "triple_count": outcome.triple_count,
            "triples_promoted": outcome.triple_count,
            "canonical_graph": crosswalk_graph_iri(perspective_id),
            "warnings": [],
            "traps": [],
            # crosswalk-specific facets (the UI + auto-rebuild hook read these).
            "is_crosswalk": True,
            "crosswalk_perspective_id": perspective_id,
            "crosswalk_participants": participants,
            "crosswalk_shared_compositions": outcome.shared_total,
            "crosswalk_built_at": outcome.built_at,
            "crosswalk_concepts": [c.name for c in config.concepts],
        }
    )
    meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")

    model = d / "model.yaml"
    if not model.is_file():
        model.write_text(
            "".join(f"- {_local_name(c.class_iri)}:\n" for c in config.concepts),
            encoding="utf-8",
        )
    diagram = d / "diagram.md"
    if not diagram.is_file():
        diagram.write_text(_default_diagram(config), encoding="utf-8")
    tools = d / "query_tools.yaml"
    if not tools.is_file():
        seeded = generic_tools_yaml(config)
        if seeded:
            tools.write_text(seeded, encoding="utf-8")
    return meta


def _local_name(iri: str) -> str:
    return iri.rsplit("#", 1)[-1].rsplit("/", 1)[-1] or iri


def _default_diagram(config: RuntimeCrosswalkConfig) -> str:
    lines = ["```mermaid", "classDiagram"]
    for c in config.concepts:
        cls = _local_name(c.class_iri)
        lines.append(f"  class {cls}")
        lines.append(f"  class Entity_{cls}")
        lines.append(f"  Entity_{cls} --> {cls} : {_local_name(c.link_predicate)}")
    lines.append("```")
    return "\n".join(lines) + "\n"


# Generic, hub-resident cross-dataset tools. Deterministic, citable, KEY-FREE — they
# belong to the JOIN (they live with the hub, not with either source dataset). Seeded
# only when no query_tools.yaml exists, so domain-specific tools authored later
# survive.
#
# One tool PER CONCEPT, built from the config's own class + link predicate. A single
# hardcoded composition tool answered 0 rows on every crosswalk that joined on
# anything else (crystal_system, sample_id, …) — the "try it" moment right after
# connecting went silently empty. Nothing here is generated code: the IRIs are the
# ones already stored in the config, and the query is a fixed template.

_TOOL_KEY = re.compile(r"[^A-Za-z0-9_]+")
_SAFE_IRI = re.compile(r"^[^\s<>\"{}|\\^`]+$")

_TOOLS_HEADER = """\
# Cross-dataset CROSSWALK tools — they live with the HUB, not with either source
# dataset, because they belong to the JOIN. The crosswalk shared entity is the
# deterministic join key, so these are reproducible, citable, key-free.
tools:
"""


def _tool_key(name: str) -> str:
    """A concept name as a parameter/tool identifier (``^[A-Za-z_]\\w*$``), or ''."""
    key = _TOOL_KEY.sub("_", name).strip("_")
    return key if key and not key[0].isdigit() else ""


def generic_tools_yaml(config: RuntimeCrosswalkConfig) -> str:
    """The seeded ``query_tools.yaml`` for a perspective: one "which datasets report
    this value?" lookup per concept, wired to that concept's own class and link
    predicate. Returns '' when no concept yields a usable tool (nothing is seeded
    rather than seeding a tool that can only answer nothing)."""
    blocks: list[str] = []
    seen: set[str] = set()
    named = len(config.concepts) > 1
    # The wording a reader sees in the tool list, kept out of the f-string below so
    # the YAML template stays readable.
    param_help = json.dumps(
        "調べたい値。両方に出てくる値をひとつ入れてください。", ensure_ascii=False
    )
    for concept in config.concepts:
        key = _tool_key(concept.name)
        if not key or not _SAFE_IRI.match(concept.class_iri or ""):
            continue
        if not _SAFE_IRI.match(concept.link_predicate or ""):
            continue
        tool_name = f"datasets_for_{key}"
        if tool_name in seen:
            continue
        seen.add(tool_name)
        # The wording is what a reader sees in 「またいで使える道具」; the concept key
        # is an internal identifier, so it only appears when several concepts would
        # otherwise carry the same title.
        title = "この値を載せているデータを調べる"
        if named:
            title = f"{title}: {concept.name}"
        blocks.append(
            f"""\
  - name: {tool_name}
    title: {json.dumps(title, ensure_ascii=False)}
    description: >
      同じ値を報告しているデータがいくつあるかを、その場で数えます。
    parameters:
      - name: {key}
        type: string
        required: true
        description: {param_help}
    query: |
      PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
      SELECT ?dataset_graph (COUNT(DISTINCT ?e) AS ?entities)
      WHERE {{
        ?shared a <{concept.class_iri}> ; rdfs:label {{{{{key}}}}} .
        ?e <{concept.link_predicate}> ?shared .
        GRAPH ?dataset_graph {{ ?e a ?cls }}
      }}
      GROUP BY ?dataset_graph
      ORDER BY DESC(?entities)
    result:
      item:
        dataset_graph: dataset_graph
        entities: {{ var: entities, number: true }}
"""
        )
    return _TOOLS_HEADER + "".join(blocks) if blocks else ""
