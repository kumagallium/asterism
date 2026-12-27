"""Per-dataset *typed query tools* declared as content (#20 P4).

product_direction "決定論・型付きを主役、LLM は escape" must hold for **any**
dataset, not just starrydata. The 4 hardcoded typed tools (sample_search /
property_ranking / ...) speak ``sd:`` and live in engine code, so a new dataset
gets nothing typed and falls back to the #18 LLM escape. P4 fixes that: a dataset
declares its convenient operations as **content** — a bundle of named,
parameterized, read-only SPARQL queries (the "MIE ``sparql_query_examples``"
shape, ADR ``ontology-canonical-lifecycle.md`` §5(a)) — and the engine turns each
into a typed, safe-to-call operation. The trust model is the same as the Tier 0
function library: a human vets the query template; nothing is generated at
runtime.

This module is the engine (schema-agnostic): it loads the declarations, binds
caller arguments into the template **safely** (type-checked, escaped — never
string-concatenated raw), and runs the result through the canonical FROM-merge
read path (so a typed tool sees exactly what Ask sees, cross-dataset). It does
NOT know any vocabulary; starrydata's tools live in
``datasets/starrydata/query_tools.yaml`` as content.

Safety: parameters are serialized per their declared type (string -> escaped
literal, number/integer -> validated+clamped numeric, iri -> validated <IRI>,
enum -> whitelist), so a value can never inject SPARQL. Templates are validated
read-only (SELECT/ASK, no update forms) at load time.

Quality gate (:func:`lint_query_tool`): the RML path learned that an LLM-drafted
artifact must be verified *before* it is stored, with the same parser the
execution engine uses — otherwise the authoring mistake surfaces as an opaque
runtime failure (observed live: a drafted tool used ``prov:generatedAtTime``
without declaring the prefix; it saved fine and then every Ask call died with an
Oxigraph ``400``). The lint renders the template with placeholder arguments and
parses it with pyoxigraph (same parser as the store), plus deterministic checks
(undeclared prefixes, filter-only variables). Save/propose paths gate on it;
loading is *lenient* (a broken declaration is skipped with a warning, never
taking the whole typed surface down with it).
"""
from __future__ import annotations

import contextlib
import logging
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from asterism.datasets import datasets_root
from asterism.plot_points import PLOT_MAX_POINTS, PLOT_OUTPUT_KINDS, plot_result
from asterism.substrate import _scan_view, read_escape, select_in_scope

_log = logging.getLogger(__name__)

# Truthy spellings accepted for ASTERISM_BUNDLED_TOOLS (case-insensitive).
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def bundled_tools_enabled() -> bool:
    """Whether the serving surfaces (Ask demo-agent, MCP server) also expose the
    repo-bundled example datasets' declared tools (``datasets/<name>/``).

    Default OFF: a user's catalog shows only their workbench-registry datasets,
    so Ask listing tools for datasets that exist nowhere in the UI reads as an
    inconsistency (real-user feedback, 2026-07-14). The bundled examples are
    dev/demo content — opt in with ``ASTERISM_BUNDLED_TOOLS=1`` (the standalone
    demo compose does). Library loaders below are NOT gated: passing an explicit
    root, or calling ``load_all_query_tools()`` directly (tests, lint, CI
    fixtures), behaves as before.
    """
    return os.environ.get("ASTERISM_BUNDLED_TOOLS", "").strip().lower() in _TRUTHY

# Update-form keywords — a declared template must be a read-only SELECT/ASK.
_UPDATE_FORM = re.compile(
    r"\b(insert|delete|load|clear|drop|create|add|move|copy)\b", re.IGNORECASE
)
_COMMENT = re.compile(r"#.*")

# Mustache-ish template tokens: {{name}} scalar, {{#name}}...{{/name}} section
# (kept iff the param is "active"), {{^name}}...{{/name}} inverse section.
_SECTION = re.compile(r"\{\{([#^])(\w+)\}\}(.*?)\{\{/\2\}\}", re.DOTALL)
_SCALAR = re.compile(r"\{\{(\w+)\}\}")
_PARAM_NAME = re.compile(r"^[A-Za-z_]\w*$")

_VALID_TYPES = frozenset({"string", "number", "integer", "iri", "enum"})


class QueryToolError(Exception):
    """A declared tool is malformed, or a call violates its parameter contract."""


# ----------------------------------------------------------------------------
# Output contract (#object-cards-ui PR A): what SHAPE a tool's answer has, and
# what each result.item column MEANS, so a downstream renderer can pick a card
# type without parsing column names for domain vocabulary (K4/product_direction:
# the engine and its contract stay schema-agnostic). Declaring these is OPTIONAL
# — a tool that omits ``output_kind`` behaves exactly as before (= "facts"),
# so every existing declaration and test stays valid unchanged.
# ----------------------------------------------------------------------------

#: The vocabulary of answer shapes a tool's result can have.
OUTPUT_KINDS: tuple[str, ...] = (
    "quantity",
    "series",
    "pairs",
    "ranked",
    "breakdown",
    "facts",
    "flow",
)

#: ``flow`` cannot be *declared* in a query_tools.yaml (Phase 1): it is only
#: produced by converting a provenance graph (:func:`asterism.prov_graph.prov_graph`),
#: never by a hand-written SPARQL template. Declaring it is a parse-time error.
DECLARABLE_OUTPUT_KINDS: tuple[str, ...] = OUTPUT_KINDS[:-1]

#: The vocabulary of roles a ``result.item`` column can be tagged with.
ITEM_ROLES: tuple[str, ...] = (
    "subject",
    "label",
    "value",
    "x",
    "y",
    "series",
    "category",
    "count",
    "at",
)

#: Per ``output_kind``, which roles a declaration MUST carry (each exactly
#: once) and which it MAY carry. ``facts`` is intentionally unrestricted (a
#: role, if any, may be anything) — see :func:`validate_roles`.
ROLE_RULES: dict[str, dict[str, tuple[str, ...]]] = {
    "quantity": {"required": ("value",), "optional": ("subject", "label", "at")},
    "series": {"required": ("x", "y"), "optional": ("series", "subject", "label")},
    "pairs": {"required": ("x", "y"), "optional": ("subject", "label")},
    "ranked": {"required": ("subject", "value"), "optional": ("label", "at")},
    "breakdown": {"required": ("category", "count"), "optional": ()},
    "facts": {"required": (), "optional": ITEM_ROLES},
}


@dataclass(frozen=True)
class ToolParam:
    """One declared parameter of a query tool."""

    name: str
    type: str = "string"
    required: bool = False
    default: Any = None
    description: str = ""
    minimum: float | None = None
    maximum: float | None = None
    enum: tuple[str, ...] | None = None


@dataclass(frozen=True)
class QueryTool:
    """A named, parameterized, read-only SPARQL operation declared as content."""

    name: str
    title: str
    description: str
    params: tuple[ToolParam, ...]
    query: str
    # output_key -> {"var": <sparql var>, "number": bool, [role], [quantity_kind], [unit]}
    # (the three bracketed keys are present only when the declaration set them —
    # never defaulted in, so the pre-existing ``{"var", "number"}`` shape of a
    # plain declaration is unchanged.)
    item: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: The answer's shape (:data:`OUTPUT_KINDS`); "facts" when not declared.
    output_kind: str = "facts"
    #: 共有のことば（``sv:`` の IRI）に紐づく問い（CQ）ツールが持つ欄。宣言に無ければ空。
    #: 空でなければ、``registry/vocab-shared/wired.json`` で「どの語も答えるデータセットが
    #: 0」かつ ``knowledge.json`` で「確定した知識の関係も 0」の間は MCP の一覧に載せない
    #: （:func:`prune_unwired_tools`）。
    for_terms: tuple[str, ...] = ()
    #: 宣言が ``output_kind`` を自分で言っているか。言っていれば推定しない
    #: （``annotate_output_kind`` と同じ規則。明示の ``facts`` は ``facts`` のまま）。
    kind_declared: bool = False

    def param(self, name: str) -> ToolParam | None:
        return next((p for p in self.params if p.name == name), None)


# ----------------------------------------------------------------------------
# Loading + validation
# ----------------------------------------------------------------------------


def _parse_param(raw: dict[str, Any]) -> ToolParam:
    name = str(raw.get("name", ""))
    if not _PARAM_NAME.match(name):
        raise QueryToolError(f"invalid parameter name: {name!r}")
    ptype = str(raw.get("type", "string"))
    if ptype not in _VALID_TYPES:
        raise QueryToolError(f"parameter {name!r}: unknown type {ptype!r}")
    enum = raw.get("enum")
    if ptype == "enum" and not enum:
        raise QueryToolError(f"parameter {name!r}: enum type needs a non-empty enum list")
    return ToolParam(
        name=name,
        type=ptype,
        required=bool(raw.get("required", False)),
        default=raw.get("default"),
        description=str(raw.get("description", "")),
        minimum=raw.get("minimum"),
        maximum=raw.get("maximum"),
        enum=tuple(str(v) for v in enum) if enum else None,
    )


def _validate_template(tool_name: str, query: str, params: tuple[ToolParam, ...]) -> None:
    """Fail fast on a malformed declaration (read-only + placeholder sanity)."""
    if not query.strip():
        raise QueryToolError(f"tool {tool_name!r}: empty query")
    if _UPDATE_FORM.search(_COMMENT.sub("", query)):
        raise QueryToolError(
            f"tool {tool_name!r}: query must be a read-only SELECT/ASK "
            "(update-form keyword found)"
        )
    known = {p.name for p in params}
    # Every referenced placeholder/section must name a declared parameter.
    for _sigil, pname, _body in _SECTION.findall(query):
        if pname not in known:
            raise QueryToolError(f"tool {tool_name!r}: section references unknown param {pname!r}")
    # A scalar {{p}} that sits OUTSIDE its own section must be always-present
    # (required or defaulted); otherwise a missing optional value leaves a hole.
    sectionless = _SECTION.sub("", query)
    always = {p.name for p in params if p.required or p.default is not None}
    for pname in _SCALAR.findall(sectionless):
        if pname not in known:
            raise QueryToolError(f"tool {tool_name!r}: references unknown param {pname!r}")
        if pname not in always:
            raise QueryToolError(
                f"tool {tool_name!r}: optional param {pname!r} used outside its "
                "{{#"
                f"{pname}"
                "}} section"
            )


def _parse_item_map(raw: Any) -> dict[str, dict[str, Any]]:
    """Parse the ``result.item`` mapping (output_key -> var / {var, number, ...}).

    ``role`` / ``quantity_kind`` / ``unit`` are copied through ONLY when the
    declaration actually sets them — a bare ``{"var": ..., "number": ...}``
    entry (the pre-existing shape) must come out unchanged, or every strict
    dict-equality test written against it before this contract existed breaks.
    """
    if not raw:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for key, spec in dict(raw).items():
        if isinstance(spec, str):
            out[str(key)] = {"var": spec, "number": False}
        elif isinstance(spec, dict):
            entry: dict[str, Any] = {
                "var": str(spec["var"]),
                "number": bool(spec.get("number", False)),
            }
            if "role" in spec:
                role = spec["role"]
                if role not in ITEM_ROLES:
                    raise QueryToolError(
                        f"result.item[{key!r}]: unknown role {role!r} (must be one of {ITEM_ROLES})"
                    )
                entry["role"] = role
            if "quantity_kind" in spec:
                entry["quantity_kind"] = spec["quantity_kind"]
            if "unit" in spec:
                entry["unit"] = spec["unit"]
            if isinstance(spec.get("label"), str):
                entry["label"] = spec["label"]
            out[str(key)] = entry
        else:
            raise QueryToolError(f"result.item[{key!r}] must be a var name or a mapping")
    return out


def validate_roles(output_kind: str, item: dict[str, dict[str, Any]]) -> list[str]:
    """Check ``item``'s declared roles against §1's per-``output_kind`` rules.

    Returns human-readable violation messages (empty = OK). ``facts`` is
    unrestricted by design (the table's "どれでも" row) and always returns no
    errors — callers only need to invoke this for a tool that EXPLICITLY
    declares a non-default ``output_kind`` (an omitted declaration defaults to
    facts and is never role-checked at all, see :func:`parse_query_tools`).
    """
    if output_kind == "facts":
        return []
    rules = ROLE_RULES.get(output_kind)
    if rules is None:
        return []
    required = rules.get("required", ())
    allowed = set(required) | set(rules.get("optional", ()))
    counts: dict[str, int] = {}
    errors: list[str] = []
    for key, spec in item.items():
        role = spec.get("role")
        if role is None:
            continue
        if role not in allowed:
            errors.append(
                f"item {key!r}: role {role!r} is not valid for output_kind {output_kind!r} "
                f"(allowed: {sorted(allowed)})"
            )
            continue
        counts[role] = counts.get(role, 0) + 1
    for role in required:
        count = counts.get(role, 0)
        if count == 0:
            errors.append(
                f"output_kind {output_kind!r} requires exactly one item with "
                f"role {role!r}, found none"
            )
        elif count > 1:
            errors.append(
                f"output_kind {output_kind!r} requires exactly one item with "
                f"role {role!r}, found {count}"
            )
    for role, count in counts.items():
        if role in required or role == "series":
            continue  # required roles already checked above; 'series' may repeat
        if count > 1:
            errors.append(f"role {role!r} appears on {count} items — it must appear at most once")
    return errors


# The item-key suffix that marks an "IRI column" for :func:`infer_output_kind`
# (structural, not vocabulary: the same convention every shipped dataset uses).
_IRI_KEY_SUFFIX = "_iri"


def _raw_item_columns(raw_tool: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """``{item_key: {"var": ..., "number": bool}}`` read straight off a RAW
    (unparsed) tool dict — :func:`infer_output_kind` runs before validation,
    on content that may not even be well-formed yet."""
    result = raw_tool.get("result") if isinstance(raw_tool, dict) else None
    item = (result or {}).get("item") if isinstance(result, dict) else None
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(item, dict):
        return out
    for key, spec in item.items():
        if isinstance(spec, str):
            out[str(key)] = {"var": spec, "number": False}
        elif isinstance(spec, dict) and "var" in spec:
            out[str(key)] = {"var": str(spec["var"]), "number": bool(spec.get("number", False))}
    return out


def infer_output_kind(raw_tool: dict[str, Any]) -> tuple[str, dict[str, str]]:
    """Guess ``(output_kind, {item_key: role})`` for a declaration that does not
    set ``output_kind`` itself, from RAW YAML content (``dict``, pre-parse).

    Structural only — never looks at what a column name or var MEANS (no
    vocabulary). Uses exactly three signals: which columns are declared
    ``number: true``, whether the query's shape matches a COUNT-aggregate /
    ``LIMIT 1`` / ``ORDER BY DESC|ASC(?numvar)`` pattern, and which item keys
    end in ``_iri``. Rules apply in order, first match wins; anything that
    does not cleanly match one of the first three stays ``facts`` with no
    roles — a tool whose shape is ambiguous (e.g. two numeric columns) is
    deliberately left unclassified rather than guessed at.
    """
    item = _raw_item_columns(raw_tool)
    query = str(raw_tool.get("query", "") if isinstance(raw_tool, dict) else "")
    numeric = [(k, v) for k, v in item.items() if v["number"]]
    iri_keys = [k for k in item if k.endswith(_IRI_KEY_SUFFIX)]

    if len(numeric) == 1:
        num_key, num_spec = numeric[0]
        num_var = num_spec["var"]
        # 1. breakdown: exactly 1 numeric + 1 non-numeric column, and the
        #    numeric column is a ``(COUNT(...) AS ?var)`` aggregate target.
        count_pattern = re.compile(
            r"\(\s*COUNT\s*\(.*?\)\s+AS\s+\?" + re.escape(num_var) + r"\s*\)",
            re.IGNORECASE | re.DOTALL,
        )
        if len(item) == 2 and count_pattern.search(query):
            category_key = next(k for k in item if k != num_key)
            return "breakdown", {category_key: "category", num_key: "count"}
        # 2. quantity: the query ends in a literal ``LIMIT 1``.
        if query.strip().upper().endswith("LIMIT 1"):
            roles = {num_key: "value"}
            if iri_keys:
                roles[iri_keys[0]] = "subject"
            return "quantity", roles
        # 3. ranked: ``ORDER BY DESC|ASC(?numvar)`` and at least one IRI column.
        order_pattern = re.compile(
            r"ORDER\s+BY\s+(?:DESC|ASC)\s*\(\s*\?" + re.escape(num_var) + r"\s*\)",
            re.IGNORECASE,
        )
        if iri_keys and order_pattern.search(query):
            return "ranked", {iri_keys[0]: "subject", num_key: "value"}
    # 4. everything else (0 numeric columns, or 2+ — judgment calls stay conservative).
    return "facts", {}


def annotate_output_kind(raw_tool: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of a RAW tool dict with ``output_kind`` always present.

    A declaration that already sets ``output_kind`` comes back unchanged plus
    ``output_kind_inferred: False``. One that omits it gets
    :func:`infer_output_kind`'s guess written in (``output_kind_inferred: True``)
    and, for any item column the guess assigned a role to, that role spliced
    into ``result.item`` (a bare shorthand string is expanded to
    ``{"var": ..., "number": False, "role": ...}`` to carry it). Never mutates
    ``raw_tool`` itself, and never rewrites the dataset's YAML on disk — this
    is a read-time presentation step (Phase 1's ``output_kind_inferred`` flag
    is precisely so a caller can tell a guess from an authored fact).
    """
    out = dict(raw_tool)
    if raw_tool.get("output_kind"):
        out["output_kind_inferred"] = False
        return out
    kind, roles = infer_output_kind(raw_tool)
    out["output_kind"] = kind
    out["output_kind_inferred"] = True
    if roles:
        result = dict(raw_tool.get("result") or {})
        item_raw = dict(result.get("item") or {})
        new_item = dict(item_raw)
        for key, role in roles.items():
            spec = item_raw.get(key)
            if isinstance(spec, str):
                new_item[key] = {"var": spec, "number": False, "role": role}
            elif isinstance(spec, dict):
                entry = dict(spec)
                entry["role"] = role
                new_item[key] = entry
        result["item"] = new_item
        out["result"] = result
    return out


def _parse_for_terms(tool_name: str, raw: Any) -> tuple[str, ...]:
    """``for_terms``（任意）を文字列の tuple に。無ければ空。形が違えば宣言の誤り。"""
    if raw is None:
        return ()
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list) or not all(isinstance(t, str) and t for t in raw):
        raise QueryToolError(f"tool {tool_name!r}: for_terms must be a list of IRI strings")
    return tuple(raw)


def parse_query_tools(data: Any) -> list[QueryTool]:
    """Parse a ``query_tools.yaml`` document into validated :class:`QueryTool`s."""
    tools_raw = (data or {}).get("tools", []) if isinstance(data, dict) else []
    tools: list[QueryTool] = []
    seen: set[str] = set()
    for raw in tools_raw:
        name = str(raw.get("name", ""))
        if not _PARAM_NAME.match(name):
            raise QueryToolError(f"invalid tool name: {name!r}")
        if name in seen:
            raise QueryToolError(f"duplicate tool name: {name!r}")
        seen.add(name)
        params = tuple(_parse_param(p) for p in raw.get("parameters", []))
        query = str(raw.get("query", ""))
        _validate_template(name, query, params)
        result = raw.get("result") or {}
        item = _parse_item_map(result.get("item"))
        # output_kind is OPTIONAL and defaults to "facts" (backward compat: a
        # pre-existing declaration that never mentions it parses exactly as
        # before). Only a tool that EXPLICITLY sets it is role-checked — an
        # omitted declaration (= facts) is never inspected (§1).
        explicit_kind = "output_kind" in raw
        output_kind = str(raw.get("output_kind") or "facts")
        if output_kind not in DECLARABLE_OUTPUT_KINDS:
            raise QueryToolError(
                f"tool {name!r}: invalid output_kind {output_kind!r} "
                f"(must be one of {DECLARABLE_OUTPUT_KINDS})"
            )
        if explicit_kind:
            role_errors = validate_roles(output_kind, item)
            if role_errors:
                raise QueryToolError(f"tool {name!r}: {'; '.join(role_errors)}")
        tools.append(
            QueryTool(
                name=name,
                title=str(raw.get("title", name)),
                description=str(raw.get("description", "")),
                params=params,
                query=query,
                item=item,
                output_kind=output_kind,
                for_terms=_parse_for_terms(name, raw.get("for_terms")),
                kind_declared=bool(raw.get("output_kind")),
            )
        )
    return tools


def parse_query_tools_lenient(data: Any) -> tuple[list[QueryTool], list[str]]:
    """Parse per-tool, skipping broken declarations instead of failing the bundle.

    Returns ``(tools, issues)`` where each issue names the skipped tool and why.
    Strictness lives at *save* time (:func:`parse_query_tools` + the lint gate);
    at *load* time one broken declaration must not take down every other typed
    tool of the dataset — availability of the vetted surface wins.
    """
    tools_raw = (data or {}).get("tools", []) if isinstance(data, dict) else []
    tools: list[QueryTool] = []
    issues: list[str] = []
    seen: set[str] = set()
    for raw in tools_raw:
        label = raw.get("name", "?") if isinstance(raw, dict) else "?"
        try:
            tool = parse_query_tools({"tools": [raw]})[0]
            if tool.name in seen:
                raise QueryToolError(f"duplicate tool name: {tool.name!r}")
            seen.add(tool.name)
            tools.append(tool)
        except QueryToolError as exc:
            issues.append(f"tool {label!r}: {exc}")
    return tools, issues


def load_query_tools(name: str, root: Path | str | None = None) -> list[QueryTool]:
    """Load dataset ``name``'s declared query tools, or ``[]`` if none.

    Best-effort on a *missing* file (returns ``[]``, mirroring ``load_dataset``)
    AND on a malformed declaration: broken tools are skipped with a logged
    warning (see :func:`parse_query_tools_lenient`). The authoring bug is
    surfaced where it belongs — at save/propose time by the strict parse + lint
    gate — not by killing the whole dataset's typed surface at load.
    """
    base = Path(root) if root is not None else datasets_root()
    if base is None:
        return []
    path = base / name / "query_tools.yaml"
    if not path.is_file():
        return []
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        _log.warning("query_tools[%s]: unreadable YAML, skipping bundle: %s", name, exc)
        return []
    tools, issues = parse_query_tools_lenient(data)
    for msg in issues:
        _log.warning("query_tools[%s]: skipped %s", name, msg)
    return tools


def available_datasets(root: Path | str | None = None) -> list[str]:
    """Names of datasets that ship a ``query_tools.yaml`` (sorted), or ``[]``."""
    base = Path(root) if root is not None else datasets_root()
    if base is None or not base.is_dir():
        return []
    return sorted(
        p.name for p in base.iterdir() if (p / "query_tools.yaml").is_file()
    )


def load_all_query_tools(root: Path | str | None = None) -> dict[str, list[QueryTool]]:
    """Map every dataset with declared tools to its :class:`QueryTool`s.

    The MCP surface is the union over all datasets (each reads the same
    cross-dataset canonical scope), so the server registers all of these.

    A tool that declares ``for_terms`` (a shared-vocabulary CQ) is left out while no
    dataset answers its term — see :func:`prune_unwired_tools`. That rule reads
    ``registry/vocab-shared/wired.json`` under ``root``; a root without it (the repo's
    bundled ``datasets/``) therefore serves no ``for_terms`` tool at all.
    """
    base = Path(root) if root is not None else datasets_root()
    return {
        name: prune_unwired_tools(load_query_tools(name, root), base)
        for name in available_datasets(root)
    }


def prune_unwired_tools(tools: list[QueryTool], root: Path | str | None) -> list[QueryTool]:
    """Drop the ``for_terms`` tools none of whose terms is answered or knowledge-tied.

    ``wired.json`` (``asterism.shared_vocab.load_wired``) maps term IRI → number of
    answering datasets; ``knowledge.json`` (``load_knowledge``) maps term IRI → number of
    confirmed knowledge lines (``isPartOf`` / ``lowers`` / ``raises`` / ``affects``) a
    person has decided. A tool is kept when it has no ``for_terms`` (the ordinary case),
    or when AT LEAST ONE of its terms has a wired count >= 1 OR a knowledge count >= 1
    (孤立の定義の改訂・利用者裁定 2026-10-20: 確定した知識の関係が 1 本以上ある語は孤立で
    ない). A tool about TWO OR MORE terms (推移・結合・値で絞る) is kept only when EVERY one
    of its terms is wired (knowledge lines do not make data answer). All terms at 0 in
    both — or missing from the files, or no files at all — drops it: failing closed, so
    an unanswerable question is never advertised. A root without ``knowledge.json``
    behaves exactly as before (wired only).
    """
    if not any(t.for_terms for t in tools):
        return tools
    from asterism.shared_vocab import (  # lazy: shared_vocab imports us
        is_wired,
        load_knowledge,
        load_wired,
    )

    wired = load_wired(root) if root is not None else {}
    knowledge = load_knowledge(root) if root is not None else {}

    def keep(t: QueryTool) -> bool:
        if not t.for_terms:
            return True
        if len(set(t.for_terms)) >= 2:  # 2 語以上の問いは、全部の語が答えるときだけ公開
            return all(is_wired(wired.get(i, 0)) for i in set(t.for_terms))
        return any(is_wired(wired.get(i, 0)) or knowledge.get(i, 0) >= 1 for i in t.for_terms)

    return [t for t in tools if keep(t)]


# ----------------------------------------------------------------------------
# Synthesizing tools from a dataset's own /trial-queries answers (ASK-34)
# ----------------------------------------------------------------------------
#
# S9's example chips ("データは何件入っている?" / "{{label}}の範囲は?") ask the
# SAME questions the kantan S7 "ためす" screen already answered deterministically
# (``GET /api/datasets/{id}/trial-queries``). Making Ask re-derive those answers
# via free-form LLM SPARQL means a weak model can fail a question the server
# already knows the answer to. Per the two-persona reconciliation on ASK-34 (see
# audit/handoff-shell-ask.md §6): the fix must NOT intercept question text in the
# UI (that would show an AI-shaped answer card for something the AI never ran) —
# it must make the dataset itself carry a VERIFIED tool for these, the same
# mechanism ``datasets/<name>/query_tools.yaml`` already gives bundled examples
# (#112/#113). This synthesizes that declaration from a promoted dataset's own
# trial-queries payload, so a freshly kantan-published dataset gets a typed,
# citation-bearing "how many / what range / which record is biggest" tool for
# free — no vocabulary-specific code, same as every other query tool.

# The fixed set of names this synthesizer ever emits. Reserved: on a re-promote,
# :func:`write_registry_query_tools` replaces exactly these names (dropping one
# that no longer applies, e.g. no ``classes`` this time round) and leaves every
# other entry in the file — including a human-authored tool saved via
# ``registry.save_query_tool`` — untouched.
SYNTHESIZED_TOOL_NAMES = frozenset({"counts_by_kind", "value_range", "top_value"})


def _safe_iri(value: Any) -> str | None:
    """``value`` if it is a well-formed http(s) IRI safe to embed literally.

    Mirrors the ``iri`` parameter check in :func:`_serialize`: defence in depth
    even though callers only ever pass IRIs the server itself just read back
    from the store (SPARQL bindings typed ``uri``), never user input.
    """
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if not text.startswith(("http://", "https://")):
        return None
    if "<" in text or ">" in text or '"' in text or " " in text:
        return None
    return text


def synthesize_query_tools_from_trial_queries(trial: dict[str, Any]) -> list[dict[str, Any]]:
    """Build ``query_tools.yaml``-shaped tool declarations from a dataset's own
    ``GET /api/datasets/{id}/trial-queries`` response (the exact JSON dict the
    endpoint returns).

    Produces up to three parameter-free, read-only tools, each narrowed to this
    dataset by baking in the exact class/predicate IRIs trial-queries just
    reported (never a caller-supplied value, so there is nothing to inject).
    Like every declared tool they run over the canonical FROM-merge rather than a
    single graph, so a term this dataset shares with another — a predicate both
    grounded to the same external standard — is answered across both on purpose;
    minted terms (the usual case) are unique to the dataset and stay narrow:

    * ``counts_by_kind`` — per-kind entity counts (``trial["classes"]``).
    * ``value_range`` — min/max of the busiest numeric field, plus each end's
      ``min_subject_iri`` / ``max_subject_iri`` as the citation (``trial["range"]``).
    * ``top_value`` — the record holding that field's maximum, ``subject_iri``
      included as the citation (``trial["top"]``).

    Returns ``[]`` when trial-queries reported nothing usable (``available``
    false, or none of the three sources present) — callers should treat that as
    "nothing to write", not an error. Pure and deterministic: same input, same
    output, no store access of its own.
    """
    if not isinstance(trial, dict) or not trial.get("available"):
        return []
    tools: list[dict[str, Any]] = []

    classes = trial.get("classes") or []
    class_iris = [
        iri for c in classes if isinstance(c, dict) and (iri := _safe_iri(c.get("iri")))
    ]
    if class_iris:
        values = " ".join(f"<{iri}>" for iri in class_iris)
        tools.append(
            {
                "name": "counts_by_kind",
                "title": "種類別の件数",
                "description": "This dataset's entities, counted by their declared kind.",
                "parameters": [],
                "query": (
                    "SELECT ?class (COUNT(DISTINCT ?s) AS ?n) WHERE { "
                    f"VALUES ?class {{ {values} }} ?s a ?class "
                    "} GROUP BY ?class ORDER BY DESC(?n) ?class"
                ),
                "output_kind": "breakdown",
                "result": {
                    "item": {
                        "class_iri": {"var": "class", "number": False, "role": "category"},
                        "count": {"var": "n", "number": True, "role": "count"},
                    }
                },
            }
        )

    range_info = trial.get("range")
    if isinstance(range_info, dict) and (p_iri := _safe_iri(range_info.get("predicate_iri"))):
        label = str(range_info.get("label") or p_iri)
        # A range answer ("20.0° 〜 80.0°") is an AGGREGATE — no single row is the
        # evidence for it. But the record that carries the min value, and the one
        # that carries the max, ARE evidence: they are the two rows that produced
        # the numbers, and they have IRIs, so they can be cited. One SELECT (not a
        # second tool) computes min/max AND the subject holding each, so the
        # citation is never optional — same reasoning as ``top_value`` below, just
        # for both ends of the range at once. Ties are broken by subject IRI
        # (ASC) so the same record is picked every time the tool runs.
        filt = (
            f"<{p_iri}> ?v FILTER(isLiteral(?v)) "
            "BIND(xsd:double(str(?v)) AS ?num) FILTER(BOUND(?num))"
        )
        tools.append(
            {
                "name": "value_range",
                "title": f"{label}の範囲",
                "description": (
                    f"Minimum and maximum observed value of {label}, with the "
                    "subject IRI of the record holding each (citable evidence)."
                ),
                "parameters": [],
                "query": (
                    "PREFIX xsd: <http://www.w3.org/2001/XMLSchema#> "
                    "SELECT ?n ?min ?max ?minSubject ?maxSubject WHERE { "
                    "{ SELECT (COUNT(?num) AS ?n) (MIN(?num) AS ?min) (MAX(?num) AS ?max) "
                    f"WHERE {{ ?s {filt} }} }} "
                    "OPTIONAL { SELECT ?minSubject WHERE "
                    f"{{ ?minSubject {filt} }} ORDER BY ASC(?num) ASC(?minSubject) LIMIT 1 }} "
                    "OPTIONAL { SELECT ?maxSubject WHERE "
                    f"{{ ?maxSubject {filt} }} ORDER BY DESC(?num) ASC(?maxSubject) LIMIT 1 }} "
                    "}"
                ),
                # facts: min AND max are both numeric "value"-shaped columns, so
                # no single role fits (§1: an aggregate range has no one
                # subject/value — role-tagging it would misrepresent the shape).
                "output_kind": "facts",
                "result": {
                    "item": {
                        "count": {"var": "n", "number": True},
                        "min": {"var": "min", "number": True},
                        "max": {"var": "max", "number": True},
                        "min_subject_iri": "minSubject",
                        "max_subject_iri": "maxSubject",
                    }
                },
            }
        )

    top_info = trial.get("top")
    if isinstance(top_info, dict) and (p_iri := _safe_iri(top_info.get("predicate_iri"))):
        label = str(top_info.get("label") or p_iri)
        value_spec: dict[str, Any] = {"var": "v", "number": True, "role": "value"}
        # trial-queries' display enrichment (K8) carries a unit when the
        # reviewed Mapping IR authored one; quantity_kind is not produced
        # there today but is copied through the same way if a future trial
        # payload adds it — never invented here.
        for key in ("unit", "quantity_kind"):
            if top_info.get(key):
                value_spec[key] = top_info[key]
        tools.append(
            {
                "name": "top_value",
                "title": f"{label}が最大の記録",
                "description": (
                    f"The record with the maximum {label}, citable via its subject IRI."
                ),
                "parameters": [],
                "query": (
                    "PREFIX xsd: <http://www.w3.org/2001/XMLSchema#> "
                    "SELECT ?s ?v WHERE { "
                    f"?s <{p_iri}> ?v FILTER(isLiteral(?v)) "
                    "BIND(xsd:double(str(?v)) AS ?num) FILTER(BOUND(?num)) "
                    "} ORDER BY DESC(?num) ?s LIMIT 1"
                ),
                "output_kind": "quantity",
                "result": {
                    "item": {
                        "subject_iri": {"var": "s", "number": False, "role": "subject"},
                        "value": value_spec,
                    }
                },
            }
        )
    return tools


def write_registry_query_tools(
    registry_root: Path | str, dataset_id: str, tools: list[dict[str, Any]]
) -> Path | None:
    """Persist synthesized tool declarations to ``registry/<id>/query_tools.yaml``.

    Vets every declaration through the same lint gate an authored save would
    use (this module's docstring: "Save/propose paths gate on it") — a tool
    that fails to parse or lint is dropped rather than persisted broken; a
    dataset that ends up with zero surviving tools leaves the file untouched
    (never writes an empty/broken one).

    MERGES by name rather than overwriting the file: ``registry.save_query_tool``
    (``api/src/asterism_api/registry.py``) upserts human-authored tools into this
    exact same ``query_tools.yaml`` (the ToolsPanel "save as tool" path), so a
    blind overwrite here would silently delete a human's tool the next time the
    dataset is (re-)promoted. Every existing entry whose name is one of
    :data:`SYNTHESIZED_TOOL_NAMES` is dropped (whether or not this call
    reproduces it — e.g. a dataset that no longer has classes stops carrying a
    stale ``counts_by_kind``) and replaced with this call's fresh output; every
    other existing entry (hand-authored, or anything not using a reserved name)
    is carried over unchanged.

    Best-effort like the rest of promote's optional post-steps: returns the
    written path on success, or ``None`` when there is nothing new to write (no
    ``tools`` passed in, all failed lint, the dataset directory does not
    exist — never mints a new registry entry out of a synthesis call — or the
    existing file cannot be read: it is then left untouched rather than
    overwritten). Raises nothing — a malformed ``tools`` list degrades to
    "dropped, logged", matching :func:`load_query_tools`'s lenience. The write is
    tmp → ``os.replace``.
    """
    base = Path(registry_root)
    dataset_dir = base / dataset_id
    if not tools or not dataset_dir.is_dir():
        return None
    parsed, issues = parse_query_tools_lenient({"tools": tools})
    for msg in issues:
        _log.warning("synthesize_query_tools[%s]: dropped %s", dataset_id, msg)
    kept_names = set()
    for qt in parsed:
        lint = lint_query_tool(qt)
        if lint.errors:
            _log.warning(
                "synthesize_query_tools[%s]: dropped tool %r (%s)",
                dataset_id,
                qt.name,
                "; ".join(lint.errors),
            )
            continue
        kept_names.add(qt.name)
    kept_raw = [t for t in tools if str(t.get("name")) in kept_names]
    if not kept_raw:
        return None
    path = dataset_dir / "query_tools.yaml"
    existing_raw = _read_existing_raw_tools(path)
    if existing_raw is None:
        # 読めない既存ファイルは上書きしない（人が書いたツールを黙って消さない）。
        _log.warning(
            "synthesize_query_tools[%s]: unreadable existing file, left untouched", dataset_id
        )
        return None
    merged = [
        t for t in existing_raw if str(t.get("name")) not in SYNTHESIZED_TOOL_NAMES
    ] + kept_raw
    _write_tools_yaml(path, merged)
    return path


class _BlockDumper(yaml.SafeDumper):
    """SafeDumper that writes multi-line strings (the SPARQL) as ``|`` blocks."""


def _str_representer(dumper: yaml.SafeDumper, data: str) -> yaml.Node:
    style = "|" if "\n" in data else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style=style)


_BlockDumper.add_representer(str, _str_representer)


def _read_existing_raw_tools(path: Path) -> list[dict[str, Any]] | None:
    """既存 ``query_tools.yaml`` の生のツール宣言。無ければ ``[]``、読めなければ ``None``。

    ``None``（YAMLError / OSError）のとき呼び出し側は書き込みを中止する。読めたが形が
    想定外（トップが dict でない・``tools`` が list でない）なら ``[]`` として扱う。
    """
    if not path.is_file():
        return []
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (yaml.YAMLError, OSError):
        return None
    existing = data.get("tools") if isinstance(data, dict) else None
    if not isinstance(existing, list):
        return []
    return [t for t in existing if isinstance(t, dict)]


def _write_tools_yaml(path: Path, tools: list[dict[str, Any]]) -> None:
    """tmp に書いて fsync してから ``os.replace``（途中で落ちても半端なファイルが残らない）。

    ``query_tools.yaml`` の書き手はここ 1 か所。例外時は tmp を消す。
    """
    text = yaml.dump({"tools": tools}, Dumper=_BlockDumper, sort_keys=False, allow_unicode=True)
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


def read_registry_raw_tools(
    registry_root: Path | str, dataset_id: str
) -> list[dict[str, Any]] | None:
    """``query_tools.yaml`` の生のツール宣言（無ければ ``[]``、読めなければ ``None``）。"""
    return _read_existing_raw_tools(Path(registry_root) / dataset_id / "query_tools.yaml")


def write_registry_raw_tools(
    registry_root: Path | str, dataset_id: str, tools: list[dict[str, Any]]
) -> Path | None:
    """``registry/<id>/query_tools.yaml`` を ``tools`` で丸ごと置き換える（検査なし）。

    既存のツールを減らす・直す側（語の撤回など）用。データセットのディレクトリが無ければ
    何もせず ``None``（登録簿に新しい項目を作らない）。
    """
    dataset_dir = Path(registry_root) / dataset_id
    if not dataset_dir.is_dir():
        return None
    path = dataset_dir / "query_tools.yaml"
    _write_tools_yaml(path, tools)
    return path


def remove_registry_query_tools_by_name(
    registry_root: Path | str, dataset_id: str, names: Iterable[str]
) -> bool | None:
    """``query_tools.yaml`` から ``names`` のツールを名前で取り除く。

    戻り値: 取り除いたものがあれば ``True``、無ければ ``False``、既存 yaml が読めない・
    ディレクトリが無いときは ``None``（何も書かない）。
    """
    dataset_dir = Path(registry_root) / dataset_id
    if not dataset_dir.is_dir():
        return None
    path = dataset_dir / "query_tools.yaml"
    existing = _read_existing_raw_tools(path)
    if existing is None:
        return None
    drop = set(names)
    kept = [t for t in existing if str(t.get("name")) not in drop]
    if len(kept) == len(existing):
        return False
    _write_tools_yaml(path, kept)
    return True


def upsert_registry_query_tools_by_name(
    registry_root: Path | str,
    dataset_id: str,
    tools: list[dict[str, Any]],
    *,
    remove_missing_prefix: str | None = None,
    remove_missing_origin: str | None = None,
) -> list[str] | None:
    """``registry/<id>/query_tools.yaml`` に ``tools`` を名前で upsert する。

    - 同名の既存は（位置を保って）置換、無ければ末尾に追加。それ以外の既存は触らない。
      :data:`SYNTHESIZED_TOOL_NAMES` の置換規則は :func:`write_registry_query_tools` の
      もので、ここでは特別扱いしない（名前で置くだけ）。
    - ``remove_missing_prefix`` を渡すと、その接頭辞で始まる既存ツールのうち今回の
      ``tools`` に**無い**ものを消す（語を作り直したとき古い問いが残らないように）。
      lint で落ちた名前は「今回あるもの」として数える（落ちたからといって既存を消さない）。
    - ``remove_missing_origin`` も渡すと、削除は既存ツールの ``origin`` がその値のものだけに
      限る（同じ接頭辞でも、人が保存した ``origin`` の無いツールは消さない）。
    - parse か :func:`lint_query_tool` を通らない宣言は書かず、その名前を返す。
    - 戻り値: 書けなかった名前の list（全部書けたら ``[]``）。**中止したら ``None``** —
      既存 yaml が読めない、データセットのディレクトリが無い（登録簿に新しい項目を
      作らない）、書くものが何も無い、のいずれか。同じ入力で 2 回呼んでも結果は同じ。
    """
    dataset_dir = Path(registry_root) / dataset_id
    if not dataset_dir.is_dir():
        return None
    parsed, issues = parse_query_tools_lenient({"tools": tools})
    rejected: list[str] = []
    for msg in issues:
        _log.warning("upsert_query_tools[%s]: dropped %s", dataset_id, msg)
    ok_names: set[str] = set()
    for qt in parsed:
        lint = lint_query_tool(qt)
        if lint.errors:
            _log.warning(
                "upsert_query_tools[%s]: dropped tool %r (%s)",
                dataset_id,
                qt.name,
                "; ".join(lint.errors),
            )
            continue
        ok_names.add(qt.name)
    seen: set[str] = set()
    kept: list[dict[str, Any]] = []
    for t in tools:
        name = str(t.get("name"))
        if name in ok_names:
            if name not in seen:
                kept.append(t)
                seen.add(name)
        elif name not in rejected:
            rejected.append(name)
    if not kept and not remove_missing_prefix:
        return None
    path = dataset_dir / "query_tools.yaml"
    existing = _read_existing_raw_tools(path)
    if existing is None:
        _log.warning("upsert_query_tools[%s]: unreadable existing file, left untouched", dataset_id)
        return None
    by_name = {str(t.get("name")): t for t in kept}
    given = {str(t.get("name")) for t in tools}
    merged: list[dict[str, Any]] = []
    for t in existing:
        name = str(t.get("name"))
        if name in by_name:
            merged.append(by_name.pop(name))
        elif (
            remove_missing_prefix
            and name.startswith(remove_missing_prefix)
            and name not in given
            and (remove_missing_origin is None or t.get("origin") == remove_missing_origin)
        ):
            continue
        else:
            merged.append(t)
    merged.extend(by_name.values())
    if merged != existing or not path.is_file():
        _write_tools_yaml(path, merged)
    return rejected


# ----------------------------------------------------------------------------
# Safe parameter binding
# ----------------------------------------------------------------------------


def _escape_literal(value: str) -> str:
    """Escape a string for safe embedding in a double-quoted SPARQL literal."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "")


def _serialize(param: ToolParam, value: Any) -> str:
    """Serialize ``value`` to a SPARQL token per ``param.type`` (injection-safe)."""
    if param.type in ("number", "integer"):
        try:
            num: float = int(value) if param.type == "integer" else float(value)
        except (TypeError, ValueError) as exc:
            raise QueryToolError(
                f"param {param.name!r}: expected {param.type}, got {value!r}"
            ) from exc
        if param.minimum is not None and num < param.minimum:
            num = type(num)(param.minimum)
        if param.maximum is not None and num > param.maximum:
            num = type(num)(param.maximum)
        return str(num)
    text = str(value)
    if param.type == "iri":
        iri = text.replace("<", "").replace(">", "")
        if not iri.startswith(("http://", "https://")):
            raise QueryToolError(f"param {param.name!r}: expected an http(s) IRI, got {text!r}")
        return f"<{iri}>"
    if param.type == "enum":
        if param.enum is None or text not in param.enum:
            raise QueryToolError(f"param {param.name!r}: {text!r} not in {param.enum}")
        return f'"{_escape_literal(text)}"'
    return f'"{_escape_literal(text)}"'  # string


def _is_active(param: ToolParam, value: Any) -> bool:
    """Whether an *optional section* for ``param`` is kept (value meaningfully set).

    None is inactive; an empty string is treated as "not provided" too.
    """
    return value is not None and not (param.type == "string" and value == "")


def bind_params(tool: QueryTool, args: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Validate ``args`` against the tool's parameters and serialize each.

    Returns ``{name: {"active": bool, "token": <sparql token> | None}}``. Raises
    :class:`QueryToolError` for an unknown arg, a missing required param, or a
    value that violates its declared type / enum.
    """
    declared = {p.name for p in tool.params}
    for key in args:
        if key not in declared:
            raise QueryToolError(f"tool {tool.name!r}: unknown argument {key!r}")
    bound: dict[str, dict[str, Any]] = {}
    for p in tool.params:
        provided = args.get(p.name)
        if provided is None and p.default is not None:
            provided = p.default
        if provided is None:
            if p.required:
                raise QueryToolError(f"tool {tool.name!r}: missing required argument {p.name!r}")
            bound[p.name] = {"active": False, "token": None}
            continue
        bound[p.name] = {"active": _is_active(p, provided), "token": _serialize(p, provided)}
    return bound


def render_query(tool: QueryTool, args: dict[str, Any]) -> str:
    """Bind ``args`` and render the SPARQL template (safe substitution)."""
    bound = bind_params(tool, args)

    def _section(m: re.Match[str]) -> str:
        sigil, pname, body = m.group(1), m.group(2), m.group(3)
        active = bound.get(pname, {}).get("active", False)
        keep = active if sigil == "#" else not active
        return body if keep else ""

    rendered = _SECTION.sub(_section, tool.query)

    def _scalar(m: re.Match[str]) -> str:
        pname = m.group(1)
        token = bound.get(pname, {}).get("token")
        # A leftover scalar for an inactive param can only occur inside a kept
        # inverse section; emit empty rather than a literal "{{p}}".
        return token if token is not None else ""

    return _SCALAR.sub(_scalar, rendered)


# ----------------------------------------------------------------------------
# Lint — the save-time quality gate (schema-agnostic, engine-parser-true)
# ----------------------------------------------------------------------------

# ``PREFIX foo:`` declarations (SPARQL, case-insensitive; group 1 = prefix label,
# None for the empty prefix). Scanned on a _scan_view so literals/IRIs/comments
# cannot fake one.
_PREFIX_DECL = re.compile(r"(?i)\bPREFIX\s+([A-Za-z][\w.-]*)?\s*:")
# A prefixed-name USE like ``sd:Curve`` / ``xsd:float``. The lookbehind keeps us
# off variables (?x), IRIs (scrubbed anyway), and double-colon artifacts.
_PNAME_USE = re.compile(r"(?<![\w:<?$-])([A-Za-z][\w.-]*):")
# Same, but capturing the local part too (for expanding against a vocabulary).
_PNAME_FULL = re.compile(r"(?<![\w:<?$-])([A-Za-z][\w.-]*):([A-Za-z_][\w.-]*)")
# A full PREFIX declaration with its IRI (read from the RAW text — _scan_view
# blanks IRIs, so the view cannot yield the binding).
_PREFIX_BINDING = re.compile(r"(?i)\bPREFIX\s+([A-Za-z][\w.-]*)?\s*:\s*<([^>\s]+)>")
_IRI_REF = re.compile(r"<(https?://[^>\s]+)>")
_FILTER_KW = re.compile(r"(?i)\bFILTER\b")
_VAR = re.compile(r"[?$](\w+)")

# Namespaces a query may always use without the dataset's RML mapping them
# (rdf:type spelling, datatype casts, schema-level probes).
_STANDARD_NS = (
    "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
    "http://www.w3.org/2000/01/rdf-schema#",
    "http://www.w3.org/2001/XMLSchema#",
    "http://www.w3.org/2002/07/owl#",
)


@dataclass(frozen=True)
class QueryToolLint:
    """Outcome of :func:`lint_query_tool`.

    ``errors`` are defects that WILL fail at execution time (broken syntax,
    undeclared prefix) — save paths must reject on them. ``warnings`` are
    almost-certainly-bugs that still parse (e.g. a variable used only inside a
    FILTER, so the filter can never match) — save paths surface them for the
    human vet but do not block.
    """

    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.errors


def _placeholder_value(p: ToolParam) -> Any:
    """A type-correct dummy value for rendering the template at lint time."""
    if p.default is not None:
        return p.default
    if p.type == "integer":
        with contextlib.suppress(TypeError, ValueError):
            if p.minimum is not None:
                return int(p.minimum)
        return 1
    if p.type == "number":
        with contextlib.suppress(TypeError, ValueError):
            if p.minimum is not None:
                return float(p.minimum)
        return 0.0
    if p.type == "iri":
        return "http://example.invalid/lint"
    if p.type == "enum":
        return p.enum[0] if p.enum else "lint"
    return "lint"


def _render_variants(tool: QueryTool) -> list[str]:
    """Render the template in the shapes execution can produce.

    Two variants cover every section state a caller can reach: all parameters
    provided (every ``{{#p}}`` block kept) and only required parameters provided
    (optional blocks dropped, ``{{^p}}`` inverse blocks kept).
    """
    full = {p.name: _placeholder_value(p) for p in tool.params}
    variants = [render_query(tool, full)]
    minimal = {p.name: _placeholder_value(p) for p in tool.params if p.required}
    if minimal != full:
        variants.append(render_query(tool, minimal))
    return variants


def _undeclared_prefixes(rendered: str) -> list[str]:
    """Prefix labels used as ``label:name`` but never declared with PREFIX."""
    view = _scan_view(rendered)
    declared: set[str] = set()

    def _blank(m: re.Match[str]) -> str:
        declared.add(m.group(1) or "")
        return " " * len(m.group(0))

    scrubbed = _PREFIX_DECL.sub(_blank, view)
    used = {m.group(1) for m in _PNAME_USE.finditer(scrubbed)}
    return sorted(u for u in used if u not in declared)


def _sparql_syntax_error(rendered: str) -> str | None:
    """Parse ``rendered`` with the SAME engine the store runs (pyoxigraph).

    An empty in-memory store makes this a pure parse+plan check (milliseconds),
    with zero dialect gap to the real Oxigraph — the exact property that made
    the observed prefix bug reach production. Returns the parser message, or
    None if the query is well-formed (or pyoxigraph is unavailable, in which
    case the deterministic checks still stand).
    """
    try:
        import pyoxigraph
    except ImportError:  # pragma: no cover - dependency is declared, belt+braces
        return None
    try:
        pyoxigraph.Store().query(rendered)
    # pyoxigraph 0.4+ raises SyntaxError; the 0.3 line (pinned by morph-kgc)
    # raises ValueError for the same parse failures.
    except (SyntaxError, ValueError) as exc:
        return str(exc)
    except Exception:  # pragma: no cover - non-syntax store issues are not lint's
        return None
    return None


def _filter_only_vars(rendered: str) -> list[str]:
    """Variables that appear ONLY inside FILTER(...) — never bound by a pattern.

    Legal SPARQL, but the filter can never match (observed live in an AI-drafted
    tool: ``FILTER(CONTAINS(LCASE(?comments), ...))`` with no ``?comments``
    triple). ``FILTER EXISTS { ... }`` blocks are skipped — they bind patterns.
    """
    view = _scan_view(rendered)
    spans: list[tuple[int, int]] = []
    for m in _FILTER_KW.finditer(view):
        i = view.find("(", m.end())
        if i == -1:
            continue
        between = view[m.end() : i]
        if "{" in between or re.search(r"(?i)\bEXISTS\b", between):
            continue
        depth, j = 0, i
        while j < len(view):
            if view[j] == "(":
                depth += 1
            elif view[j] == ")":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        spans.append((i, j + 1))
    in_filter: set[str] = set()
    for a, b in spans:
        in_filter |= {m.group(1) for m in _VAR.finditer(view[a:b])}
    outside = list(view)
    for a, b in spans:
        outside[a:b] = " " * (b - a)
    out_vars = {m.group(1) for m in _VAR.finditer("".join(outside))}
    return sorted(in_filter - out_vars)


def _vocabulary_issues(rendered: str, vocabulary: dict[str, Any]) -> list[str]:
    """Terms the query uses that the dataset's RML never maps (schema drift).

    ``vocabulary`` is :func:`asterism.rml_validate.extract_rml_vocabulary`'s
    shape (``{"prefixes": {label: iri}, "terms": set[iri]}``). A term outside
    the mapped set matches nothing in the ingested data — the classic 0-row
    tool an LLM drafts by guessing a plausible predicate. Deterministic and
    dataset-agnostic: the closed set comes from the mapping, not from any
    hardcoded schema.
    """
    terms = set(vocabulary.get("terms") or ())
    if not terms:
        return []
    rml_prefixes = {str(k): str(v) for k, v in dict(vocabulary.get("prefixes") or {}).items()}
    issues: list[str] = []
    q_prefixes = {(m.group(1) or ""): m.group(2) for m in _PREFIX_BINDING.finditer(rendered)}
    # A same-label prefix bound to a DIFFERENT IRI than the RML's is the classic
    # everything-matches-nothing drift; say so explicitly.
    for label, iri in q_prefixes.items():
        rml_iri = rml_prefixes.get(label)
        if rml_iri and rml_iri.rstrip("#/") != iri.rstrip("#/"):
            issues.append(
                f"PREFIX {label}: is <{iri}> here but the dataset's RML binds "
                f"{label}: to <{rml_iri}> — patterns using it will match nothing"
            )
    # Collect every term the query references: expanded prefixed names (on the
    # scan view, declarations scrubbed) + literal <IRI> refs (raw text, minus
    # the PREFIX binding IRIs themselves).
    view = _scan_view(rendered)
    scrubbed = _PREFIX_DECL.sub(lambda m: " " * len(m.group(0)), view)
    used: set[str] = set()
    for m in _PNAME_FULL.finditer(scrubbed):
        base = q_prefixes.get(m.group(1))
        if base:
            used.add(base + m.group(2))
    binding_iris = set(q_prefixes.values())
    for m in _IRI_REF.finditer(rendered):
        if m.group(1) not in binding_iris:
            used.add(m.group(1))
    unknown = sorted(
        iri
        for iri in used
        if iri not in terms and not iri.startswith(_STANDARD_NS)
    )
    for iri in unknown[:12]:
        issues.append(
            f"term <{iri}> is not mapped by this dataset's RML — the pattern "
            "using it will match nothing (0 rows)"
        )
    return issues


def lint_query_tool(tool: QueryTool, vocabulary: dict[str, Any] | None = None) -> QueryToolLint:
    """Lint one parsed tool: will its template actually run against the store?

    This is the query_tools counterpart of the RML design checks
    (``asterism.rml_validate``): deterministic, vocabulary-agnostic, and run
    BEFORE the artifact is persisted, so an authoring mistake (human or
    LLM-drafted) surfaces as an actionable message at save time instead of an
    opaque store error at ask time.

    ``vocabulary`` (optional): the dataset's mapped vocabulary from
    :func:`asterism.rml_validate.extract_rml_vocabulary`. When given, terms the
    RML never maps are flagged as warnings (a 0-row tool, the second failure
    family observed live). Still schema-agnostic — the closed set is derived
    from the dataset's own mapping.
    """
    try:
        variants = _render_variants(tool)
    except QueryToolError as exc:
        return QueryToolLint(errors=(f"template cannot be rendered: {exc}",))
    errors: list[str] = []
    warnings: list[str] = []
    for rendered in variants:
        missing = _undeclared_prefixes(rendered)
        if missing:
            for p in missing:
                msg = f"uses prefix '{p}:' without a PREFIX declaration"
                if msg not in errors:
                    errors.append(msg)
        else:
            err = _sparql_syntax_error(rendered)
            if err:
                msg = f"SPARQL syntax error: {err}"
                if msg not in errors:
                    errors.append(msg)
        for v in _filter_only_vars(rendered):
            msg = (
                f"variable ?{v} is used only inside FILTER and never bound by a "
                "graph pattern — that filter can never match"
            )
            if msg not in warnings:
                warnings.append(msg)
        if vocabulary is not None:
            for msg in _vocabulary_issues(rendered, vocabulary):
                if msg not in warnings:
                    warnings.append(msg)
    for msg in _output_kind_unit_warnings(tool):
        if msg not in warnings:
            warnings.append(msg)
    return QueryToolLint(errors=tuple(errors), warnings=tuple(warnings))


# output_kind values whose numeric-role columns SHOULD carry a quantity_kind or
# unit to be legible to a downstream renderer — but a tool where the unit is
# itself parameter-dependent (e.g. property_ranking's value changes meaning
# with property_y) legitimately has neither, so this is a warning, not an
# error (§1's intentional deviation from the handoff's "must" — see ADR
# object-cards-ui.md).
_UNIT_ROLES_BY_KIND: dict[str, tuple[str, ...]] = {
    "quantity": ("value",),
    "series": ("y",),
    "pairs": ("x", "y"),
}


def _output_kind_unit_warnings(tool: QueryTool) -> list[str]:
    """Warn (never error) when a quantity/series/pairs value/x/y column has
    neither ``quantity_kind`` nor ``unit`` declared.

    ``series``'s ``x`` role is exempt: it is often a coordinate (e.g. a year
    or date) rather than a physical quantity, so it is not checked here — see
    ADR object-cards-ui.md O25.
    """
    target_roles = _UNIT_ROLES_BY_KIND.get(tool.output_kind)
    if not target_roles:
        return []
    warnings: list[str] = []
    for key, spec in tool.item.items():
        role = spec.get("role")
        if role not in target_roles:
            continue
        if not spec.get("quantity_kind") and not spec.get("unit"):
            warnings.append(
                f"item {key!r} (role {role!r}, output_kind {tool.output_kind!r}) has "
                "neither quantity_kind nor unit declared"
            )
    return warnings


# ----------------------------------------------------------------------------
# Execution (read-only, via the canonical FROM-merge)
# ----------------------------------------------------------------------------


def _cell(row: dict[str, Any], var: str) -> Any:
    node = row.get(var)
    return node.get("value") if node else None


def _shape_row(item_map: dict[str, dict[str, Any]], row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, spec in item_map.items():
        val = _cell(row, spec["var"])
        if spec["number"] and val is not None:
            with contextlib.suppress(TypeError, ValueError):
                val = float(val)
        out[key] = val
    return out


_TRAILING_LIMIT = re.compile(r"\bLIMIT\s+(\d+)\s*\Z", re.IGNORECASE)


async def run_query_tool(
    client: Any, tool: QueryTool, args: dict[str, Any], *, max_rows: int = 200
) -> dict[str, Any]:
    """Render ``tool`` with ``args`` and run it over the canonical FROM-merge.

    Read-only by construction: the template is validated SELECT/ASK at load and
    the rendered query goes through ``read_escape`` (the same
    cross-dataset scope Ask uses). Returns
    ``{tool, count, items, truncated, sparql}`` where ``items`` are rows shaped
    per the tool's ``result.item`` mapping (or raw ``{var: value}`` if none).
    """
    # 図（series/pairs）は先頭から切らず、x の全範囲を覆ったまま ``max_rows`` 点に
    # 間引く（:mod:`asterism.plot_points`）。上限も図の分だけ大きく取れる。
    is_plot = tool.output_kind in PLOT_OUTPUT_KINDS and bool(tool.item)
    max_rows = max(1, min(int(max_rows), PLOT_MAX_POINTS if is_plot else 2000))
    sparql = render_query(tool, args)
    try:
        effective, scope = await read_escape(client, sparql)
    except ValueError as exc:
        # The canonical read scope rejected the template (e.g. a GRAPH pattern
        # with no canonical graphs published yet) — a content/state problem the
        # caller can act on, not an opaque server failure.
        raise QueryToolError(f"tool {tool.name!r}: {exc}") from exc
    try:
        raw = await select_in_scope(client, effective, scope)
    except Exception as exc:
        # If the template itself is broken (a pre-gate saved tool, or content
        # edited out-of-band), say WHY instead of leaking a bare store 400 —
        # the Ask agent relays this message to the user. A clean-linting
        # template that still fails is a real store/transport problem: re-raise
        # so callers keep treating it as a 5xx.
        lint = lint_query_tool(tool)
        if lint.errors:
            raise QueryToolError(
                f"tool {tool.name!r}: broken SPARQL template "
                f"({'; '.join(lint.errors)}) — fix the dataset's query_tools.yaml; "
                f"store said: {exc}"
            ) from exc
        raise
    results = raw.get("results", {}) if isinstance(raw, dict) else {}
    bindings = results.get("bindings", []) if isinstance(results, dict) else []
    if is_plot:
        shaped = [_shape_row(tool.item, r) for r in bindings]
        plotted = plot_result(shaped, dict(tool.item), max_points=max_rows, read_cap=None)
        return {"tool": tool.name, **plotted, "sparql": effective}
    truncated = len(bindings) > max_rows
    # 宣言のクエリ自身が ``LIMIT n`` で打ち切る形（推移・〜ごと）は、n 行に届いたら
    # 「まだ先がある」ものとして truncated を立てる（届いただけでは全部とは言えない）。
    m_limit = _TRAILING_LIMIT.search(sparql)
    if m_limit and len(bindings) >= int(m_limit.group(1)):
        truncated = True
    rows = bindings[:max_rows]
    if tool.item:
        items = [_shape_row(tool.item, r) for r in rows]
    else:
        items = [{k: _cell(r, k) for k in r} for r in rows]
    return {
        "tool": tool.name,
        "count": len(items),
        "items": items,
        "truncated": truncated,
        "total": len(bindings),
        "sparql": effective,
    }
