"""Dataset **discovery** for the serving surfaces (the `find_databases` analogue).

A consumer that mounts the asterism MCP server next to other knowledge-graph MCP
servers (dbcls/togomcp & co) faces the same first question everywhere: *which
dataset holds the thing I am asking about, and what may I call on it?* togomcp
answers it with ``find_databases`` / ``get_MIE_file``; asterism had no
equivalent, so an agent could only guess from the flat tool list — every
dataset's typed tools arrive as sibling names with no indication of which
dataset they belong to, whether that dataset is citable yet, or what vocabulary
it speaks.

This module is that answer, and it is **LLM-free** (product direction
"決定論・型付きが主役"): it reads what is already on disk — the workbench
registry's ``meta.json`` (identity, lifecycle, the classes the design declares)
and each dataset's declared ``query_tools.yaml`` — and returns a compact record
per dataset. Nothing is inferred; a field is present because a human-vetted
artifact says so.

Two invariants the callers depend on:

* **Only citable datasets are listed by default.** A draft has no promoted
  graph, so a tool call against it answers from nothing (or from a staged
  version graph that may still be withdrawn). ``include_drafts=True`` opts in.
* **The reported tool name is the name the caller must actually send.** The MCP
  server prefixes a declared tool with ``{dataset}_`` when its name is already
  taken; discovery that reported the *declared* name would hand the agent a
  name that does not exist. :func:`resolve_tool_names` is therefore the single
  source of that mapping, shared by the server's registration path and by
  :func:`find_datasets`.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from asterism.datasets import datasets_root, load_dataset
from asterism.query_tools import (
    QueryTool,
    bundled_tools_enabled,
    infer_output_kind,
    load_all_query_tools,
)

logger = logging.getLogger(__name__)

#: Tool names the MCP server registers itself. A dataset-declared tool that
#: collides with one of these is served under a ``{dataset}_`` prefix — keep this
#: in sync with the hardcoded ``@mcp.tool`` names in ``asterism_mcp.server``.
RESERVED_TOOL_NAMES: tuple[str, ...] = (
    "template_curve_fetch",
    "provenance_of",
    "schema_summary",
    "sparql_query",
    "find_datasets",
    "answer_knowledge_question",
    "list_relations",
    "list_metrics",
    "list_operations",
    "list_sources",
    # アプリ内の /mcp が足す書き込みの道具（asterism_api.mcp_write_tools）
    "append_rows",
    "resync_rows",
)

#: Same env var the api / demo-agent / MCP server read for the workbench registry.
ENV_REGISTRY_ROOT = "CSV2RDF_REGISTRY_ROOT"

_META_FILE = "meta.json"
_META_TTL_FILE = "metadata.ttl"
_SAFE_ID = re.compile(r"[a-z0-9-]{1,128}")
#: A description graph is authored content, not a data file; anything larger is
#: not a description and is not worth parsing on a discovery call.
_MAX_META_BYTES = 512 * 1024
_DEFAULT_LIMIT = 50


def registry_root(root: Path | str | None = None) -> Path | None:
    """Resolve the workbench registry root: explicit argument, else the env var."""
    if root is not None:
        p = Path(root)
        return p if p.is_dir() else None
    raw = os.environ.get(ENV_REGISTRY_ROOT)
    if not raw:
        return None
    p = Path(raw)
    return p if p.is_dir() else None


def tool_sources(root: Path | str | None = None) -> dict[str, list[QueryTool]]:
    """Every dataset's declared query tools, in the order the server registers them.

    Bundled repo examples (``datasets/<name>/``) come first and only under the
    ``ASTERISM_BUNDLED_TOOLS=1`` opt-in; the workbench registry always follows.
    Kept here — not inline in the server — so registration and discovery cannot
    drift apart on ordering (which decides who wins a name collision).
    """
    sources: dict[str, list[QueryTool]] = (
        dict(load_all_query_tools()) if bundled_tools_enabled() else {}
    )
    reg = registry_root(root)
    if reg is not None:
        with contextlib.suppress(Exception):
            sources.update(load_all_query_tools(reg))
    return sources


def resolve_tool_names(
    sources: dict[str, list[QueryTool]],
    reserved: tuple[str, ...] = RESERVED_TOOL_NAMES,
) -> dict[str, dict[str, str]]:
    """Map ``{dataset: {declared_name: served_name}}`` for a tool-source mapping.

    Mirrors the server's collision rule exactly: first declaration keeps the bare
    name, later collisions (and anything colliding with a reserved name) are
    prefixed with ``{dataset}_``.
    """
    taken = set(reserved)
    out: dict[str, dict[str, str]] = {}
    for dataset, tools in sources.items():
        mapping: dict[str, str] = {}
        for tool in tools:
            served = tool.name if tool.name not in taken else f"{dataset}_{tool.name}"
            taken.add(served)
            mapping[tool.name] = served
        out[dataset] = mapping
    return out


def _ttl_description(dataset_dir: Path) -> str:
    """The dataset's ``dcterms:description``, read from its registry
    ``metadata.ttl`` (ADR dataset-description-in-the-store.md §7.1), or ``""``.

    ``mie.yaml`` is no longer read here: per the ADR it is a deterministic
    PROJECTION of the same triples (written by ``registry.save_dataset``), not
    a place a human edits — reading it too would just be a second, possibly
    stale copy of what ``metadata.ttl`` already says. A pre-migration design
    (``mie.yaml`` with no ``metadata.ttl`` written alongside it yet) simply has
    no description here; nothing falls back to the old file.

    Best-effort by contract: a missing / oversized / unparseable
    ``metadata.ttl`` degrades to no description rather than failing the whole
    discovery call.
    """
    path = dataset_dir / _META_TTL_FILE
    try:
        if not path.is_file() or path.stat().st_size > _MAX_META_BYTES:
            return ""
        import rdflib  # local import: discovery must not cost an rdflib import when unused

        from asterism.substrate import dataset_iri

        graph = rdflib.Graph()
        graph.parse(data=path.read_text(encoding="utf-8"), format="turtle")
        subject = rdflib.URIRef(dataset_iri(dataset_dir.name))
        value = graph.value(subject, rdflib.URIRef("http://purl.org/dc/terms/description"))
        return str(value).strip() if value is not None else ""
    except Exception:  # never let one bad artifact hide every dataset
        logger.debug("unreadable metadata.ttl at %s", path, exc_info=True)
    return ""


def _origins(raw: object) -> list[dict[str, Any]]:
    """The dataset's ``source_origins`` (ADR source-switch-mcp-client.md §6) as the
    catalog shows them: the original file's name, its content hash, and — when the
    file lives in a source server such as Graphium — ``home`` (server / id / name).
    Malformed entries are dropped one by one (the same "one bad artifact must not
    hide the dataset" contract as the rest of this module)."""
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            continue
        entry: dict[str, Any] = {"name": item["name"]}
        if isinstance(item.get("sha256"), str):
            entry["sha256"] = item["sha256"]
        home = item.get("home")
        if (
            isinstance(home, dict)
            and isinstance(home.get("server"), str)
            and isinstance(home.get("id"), str)
        ):
            entry["home"] = {
                "server": home["server"],
                "id": home["id"],
                "name": home["name"] if isinstance(home.get("name"), str) else item["name"],
            }
        out.append(entry)
    return out


def _source_paper(raw: object) -> dict[str, str] | None:
    """論文の表から取り込んだデータセットの出所（13e・``meta.source_paper``）を
    ``{dataset_id, name, label, caption}`` に整える。無い・壊れていれば ``None``
    （そのときは一覧の 1 件にこの項目を足さない）。"""
    if not isinstance(raw, dict):
        return None
    dataset_id = raw.get("dataset_id")
    if not isinstance(dataset_id, str) or not dataset_id.strip():
        return None
    return {k: str(raw.get(k) or "") for k in ("dataset_id", "name", "label", "caption")}


def _registry_entries(
    reg: Path,
    descriptions: Mapping[str, str] | None = None,
    *,
    with_description: bool = True,
) -> list[dict[str, Any]]:
    """One record per registry dataset, built from its ``meta.json``.

    ``descriptions`` is an optional ``{dataset_id: description}`` the caller
    already resolved (the MCP server's store read — ADR
    dataset-description-in-the-store.md §7.1); when it names this dataset it
    wins over ``metadata.ttl``, since it reflects the STORE's current say-so
    for a promoted dataset, one step fresher than the registry file.
    """
    entries: list[dict[str, Any]] = []
    for child in sorted(reg.iterdir()):
        if not child.is_dir() or not _SAFE_ID.fullmatch(child.name):
            continue
        meta_path = child / _META_FILE
        if not meta_path.is_file():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(meta, dict) and meta.get("is_shared_vocab"):
            continue  # 共有のことば（registry/vocab-shared）はデータセットではない
        dataset_id = str(meta.get("id") or child.name)
        # 説明文を使わない呼び手（list_metrics）は metadata.ttl の解析を飛ばす
        description = (descriptions or {}).get(dataset_id) or (
            _ttl_description(child) if with_description else ""
        )
        entry = {
            "id": dataset_id,
            "name": str(meta.get("name") or child.name),
            "description": description,
            "source": "registry",
            "promoted": bool(meta.get("promoted")),
            "status": str(meta.get("status") or "active"),
            "classes": [str(c) for c in (meta.get("classes") or [])],
            "graph": meta.get("live_graph") or meta.get("canonical_graph"),
            "triples": meta.get("triples_promoted"),
            "promoted_at": meta.get("promoted_at"),
            "origins": _origins(meta.get("source_origins")),
        }
        source_paper = _source_paper(meta.get("source_paper"))
        if source_paper:
            entry["source_paper"] = source_paper
        entries.append(entry)
    return entries


def _bundled_entries() -> list[dict[str, Any]]:
    """Repo-bundled example datasets (``datasets/<name>/dataset.toml``).

    Only reachable under the ``ASTERISM_BUNDLED_TOOLS=1`` opt-in — the same gate
    that decides whether their tools are served at all, so discovery never lists
    a dataset whose tools the caller cannot call.
    """
    base = datasets_root()
    if base is None:
        return []
    entries: list[dict[str, Any]] = []
    for child in sorted(base.iterdir()):
        if not child.is_dir():
            continue
        desc = load_dataset(child.name)
        if desc is None:
            continue
        entries.append(
            {
                "id": desc.name,
                "name": desc.name,
                "description": desc.description,
                "source": "bundled",
                # Bundled content ships with the image; it is citable as soon as
                # the store holds it, and carries no registry lifecycle.
                "promoted": True,
                "status": "active",
                "classes": [],
                "graph": desc.graph_base,
                "triples": None,
                "promoted_at": None,
                "origins": [],
            }
        )
    return entries


def _haystack(entry: dict[str, Any]) -> str:
    parts = [
        entry.get("id", ""),
        entry.get("name", ""),
        entry.get("description", ""),
        " ".join(entry.get("classes") or []),
    ]
    for tool in entry.get("tools") or []:
        parts.append(tool.get("name", ""))
        parts.append(tool.get("description", ""))
    return " ".join(str(p) for p in parts).lower()


def find_datasets(
    keywords: list[str] | tuple[str, ...] | str | None = None,
    *,
    root: Path | str | None = None,
    include_drafts: bool = False,
    limit: int = _DEFAULT_LIMIT,
    descriptions: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Discover the datasets this deployment serves, with the tools each carries.

    ``keywords`` narrows by case-insensitive substring over the dataset's id,
    name, dataset description (store / metadata.ttl), declared classes, and its
    tools' names/descriptions. **All** keywords must match (AND) — an OR over
    several terms floods the result with near-misses, which is the failure mode
    a discovery call exists to avoid. No keywords lists everything (bounded by
    ``limit``).

    ``descriptions`` is an optional ``{dataset_id: description}`` a caller with
    store access already resolved (ADR dataset-description-in-the-store.md
    §7.1) — this module stays synchronous and store-free (:func:`find_datasets`
    is called un-awaited from the MCP server), so the store read, when wanted,
    happens on the caller's side and is handed in here. A dataset absent from
    the mapping falls back to its registry ``metadata.ttl``.

    Returns ``{"datasets": [...], "count": n, "truncated": bool}``; each dataset
    carries ``tools[].name`` as the name the caller must actually send. A dataset
    imported from a table of a paper (13e) also carries ``source_paper``
    ``{dataset_id, name, label, caption}`` so a number can be cited "from table N
    of paper X"; datasets without one do not have the key.
    """
    if isinstance(keywords, str):
        keywords = [keywords]
    terms = [k.strip().lower() for k in (keywords or []) if str(k).strip()]

    reg = registry_root(root)
    entries: list[dict[str, Any]] = []
    if bundled_tools_enabled():
        entries.extend(_bundled_entries())
    if reg is not None:
        entries.extend(_registry_entries(reg, descriptions))

    sources = tool_sources(root)
    served = resolve_tool_names(sources)
    by_id = {e["id"]: e for e in entries}
    for dataset, tools in sources.items():
        entry = by_id.get(dataset)
        if entry is None:
            # A dataset dir that declares tools but has no meta.json / descriptor:
            # serve it anyway (its tools ARE registered) rather than hiding a
            # callable surface from discovery.
            entry = {
                "id": dataset,
                "name": dataset,
                "description": "",
                "source": "registry" if reg is not None else "bundled",
                "promoted": True,
                "status": "active",
                "classes": [],
                "graph": None,
                "triples": None,
                "promoted_at": None,
                "origins": [],
            }
            by_id[dataset] = entry
            entries.append(entry)
        entry["tools"] = [
            {
                "name": served[dataset][t.name],
                "title": t.title,
                "description": t.description,
                "params": [p.name for p in t.params],
            }
            for t in tools
        ]

    out: list[dict[str, Any]] = []
    for entry in entries:
        entry.setdefault("tools", [])
        if not include_drafts and not (
            entry["promoted"] and entry["status"] != "retracted"
        ):
            continue
        if terms and not all(t in _haystack(entry) for t in terms):
            continue
        out.append(entry)

    out.sort(key=lambda e: (e["source"] != "registry", e["name"].lower()))
    limit = max(1, int(limit))
    return {
        "datasets": out[:limit],
        "count": len(out[:limit]),
        "truncated": len(out) > limit,
    }


# ----------------------------------------------------------------------------
# list_metrics — 指標の一覧（設計 §24.6・ADR metric-list.md）
# ----------------------------------------------------------------------------
#
# 指標 = 型つきの道具（query_tools.yaml の宣言）のうち、答えの形が ``facts`` 以外のもの。
# 正本は宣言のまま（ここは読むだけ）。データセットをまたぐ指標の持ち主は共有のことば
# （``registry/vocab-shared``）で、一覧は持ち主を ``owner.kind`` で言い分ける。

#: 共有のことばのレジストリ上の名前（``shared_vocab.REGISTRY_ID`` と同じ値。shared_vocab は
#: 重いので、ここでは値だけ持ち、同期はテストで見張る）。
SHARED_OWNER_ID = "vocab-shared"

#: 値の列に付く札（``result.item`` の ``role``）。この札の列を「指標の値」として返す。
_VALUE_ROLES = frozenset({"value", "count", "y", "x"})


def _metric_kind(tool: QueryTool) -> tuple[str, bool, dict[str, str]]:
    """``(答えの形, 推定したか, 推定で付いた札)``。

    宣言が ``output_kind`` を言っていればそれ（明示の ``facts`` も）。言っていなければ、
    宣言を書き換えずに ``infer_output_kind`` の推定を使う（画面のカードと同じ規則）。"""
    if tool.kind_declared or tool.output_kind != "facts":
        return tool.output_kind, False, {}
    kind, roles = infer_output_kind({"query": tool.query, "result": {"item": tool.item}})
    return kind, kind != "facts", roles


def _metric_values(tool: QueryTool, inferred_roles: dict[str, str]) -> list[dict[str, Any]]:
    """値の列（札・量の種類・単位つき）。札の無い数の列も値として返す。"""
    out: list[dict[str, Any]] = []
    for key, spec in tool.item.items():
        role = spec.get("role") or inferred_roles.get(key)
        if role not in _VALUE_ROLES and not (role is None and spec.get("number")):
            continue
        value: dict[str, Any] = {"key": key, "role": role}
        for extra in ("quantity_kind", "unit", "label"):
            if spec.get(extra):
                value[extra] = spec[extra]
        out.append(value)
    return out


def _metric_params(tool: QueryTool) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for p in tool.params:
        param: dict[str, Any] = {"name": p.name, "type": p.type, "required": p.required}
        if p.description:
            param["description"] = p.description
        if p.default is not None:
            param["default"] = p.default
        if p.enum:
            param["enum"] = list(p.enum)
        if p.minimum is not None:
            param["minimum"] = p.minimum
        if p.maximum is not None:
            param["maximum"] = p.maximum
        out.append(param)
    return out


def _owner_name(reg: Path | None, owner_id: str) -> str:
    """一覧に載らない持ち主（共有のことば・``meta.json`` の無い置き場）の名前。読めなければ id。"""
    if reg is None or not _SAFE_ID.fullmatch(owner_id):
        return owner_id
    try:
        meta = json.loads((reg / owner_id / _META_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return owner_id
    name = meta.get("name") if isinstance(meta, dict) else None
    return name if isinstance(name, str) and name.strip() else owner_id


def list_metrics(
    keywords: list[str] | tuple[str, ...] | str | None = None,
    *,
    root: Path | str | None = None,
    include_drafts: bool = False,
    limit: int = 200,
) -> dict[str, Any]:
    """指標の一覧 ``{"metrics": [...], "count": n, "truncated": bool}``。

    1 件 = 型つきの道具のうち答えの形が ``facts`` 以外のもの。``name`` は呼ぶときの名前
    （:func:`resolve_tool_names`・:func:`find_datasets` と同じ）。``owner`` は宣言の持ち主で、
    ``kind`` が ``"dataset"``（そのデータセットの指標）か ``"shared"``（共有のことばが持つ、
    データセットをまたぐ指標）。``shared`` の指標は ``terms``（結んだ用語の IRI）と
    ``answering_datasets``（全部の用語に答えるデータセットの数の下限）を持つ。

    レジストリを毎回読むので、動いている間に足した指標も出る。下書き・取り下げた
    データセットの指標は ``include_drafts`` のときだけ。``keywords`` は名前・題・説明・
    持ち主の名前への部分一致（大文字小文字を見ない・全部に当たったものだけ）。
    """
    if isinstance(keywords, str):
        keywords = [keywords]
    terms = [k.strip().lower() for k in (keywords or []) if str(k).strip()]

    reg = registry_root(root)
    owners: dict[str, dict[str, Any]] = {}
    if bundled_tools_enabled():
        owners.update({e["id"]: e for e in _bundled_entries()})
    if reg is not None:
        owners.update({e["id"]: e for e in _registry_entries(reg, with_description=False)})

    wired: Mapping[str, int] = {}
    if reg is not None:
        with contextlib.suppress(Exception):
            from asterism.shared_vocab import load_wired  # lazy: shared_vocab は重い

            wired = load_wired(reg)

    sources = tool_sources(root)
    served = resolve_tool_names(sources)
    out: list[dict[str, Any]] = []
    for dataset, tools in sources.items():
        shared = dataset == SHARED_OWNER_ID
        entry = owners.get(dataset)
        if entry is not None and not include_drafts and not (
            entry["promoted"] and entry["status"] != "retracted"
        ):
            continue
        owner = {
            "kind": "shared" if shared else "dataset",
            "id": dataset,
            "name": entry["name"] if entry else _owner_name(reg, dataset),
        }
        for tool in tools:
            kind, inferred, roles = _metric_kind(tool)
            if kind == "facts":
                continue
            metric: dict[str, Any] = {
                "name": served[dataset][tool.name],
                "title": tool.title,
                "description": tool.description,
                "output_kind": kind,
                "output_kind_inferred": inferred,
                "params": _metric_params(tool),
                "values": _metric_values(tool, roles),
                "owner": owner,
            }
            if tool.for_terms:
                metric["terms"] = list(tool.for_terms)
                metric["answering_datasets"] = min(
                    (wired.get(i, 0) for i in set(tool.for_terms)), default=0
                )
            hay = " ".join(
                [metric["name"], tool.title, tool.description, owner["id"], owner["name"]]
            ).lower()
            if terms and not all(t in hay for t in terms):
                continue
            out.append(metric)

    out.sort(key=lambda m: (m["owner"]["kind"] != "shared", m["owner"]["name"].lower(), m["name"]))
    limit = max(1, int(limit))
    return {"metrics": out[:limit], "count": len(out[:limit]), "truncated": len(out) > limit}
