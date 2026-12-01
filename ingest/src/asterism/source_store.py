"""取り込み元の目録をストアに置く（S0・ADR ``docs/architecture/source-catalog.md``）。

行（api の ``source_catalog.describe`` が設定から作る・起動コマンドを含まない）を、専用のグラフ
（:data:`asterism.substrate.SOURCE_CATALOG_GRAPH`）へ RDF として置き、同じ形に読み戻す。
欄の型 → RDF の規則は ``relation_store`` の物を使う（関係・操作の目録と同じ）。

関係・操作の目録と違い、コードの目録（組み込み）は無い。行は設定の写しなので、
:func:`replace` はグラフをまるごと置き換える（設定からサーバを消せば行も消える）。

**このモジュールは受け取った行をそのまま書く。** 何を行に入れてよいかは作る側が決めるが、
ここでも欄の名前を :data:`ALLOWED_FIELDS` で検査し、知らない欄（``command`` など）が来たら断る。
"""

from __future__ import annotations

import re
from typing import Any

import rdflib
from rdflib import RDF, XSD, Literal, URIRef

from asterism import outer_marks, substrate
from asterism.crosswalk import XW
from asterism.relation_store import (
    _ADDED_BY,
    _ISO_AT,
    _ORDER,
    _PROV_AT,
    _emit,
    _infer_fields,
    _Node,
    _order_of,
    _read_fields,
)

CATALOG_NS = "https://kumagallium.github.io/asterism/vocab/source-catalog#"
CATALOG_GRAPH = substrate.SOURCE_CATALOG_GRAPH

_X = rdflib.Namespace(XW)
SOURCE_ENTRY = _X.SourceEntry

#: 行の欄（最上位）と、``roles`` の 1 件の欄。これ以外は書かない。
ALLOWED_FIELDS = frozenset(
    {"name", "enabled", "transport", "is_home", "reading", "roles", "gives", "takes"}
)
ALLOWED_ROLE_FIELDS = frozenset({"role", "tool", "operation"})

#: 設定のサーバ名の規則（api の ``mcp_client._NAME_RE`` と同じ）。
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}\Z")

#: 読み戻しの雛形（欄の名前と型）。行が 0 件でも型が決まるように、コードに 1 件持つ。
_TEMPLATE: dict[str, Any] = {
    "name": "x",
    "enabled": True,
    "transport": "stdio",
    "is_home": True,
    "reading": "copy",
    "roles": [{"role": "list", "tool": "x", "operation": "source_list"}],
    "gives": ["file"],
    "takes": ["table_original"],
}


def source_iri(name: str) -> URIRef:
    """行の IRI。サーバ名の ``.`` と ``-`` は子の節の区切りとぶつかるので 16 進に逃がす。"""
    safe = "".join(c if c.isalnum() else f"_{ord(c):02x}" for c in name)
    return URIRef(f"{CATALOG_NS}s_{safe}")


#: 値の規則（2 段目の守り）。起動コマンド・パス・URL のような値が、許された欄に紛れ込んでも断る。
TRANSPORTS = frozenset({"stdio", "http"})
READINGS = frozenset({"copy"})
ROLES = frozenset({"list", "get", "knowledge", "add"})
#: 種類・操作の名前（操作の目録の名前と同じ規則）。
_WORD_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}\Z")
#: 相手の道具の名前。空白・``/``・``:``・引用符を含まない（パスや URL やコマンドは通らない）。
TOOL_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}\Z")


def _check_row(row: Any) -> None:
    if not isinstance(row, dict):
        raise ValueError("source row must be an object")
    name = row.get("name")
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise ValueError(f"invalid source name {name!r}")
    extra = set(row) - ALLOWED_FIELDS
    if extra:
        raise ValueError(f"source {name}: field(s) not allowed in the catalog: {sorted(extra)}")
    missing = ALLOWED_FIELDS - set(row)
    if missing:
        raise ValueError(f"source {name}: missing field(s): {sorted(missing)}")
    if not isinstance(row["enabled"], bool) or not isinstance(row["is_home"], bool):
        raise ValueError(f"source {name}: enabled / is_home must be booleans")
    if row["transport"] not in TRANSPORTS:
        raise ValueError(f"source {name}: transport must be one of {sorted(TRANSPORTS)}")
    if row["reading"] not in READINGS:
        raise ValueError(f"source {name}: reading must be one of {sorted(READINGS)}")
    roles = row["roles"]
    if not isinstance(roles, list):
        raise ValueError(f"source {name}: roles must be a list")
    for role in roles:
        if not isinstance(role, dict) or set(role) != ALLOWED_ROLE_FIELDS:
            raise ValueError(f"source {name}: a role carries exactly {sorted(ALLOWED_ROLE_FIELDS)}")
        if role["role"] not in ROLES:
            raise ValueError(f"source {name}: unknown role {role['role']!r}")
        if not isinstance(role["tool"], str) or not TOOL_RE.match(role["tool"]):
            raise ValueError(f"source {name}: role {role['role']}: not a tool name")
        if not isinstance(role["operation"], str) or not _WORD_RE.match(role["operation"]):
            raise ValueError(f"source {name}: role {role['role']}: not an operation name")
    for key in ("gives", "takes"):
        vals = row[key]
        if not isinstance(vals, list) or not all(
            isinstance(v, str) and _WORD_RE.match(v) for v in vals
        ):
            raise ValueError(f"source {name}: {key} must be a list of kind names")


def catalog_triples(rows: list[dict[str, Any]], *, at: str | None = None) -> rdflib.Graph:
    """行 → RDF。純関数・決定論。知らない欄のある行は ``ValueError``。"""
    g = rdflib.Graph()
    seen: set[str] = set()
    for i, row in enumerate(rows):
        _check_row(row)
        if row["name"] in seen:
            raise ValueError(f"duplicate source name {row['name']!r}")
        seen.add(row["name"])
        top = source_iri(row["name"])
        g.add((top, RDF.type, SOURCE_ENTRY))
        g.add((top, _ORDER, Literal(i, datatype=XSD.integer)))
        if at is not None:
            g.add((top, _PROV_AT, Literal(at, datatype=XSD.dateTime)))
            g.add((top, _ADDED_BY, Literal("machine")))
        for k, v in row.items():
            _emit(g, top, k, v, top)
    return g


async def read_catalog(client: Any) -> list[dict[str, Any]]:
    """ストアの目録グラフ → 行（並びは ``xw:order``）。空なら ``[]``。"""
    res = await client.sparql_select(
        "SELECT ?s ?p ?o ?lang WHERE { "
        f"GRAPH <{CATALOG_GRAPH}> {{ ?s ?p ?o }} BIND(LANG(?o) AS ?lang) }}"
    )
    data: dict[str, _Node] = {}
    for b in res.get("results", {}).get("bindings", []):
        o = b["o"]
        lang = (b.get("lang") or {}).get("value") or o.get("xml:lang") or ""
        data.setdefault(b["s"]["value"], {}).setdefault(b["p"]["value"], []).append(
            (o["value"], lang, o.get("type") == "uri")
        )
    specs = _infer_fields([_TEMPLATE])
    tops = [
        s
        for s, props in data.items()
        if any(v == str(SOURCE_ENTRY) for v, _, _ in props.get(str(RDF.type), []))
    ]
    tops.sort(key=lambda s: _order_of(data, s))
    return [_read_fields(data, s, specs) for s in tops]


async def replace(client: Any, rows: list[dict[str, Any]], *, at: str) -> bool:
    """目録を ``rows`` でまるごと置き換える。書いたら ``True``、同じなら何も書かず ``False``。"""
    if not _ISO_AT.match(at):
        raise ValueError(f"at must be an ISO-8601 datetime: {at!r}")
    graph = catalog_triples(rows, at=at)  # 先に検査（悪い行なら何も消さない）
    if await read_catalog(client) == rows:
        return False
    nt = graph.serialize(format="nt")
    if isinstance(nt, bytes):
        nt = nt.decode()
    insert = f" ;\nINSERT DATA {{ GRAPH <{CATALOG_GRAPH}> {{\n{nt}\n}} }}" if rows else ""
    await outer_marks.write_update(
        client,
        f"CLEAR SILENT GRAPH <{CATALOG_GRAPH}>{insert}",
        [CATALOG_GRAPH],
        outer_removal=f"CLEAR SILENT GRAPH <{CATALOG_GRAPH}>",  # 消す部分だけ外側が先
        sync=True,
    )
    return True


async def listing(client: Any) -> dict[str, Any]:
    """MCP ``list_sources`` の返り ``{"sources": [...], "count": n}``。ストアが無い・読めない
    ときは空の一覧（コードの目録は無い）。"""
    if client is None:
        return {"sources": [], "count": 0}
    try:
        rows = await read_catalog(client)
    except Exception:
        return {"sources": [], "count": 0}
    rows = [r for r in rows if isinstance(r.get("name"), str) and r["name"]]
    return {"sources": rows, "count": len(rows)}
