# ruff: noqa: E501
"""外側の写しの検査用の「作り物の世界」と、本物の Oxigraph 2 つから写す役を組む部品。

公開中（blank node を含む版・含まない版）・未公開・取り下げた・削除した・置き換えた版・線・語彙・
目録・引っ越しの連鎖・記録・下書きを、内側へ 1 通り置く。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from asterism import outer_marks, records, substrate
from asterism import record_ticket as rt
from asterism.outer_mirror import OuterIO, OuterMirror
from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
from asterism.store_copy import OuterStoreWriter
from asterism.store_inner import InnerStore
from asterism.store_outer import OuterStore

EX = "https://example.org/t/"
XW = "https://kumagallium.github.io/asterism/crosswalk/vocab#"
SV = "https://kumagallium.github.io/asterism/shared/"


def ticket() -> rt.RecordTicket:
    return rt.RecordTicket(kind=rt.TICKET_MACHINE, entry=rt.ENTRY_TEST)


@dataclass
class Stores:
    inner_client: OxigraphClient
    outer_reader_client: OxigraphClient
    outer_writer_client: OxigraphClient
    inner: InnerStore
    outer_reader: OuterStore
    outer: OuterIO
    mirror: OuterMirror

    async def aclose(self) -> None:
        for c in (self.inner_client, self.outer_reader_client, self.outer_writer_client):
            await c.aclose()


async def make_stores(inner_url: str, outer_url: str, **mirror_kw: Any) -> Stores:
    ic = OxigraphClient(OxigraphConfig(base_url=inner_url))
    orc = OxigraphClient(OxigraphConfig(base_url=outer_url))
    owc = OxigraphClient(OxigraphConfig(base_url=outer_url))
    inner = InnerStore.wrap(ic)
    reader = OuterStore.wrap(orc)
    io = OuterIO(reader, OuterStoreWriter.wrap(owc))
    mirror = OuterMirror(ic, io, **mirror_kw)
    outer_marks.attach_mirror(ic, None)
    return Stores(ic, orc, owc, inner, reader, io, mirror)


async def toy_hub_builder(io: OuterIO, perspective_id: str, t: rt.RecordTicket) -> None:
    """外側に在る公開中の版だけから作る、代わりのハブ（版ごとの主語の数）。"""
    key = substrate.CANONICAL_GRAPH_BASE + (
        "crosswalk" if perspective_id == "composition" else f"crosswalk/{perspective_id}"
    )
    graphs = await substrate.canonical_graphs(io)
    graphs = [
        g for g in graphs if not substrate.is_hub_graph(g) and not substrate.is_alignment_graph(g)
    ]
    await substrate.drop_graph(io, key)
    triples = []
    for i, g in enumerate(graphs):
        triples.append(f"<{EX}hub/{i}> <{EX}fromGraph> <{g}> .")
    if triples:
        await io.post_turtle_bytes("\n".join(triples).encode(), graph_iri=key)
    await substrate.mark_graph_promoted(io, key, ticket=t)


def lit(s: str) -> str:
    return '"' + s.replace('"', '\\"') + '"'


async def put(client: OxigraphClient | InnerStore, graph: str, triples: str) -> None:
    await client.sparql_update(f"INSERT DATA {{ GRAPH <{graph}> {{ {triples} }} }}")


async def publish(
    client: Any, dataset_id: str, version: int, *, triples: str, bnode: bool = False
) -> str:
    """版のグラフを置いて公開（旗）する。"""
    vg = substrate.versioned_graph_iri(dataset_id, version)
    body = triples
    if bnode:
        body += f" <{EX}{dataset_id}/n1> <{EX}p/has> [ <{EX}p/inner> {lit('b')} ; <{EX}p/inner2> {lit('c')} ] ."
    await put(client, vg, body)
    key = substrate.canonical_graph_iri(dataset_id)
    await substrate.promote_to_canonical(client, key, vg, ticket=ticket())
    return vg


async def build_world(inner: InnerStore | OxigraphClient) -> dict[str, str]:
    """内側へ 1 通り置く。名前の辞書を返す。"""
    n: dict[str, str] = {}
    # 公開中 A（blank node を含む）・B2（含まない）・置き換えた E（v1 → v2）
    n["a_v1"] = await publish(
        inner,
        "ds-a",
        1,
        triples=f"<{EX}a/1> <{EX}p/name> {lit('a1')} . <{EX}a/2> <{EX}p/name> {lit('a2')} .",
        bnode=True,
    )
    n["b_v1"] = await publish(inner, "ds-b", 1, triples=f"<{EX}b/1> <{EX}p/name> {lit('b1')} .")
    n["e_v1"] = substrate.versioned_graph_iri("ds-e", 1)
    await put(inner, n["e_v1"], f"<{EX}e/old> <{EX}p/name> {lit('old')} .")
    n["e_v2"] = await publish(inner, "ds-e", 2, triples=f"<{EX}e/new> <{EX}p/name> {lit('new')} .")
    # 取り下げた R
    n["r_v1"] = await publish(inner, "ds-r", 1, triples=f"<{EX}r/1> <{EX}p/name> {lit('r1')} .")
    await substrate.retract_canonical(
        inner,
        substrate.canonical_graph_iri("ds-r"),
        invalidated_at="2026-01-01T00:00:00Z",
        ticket=ticket(),
    )
    # 削除した D（墓標）
    n["d_v1"] = await publish(inner, "ds-d", 1, triples=f"<{EX}d/1> <{EX}p/name> {lit('d1')} .")
    await put(
        inner,
        substrate.ontology_graph_iri("ds-d"),
        f"<{EX}term/d> a <http://www.w3.org/2000/01/rdf-schema#Class> .",
    )
    await substrate.tombstone_deleted(
        inner,
        substrate.canonical_graph_iri("ds-d"),
        deleted_at="2026-01-02T00:00:00Z",
        ticket=ticket(),
    )
    await put(
        inner,
        RETIRED_TERMS("ds-d"),
        f"<{EX}term/d> <{substrate.ASTERISM_NS}retiredTerm> <{substrate.dataset_iri('ds-d')}> .",
    )
    # 未公開 U（版・ontology・meta はあるが旗が無い）
    n["u_v1"] = substrate.versioned_graph_iri("ds-u", 1)
    await put(inner, n["u_v1"], f"<{EX}u/1> <{EX}p/name> {lit('u1')} .")
    await put(
        inner,
        substrate.ontology_graph_iri("ds-u"),
        f"<{EX}term/u> a <http://www.w3.org/2000/01/rdf-schema#Class> .",
    )
    await put(
        inner,
        substrate.meta_graph_iri("ds-u"),
        f"<{substrate.dataset_iri('ds-u')}> <{EX}p/title> {lit('U')} .",
    )
    await put(
        inner,
        substrate.ontology_graph_iri("ds-r"),
        f"<{EX}term/r> a <http://www.w3.org/2000/01/rdf-schema#Class> .",
    )
    await put(
        inner,
        substrate.meta_graph_iri("ds-r"),
        f"<{substrate.dataset_iri('ds-r')}> <{EX}p/title> {lit('R')} .",
    )
    # 公開中の ontology・meta
    await put(
        inner,
        substrate.ontology_graph_iri("ds-a"),
        f"<{EX}term/a> a <http://www.w3.org/2000/01/rdf-schema#Class> .",
    )
    await put(
        inner,
        substrate.ontology_graph_iri("ds-b"),
        f"<{EX}term/b> a <http://www.w3.org/2000/01/rdf-schema#Class> .",
    )
    await put(
        inner,
        substrate.meta_graph_iri("ds-a"),
        f"<{substrate.dataset_iri('ds-a')}> <{EX}p/title> {lit('A')} .",
    )
    await put(
        inner,
        substrate.meta_graph_iri("ds-b"),
        f"<{substrate.dataset_iri('ds-b')}> <{EX}p/title> {lit('B')} .",
    )
    # 引っ越しの連鎖: v1 → v2 → v3（v3 は ds-a に居る）。辿り着かない行は載らない。
    await put(
        inner,
        substrate.moved_graph_iri("ds-a"),
        f"<{EX}a/old1> <{substrate.ID_MOVED_PREDICATE}> <{EX}a/mid> . "
        f"<{EX}a/mid> <{substrate.ID_MOVED_PREDICATE}> <{EX}a/1> . "
        f"<{EX}a/lost> <{substrate.ID_MOVED_PREDICATE}> <{EX}a/nowhere> .",
    )
    # 共通の語彙・目録
    await put(
        inner,
        substrate.SHARED_VOCAB_GRAPH,
        f"<{SV}t1> a <http://www.w3.org/2000/01/rdf-schema#Class> ; <http://www.w3.org/2000/01/rdf-schema#label> {lit('語')} .",
    )
    await put(inner, substrate.RELATION_CATALOG_GRAPH, f"<{EX}rel/1> <{EX}p/label> {lit('rel')} .")
    await put(inner, substrate.OPERATION_CATALOG_GRAPH, f"<{EX}op/1> <{EX}p/label> {lit('op')} .")
    await put(inner, substrate.SOURCE_CATALOG_GRAPH, f"<{EX}src/1> <{EX}p/label> {lit('src')} .")
    # 線: 公開 A の語どうし・A と標準・A と取り下げ R の語（載らない）・A と削除 D の語（載らない）
    pairs = [
        ("l_ok", f"{EX}term/a", f"{EX}term/b"),
        ("l_std", f"{EX}term/a", "https://standard.example/qk/Length"),
        ("l_shared", f"{EX}term/a", f"{SV}t1"),
        ("l_retracted", f"{EX}term/a", f"{EX}term/r"),
        ("l_deleted", f"{EX}term/d", f"{EX}term/a"),
        ("l_unpub", f"{EX}term/u", f"{EX}term/b"),
    ]
    rel = "http://www.w3.org/2000/01/rdf-schema#subClassOf"
    for name, s, t in pairs:
        rid = f"{EX}align/{name}"
        await put(
            inner,
            substrate.ALIGNMENT_GRAPH,
            f"<{s}> <{rel}> <{t}> . <{rid}> a <{XW}Alignment> ; <{XW}alignSource> <{s}> ; "
            f"<{XW}alignTarget> <{t}> ; <{XW}reason> {lit(name)} .",
        )
    await substrate.mark_graph_promoted(inner, substrate.ALIGNMENT_GRAPH, ticket=ticket())
    # ハブ（内側の物。外側は自分で作る）
    hub = substrate.CANONICAL_GRAPH_BASE + "crosswalk"
    await put(inner, hub, f"<{EX}hub/x> <{EX}fromGraph> <{n['a_v1']}> .")
    await substrate.mark_graph_promoted(inner, hub, ticket=ticket())
    # 記録・下書き（外側へは載らない）
    await put(inner, records.RECORDS_GRAPH, f"<{EX}rec/1> <{EX}p/x> {lit('rec')} .")
    await put(inner, substrate.draft_graph_iri("ds-u"), f"<{EX}draft/1> <{EX}p/x> {lit('draft')} .")
    return n


def RETIRED_TERMS(dataset_id: str) -> str:
    return f"{substrate.LIFECYCLE_GRAPH_BASE}retired-terms/{dataset_id}"


async def graph_names(client: Any) -> set[str]:
    data = await client.sparql_select("SELECT DISTINCT ?g WHERE { GRAPH ?g {} }")
    return {b["g"]["value"] for b in data["results"]["bindings"]}  # type: ignore[index]


async def triples_of(client: Any, graph: str) -> int:
    data = await client.sparql_select(
        f"SELECT (COUNT(*) AS ?c) WHERE {{ GRAPH <{graph}> {{ ?s ?p ?o }} }}"
    )
    return int(data["results"]["bindings"][0]["c"]["value"])  # type: ignore[index]
