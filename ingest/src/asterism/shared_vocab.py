"""Shared vocabulary runtime (ADR upper-structure-shared-terms.md §2.1〜§2.4).

A *shared term* (``sv:<slug>``) is a TBox-only word a human mints — a class or a
property with no individuals of its own. It lives in its own named graph
(:data:`SHARED_VOCAB_GRAPH`), is hung under by dataset terms through alignment lines
(the existing alignment graph), and is justified by at least one competency question
(CQ) that is stored with it as a declarative query tool.

Everything here is deterministic — no LLM, no reasoner, no generated code. The store
is read and written through the same client the crosswalk runtime uses (anything with
``sparql_select`` / ``sparql_update``). Nothing here puts :data:`SHARED_VOCAB_GRAPH`
into the canonical set: it is readable on the raw-SPARQL escape (substrate allowlist)
and nowhere else.

Invariants (ADR §2.1〜§2.3, handoff §7):

* ``sv:`` holds slugs only; provenance predicates are ``xw:``.
* The upward-path expression lives in exactly ONE definition
  (:data:`UPPER_PATH_CLASS` / :data:`UPPER_PATH_PROPERTY`); the CQ templates, the
  answering-dataset count and :func:`upper_map` all reuse it.
* A term is *wired* when at least one published dataset answers its CQ.
"""

# ruff: noqa: RUF001
from __future__ import annotations

import json
import os
import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from asterism import outer_marks, relation_catalog, substrate
from asterism import record_ticket as _rt
from asterism.crosswalk import XW
from asterism.crosswalk_runtime import (
    ALIGN_RELATIONS,
    ALIGNMENT_GRAPH,
    ROLES,
    _check_same_shape,
    _declared_roles,
    _declared_shapes,
    _endpoint_context,
    _kind_of,
    _sparql_str,
    canonical_ends,
    check_roles,
)
from asterism.query_tools import (
    lint_query_tool,
    parse_query_tools,
    read_registry_raw_tools,
    remove_registry_query_tools_by_name,
    upsert_registry_query_tools_by_name,
    write_registry_raw_tools,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: The ``sv:`` namespace — slugs only (provenance predicates are ``xw:``).
SV = "https://kumagallium.github.io/asterism/vocab/shared#"
SHARED_VOCAB_GRAPH = substrate.SHARED_VOCAB_GRAPH
SLUG_RE = r"^[a-z][a-z0-9_]*$"
_SLUG_PATTERN = r"^[a-z][a-z0-9_]*\Z"
#: The registry entry that carries the shared terms' CQs + ``wired.json``. It is a
#: registry item, not a dataset (meta ``is_shared_vocab``).
REGISTRY_ID = "vocab-shared"

_RDFS = "http://www.w3.org/2000/01/rdf-schema#"
_RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
_OWL = "http://www.w3.org/2002/07/owl#"
_PROV = "http://www.w3.org/ns/prov#"
_XSD = "http://www.w3.org/2001/XMLSchema#"
_QUDT_QK = "http://qudt.org/vocab/quantitykind/"
_SKOS_ALT = "http://www.w3.org/2004/02/skos/core#altLabel"
#: ``xw:draftedBy`` の値は閉じた集合（AI の下書きを人が採用した、の印だけ）。
DRAFTED_BY = ("ai",)
#: 別名（``skos:altLabel``）の数・長さの上限。列名のゆれを覚えるための手がかりで、説明文ではない。
ALIAS_MAX = 20
ALIAS_MAX_LEN = 80

#: The upward path (ADR §2.2). ``≡`` is stored as ONE directed triple, so the walk
#: also goes backwards over it (``^``). Length 0 is included, so a term used directly
#: by a dataset counts as answering. The only definition in the code base.
UPPER_PATH_CLASS = f"(<{_RDFS}subClassOf>|<{_OWL}equivalentClass>|^<{_OWL}equivalentClass>)*"
UPPER_PATH_PROPERTY = (
    f"(<{_RDFS}subPropertyOf>|<{_OWL}equivalentProperty>|^<{_OWL}equivalentProperty>)*"
)

#: ``isPartOf``（BFO part of）の経路。上位パスではない — 上位パス（``UPPER_PATH_*``）は
#: sub / eq のままで、``isPartOf`` は「答えるデータセット」の数に入れない。循環の検査
#: （:func:`asterism.crosswalk_runtime._upper_path_reaches`）だけが使う。
PART_OF_PATH = f"(<{ALIGN_RELATIONS['isPartOf']}>)*"

#: ``sv:`` の slug に使えない予約語。知識の関係の名前（述語は ``sv:`` に置かない）と
#: 取り違えないため。``mint_term`` と ``themes`` の slug 検査が拒む。
#: 関係の名前は目録（:mod:`asterism.relation_catalog`）から導く。目録に無い書き方（英語の名前や
#: 述語の別の綴り）だけをここに置く。
RESERVED_SLUGS = relation_catalog.reserved_slugs() | frozenset(
    {"part_of", "regulates", "competes_with"}
)

#: 役割の札を付けた主体（``xw:roleBy``）の閉じた値。
ROLE_BY = ("human", "machine", "ai")

#: Labels too generic to suggest a fit (already :func:`normalize_label`-ed).
GENERIC_LABELS = frozenset(
    {"name", "id", "type", "date", "value", "no", "名前", "番号", "種類", "日付", "値"}
)

_KINDS = ("class", "property")
_OPS = {"class": "count", "property": "values"}
#: データで答える形のうち、種類（class）の語に付くもの。``count`` の他に、値で絞る・〜ごと・推移・
#: 結合 1 段（design.md §3「閉じた形の拡張」）。項目（property）の語には ``values`` だけ。
DATA_OPS = ("filter", "group", "trend", "join")
_CLASS_OPS = ("count", *DATA_OPS)
#: ``filter`` の一致のしかた（部分一致か完全一致）。
MATCH_MODES = ("contains", "exact")
#: ``filter`` の値の長さの上限（問いの文に書かれていた語・データの値ではない）。
VALUE_MAX = 120
#: ``group`` の行数・``trend`` の行数の上限（SPARQL の LIMIT・固定）。
GROUP_LIMIT = 500
TREND_LIMIT = 2000
_XSD_DOUBLE = "http://www.w3.org/2001/XMLSchema#double"
_SLUG = re.compile(_SLUG_PATTERN)
_ISO_AT = re.compile(r"^\d{4}-\d{2}-\d{2}T[0-9:.]+(?:Z|[+-]\d{2}:\d{2})?\Z")
_LANGTAG_OK = re.compile(r"^[a-z]{2,3}$")
_IRI = re.compile(r'^[a-z][a-z0-9+.\-]*://[^\s<>"{}|\\^`]+\Z', re.IGNORECASE)

_META_FILE = "meta.json"
_TOOLS_FILE = "query_tools.yaml"
_WIRED_FILE = "wired.json"
_KNOWLEDGE_FILE = "knowledge.json"
_DISMISSED_FILE = "dismissed.json"
_SHARED_NAME = "用語"



# ---------------------------------------------------------------------------
# Errors + value types
# ---------------------------------------------------------------------------


class TermError(ValueError):
    """A shared-term operation was refused (the caller maps it to a 4xx)."""


class TermExists(TermError):
    """That slug is already minted (409)."""


class TermHasLines(TermError):
    """The term still has alignment lines; withdraw them first (409)."""


class TermNotFound(TermError):
    """No such minted term (404)."""


@dataclass(frozen=True)
class CQSpec:
    """One competency question: ``title`` is human text, ``op`` is a closed choice
    (``"count"`` for a class, ``"values"`` for a property).

    The four wider shapes (:data:`DATA_OPS`) hang on a CLASS term — the kind the question is
    about — and carry the other ends as IRIs the caller picked from the closed list of
    terms (never typed SQL): ``property`` (the item to filter / group / put on the x axis /
    follow from the kind), ``property2`` (``trend``: the y item), ``kind2`` (``join``: the
    kind the item points to), ``value`` + ``match`` (``filter``: the word and
    ``contains`` / ``exact``)."""

    title: str
    op: str
    property: str | None = None
    property2: str | None = None
    kind2: str | None = None
    value: str | None = None
    match: str = "contains"


@dataclass(frozen=True)
class SharedTerm:
    iri: str
    slug: str
    kind: str  # "class" | "property"
    label: str
    label_en: str | None
    comment: str | None
    created_at: str
    declined_standard: str | None = None
    declined_reason: str | None = None
    #: 別名（``skos:altLabel``）。``/api/vocab/fit`` の完全一致に効く（部分一致には使わない）。
    aliases: tuple[str, ...] = ()
    #: ``xw:draftedBy``（``"ai"`` = AI の下書きを人が採用）と ``xw:confirmedAt``（確定した日時）。
    drafted_by: str | None = None
    confirmed_at: str | None = None
    #: 役割の札（``xw:role``・:data:`~asterism.crosswalk_runtime.ROLES`）と付けた主体
    #: （``xw:roleBy``）。
    #: 種類（class）の語にだけ付く任意の札。
    role: str | None = None
    role_by: str | None = None


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def normalize_label(s: str) -> str:
    """NFKC → casefold → whitespace folded. The SAME rule as step0's
    ``skeleton_annotate._meaning_key`` (a test pins the two together). Symbols are
    not dropped."""
    return " ".join(unicodedata.normalize("NFKC", s).casefold().split())


def clean_aliases(aliases: Iterable[str] | None) -> tuple[str, ...]:
    """別名を整える: 前後の空白を落とし、空・長すぎるものを除き、:func:`normalize_label` が
    同じものは先の 1 つだけ残す（順序は保つ）。件数は :data:`ALIAS_MAX` まで。"""
    out: list[str] = []
    seen: set[str] = set()
    for raw in aliases or ():
        a = " ".join(str(raw).split())
        key = normalize_label(a)
        if not a or len(a) > ALIAS_MAX_LEN or key in seen:
            continue
        seen.add(key)
        out.append(a)
        if len(out) >= ALIAS_MAX:
            break
    return tuple(out)


def is_system_entry(meta: dict) -> bool:
    """True for a registry entry that is NOT a dataset (the crosswalk hub or the
    shared vocabulary) — dataset lists, discovery and autolink skip these."""
    return bool(meta.get("is_crosswalk") or meta.get("is_shared_vocab"))


def term_iri(slug: str) -> str:
    if not _SLUG.match(slug or ""):
        raise ValueError(f"slug must match {SLUG_RE}: {slug!r}")
    return SV + slug


def slug_of(iri: str) -> str | None:
    """The slug of an ``sv:`` IRI, or ``None`` when ``iri`` is not one."""
    if isinstance(iri, str) and iri.startswith(SV):
        slug = iri[len(SV) :]
        if _SLUG.match(slug):
            return slug
    return None


def is_shared_iri(iri: str) -> bool:
    return slug_of(iri) is not None


def is_wired(n: int) -> bool:
    """A term is wired (not isolated) when at least one dataset answers its CQ."""
    return n >= 1


def answering_of(counts: Mapping[str, int], for_terms: Iterable[str]) -> int:
    """「データ N」: 問いが関わる語が **全部** そろって答えるデータセット数。

    語が 1 つなら、その語の数（``wired.json`` のまま）。2 語以上（推移・結合・値で絞る）は
    **どれか 1 語が 0 なら 0**、そうでなければ最も少ない語の数（全部の語を答えるデータセットは
    それ以下 — 数え上げずに安全側に倒す下限）。``counts`` に無い語は 0。"""
    return min((counts.get(x, 0) for x in set(for_terms)), default=0)


def known_namespaces() -> list[str]:
    """Namespaces of the curated standards (``known_vocabs.yaml``) plus QUDT's
    ``quantitykind/`` — the ``standard`` kind of :func:`classify_endpoint`."""
    from asterism.grounding.catalog import vocabularies

    out = [v.namespace for v in vocabularies()]
    if _QUDT_QK not in out:
        out.append(_QUDT_QK)
    return out


def classify_endpoint(
    iri: str,
    *,
    ontology_terms: dict[str, str],
    shared_iris: set[str],
    known_namespaces: Iterable[str],
) -> tuple[str, str | None]:
    """Which kind of word ``iri`` is, computed at read time (ADR §2.2).

    The NAMESPACE decides first (so a dataset that reuses ``sv:`` or a standard term
    in its own ontology graph is still ``shared`` / ``standard``):

    ``sv:`` → ``shared`` (or ``shared_unminted`` when not in ``shared_iris``) →
    ``xw:`` → ``perspective`` → a known standard namespace → ``standard`` → listed in
    a dataset's ontology graph → ``dataset`` (with its dataset id) → ``unknown``.
    """
    if iri.startswith(SV):
        return ("shared", None) if iri in shared_iris else ("shared_unminted", None)
    if iri.startswith(XW):
        return ("perspective", None)
    if any(iri.startswith(ns) for ns in known_namespaces):
        return ("standard", None)
    if iri in ontology_terms:
        return ("dataset", ontology_terms[iri])
    return ("unknown", None)


# ---------------------------------------------------------------------------
# Store helpers
# ---------------------------------------------------------------------------


async def _bindings(client: Any, query: str) -> list[dict]:
    data = await client.sparql_select(query)
    results = data.get("results", {}) if isinstance(data, dict) else {}
    return results.get("bindings", []) if isinstance(results, dict) else []


async def _ask(client: Any, query: str) -> bool:
    data = await client.sparql_select(query)
    return bool(data.get("boolean")) if isinstance(data, dict) else False


def _check_iri(iri: str) -> None:
    if not _IRI.match(iri):
        raise ValueError(f"not an absolute IRI: {iri!r}")


def _local(iri: str) -> str:
    return re.split(r"[#/]", iri.rstrip("/#"))[-1] or iri


def _is_hub_or_alignment(graph_iri: str) -> bool:
    """A graph that is NOT a dataset's data: any crosswalk hub (the legacy
    ``…/canonical/crosswalk`` included) or the alignment graph."""
    return (
        substrate.is_alignment_graph(graph_iri)
        or substrate.hub_perspective_name(graph_iri) is not None
    )


def _hub_filter(var: str) -> str:
    """SPARQL FILTER body excluding every ``…/canonical/crosswalk[/…]`` graph."""
    base = f"{substrate.CANONICAL_GRAPH_BASE}crosswalk"
    return f'STR({var}) != "{base}" && !STRSTARTS(STR({var}), "{base}/")'


# ---------------------------------------------------------------------------
# Registry files (meta.json / query_tools.yaml / wired.json)
# ---------------------------------------------------------------------------


def _dir(root: Path | str) -> Path:
    return Path(root) / REGISTRY_ID


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _scaffold(root: Path | str) -> None:
    """Create ``registry/vocab-shared/meta.json`` if absent (never clobbers)."""
    meta_path = _dir(root) / _META_FILE
    if meta_path.is_file():
        return
    meta = {"id": REGISTRY_ID, "is_shared_vocab": True, "promoted": True, "name": _SHARED_NAME}
    _atomic_write(meta_path, json.dumps(meta, indent=2, ensure_ascii=False))


def _read_cq_tools(root: Path | str) -> list[dict]:
    """The raw tool declarations in ``query_tools.yaml`` ([] when absent). An
    unreadable file aborts rather than being overwritten."""
    tools = read_registry_raw_tools(root, REGISTRY_ID)
    if tools is None:
        raise TermError(f"{_TOOLS_FILE} が読めないため書き換えを中止しました")
    return tools


def _save_cq_tools(root: Path | str, tools: list[dict]) -> None:
    """Replace ``query_tools.yaml`` with ``tools`` through the one YAML writer in
    :mod:`asterism.query_tools` (tmp → fsync → replace)."""
    if write_registry_raw_tools(root, REGISTRY_ID, tools) is None:
        raise TermError(f"{_TOOLS_FILE} を書けません (登録簿の項目がありません)")


def _write_cq_tools(root: Path | str, tools: list[dict]) -> None:
    """Upsert ``tools`` into ``query_tools.yaml`` BY NAME via the registry-wide
    :func:`asterism.query_tools.upsert_registry_query_tools_by_name` (tmp → replace; an
    unreadable file or a declaration that fails lint aborts with :class:`TermError`)."""
    rejected = upsert_registry_query_tools_by_name(root, REGISTRY_ID, tools)
    if rejected is None:
        raise TermError(f"{_TOOLS_FILE} が読めないため書き換えを中止しました")
    if rejected:
        raise TermError(f"問いのツールが検査を通りません: {', '.join(rejected)}")


def load_wired(root: Path | str) -> dict[str, int]:
    """term IRI → number of answering datasets from ``wired.json`` ({} when absent or
    unreadable). Reads both ``{"terms": {...}, "at": …}`` and a flat ``{iri: n}``."""
    path = _dir(root) / _WIRED_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    terms = data.get("terms") if isinstance(data.get("terms"), dict) else data
    return {
        str(k): int(v)
        for k, v in terms.items()
        if isinstance(v, int) and not isinstance(v, bool) and k != "at"
    }


def load_knowledge(root: Path | str) -> dict[str, int]:
    """term IRI → number of confirmed knowledge lines (``isPartOf`` / ``lowers`` /
    ``raises`` / ``affects``) from ``knowledge.json`` ({} when absent or unreadable —
    which reads as "no knowledge", the pre-knowledge behaviour). Same two shapes as
    :func:`load_wired`."""
    path = _dir(root) / _KNOWLEDGE_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    terms = data.get("terms") if isinstance(data.get("terms"), dict) else data
    return {
        str(k): int(v)
        for k, v in terms.items()
        if isinstance(v, int) and not isinstance(v, bool) and k != "at"
    }


# ---------------------------------------------------------------------------
# CQ templates (ADR §2.3)
# ---------------------------------------------------------------------------


def _data_op_query(term: SharedTerm, cq: CQSpec) -> tuple[str, str, dict, list[str]]:
    """``(query, description, result.item, for_terms)`` of one of the four wider shapes
    (:data:`DATA_OPS`) hung on the class ``term``. A fixed template — the strings put into
    it are IRIs checked by :func:`_check_iri` and one word escaped by ``_sparql_str``; the
    upward path (:data:`UPPER_PATH_CLASS` / :data:`UPPER_PATH_PROPERTY`) is what makes a
    line answer, exactly as for ``count`` / ``values``."""
    op = cq.op

    def check(x: str) -> None:
        try:
            _check_iri(x)
        except ValueError as exc:  # 選んだ語が IRI でない = 問いの形の誤り（422）
            raise TermError(str(exc)) from exc

    iri = term.iri
    check(iri)
    prop = cq.property
    if not prop:
        raise TermError(f"{op} の問いには、項目が要ります")
    check(prop)
    flt = _hub_filter("?dataset_graph")
    label = term.label
    kind_path = f"  ?k {UPPER_PATH_CLASS} <{iri}> .\n"
    prop_path = f"  ?p {UPPER_PATH_PROPERTY} <{prop}> .\n"
    for_terms = [iri, prop]
    if op == "filter":
        value = " ".join((cq.value or "").split())
        if not value:
            raise TermError("filter の問いには、値が要ります")
        if len(value) > VALUE_MAX:
            raise TermError(f"filter の値は {VALUE_MAX} 文字までです")
        if cq.match not in MATCH_MODES:
            raise TermError(f"match は {MATCH_MODES} のどれかです ({cq.match!r})")
        lit = f'"{_sparql_str(value)}"'
        cond = (
            f"STR(?v) = {lit}"
            if cq.match == "exact"
            else f"CONTAINS(LCASE(STR(?v)), LCASE({lit}))"
        )
        query = (
            "SELECT ?dataset_graph (COUNT(DISTINCT ?e) AS ?entities)\n"
            "WHERE {\n"
            f"{kind_path}{prop_path}"
            "  GRAPH ?dataset_graph { ?e a ?k . ?e ?p ?v }\n"
            f"  FILTER({flt} && {cond})\n"
            "}\n"
            "GROUP BY ?dataset_graph\n"
            "ORDER BY DESC(?entities)\n"
        )
        how = "に一致する" if cq.match == "exact" else "を含む"
        describe = (
            f"「{label}」のうち、項目の値が「{value}」{how}ものを、データセットごとに数えます。"
        )
        item: dict = {
            "dataset_graph": "dataset_graph",
            "entities": {"var": "entities", "number": True},
        }
    elif op == "group":
        query = (
            "SELECT ?dataset_graph ?v (COUNT(DISTINCT ?e) AS ?entities)\n"
            "WHERE {\n"
            f"{kind_path}{prop_path}"
            "  GRAPH ?dataset_graph { ?e a ?k . ?e ?p ?v }\n"
            f"  FILTER({flt})\n"
            "}\n"
            "GROUP BY ?dataset_graph ?v\n"
            "ORDER BY DESC(?entities) ?dataset_graph ?v\n"
            f"LIMIT {GROUP_LIMIT}\n"
        )
        describe = (
            f"「{label}」を、項目の値ごとに数えます"
            f"（件数の多い {GROUP_LIMIT} 行・データセット横断）。"
        )
        item = {
            "dataset_graph": "dataset_graph",
            "value": "v",
            "entities": {"var": "entities", "number": True},
        }
    elif op == "trend":
        prop2 = cq.property2
        if not prop2:
            raise TermError("trend の問いには、2 つ目の項目が要ります")
        check(prop2)
        for_terms.append(prop2)
        query = (
            "SELECT ?dataset_graph ?x ?y\n"
            "WHERE {\n"
            f"{kind_path}"
            f"  ?px {UPPER_PATH_PROPERTY} <{prop}> .\n"
            f"  ?py {UPPER_PATH_PROPERTY} <{prop2}> .\n"
            "  GRAPH ?dataset_graph { ?e a ?k . ?e ?px ?x . ?e ?py ?y }\n"
            f"  FILTER({flt})\n"
            f"  BIND(<{_XSD_DOUBLE}>(STR(?x)) AS ?xn)\n"
            "}\n"
            "ORDER BY ?dataset_graph (!BOUND(?xn)) ?xn ?x\n"
            f"LIMIT {TREND_LIMIT}\n"
        )
        describe = (
            f"「{label}」の 2 つの項目の値の組を、1 つ目の値の大きさの順に並べます"
            f"（データセットごと・先頭 {TREND_LIMIT} 点まで）。"
        )
        item = {
            "dataset_graph": "dataset_graph",
            "x": {"var": "x", "number": True},
            "y": {"var": "y", "number": True},
        }
    else:  # join
        kind2 = cq.kind2
        if not kind2:
            raise TermError("join の問いには、つなぐ先の種類が要ります")
        check(kind2)
        for_terms.append(kind2)
        query = (
            "SELECT ?dataset_graph (COUNT(DISTINCT ?pair) AS ?pairs)\n"
            "WHERE {\n"
            f"  ?ka {UPPER_PATH_CLASS} <{iri}> .\n"
            f"{prop_path}"
            f"  ?kb {UPPER_PATH_CLASS} <{kind2}> .\n"
            "  GRAPH ?dataset_graph { ?a a ?ka . ?a ?p ?b . ?b a ?kb }\n"
            '  BIND(CONCAT(STR(?a), " ", STR(?b)) AS ?pair)\n'
            f"  FILTER({flt})\n"
            "}\n"
            "GROUP BY ?dataset_graph\n"
            "ORDER BY DESC(?pairs)\n"
        )
        describe = (
            f"「{label}」から、項目でつながる別の種類へ 1 段たどった組を、"
            "データセットごとに数えます。"
        )
        item = {
            "dataset_graph": "dataset_graph",
            "pairs": {"var": "pairs", "number": True},
        }
    return query, describe, item, for_terms


def default_cq_tools(term: SharedTerm, cqs: list[CQSpec]) -> list[dict]:
    """The declarative query tools for ``term``'s CQs (raw ``query_tools.yaml``
    entries, ``for_terms``: the IRIs of every term the question is about). A fixed template
    filled from a closed choice — nothing is generated. Names are ``cq_<slug>_<op>`` (a
    repeated op gets ``_2``…).

    A class term takes ``count`` (how many of the kind) and the four wider shapes
    (:data:`DATA_OPS`: ``filter`` / ``group`` / ``trend`` / ``join``, see
    :func:`_data_op_query`); a property term takes ``values``.

    The query reads the dataset graphs ``?dataset_graph`` (the hub graphs, old and new
    form, and the alignment graph are filtered out) and walks the upward path to the
    term, so an alignment line is what makes a dataset answer."""
    if term.kind not in _KINDS:
        raise TermError(f"kind must be one of {_KINDS}: {term.kind!r}")
    op = _OPS[term.kind]
    allowed = _CLASS_OPS if term.kind == "class" else (op,)
    path = UPPER_PATH_CLASS if term.kind == "class" else UPPER_PATH_PROPERTY
    iri = term.iri
    _check_iri(iri)
    flt = _hub_filter("?dataset_graph")
    if term.kind == "class":
        pattern = "GRAPH ?dataset_graph { ?e a ?k }"
        select = "(COUNT(DISTINCT ?e) AS ?entities)"
        out_var = "entities"
        describe = f"「{term.label}」に当たる種類を、どのデータセットが何件持っているかを数えます。"
    else:
        pattern = "GRAPH ?dataset_graph { ?e ?k ?v }"
        select = "(COUNT(*) AS ?value_count)"
        out_var = "value_count"
        describe = (
            f"「{term.label}」に当たる項目の値を、どのデータセットがいくつ持っているかを数えます。"
        )
    query = (
        f"SELECT ?dataset_graph {select}\n"
        "WHERE {\n"
        f"  ?k {path} <{iri}> .\n"
        f"  {pattern}\n"
        f"  FILTER({flt})\n"
        "}\n"
        "GROUP BY ?dataset_graph\n"
        f"ORDER BY DESC(?{out_var})\n"
    )
    tools: list[dict] = []
    seen: dict[str, int] = {}
    for cq in cqs:
        if cq.op not in allowed:
            raise TermError(
                f"{term.kind} の問いの op は {' / '.join(repr(a) for a in allowed)} です"
                f" ({cq.op!r} は使えません)"
            )
        if not cq.title.strip():
            raise TermError("問いの題が空です")
        n = seen.get(cq.op, 0) + 1
        seen[cq.op] = n
        name = f"cq_{term.slug}_{cq.op}" + ("" if n == 1 else f"_{n}")
        if cq.op in DATA_OPS:
            q, desc, item, for_terms = _data_op_query(term, cq)
        else:
            q, desc = query, describe
            item = {
                "dataset_graph": "dataset_graph",
                out_var: {"var": out_var, "number": True},
            }
            for_terms = [iri]
        tools.append(
            {
                "name": name,
                "title": cq.title.strip(),
                "description": desc,
                "for_terms": for_terms,
                "parameters": [],
                "query": q,
                "result": {"item": item},
            }
        )
    return tools


def _lint_or_raise(tools: list[dict]) -> None:
    """A CQ that does not lint is never saved (handoff §7)."""
    try:
        parsed = parse_query_tools({"tools": tools})
    except Exception as exc:  # QueryToolError — message is the useful part
        raise TermError(f"問いの形が不正です: {exc}") from exc
    for qt in parsed:
        lint = lint_query_tool(qt)
        if lint.errors:
            raise TermError(f"問い {qt.name!r} が検査に通りません: {'; '.join(lint.errors)}")


# ---------------------------------------------------------------------------
# Terms: mint / list / remove
# ---------------------------------------------------------------------------


def _lit(s: str, lang: str | None = None) -> str:
    body = f'"{_sparql_str(s)}"'
    return f"{body}@{lang}" if lang else body


async def minted_iris(client: Any) -> list[str]:
    rows = await _bindings(
        client,
        f"SELECT DISTINCT ?s WHERE {{ GRAPH <{SHARED_VOCAB_GRAPH}> {{ ?s a ?t . "
        f"VALUES ?t {{ <{_RDFS}Class> <{_RDF}Property> }} }} }} ORDER BY ?s",
    )
    return [b["s"]["value"] for b in rows if b.get("s", {}).get("type") == "uri"]


async def mint_term(
    client: Any,
    root: Path | str,
    *,
    slug: str,
    kind: str,
    label: str,
    cqs: list[CQSpec],
    at: str,
    label_en: str | None = None,
    comment: str | None = None,
    declined_standard: str | None = None,
    declined_reason: str | None = None,
    aliases: Iterable[str] | None = None,
    drafted_by: str | None = None,
    theme_id: str | None = None,
    role: str | None = None,
    role_by: str | None = None,
    ticket: _rt.RecordTicket,
) -> dict:
    """Mint ``sv:<slug>`` (ADR §2.1, 改訂 design.md §15.2 / 利用者裁定 2026-10-20):

    The gate is "a term that is not tied to a theme's question by a relation is not
    made". Here that means: either ``cqs`` (the first CQ(s), stored with the term in
    ONE operation) or a ``theme_id`` (the term belongs to a theme and answers no
    question of its own — a factor is placed by its relations alone). Whether the
    relations really reach a question's target is checked by ``themes`` (the caller);
    this function only requires one of the two.

    * ``ValueError`` — bad slug (a reserved one included: :data:`RESERVED_SLUGS`) /
      kind / label / ``at`` / IRI;
    * :class:`TermError` — neither ``cqs`` nor ``theme_id`` (422), a CQ that does not
      lint, or an unreadable ``query_tools.yaml``; :class:`TermExists` — the slug is
      already minted (409).

    ``aliases`` are written as ``skos:altLabel`` (the exact-match hints of
    :func:`fit_candidates`). ``drafted_by="ai"`` records that a person adopted an AI
    draft: ``xw:draftedBy`` plus ``xw:confirmedAt`` (= ``at``). Nothing else about the
    draft (the raw output, the rejected suggestions) is kept.

    ``role`` は役割の札（:data:`~asterism.crosswalk_runtime.ROLES` のどれか・種類の語だけ）。
    ``role_by`` の既定は ``"human"``。違えば ``ValueError``。

    Everything that can be refused is checked before the first write. Returns the
    :class:`SharedTerm` as a dict.

    ``ticket`` (必須) — 記録の札。置いた語を札に知らせる。"""
    ticket = _rt.require_ticket(ticket, "mint_term")
    iri = term_iri(slug)
    if role is not None:
        if role not in ROLES:
            raise ValueError(f"role must be one of {ROLES}: {role!r}")
        if kind != "class":
            raise ValueError("役割の札は種類の語にだけ付けられます")
        role_by = role_by or "human"
        if role_by not in ROLE_BY:
            raise ValueError(f"role_by must be one of {ROLE_BY}: {role_by!r}")
    else:
        role_by = None
    if kind not in _KINDS:
        raise ValueError(f"kind must be one of {_KINDS}: {kind!r}")
    if not (label or "").strip():
        raise ValueError("label (日本語) は必須です")
    if not _ISO_AT.match(at or ""):
        raise ValueError(f"at must be an ISO datetime: {at!r}")
    if declined_standard:
        _check_iri(declined_standard)
    if drafted_by is not None and drafted_by not in DRAFTED_BY:
        raise ValueError(f"drafted_by must be one of {DRAFTED_BY}: {drafted_by!r}")
    if slug in RESERVED_SLUGS:
        raise ValueError(f"slug {slug!r} は予約語です（知識の関係の名前と取り違えるため）")
    if not cqs and not theme_id:
        raise TermError(
            "用語は、問いを 1 つ以上添えて作ります"
            "（テーマの問いに関係でつなぐ場合は theme_id を渡す）"
        )
    term = SharedTerm(
        iri=iri,
        slug=slug,
        kind=kind,
        label=label.strip(),
        label_en=(label_en or "").strip() or None,
        comment=(comment or "").strip() or None,
        created_at=at,
        declined_standard=declined_standard or None,
        declined_reason=(declined_reason or "").strip() or None,
        aliases=clean_aliases(aliases),
        drafted_by=drafted_by,
        confirmed_at=at if drafted_by else None,
        role=role,
        role_by=role_by,
    )
    tools = default_cq_tools(term, cqs)
    _lint_or_raise(tools)
    _read_cq_tools(root)  # abort now if the yaml is unreadable (nothing written yet)
    if await _ask(client, f"ASK {{ GRAPH <{SHARED_VOCAB_GRAPH}> {{ <{iri}> ?p ?o }} }}"):
        raise TermExists(f"{slug!r} はすでにあります。既存の用語を使ってください")

    rdf_type = f"{_RDFS}Class" if kind == "class" else f"{_RDF}Property"
    triples = [
        f"<{iri}> a <{rdf_type}>",
        f"<{iri}> <{_RDFS}label> {_lit(term.label, 'ja')}",
    ]
    if term.label_en:
        triples.append(f"<{iri}> <{_RDFS}label> {_lit(term.label_en, 'en')}")
    if term.comment:
        triples.append(f"<{iri}> <{_RDFS}comment> {_lit(term.comment, 'ja')}")
    if term.declined_standard:
        triples.append(f"<{iri}> <{XW}declinedStandard> <{term.declined_standard}>")
    if term.declined_reason:
        triples.append(f"<{iri}> <{XW}declinedReason> {_lit(term.declined_reason)}")
    triples.extend(f"<{iri}> <{_SKOS_ALT}> {_lit(a)}" for a in term.aliases)
    if term.drafted_by:
        triples.append(f"<{iri}> <{XW}draftedBy> {_lit(term.drafted_by)}")
        triples.append(f'<{iri}> <{XW}confirmedAt> "{at}"^^<{_XSD}dateTime>')
    if term.role:
        triples.append(f"<{iri}> <{XW}role> {_lit(term.role)}")
        triples.append(f"<{iri}> <{XW}roleBy> {_lit(term.role_by or 'human')}")
        triples.append(f'<{iri}> <{XW}roleAt> "{at}"^^<{_XSD}dateTime>')
    triples.append(f'<{iri}> <{_PROV}generatedAtTime> "{at}"^^<{_XSD}dateTime>')
    # Order: files first (scaffold + CQ upsert), then the store INSERT. If the INSERT
    # fails the CQs just written are taken back out by name, so a retry is not a
    # TermExists and no CQ outlives a term that was never minted.
    ticket.touch(_rt.KIND_TERMS)  # 最初の書き込みの前に
    _scaffold(root)
    if tools:  # theme_id 付きで問い 0 件の語は、書くツールが無い（要因の概念）
        _write_cq_tools(root, tools)
    try:
        await outer_marks.write_update(
            client,
            f"INSERT DATA {{ GRAPH <{SHARED_VOCAB_GRAPH}> {{ {' . '.join(triples)} }} }}",
            [SHARED_VOCAB_GRAPH],
        )
    except BaseException:
        if tools:
            remove_registry_query_tools_by_name(root, REGISTRY_ID, [t["name"] for t in tools])
        raise
    ticket.note_placed(_rt.term_fact(iri, term.label), "")
    await recompute_wired(client, root)
    out = asdict(term)
    out["aliases"] = list(term.aliases)
    return out


async def _read_terms(client: Any) -> list[SharedTerm]:
    rows = await _bindings(
        client,
        f"SELECT ?s ?p ?o WHERE {{ GRAPH <{SHARED_VOCAB_GRAPH}> {{ ?s a ?t . ?s ?p ?o . "
        f"VALUES ?t {{ <{_RDFS}Class> <{_RDF}Property> }} }} }}",
    )
    acc: dict[str, dict[str, Any]] = {}
    for b in rows:
        s = b["s"]["value"]
        slug = slug_of(s)
        if slug is None:
            continue
        d = acc.setdefault(
            s,
            {"slug": slug, "kind": None, "ja": [], "en": [], "plain": [], "comment": [], "alt": []},
        )
        p, o = b["p"]["value"], b["o"]
        v = o["value"]
        lang = (o.get("xml:lang") or "").lower()
        if p == f"{_RDF}type":
            if v == f"{_RDFS}Class":
                d["kind"] = "class"
            elif v == f"{_RDF}Property" and d["kind"] is None:
                d["kind"] = "property"
        elif p == f"{_RDFS}label":
            d["en" if lang.startswith("en") else "ja" if lang.startswith("ja") else "plain"].append(
                v
            )
        elif p == f"{_RDFS}comment":
            d["comment"].append(v)
        elif p == f"{XW}declinedStandard":
            d["ds"] = v
        elif p == f"{XW}declinedReason":
            d["dr"] = v
        elif p == _SKOS_ALT:
            d["alt"].append(v)
        elif p == f"{XW}draftedBy":
            d["by"] = v
        elif p == f"{XW}confirmedAt":
            d["conf"] = v
        elif p == f"{XW}role":
            d["role"] = v
        elif p == f"{XW}roleBy":
            d["role_by"] = v
        elif p == f"{_PROV}generatedAtTime":
            d["at"] = v
    out: list[SharedTerm] = []
    for iri, d in acc.items():
        labels = sorted(d["ja"]) or sorted(d["plain"]) or sorted(d["en"])
        out.append(
            SharedTerm(
                iri=iri,
                slug=d["slug"],
                kind=d["kind"] or "class",
                label=labels[0] if labels else d["slug"],
                label_en=sorted(d["en"])[0] if d["en"] else None,
                comment=sorted(d["comment"])[0] if d["comment"] else None,
                created_at=d.get("at", ""),
                declined_standard=d.get("ds"),
                declined_reason=d.get("dr"),
                aliases=tuple(sorted(set(d["alt"]), key=lambda a: (normalize_label(a), a))),
                drafted_by=d.get("by"),
                confirmed_at=d.get("conf"),
                role=d["role"] if d.get("role") in ROLES else None,
                role_by=d.get("role_by") if d.get("role") in ROLES else None,
            )
        )
    return sorted(out, key=lambda t: t.slug)


async def set_term_role(
    client: Any,
    slug: str,
    role: str | None,
    *,
    at: str,
    by: str = "human",
    ticket: _rt.RecordTicket,
) -> dict:
    """語の役割の札を置き換える（``role=None`` で外す）。

    * :class:`TermNotFound` — その語が無い;
    * ``ValueError`` — 項目（property）の語・``role`` が :data:`~asterism.crosswalk_runtime.ROLES`
      に無い・``by`` が :data:`ROLE_BY` に無い・``at`` が ISO でない。

    札を変えても、既にある線は調べ直さない（外すのは人）。更新後の :class:`SharedTerm` を
    dict で返す。

    ``ticket`` (必須) — 記録の札。役割の札は属性で語の集合は変えない（触った種類だけ知らせる）。"""
    ticket = _rt.require_ticket(ticket, "set_term_role")
    ticket.touch(_rt.KIND_TERMS)
    iri = term_iri(slug)
    if role is not None and role not in ROLES:
        raise ValueError(f"role must be one of {ROLES}: {role!r}")
    if by not in ROLE_BY:
        raise ValueError(f"by must be one of {ROLE_BY}: {by!r}")
    if not _ISO_AT.match(at or ""):
        raise ValueError(f"at must be an ISO datetime: {at!r}")
    term = next((t for t in await _read_terms(client) if t.iri == iri), None)
    if term is None:
        raise TermNotFound(f"{slug!r} という用語はありません")
    if term.kind != "class":
        raise ValueError("役割の札は種類の語にだけ付けられます")
    clear = (
        f"DELETE WHERE {{ GRAPH <{SHARED_VOCAB_GRAPH}> {{ <{iri}> <{XW}role> ?o }} }} ;"
        f"DELETE WHERE {{ GRAPH <{SHARED_VOCAB_GRAPH}> {{ <{iri}> <{XW}roleBy> ?o }} }} ;"
        f"DELETE WHERE {{ GRAPH <{SHARED_VOCAB_GRAPH}> {{ <{iri}> <{XW}roleAt> ?o }} }}"
    )
    if role is None:
        await outer_marks.write_update(client, clear, [SHARED_VOCAB_GRAPH], outer_first=True)
    else:
        await outer_marks.write_update(
            client,
            f"{clear} ;"
            f"INSERT DATA {{ GRAPH <{SHARED_VOCAB_GRAPH}> {{ "
            f"<{iri}> <{XW}role> {_lit(role)} . <{iri}> <{XW}roleBy> {_lit(by)} . "
            f'<{iri}> <{XW}roleAt> "{at}"^^<{_XSD}dateTime> }} }}',
            [SHARED_VOCAB_GRAPH],
            outer_removal=clear,  # 先に流すのは消す部分だけ
        )
    now = next(t for t in await _read_terms(client) if t.iri == iri)
    out = asdict(now)
    out["aliases"] = list(now.aliases)
    return out


async def term_provenance(client: Any, iri: str) -> dict[str, str] | None:
    """A minted term's provenance, read only: ``{"drafted_by": "ai"|"human", "at": iso}``.

    ``drafted_by`` is ``"ai"`` when ``xw:draftedBy`` was written (an AI draft a person
    adopted), else ``"human"``; ``at`` is ``xw:confirmedAt`` (else ``prov:generatedAtTime``).
    ``None`` when the term is not in the shared graph. Nothing is written."""
    _check_iri(iri)
    rows = await _bindings(
        client,
        f"SELECT ?p ?o WHERE {{ GRAPH <{SHARED_VOCAB_GRAPH}> {{ <{iri}> ?p ?o }} "
        f"VALUES ?p {{ <{XW}draftedBy> <{XW}confirmedAt> <{_PROV}generatedAtTime> }} }}",
    )
    if not rows:
        return None
    got = {b["p"]["value"]: b["o"]["value"] for b in rows}
    by = got.get(f"{XW}draftedBy")
    return {
        "drafted_by": by if by in DRAFTED_BY else "human",
        "at": got.get(f"{XW}confirmedAt") or got.get(f"{_PROV}generatedAtTime") or "",
    }


async def ontology_terms(client: Any) -> dict[str, str]:
    """Every class / property in a dataset's ontology graph → that dataset's id (the
    last segment of ``…/graph/ontology/{id}``). On an IRI that two datasets declare,
    the id that sorts first wins (deterministic)."""
    rows = await _bindings(
        client,
        "SELECT DISTINCT ?s ?g WHERE { GRAPH ?g { ?s a ?t } "
        f"VALUES ?t {{ <{_RDFS}Class> <{_RDF}Property> }} "
        f'FILTER(isIRI(?s) && STRSTARTS(STR(?g), "{substrate.ONTOLOGY_GRAPH_BASE}")) }} '
        "ORDER BY ?g ?s",
    )
    out: dict[str, str] = {}
    for b in rows:
        g = b["g"]["value"]
        out.setdefault(b["s"]["value"], g[len(substrate.ONTOLOGY_GRAPH_BASE) :])
    return out


async def _display_labels(client: Any, iris: list[str]) -> dict[str, str]:
    """rdfs:label (ja first) of ``iris`` from the dataset ontology graphs + the shared
    graph; falls back to the IRI's local name."""
    out: dict[str, str] = {}
    safe = sorted({i for i in iris if _IRI.match(i)})
    if safe:
        values = " ".join(f"<{i}>" for i in safe)
        rows = await _bindings(
            client,
            "SELECT ?s ?l WHERE { GRAPH ?g { ?s "
            f"<{_RDFS}label> ?l }} VALUES ?s {{ {values} }} "
            f'FILTER(STRSTARTS(STR(?g), "{substrate.ONTOLOGY_GRAPH_BASE}") '
            f"|| ?g = <{SHARED_VOCAB_GRAPH}>) }}",
        )
        ranked: dict[str, tuple[int, str]] = {}
        for b in rows:
            lang = (b["l"].get("xml:lang") or "").lower()
            rank = 0 if lang.startswith("ja") else 1 if not lang else 2
            cand = (rank, b["l"]["value"])
            cur = ranked.get(b["s"]["value"])
            if cur is None or cand < cur:
                ranked[b["s"]["value"]] = cand
        out = {k: v[1] for k, v in ranked.items()}
    for i in iris:
        out.setdefault(i, _local(i))
    return out


_REL_BY_IRI = {v: k for k, v in ALIGN_RELATIONS.items()}


async def _alignment_lines(client: Any) -> list[tuple[str, str, str]]:
    """(source, relation key, target) for every semantic line in the alignment graph."""
    align = relation_catalog.align_relations()  # 足した関係の述語も読み戻す（呼ぶたびに引く）
    rel_by_iri = {v: k for k, v in align.items()}
    values = " ".join(f"<{v}>" for v in align.values())
    rows = await _bindings(
        client,
        f"SELECT ?s ?r ?t WHERE {{ GRAPH <{ALIGNMENT_GRAPH}> {{ ?s ?r ?t }} "
        f"VALUES ?r {{ {values} }} FILTER(isIRI(?s) && isIRI(?t)) }} ORDER BY ?s ?r ?t",
    )
    return [
        (b["s"]["value"], rel_by_iri[b["r"]["value"]], b["t"]["value"])
        for b in rows
        if b["r"]["value"] in rel_by_iri
    ]


async def list_terms(client: Any, root: Path | str) -> list[dict]:
    """Every minted term with what hangs under it (``narrower``), the standards it is
    tied to (``standards``), its CQs (``cqs``) and whether anything answers
    (``answering_datasets`` / ``wired``, read from ``wired.json``). Sorted by slug."""
    terms = await _read_terms(client)
    if not terms:
        return []
    shared = {t.iri for t in terms}
    onto = await ontology_terms(client)
    ns = known_namespaces()
    lines = await _alignment_lines(client)
    kinds: dict[str, tuple[str, str | None]] = {}

    def kind_of(iri: str) -> tuple[str, str | None]:
        if iri not in kinds:
            kinds[iri] = classify_endpoint(
                iri, ontology_terms=onto, shared_iris=shared, known_namespaces=ns
            )
        return kinds[iri]

    narrower: dict[str, dict[str, dict]] = {t.iri: {} for t in terms}
    standards: dict[str, list[dict]] = {t.iri: [] for t in terms}
    for src, rel, tgt in lines:
        sub = rel in ("subClassOf", "subPropertyOf")
        eq = rel in ("equivalentClass", "equivalentProperty")
        if sub and tgt in narrower and kind_of(src)[0] in ("dataset", "perspective"):
            narrower[tgt][src] = {
                "iri": src,
                "kind": kind_of(src)[0],
                "dataset_id": kind_of(src)[1],
            }
        if eq:
            for me, other in ((tgt, src), (src, tgt)):
                if me in narrower and kind_of(other)[0] in ("dataset", "perspective"):
                    narrower[me][other] = {
                        "iri": other,
                        "kind": kind_of(other)[0],
                        "dataset_id": kind_of(other)[1],
                    }
        if (
            src in standards
            and rel in ("equivalentClass", "equivalentProperty", "hasQuantityKind")
            and kind_of(tgt)[0] == "standard"
        ):
            standards[src].append({"iri": tgt, "relation": rel})

    need = sorted({n for per in narrower.values() for n in per})
    labels = await _display_labels(client, need) if need else {}
    wired = load_wired(root)
    raw_tools = _read_cq_tools(root)
    out: list[dict] = []
    for t in terms:
        n = wired.get(t.iri, 0)
        cqs = []
        for tool in raw_tools:
            for_terms = [str(x) for x in (tool.get("for_terms") or [])]
            if t.iri in for_terms:
                cqs.append(
                    {
                        "tool_name": str(tool.get("name")),
                        "title": str(tool.get("title", tool.get("name"))),
                        "answering_datasets": answering_of(wired, for_terms),
                    }
                )
        nar = [
            {**e, "label": labels.get(e["iri"], _local(e["iri"]))}
            for e in sorted(narrower[t.iri].values(), key=lambda e: (e["kind"], e["iri"]))
        ]
        d = asdict(t)
        d.update(
            aliases=list(t.aliases),
            narrower=nar,
            standards=sorted(standards[t.iri], key=lambda e: (e["iri"], e["relation"])),
            cqs=cqs,
            answering_datasets=n,
            wired=is_wired(n),
        )
        out.append(d)
    return out


async def remove_term(
    client: Any, root: Path | str, slug: str, *, ticket: _rt.RecordTicket
) -> None:
    """Withdraw a minted term. Refused (:class:`TermHasLines`) while ANY alignment
    line touches it. Its CQs go with it: a tool whose only term this is is deleted, a
    tool over several terms is NOT edited (that would leave a question whose shape no
    longer matches its query): a term such a question uses cannot be withdrawn
    (:class:`TermHasLines`, "問い『…』が使っています") until the question goes.

    ``ticket`` (必須) — 記録の札。外した語を札に知らせる。"""
    ticket = _rt.require_ticket(ticket, "remove_term")
    iri = term_iri(slug)
    if not await _ask(client, f"ASK {{ GRAPH <{SHARED_VOCAB_GRAPH}> {{ <{iri}> ?p ?o }} }}"):
        raise TermNotFound(f"{slug!r} という用語はありません")
    if await _ask(
        client,
        f"ASK {{ GRAPH <{ALIGNMENT_GRAPH}> {{ {{ <{iri}> ?p ?o }} UNION {{ ?s ?p <{iri}> }} }} }}",
    ):
        raise TermHasLines("線が残っています。先に線を外してください")
    existing = _read_cq_tools(root)  # abort before writing when unreadable
    for tool in existing:
        for_terms = {str(x) for x in (tool.get("for_terms") or [])}
        if iri in for_terms and len(for_terms) >= 2:
            raise TermHasLines(f"問い『{tool.get('title') or tool.get('name')}』が使っています")
    ticket.touch(_rt.KIND_TERMS)  # 最初の書き込みの前に
    await outer_marks.write_update(
        client,
        f"DELETE WHERE {{ GRAPH <{SHARED_VOCAB_GRAPH}> {{ <{iri}> ?p ?o }} }}",
        [SHARED_VOCAB_GRAPH],
        outer_first=True,  # 外す向き: 外側が先。外せなければ操作も失敗
    )
    ticket.note_removed(_rt.term_fact(iri), "")
    kept = [t for t in existing if iri not in [str(x) for x in (t.get("for_terms") or [])]]
    if kept != existing:
        _save_cq_tools(root, kept)
    await recompute_wired(client, root)


# ---------------------------------------------------------------------------
# Answering datasets / wired
# ---------------------------------------------------------------------------


async def answering_datasets(client: Any, term_iris: list[str]) -> dict[str, int]:
    """term IRI → number of published DATASETS that answer it, in ONE aggregate query.

    A dataset answers a term when one of its terms reaches it by the upward path
    (length 0 included, so a direct use counts) and has individuals (class) / values
    (property) in its data graph. Only dataset data graphs are read: the hub graphs
    (old ``…/canonical/crosswalk`` and new) and the alignment graph are left out, and
    version graphs fold onto their dataset id so one dataset counts once. With no
    published dataset graph nothing is sent to the store and every count is 0."""
    iris = sorted(set(term_iris))
    out = dict.fromkeys(iris, 0)
    for i in iris:
        _check_iri(i)
    if not iris:
        return out
    graphs = [g for g in await substrate.canonical_graphs(client) if not _is_hub_or_alignment(g)]
    graphs = [g for g in graphs if substrate.dataset_id_of_canonical_graph(g)]
    if not graphs:
        return out
    t_values = " ".join(f"<{i}>" for i in iris)
    g_values = " ".join(f"<{g}>" for g in sorted(set(graphs)))
    a = f"GRAPH <{ALIGNMENT_GRAPH}>"
    # Four branches (class / property × direct / via a line). The direct branch binds
    # ?k = ?t itself, so a term no line mentions still counts (a zero-length path over a
    # variable subject only visits nodes of the active graph, so it is not relied on).
    branches = [
        f"{{ VALUES ?t {{ {t_values} }} BIND(?t AS ?k) GRAPH ?g {{ ?e a ?k }} }}",
        f"{{ VALUES ?t {{ {t_values} }} {a} {{ ?k {UPPER_PATH_CLASS} ?t }} "
        "GRAPH ?g { ?e a ?k } }",
        f"{{ VALUES ?t {{ {t_values} }} BIND(?t AS ?k) GRAPH ?g {{ ?e ?k ?v }} }}",
        f"{{ VALUES ?t {{ {t_values} }} {a} {{ ?k {UPPER_PATH_PROPERTY} ?t }} "
        "GRAPH ?g { ?e ?k ?v } }",
    ]
    query = (
        "SELECT DISTINCT ?t ?g WHERE { "
        f"VALUES ?g {{ {g_values} }} " + " UNION ".join(branches) + " }"
    )
    seen: dict[str, set[str]] = {i: set() for i in iris}
    for b in await _bindings(client, query):
        t, g = b["t"]["value"], b["g"]["value"]
        did = substrate.dataset_id_of_canonical_graph(g)
        if t in seen and did:
            seen[t].add(did)
    return {i: len(seen[i]) for i in iris}


async def knowledge_counts(client: Any) -> dict[str, int]:
    """term IRI → number of confirmed KNOWLEDGE lines the term is an end of (``to`` or
    ``from``) in the alignment graph: ``isPartOf`` / ``lowers`` / ``raises`` /
    ``affects`` (:data:`~asterism.crosswalk_runtime.KNOWLEDGE_RELATIONS`).

    A term with one or more is not an orphan even when no dataset answers it (利用者裁定
    2026-10-20・design.md §15.2): Ask / MCP answer "knowledge N, data 0" with who decided
    it and when. A term no knowledge line touches is absent. Reads the alignment graph
    only — never a dataset's data graph — so it works with no published dataset."""
    align = relation_catalog.align_relations()
    values = " ".join(f"<{align[r]}>" for r in relation_catalog.knowledge_relations())
    rows = await _bindings(
        client,
        f"SELECT DISTINCT ?s ?r ?t WHERE {{ GRAPH <{ALIGNMENT_GRAPH}> {{ ?s ?r ?t }} "
        f"VALUES ?r {{ {values} }} FILTER(isIRI(?s) && isIRI(?t)) }}",
    )
    out: dict[str, int] = {}
    for b in rows:
        for end in {b["s"]["value"], b["t"]["value"]}:  # a line counts once per end
            out[end] = out.get(end, 0) + 1
    return out


async def recompute_wired(
    client: Any, root: Path | str, *, at: str | None = None
) -> dict[str, int]:
    """Recount every minted term's answering datasets and write
    ``registry/vocab-shared/wired.json`` (``{"terms": {iri: n}, "at": …}``, tmp →
    replace), and beside it ``knowledge.json`` (same shape: term → confirmed knowledge
    lines, :func:`knowledge_counts`). Returns the wired ``{iri: n}`` (what callers have
    always got; read the knowledge with :func:`load_knowledge`)."""
    counts = await answering_datasets(client, await minted_iris(client))
    knowledge = await knowledge_counts(client)
    stamp = at or datetime.now(UTC).isoformat()
    _atomic_write(
        _dir(root) / _WIRED_FILE,
        json.dumps({"terms": counts, "at": stamp}, indent=2, ensure_ascii=False, sort_keys=True),
    )
    _atomic_write(
        _dir(root) / _KNOWLEDGE_FILE,
        json.dumps({"terms": knowledge, "at": stamp}, indent=2, ensure_ascii=False, sort_keys=True),
    )
    return counts


# ---------------------------------------------------------------------------
# 「ひとこと決める」の帰結の試算（store には書かない）と、外した提案
# ---------------------------------------------------------------------------

_SUBSUMPTION_RELS = relation_catalog.subsumption_predicates()
# 輪を調べる辺（上へ辿る線と、同じものを言う線）。目録の述語の ``cycle_rels``
_CLASS_RELS = relation_catalog.predicate("subClassOf").cycle_rels
_PROP_RELS = relation_catalog.predicate("subPropertyOf").cycle_rels
_Edge = tuple[str, str, str]


def cycle_rels(relation: str) -> tuple[str, ...] | None:
    """``relation`` の線を足したとき循環を調べる辺の種類（:func:`_down_set` の ``rels``）。
    循環を拒まない述語（``lowers`` / ``raises`` / ``affects`` ほか）は ``None``。
    ``assert_alignment`` の検査（:data:`~asterism.crosswalk_runtime._SUBSUMPTION`）と同じ表。"""
    return relation_catalog.cycle_rels(relation)


def _down_set(term: str, edges: Iterable[_Edge], rels: tuple[str, ...]) -> set[str]:
    """``term`` へ上位パス（⊂ ・≡ の両向き）で届く語の集合（``term`` 自身を含む）。

    :data:`UPPER_PATH_CLASS` / :data:`UPPER_PATH_PROPERTY` と同じ意味を Python で辿る:
    ``(s ⊂ t)`` は s → t の 1 歩、``(s ≡ t)`` は両向きの 1 歩。store には何も書かない。"""
    preds: dict[str, set[str]] = {}
    for s, r, t in edges:
        if r not in rels:
            continue
        preds.setdefault(t, set()).add(s)
        if r.startswith("equivalent"):
            preds.setdefault(s, set()).add(t)
    seen = {term}
    stack = [term]
    while stack:
        cur = stack.pop()
        for p in preds.get(cur, ()):
            if p not in seen:
                seen.add(p)
                stack.append(p)
    return seen


def _count_answering(
    terms: Iterable[str],
    edges: set[_Edge],
    class_use: dict[str, set[str]],
    prop_use: dict[str, set[str]],
) -> dict[str, int]:
    """:func:`answering_datasets` と同じ規則を、線の集合 ``edges`` の上で数える。

    データセットは、その種類（``class_use``）が上位パスで語に届く、または項目
    （``prop_use``）が項目の上位パスで語に届くとき、その語に答える（長さ 0 を含む）。"""
    out: dict[str, int] = {}
    for t in terms:
        dc = _down_set(t, edges, _CLASS_RELS)
        dp = _down_set(t, edges, _PROP_RELS)
        hit = {d for d, ks in class_use.items() if ks & dc} | {
            d for d, ps in prop_use.items() if ps & dp
        }
        out[t] = len(hit)
    return out


async def _usage_by_dataset(
    client: Any, predicates: Iterable[str]
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """データセット id → 使っている種類の集合・項目（``predicates`` のうち）の集合。

    種類・項目とも、公開済みの版 graph（ハブと線の graph を除く）を、``predicates`` の
    語だけに絞った SPARQL（``VALUES``）で引く。``kind_counts`` の行数上限（5000 行で打ち切り）
    には従わない — 打ち切られると後ろの graph の種類が丸ごと欠け、試算が実際の
    :func:`recompute_wired` より小さくなるため。版 graph はデータセット id に畳む（1 つの
    データセットは 1 回）。"""
    terms = sorted({p for p in predicates if _IRI.match(p)})
    graphs = [g for g in await substrate.canonical_graphs(client) if not _is_hub_or_alignment(g)]
    graphs = [g for g in graphs if substrate.dataset_id_of_canonical_graph(g)]
    class_use: dict[str, set[str]] = {}
    prop_use: dict[str, set[str]] = {}
    if terms and graphs:
        g_values = " ".join(f"<{g}>" for g in sorted(set(graphs)))
        t_values = " ".join(f"<{p}>" for p in terms)
        rows = await _bindings(
            client,
            f"SELECT DISTINCT ?g ?c WHERE {{ VALUES ?g {{ {g_values} }} "
            f"VALUES ?c {{ {t_values} }} GRAPH ?g {{ ?e a ?c }} }}",
        )
        for b in rows:
            did = substrate.dataset_id_of_canonical_graph(b["g"]["value"])
            if did:
                class_use.setdefault(did, set()).add(b["c"]["value"])
        rows = await _bindings(
            client,
            f"SELECT DISTINCT ?g ?p WHERE {{ VALUES ?g {{ {g_values} }} "
            f"VALUES ?p {{ {t_values} }} GRAPH ?g {{ ?e ?p ?v }} }}",
        )
        for b in rows:
            did = substrate.dataset_id_of_canonical_graph(b["g"]["value"])
            if did:
                prop_use.setdefault(did, set()).add(b["p"]["value"])
    return class_use, prop_use


async def preview_alignment(
    client: Any,
    registry_root: Path | str,
    source: str,
    target: str,
    relation: str,
    *,
    remove: bool = False,
) -> dict:
    """線を 1 本足した（``remove=True`` なら外した）あとの「用語ごとの答えるデータセット数」
    を、**store に書かずに**試算する。

    現在の線（:func:`_alignment_lines`）と種類・項目の使われ方（:func:`_usage_by_dataset`）
    を読み、仮の線 1 本を足し引きした集合の上で Python が上位パスを辿って数える。結果は、
    実際に ``assert_alignment`` → :func:`recompute_wired` した値と一致する（統合テストで固定）。

    戻り値: ``{valid, reason, questions: [{tool_name, title, before, after}],
    terms: [{iri, label, before, after}]}``。``reason`` は ``same`` / ``unminted`` /
    ``mixed`` / ``role`` / ``cycle``（``valid`` のときは ``None``）。向きの無い関係は
    :func:`~asterism.crosswalk_runtime.canonical_ends` で並べ替えてから試算する。
    ``valid=False`` では ``questions`` と ``terms`` は空。``before`` は ``wired.json``
    （その語が無ければ同じ計算）。

    ``ValueError`` — 関係が閉集合に無い・IRI の形が不正。"""
    if relation not in relation_catalog.align_relations():
        names = sorted(relation_catalog.align_relations())
        raise ValueError(f"relation must be one of {names}, got {relation!r}")
    _check_iri(source)
    _check_iri(target)
    source, target = canonical_ends(relation, source, target)

    def refused(reason: str) -> dict:
        return {"valid": False, "reason": reason, "questions": [], "terms": []}

    lines = await _alignment_lines(client)
    edges: set[_Edge] = set(lines)
    one: _Edge = (source, relation, target)
    if remove:
        after_edges = edges - {one}
    else:
        ctx = await _endpoint_context(client)
        if "shared_unminted" in (_kind_of(source, ctx)[0], _kind_of(target, ctx)[0]):
            return refused("unminted")
        if source == target:
            return refused("same")
        try:
            _check_same_shape(
                relation, source, target, await _declared_shapes(client, [source, target])
            )
        except ValueError:
            return refused("mixed")
        if relation in relation_catalog.role_rules():
            roles = await _declared_roles(client, [source, target])
            try:
                check_roles(relation, roles.get(source), roles.get(target))
            except ValueError:
                return refused("role")
        rels = cycle_rels(relation)
        if rels is not None and target in _down_set(source, edges, rels):
            return refused("cycle")
        after_edges = edges | {one}

    minted = await minted_iris(client)
    nodes = {x for e in edges | after_edges for x in (e[0], e[2])} | set(minted)
    class_use, prop_use = await _usage_by_dataset(client, nodes)
    computed = _count_answering(minted, edges, class_use, prop_use)
    after = _count_answering(minted, after_edges, class_use, prop_use)
    wired = load_wired(registry_root)
    before = {i: wired[i] if i in wired else computed[i] for i in minted}

    shown = {i for i in minted if before[i] != after[i] or i in (source, target)}
    label_of = {t.iri: t.label for t in await _read_terms(client)}
    terms = [
        {"iri": i, "label": label_of.get(i, _local(i)), "before": before[i], "after": after[i]}
        for i in sorted(shown)
    ]
    try:
        raw_tools = _read_cq_tools(registry_root)
    except TermError:
        raw_tools = []
    questions: list[dict] = []
    for tool in raw_tools:
        for_terms = [str(x) for x in (tool.get("for_terms") or [])]
        if not shown.intersection(for_terms):
            continue
        questions.append(
            {
                "tool_name": str(tool.get("name")),
                "title": str(tool.get("title", tool.get("name"))),
                "before": answering_of(before, for_terms),
                "after": answering_of(after, for_terms),
            }
        )
    return {"valid": True, "reason": None, "questions": questions, "terms": terms}


#: 概念の却下（「この概念は出さない」）の ``term`` の固定値。鍵は ``subject``
#: （``concept:<normalize_label(label_ja)>``）に持つ。
CONCEPT_DISMISS_TERM = "concept"
CONCEPT_SUBJECT_PREFIX = "concept:"


def concept_subject(label_ja: str) -> str:
    """概念の却下の鍵 ``concept:<normalize_label(label_ja)>``。"""
    return f"{CONCEPT_SUBJECT_PREFIX}{normalize_label(label_ja)}"


def load_dismissed(root: Path | str) -> list[dict]:
    """外した提案 ``[{subject, term, at, relation?}]``（``dismissed.json``・無い／壊れていれば
    ``[]``）。``relation`` が無い行は従来の「当てはまるものは無い」、あれば関係の却下
    （その述語で ``subject`` → ``term`` と結ばない）。概念の却下は ``term="concept"``。"""
    try:
        data = json.loads((_dir(root) / _DISMISSED_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    out: list[dict] = []
    for d in data:
        if not (
            isinstance(d, dict)
            and isinstance(d.get("subject"), str)
            and isinstance(d.get("term"), str)
        ):
            continue
        row = {"subject": d["subject"], "term": d["term"], "at": str(d.get("at", ""))}
        if isinstance(d.get("relation"), str) and d["relation"]:
            row["relation"] = d["relation"]
        out.append(row)
    return out


def _save_dismissed(root: Path | str, rows: list[dict]) -> None:
    _atomic_write(_dir(root) / _DISMISSED_FILE, json.dumps(rows, indent=2, ensure_ascii=False))


def _same_dismissal(r: dict, subject: str, term: str, relation: str | None) -> bool:
    if r.get("relation") != relation:
        return False
    if r["subject"] == subject and r["term"] == term:
        return True
    # 向きの無い関係は、両端の順を問わず同じ却下
    symmetric = relation_catalog.symmetric_predicates()
    return relation in symmetric and r["subject"] == term and r["term"] == subject


def dismiss_fit(
    root: Path | str, subject: str, term: str, *, at: str, relation: str | None = None
) -> bool:
    """「当てはまるものは無い」: ``subject`` に ``term`` を提案しないと決める。冪等（同じ対は
    1 件・最初の ``at`` を残す）。新しく足したら ``True``。

    ``term`` は絶対 IRI。``subject`` は提案を受ける側の鍵 — 公開済みの種類・項目なら IRI、
    まだ公開前の列・種類なら画面が付ける鍵（``column:…``）でもよい（空・制御文字は不可）。

    拡張（design.md §15.2 却下の保存）:

    * ``relation`` を渡すと **関係の却下**（:data:`ALIGN_RELATIONS` の述語で
      ``subject`` → ``term`` と結ぶ下書きを次から出さない）。同じ対でも ``relation`` が違えば
      別の行。``term`` は IRI か、概念の鍵（``concept:…``。まだ置かれていない概念どうしの関係）。
    * **概念の却下**は ``subject=concept_subject(label)``・``term="concept"`` の固定値
      （``relation`` なし）。鍵は ``subject``。"""
    if (
        not isinstance(subject, str)
        or not subject.strip()
        or len(subject) > 1000
        or any(ord(c) < 32 for c in subject)
    ):
        raise ValueError(f"subject must be a non-empty key: {subject!r}")
    if relation is not None:
        if relation not in relation_catalog.align_relations():
            names = sorted(relation_catalog.align_relations())
            raise ValueError(f"relation must be one of {names}: {relation!r}")
        if not term.startswith(CONCEPT_SUBJECT_PREFIX):
            _check_iri(term)
        elif not term[len(CONCEPT_SUBJECT_PREFIX) :].strip() or any(ord(c) < 32 for c in term):
            raise ValueError(f"term must be a non-empty key: {term!r}")
    elif subject.startswith(CONCEPT_SUBJECT_PREFIX):
        if subject == CONCEPT_SUBJECT_PREFIX or term != CONCEPT_DISMISS_TERM:
            raise ValueError(
                f"a concept dismissal needs term={CONCEPT_DISMISS_TERM!r}: {subject!r}, {term!r}"
            )
    else:
        _check_iri(term)
    rows = load_dismissed(root)
    if any(_same_dismissal(r, subject, term, relation) for r in rows):
        return False
    row = {"subject": subject, "term": term, "at": at}
    if relation is not None:
        row["relation"] = relation
    rows.append(row)
    _save_dismissed(root, rows)
    return True


def undismiss_fit(
    root: Path | str, subject: str, term: str, *, relation: str | None = None
) -> bool:
    """外した提案を戻す。冪等。消したら ``True``。``relation`` は :func:`dismiss_fit` と同じ
    対応（無ければ従来の行だけ、あれば関係の行だけを消す）。"""
    rows = load_dismissed(root)
    kept = [r for r in rows if not _same_dismissal(r, subject, term, relation)]
    if len(kept) == len(rows):
        return False
    _save_dismissed(root, kept)
    return True


def is_dismissed(
    dismissed: Iterable[dict], subject: str, term: str, relation: str | None = None
) -> bool:
    """``(subject, term)``（``relation`` 付きなら関係の行）が外されているか。``relation``
    無しは従来どおり — 関係の行は数えない（「当てはまるものは無い」とは別の決め）。"""
    return any(_same_dismissal(r, subject, term, relation) for r in dismissed)


# ---------------------------------------------------------------------------
# Upper map (ADR §2.6) — collapses dataset terms onto the top shared term
# ---------------------------------------------------------------------------


async def _upper_for(client: Any, rels: tuple[str, ...], path: str) -> dict[str, str]:
    rel_values = " ".join(f"<{ALIGN_RELATIONS[r]}>" for r in rels)
    keys = {
        b["x"]["value"]
        for b in await _bindings(
            client,
            f"SELECT DISTINCT ?x WHERE {{ GRAPH <{ALIGNMENT_GRAPH}> {{ "
            f"{{ ?x ?r ?y }} UNION {{ ?y ?r ?x }} }} VALUES ?r {{ {rel_values} }} "
            "FILTER(isIRI(?x) && isIRI(?y)) }",
        )
    }
    reach: dict[str, set[str]] = {k: set() for k in keys}
    rows = await _bindings(
        client,
        f"SELECT DISTINCT ?x ?up WHERE {{ GRAPH <{ALIGNMENT_GRAPH}> {{ ?x {path} ?up }} "
        f'FILTER(isIRI(?x) && STRSTARTS(STR(?up), "{SV}")) }}',
    )
    for b in rows:
        x, up = b["x"]["value"], b["up"]["value"]
        if x in reach and slug_of(up):
            reach[x].add(up)
    out: dict[str, str] = {}

    def is_top(u: str) -> bool:
        # A "top" term reaches nothing above itself: everything it reaches reaches it
        # back (≡ makes mutual reachability, which is not "above").
        return all(v == u or u in reach.get(v, ()) for v in reach.get(u, ()))

    for x in sorted(keys):
        tops = [u for u in reach[x] if is_top(u)]
        out[x] = min(tops, key=lambda u: slug_of(u) or u) if tops else x
    return out


async def upper_map(client: Any) -> dict[str, dict[str, str]]:
    """``{"classes": {iri: top}, "properties": {iri: top}}`` from the alignment lines
    ALONE. ``top`` is the topmost ``sv:`` term :data:`UPPER_PATH_CLASS` /
    :data:`UPPER_PATH_PROPERTY` reaches from the IRI (no further ``sv:`` above it); with
    several, the first by slug. An IRI that reaches no ``sv:`` term maps to itself.
    Every IRI that appears in a line is a key."""
    return {
        "classes": await _upper_for(client, _CLASS_RELS, UPPER_PATH_CLASS),
        "properties": await _upper_for(client, _PROP_RELS, UPPER_PATH_PROPERTY),
    }


# ---------------------------------------------------------------------------
# Fit candidates (ADR §2.5 ③) — pure
# ---------------------------------------------------------------------------


def fit_candidates(
    label: str,
    column: str,
    *,
    shared_terms: list[SharedTerm],
    dataset_terms: list[dict],
    standard_hits: list[dict],
) -> list[dict]:
    """Words a column could be fitted to, by EXACT match only (after
    :func:`normalize_label`) — never fuzzy. ``standard_hits`` (``{iri, label}``, the
    exact-grade result of ``ground_terms`` on the column name) come first as kind
    ``standard``, then shared terms (``label`` / ``label_en``), then other datasets'
    item labels (``dataset_terms``: ``{iri, label, dataset_id, kind}``) — these two
    are matched against the column's MEANING (``label``) only, never the column name.
    A shared term also matches on its aliases (``skos:altLabel``) — against the meaning
    OR the column name, because an alias is what a person wrote down as "this term
    arrives under that name" (``matched_by`` is then ``"alias"``). Every candidate
    carries ``term_kind`` (``"class"`` | ``"property"``) so the caller
    can tell a kind from an item; ``standard_hits`` pass theirs as ``kind``. A label or
    column that is generic (:data:`GENERIC_LABELS`) yields nothing at all."""
    nl, nc = normalize_label(label or ""), normalize_label(column or "")
    if nl in GENERIC_LABELS or nc in GENERIC_LABELS:
        return []
    # Shared terms and other datasets' items are matched on the MEANING only (the
    # label a person settled in ③). A bare column name (``source``, ``category``)
    # matched another dataset's item of the same spelling regardless of what either
    # column meant — noise the screen showed on the first real run (2026-10-09).
    # The column name still reaches standard terms, via ``standard_hits`` (the
    # caller grounds the ASCII column, since ``ground_terms`` cannot read Japanese).
    keys = [(nl, "label")]

    def matched_by(*texts: str | None) -> str | None:
        norms = {normalize_label(t) for t in texts if t}
        for key, by in keys:
            if key and key in norms:
                return by
        return None

    def alias_hit(aliases: Iterable[str]) -> str | None:
        """当たった別名（書いたままの綴り）。別名は、人が「この名前で呼ばれる／この列名で来る」と
        書いたもの。意味（label）にも列名にも完全一致で当てる（部分一致は出さない・D2）。"""
        for a in aliases:
            if a and normalize_label(a) in (nl, nc) and normalize_label(a):
                return a
        return None

    out: list[dict] = []
    seen: set[str] = set()
    for h in standard_hits:
        iri = h.get("iri")
        if iri and iri not in seen:
            seen.add(iri)
            out.append(
                {
                    "term": iri,
                    "kind": "standard",
                    "term_kind": h.get("kind") or "",
                    "label": h.get("label") or _local(iri),
                    "matched_by": h.get("matched_by") or "column",
                }
            )
    for t in sorted(shared_terms, key=lambda t: t.iri):
        by = matched_by(t.label, t.label_en)
        hit = None if by else alias_hit(t.aliases)
        if hit is not None:
            by = "alias"
        if by and t.iri not in seen:
            seen.add(t.iri)
            cand = {
                "term": t.iri,
                "kind": "shared",
                "term_kind": t.kind,
                "label": t.label,
                "matched_by": by,
            }
            if hit is not None:
                cand["alias"] = hit  # 「（別名 composition が一致）」と言うための綴り
            out.append(cand)
    for d in sorted(dataset_terms, key=lambda d: (str(d.get("dataset_id")), str(d.get("iri")))):
        by = matched_by(d.get("label"))
        iri = d.get("iri")
        if by and iri and iri not in seen:
            seen.add(iri)
            out.append(
                {
                    "term": iri,
                    "kind": "dataset",
                    "term_kind": d.get("kind") or "",
                    "label": d["label"],
                    "matched_by": by,
                }
            )
    return out


# ---------------------------------------------------------------------------
# 問いの実行文（決定論・⑤と問いの一覧で必ず併記する）
# ---------------------------------------------------------------------------

#: 閉じた選択の「数え方」。``count`` / ``range`` / ``top`` / ``filter`` / ``group`` / ``trend`` /
#: ``join`` はどれも宣言ツールで答えられる（``filter`` 以降は :func:`default_cq_tools` の
#: テンプレート・``themes.FITTING_OPS``）。``values`` は項目の語に付く既定の問い（項目の値が
#: どのデータセットにいくつあるか）。
SELECTION_OPS = ("count", "range", "top", "filter", "group", "trend", "join", "values")

_PER_JA = "（データセットごと）"
_PER_EN = " (per dataset)."

#: 数え方ごとに、足りなければならない部分（``kind`` / ``property`` / ``value`` /
#: ``property2`` / ``kind2``）。
_EXEC_NEEDS = {
    "count": ("kind",),
    "values": ("property",),
    "range": ("property",),
    "top": ("property",),
    "filter": ("kind", "property", "value"),
    "group": ("kind", "property"),
    "trend": ("kind", "property", "property2"),
    "join": ("kind", "property", "kind2"),
}


#: 知識で答える問い（``asterism.knowledge`` の走者）の実行文の型。``factors`` は向き（下げる／
#: 上げる／変える）で文が変わる。
_KNOWLEDGE_SENTENCES: dict[str, dict[str, dict[str, str]]] = {
    "factors": {
        "ja": {"lowers": "を下げるもの", "raises": "を上げるもの", "affects": "を変えるもの"},
        "en": {
            "lowers": "What lowers {t}",
            "raises": "What raises {t}",
            "affects": "What changes {t}",
        },
    },
    "parts": {"ja": {"": "の一部"}, "en": {"": "Parts of {t}"}},
    "kinds": {"ja": {"": "の一種"}, "en": {"": "Kinds of {t}"}},
    # 14a-2: 実験の記録の関係（作る・測る・変わる・競合する・物性）
    "makers": {"ja": {"": "を作る手法"}, "en": {"": "Methods that make {t}"}},
    "products": {"ja": {"": "で作るもの"}, "en": {"": "What {t} makes"}},
    "measurers": {"ja": {"": "を測る手法"}, "en": {"": "Methods that measure {t}"}},
    "measured": {"ja": {"": "で測るもの"}, "en": {"": "What {t} measures"}},
    "sources": {"ja": {"": "に変わるもの"}, "en": {"": "What turns into {t}"}},
    "outcomes": {"ja": {"": "が変わる先"}, "en": {"": "What {t} turns into"}},
    "competitors": {"ja": {"": "と競合するもの"}, "en": {"": "What competes with {t}"}},
    "properties": {"ja": {"": "の物性"}, "en": {"": "Properties of {t}"}},
    "bearers": {"ja": {"": "を持つ材料"}, "en": {"": "Materials that have {t}"}},
    "missing": {
        "ja": {"": "でまだ無い物性"},
        "en": {"": "Properties not yet recorded for {t}"},
    },
}


def _describe_knowledge(selection: dict, lang: str) -> str:
    """知識の問いの文: 「熱伝導率 を下げるもの」「熱伝導率 の一部」「熱伝導率 の一種」。
    ``target`` = 画面に出す名前、``direction`` は ``factors`` だけ。足りなければ ``""``。"""
    op = str(selection.get("op"))
    target = str(selection.get("target") or selection.get("kind") or "").strip()
    direction = str(selection.get("direction") or "") if op == "factors" else ""
    table = _KNOWLEDGE_SENTENCES[op]["en" if lang.startswith("en") else "ja"]
    if not target or direction not in table:
        return ""
    if lang.startswith("en"):
        return table[direction].format(t=target)
    return f"{target} {table[direction]}"


def describe_selection(selection: dict, lang: str = "ja") -> str:
    """閉じた選択（数え方 × 種類 × 項目）を、機械が組む「実行文」に直す（決定論・LLM なし）。

    ``selection`` は ``{"op", "kind", "property", "value", "match", "property2", "kind2"}``
    （``kind`` / ``property`` / ``property2`` / ``kind2`` は画面に出す名前・``match`` は
    ``contains`` | ``exact``）。例 ja:「電池セルのうち、容量がいちばん大きいものを出します
    （データセットごと）」。値で絞る・〜ごと・推移・結合 1 段は名詞句で言い切る:
    「試料のうち、組成に SnSe を含むもの」「試料を 組成 ごとに数える」
    「測定曲線の 温度 と Seebeck 係数 の並び」「論文 が 報告する 試料」。
    知識で答える問い（``op`` = ``factors`` / ``parts`` / ``kinds`` と、14a-2 の ``makers`` /
    ``products`` / ``measurers`` / ``measured`` / ``sources`` / ``outcomes`` / ``competitors`` /
    ``properties`` / ``bearers`` / ``missing``・``target`` と ``direction``）は
    「熱伝導率 を下げるもの」「熱伝導率 の一部」「熱伝導率 の一種」「Mg2Si を作る手法」
    「Mg2Si の物性」「Mg2Si でまだ無い物性」。
    数え方が閉集合に無い・足りない部分がある（``count`` に種類が無い等）ときは ``""``。
    データの値は読まない — 選んだ名前を型に流し込むだけ。"""
    op = selection.get("op")
    if op in _KNOWLEDGE_SENTENCES:
        return _describe_knowledge(selection, lang)
    if op not in _EXEC_NEEDS:
        return ""
    k = str(selection.get("kind") or "").strip()
    p = str(selection.get("property") or "").strip()
    v = str(selection.get("value") or "").strip()
    p2 = str(selection.get("property2") or "").strip()
    k2 = str(selection.get("kind2") or "").strip()
    exact = selection.get("match") == "exact"
    have = {"kind": k, "property": p, "value": v, "property2": p2, "kind2": k2}
    if any(not have[need] for need in _EXEC_NEEDS[op]):
        return ""
    if lang.startswith("en"):
        if op == "filter":
            return f'{k}: {p} is "{v}"' if exact else f'{k}: {p} contains "{v}"'
        if op == "group":
            return f"Count {k} by {p}"
        if op == "trend":
            return f"{k}: {p} and {p2}, in order"
        if op == "join":
            return f"{k} {p} {k2}"
        what = k or "one"
        of_kind = f" of {k}" if k else ""
        by = {
            "count": f"Counts the {k}",
            "values": f"Counts how many values of {p} each dataset has.",
            "range": f"Gives the minimum and maximum {p}{of_kind}",
            "top": f"Gives the {what} with the largest {p}",
        }[op]
        return by if op == "values" else by + _PER_EN
    # データで答える 4 つの形（値で絞る・〜ごと・推移・結合 1 段）は名詞句で言い切る
    if op == "filter":
        return f"{k}のうち、{p}が {v} のもの" if exact else f"{k}のうち、{p}に {v} を含むもの"
    if op == "group":
        return f"{k}を {p} ごとに数える"
    if op == "trend":
        return f"{k}の {p} と {p2} の並び"
    if op == "join":
        return f"{k} が {p} {k2}"
    k_of = f"{k}の" if k else ""
    k_in = f"{k}のうち、" if k else ""
    by = {
        "count": f"{k}の件数を数えます",
        "values": f"{p}の値が、どのデータセットにいくつあるかを数えます",
        "range": f"{k_of}{p}の最小と最大を出します",
        "top": f"{k_in}{p}がいちばん大きいものを出します",
    }[op]
    return by if op == "values" else by + _PER_JA


__all__ = [
    "CONCEPT_DISMISS_TERM",
    "DATA_OPS",
    "GENERIC_LABELS",
    "MATCH_MODES",
    "PART_OF_PATH",
    "REGISTRY_ID",
    "RESERVED_SLUGS",
    "ROLE_BY",
    "SELECTION_OPS",
    "SHARED_VOCAB_GRAPH",
    "SLUG_RE",
    "SV",
    "UPPER_PATH_CLASS",
    "UPPER_PATH_PROPERTY",
    "CQSpec",
    "SharedTerm",
    "TermError",
    "TermExists",
    "TermHasLines",
    "TermNotFound",
    "answering_datasets",
    "answering_of",
    "classify_endpoint",
    "clean_aliases",
    "concept_subject",
    "cycle_rels",
    "default_cq_tools",
    "describe_selection",
    "dismiss_fit",
    "fit_candidates",
    "is_dismissed",
    "is_shared_iri",
    "is_system_entry",
    "is_wired",
    "knowledge_counts",
    "known_namespaces",
    "list_terms",
    "load_dismissed",
    "load_knowledge",
    "load_wired",
    "mint_term",
    "minted_iris",
    "normalize_label",
    "ontology_terms",
    "preview_alignment",
    "recompute_wired",
    "remove_term",
    "set_term_role",
    "slug_of",
    "term_iri",
    "term_provenance",
    "undismiss_fit",
    "upper_map",
]
