"""操作の目録をストアの正本に置く（O0・ADR ``docs/architecture/operation-catalog.md``）。

関係の目録（:mod:`asterism.relation_store`）と同じ規則で、目録の JSON
（:func:`asterism.operation_catalog.catalog_to_json`）を専用のグラフ
（:data:`asterism.substrate.OPERATION_CATALOG_GRAPH`）へ RDF として置き、同じ形の dict に
読み戻す。欄の型 → RDF の写し方と読み戻しは ``relation_store`` の物をそのまま使う
（規則を 2 つ持たない）。グラフと項目の名前空間は別なので、関係の目録とは混ざらない。

- :func:`catalog_triples` — 目録 → RDF（純関数・決定論）
- :func:`read_catalog` — ストア → 目録の dict
- :func:`seed_builtin` — 組み込みを置く（冪等。組み込みでない項目には触らない）

人が操作を足す口は無い（O0 は説明だけ）。
"""

from __future__ import annotations

import re
from typing import Any

import rdflib
from rdflib import RDF, XSD, Literal, URIRef

from asterism import operation_catalog, outer_marks, substrate
from asterism.crosswalk import XW
from asterism.relation_store import (
    _ADDED_BY,
    _BUILTIN,
    _ISO_AT,
    _ORDER,
    _OWNER,
    _PROV_AT,
    _check_fields,
    _emit,
    _infer_fields,
    _Node,
    _order_of,
    _read_fields,
)

#: 目録の項目の名前空間。操作は ``#<名前>``、種類は ``#kind-<名前>``。
CATALOG_NS = "https://kumagallium.github.io/asterism/vocab/operation-catalog#"
CATALOG_GRAPH = substrate.OPERATION_CATALOG_GRAPH

_X = rdflib.Namespace(XW)
OPERATION_ENTRY = _X.OperationEntry
KIND_ENTRY = _X.OperationKindEntry

#: 項目の名前の規則（``-`` を含まない＝子の節・``kind-<名前>`` の IRI とぶつからない）。
NAME_RE = re.compile(r"^[a-z][a-z0-9_]*\Z")

#: ``relation_store._emit`` が特別扱いする欄名。操作の目録では使わない（意味が違う）。
_FORBIDDEN_FIELDS = frozenset({"iri", "predicates"})


def operation_iri(name: str) -> URIRef:
    return URIRef(f"{CATALOG_NS}{name}")


def kind_iri(name: str) -> URIRef:
    return URIRef(f"{CATALOG_NS}kind-{name}")


_SECTIONS = (
    ("operations", OPERATION_ENTRY, operation_iri),
    ("kinds", KIND_ENTRY, kind_iri),
)


def _check_no_special(obj: Any, where: str) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in _FORBIDDEN_FIELDS:
                raise ValueError(f"{where}: field name {k!r} is not allowed here")
            _check_no_special(v, where)
    elif isinstance(obj, list):
        for v in obj:
            _check_no_special(v, where)


def catalog_triples(catalog: dict[str, Any], *, at: str | None = None) -> rdflib.Graph:
    """目録の JSON → RDF。純関数・決定論。項目は全部組み込み（``xw:builtin true``）。"""
    g = rdflib.Graph()
    for section, typ, make in _SECTIONS:
        for i, entry in enumerate(catalog.get(section, [])):
            name = entry.get("name")
            if not isinstance(name, str) or not NAME_RE.match(name):
                raise ValueError(f"{section}: invalid name {name!r}")
            _check_fields(entry, f"{section}/{name}")
            _check_no_special(entry, f"{section}/{name}")
            top = make(name)
            g.add((top, RDF.type, typ))
            g.add((top, _ORDER, Literal(i, datatype=XSD.integer)))
            # 項目は全部組み込み。行の ``builtin`` の欄に頼らず、ここで必ず印を付ける
            # （種まきの置き換えが、この印の付いた項目を消す）。
            g.add((top, _BUILTIN, Literal(True, datatype=XSD.boolean)))
            if at is not None:
                g.add((top, _PROV_AT, Literal(at, datatype=XSD.dateTime)))
                g.add((top, _ADDED_BY, Literal("machine")))
            for k, v in entry.items():
                _emit(g, top, k, v, top)
    return g


async def _load(client: Any) -> dict[str, _Node]:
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
    return data


async def read_catalog(client: Any) -> dict[str, Any]:
    """ストアの目録グラフ → ``catalog_to_json`` と同じ形の dict（並びは ``xw:order``）。

    読み方の型は、今のコードの目録の形（欄の名前と型）を雛形にする。"""
    data = await _load(client)
    code = operation_catalog.catalog_to_json()
    out: dict[str, Any] = {}
    for section, typ, _make in _SECTIONS:
        specs = _infer_fields(code[section])
        tops = [
            s
            for s, props in data.items()
            if any(v == str(typ) for v, _, _ in props.get(str(RDF.type), []))
        ]
        tops.sort(key=lambda s: _order_of(data, s))
        out[section] = [_read_fields(data, s, specs) for s in tops]
    return out


_DELETE_BUILTIN = (
    f"DELETE {{ GRAPH <{CATALOG_GRAPH}> {{ ?s ?p ?o }} }} "
    f"WHERE {{ GRAPH <{CATALOG_GRAPH}> {{ ?top <{_BUILTIN}> true . "
    "{ ?top ?p ?o . BIND(?top AS ?s) } UNION { ?s <" + str(_OWNER) + "> ?top . ?s ?p ?o } } }"
)


async def seed_builtin(client: Any, *, at: str) -> bool:
    """組み込みの目録をストアに置く。置いたら ``True``、何も書かなかったら ``False``。

    冪等: ストアの目録が今のコードの目録と同じなら何も書かない。違えば組み込みの項目だけを
    置き換える。時刻（``at``）は置いたときだけ付く。"""
    if not _ISO_AT.match(at):
        raise ValueError(f"at must be an ISO-8601 datetime: {at!r}")
    target = operation_catalog.catalog_to_json()
    if await read_catalog(client) == target:
        return False
    nt = catalog_triples(target, at=at).serialize(format="nt")
    if isinstance(nt, bytes):
        nt = nt.decode()
    await outer_marks.write_update(
        client,
        f"{_DELETE_BUILTIN} ;\nINSERT DATA {{ GRAPH <{CATALOG_GRAPH}> {{\n{nt}\n}} }}",
        [CATALOG_GRAPH],
        sync=True,
    )
    return True


def _well_formed(catalog: Any, code: dict[str, Any]) -> bool:
    """読み戻した目録が形の検査に通るか: 各節が空でない配列で、各項目が ``name`` を持ち、
    コードの目録の名前が全部ある（種まきが欠けた・壊れたストアを弾く）。"""
    if not isinstance(catalog, dict):
        return False
    for section, _typ, _make in _SECTIONS:
        items = catalog.get(section)
        if not isinstance(items, list) or not items:
            return False
        if not all(isinstance(i, dict) and isinstance(i.get("name"), str) for i in items):
            return False
        if not {i["name"] for i in code[section]} <= {i["name"] for i in items}:
            return False
    return True


async def listing(client: Any) -> dict[str, Any]:
    """読む口の返り ``{"operations", "kinds", "source"}``（``GET /api/operations`` と MCP
    ``list_operations`` が同じ物を返す）。

    正本はストア。ストアが無い・読めない・空・形の検査に通らないときはコードの目録を返し、
    ``source`` を ``"code"`` にする。"""
    code = operation_catalog.catalog_to_json()
    if client is None:
        return {**code, "source": "code"}
    try:
        stored = await read_catalog(client)
    except Exception:
        return {**code, "source": "code"}
    if not _well_formed(stored, code):
        return {**code, "source": "code"}
    return {"operations": stored["operations"], "kinds": stored["kinds"], "source": "store"}
