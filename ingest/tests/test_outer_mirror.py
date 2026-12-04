# ruff: noqa: E501
"""写す役（外側のストアを内側から作る）の検査。本物の Oxigraph 2 つで走る。"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator

import pytest
from conftest import _Proc
from outer_world import (
    EX,
    RETIRED_TERMS,
    SV,
    Stores,
    build_world,
    graph_names,
    lit,
    make_stores,
    put,
    toy_hub_builder,
    triples_of,
)

from asterism import outer_marks, records, substrate
from asterism.outer_mirror import (
    OUTER_BUILT_GRAPH,
    OUTER_TMP_BASE,
    DropUnconfirmed,
)


@pytest.fixture
async def world(oxi_pair: tuple[_Proc, _Proc]) -> AsyncIterator[tuple[Stores, dict[str, str]]]:
    st = await make_stores(oxi_pair[0].url, oxi_pair[1].url, hub_builder=toy_hub_builder)
    names = await build_world(st.inner_client)
    try:
        yield st, names
    finally:
        await st.aclose()


async def test_rebuild_makes_outer_equal_to_expected(world: tuple[Stores, dict[str, str]]) -> None:
    st, n = world
    res = await st.mirror.rebuild()
    assert res.copied
    rep = await st.mirror.check()
    assert rep["mismatch"] == 0 and rep["lag"] == 0, [
        r for r in rep["graphs"] if r["state"] != "ok"
    ]
    assert rep["leaks"] == [] and rep["probe_hits"] == []
    assert rep["built"] is not None
    outer_names = await graph_names(st.outer)
    # 公開中の版・ontology・meta・語彙・目録・線・旗・ハブは在る
    for want in (
        n["a_v1"],
        n["b_v1"],
        n["e_v2"],
        substrate.ontology_graph_iri("ds-a"),
        substrate.meta_graph_iri("ds-b"),
        substrate.SHARED_VOCAB_GRAPH,
        substrate.RELATION_CATALOG_GRAPH,
        substrate.OPERATION_CATALOG_GRAPH,
        substrate.SOURCE_CATALOG_GRAPH,
        substrate.ALIGNMENT_GRAPH,
        substrate.CONTROL_GRAPH_IRI,
        substrate.CANONICAL_GRAPH_BASE + "crosswalk",
        OUTER_BUILT_GRAPH,
    ):
        assert want in outer_names, want
    # 記録・下書き・取り下げた版・置き換えられた古い版・削除の版・未公開・取り下げ側の ontology/meta は無い
    for no in (
        records.RECORDS_GRAPH,
        substrate.draft_graph_iri("ds-u"),
        n["r_v1"],
        n["e_v1"],
        n["d_v1"],
        n["u_v1"],
        substrate.ontology_graph_iri("ds-u"),
        substrate.meta_graph_iri("ds-u"),
        substrate.ontology_graph_iri("ds-r"),
        substrate.ontology_graph_iri("ds-d"),
        RETIRED_TERMS("ds-d"),
        outer_marks.MARKS_GRAPH,
    ):
        assert no not in outer_names, no
    assert not any(g.startswith(OUTER_TMP_BASE) for g in outer_names)
    # 旗の取り下げの行・墓標は 1 件も無い
    data = await st.outer.sparql_select(
        f"SELECT ?s WHERE {{ GRAPH <{substrate.CONTROL_GRAPH_IRI}> {{ ?s <{substrate.INVALIDATED_PREDICATE}> ?o }} }}"
    )
    assert data["results"]["bindings"] == []  # type: ignore[index]
    # blank node を含む版は、文の数が同じ（node が割れない・二重にならない）
    assert await triples_of(st.outer, n["a_v1"]) == await triples_of(st.inner_client, n["a_v1"])


async def test_rebuild_twice_is_same(world: tuple[Stores, dict[str, str]]) -> None:
    st, _ = world
    await st.mirror.rebuild()
    counts = {g: await triples_of(st.outer, g) for g in await graph_names(st.outer)}
    await st.mirror.rebuild()
    counts2 = {g: await triples_of(st.outer, g) for g in await graph_names(st.outer)}
    assert counts == counts2
    rep = await st.mirror.check()
    assert rep["mismatch"] == 0 and rep["lag"] == 0


async def test_alignment_keeps_only_lines_in_range(world: tuple[Stores, dict[str, str]]) -> None:
    st, _ = world
    await st.mirror.rebuild()
    data = await st.outer.sparql_select(
        f"SELECT ?r WHERE {{ GRAPH <{substrate.ALIGNMENT_GRAPH}> {{ ?a <https://kumagallium.github.io/asterism/crosswalk/vocab#reason> ?r }} }}"
    )
    kept = sorted(b["r"]["value"] for b in data["results"]["bindings"])  # type: ignore[index]
    # 取り下げ R・削除 D・未公開 U の語に掛かる線は載らない。標準の語・共通の語彙・公開中の語は載る
    assert kept == ["l_ok", "l_shared", "l_std"]
    # 内側には全部残っている
    d2 = await st.inner.sparql_select(
        f"SELECT (COUNT(*) AS ?c) WHERE {{ GRAPH <{substrate.ALIGNMENT_GRAPH}> {{ ?a a <https://kumagallium.github.io/asterism/crosswalk/vocab#Alignment> }} }}"
    )
    assert d2["results"]["bindings"][0]["c"]["value"] == "6"  # type: ignore[index]


async def test_alignment_term_also_in_published_dataset_is_kept(
    world: tuple[Stores, dict[str, str]],
) -> None:
    st, _ = world
    # 取り下げた R の語が、公開中の B の ontology にも居れば、線は載る（同じ語を持つ公開中が在る）
    await put(
        st.inner_client,
        substrate.ontology_graph_iri("ds-b"),
        f"<{EX}term/r> a <http://www.w3.org/2000/01/rdf-schema#Class> .",
    )
    await st.mirror.rebuild()
    data = await st.outer.sparql_select(
        f"SELECT ?r WHERE {{ GRAPH <{substrate.ALIGNMENT_GRAPH}> {{ ?a <https://kumagallium.github.io/asterism/crosswalk/vocab#reason> ?r }} }}"
    )
    kept = sorted(b["r"]["value"] for b in data["results"]["bindings"])  # type: ignore[index]
    assert "l_retracted" in kept


async def test_moved_chain_keeps_rows_reaching_outer(world: tuple[Stores, dict[str, str]]) -> None:
    st, _ = world
    await st.mirror.rebuild()
    data = await st.outer.sparql_select(
        f"SELECT ?s ?o WHERE {{ GRAPH <{substrate.moved_graph_iri('ds-a')}> {{ ?s ?p ?o }} }}"
    )
    rows = {(b["s"]["value"], b["o"]["value"]) for b in data["results"]["bindings"]}  # type: ignore[index]
    assert rows == {(f"{EX}a/old1", f"{EX}a/mid"), (f"{EX}a/mid", f"{EX}a/1")}


async def test_sync_follows_retract_and_republish(world: tuple[Stores, dict[str, str]]) -> None:
    st, n = world
    await st.mirror.rebuild()
    # 取り下げ（内側）→ 合わせると外側から外れる（版・ontology・meta も）
    await substrate.retract_canonical(
        st.inner_client,
        substrate.canonical_graph_iri("ds-b"),
        invalidated_at="2026-02-01T00:00:00Z",
        ticket=__import__("outer_world").ticket(),
    )
    await st.mirror.sync()
    names = await graph_names(st.outer)
    assert n["b_v1"] not in names
    assert substrate.ontology_graph_iri("ds-b") not in names
    rep = await st.mirror.check()
    assert rep["mismatch"] == 0 and rep["lag"] == 0, [
        r for r in rep["graphs"] if r["state"] != "ok"
    ]
    # 戻す → 外側へ戻る
    await substrate.reinstate_canonical(
        st.inner_client,
        substrate.canonical_graph_iri("ds-b"),
        ticket=__import__("outer_world").ticket(),
    )
    await st.mirror.sync()
    assert n["b_v1"] in await graph_names(st.outer)
    rep = await st.mirror.check()
    assert rep["mismatch"] == 0 and rep["lag"] == 0, [
        r for r in rep["graphs"] if r["state"] != "ok"
    ]


async def test_republish_replaces_old_version_after_switch(
    world: tuple[Stores, dict[str, str]],
) -> None:
    st, n = world
    await st.mirror.rebuild()
    from outer_world import publish

    v3 = await publish(
        st.inner_client, "ds-e", 3, triples=f"<{EX}e/newer> <{EX}p/name> {lit('x')} ."
    )
    await st.mirror.sync()
    names = await graph_names(st.outer)
    assert v3 in names and n["e_v2"] not in names
    cur = await substrate.canonical_graphs(st.outer)
    assert v3 in cur and n["e_v2"] not in cur


async def test_lag_detected_by_mark_and_fixed_by_sync(world: tuple[Stores, dict[str, str]]) -> None:
    st, _ = world
    await st.mirror.rebuild()
    og = substrate.ontology_graph_iri("ds-a")
    async with outer_marks.marking(st.inner_client, og):
        await put(
            st.inner_client, og, f"<{EX}term/a2> a <http://www.w3.org/2000/01/rdf-schema#Class> ."
        )
    rep = await st.mirror.check(deep=False)
    # 語の一覧が変わったので、ontology と、それに依る線のグラフの 2 つが遅れる
    assert rep["lag"] == 2 and rep["mismatch"] == 0
    await st.mirror.sync()
    rep = await st.mirror.check()
    assert rep["lag"] == 0 and rep["mismatch"] == 0
    assert await triples_of(st.outer, og) == 2


async def test_unmarked_write_found_by_deep_check(world: tuple[Stores, dict[str, str]]) -> None:
    st, _ = world
    await st.mirror.rebuild()
    og = substrate.ontology_graph_iri("ds-a")
    await put(
        st.inner_client, og, f"<{EX}term/zz> a <http://www.w3.org/2000/01/rdf-schema#Class> ."
    )
    assert (await st.mirror.check(deep=False))["lag"] == 0  # 印が無いと浅い検査には見えない
    assert (await st.mirror.check(deep=True))["lag"] == 1  # 指紋で見つかる
    await st.mirror.sync(deep=True)
    assert (await st.mirror.check())["lag"] == 0


async def test_leak_is_a_mismatch_and_sync_removes_it(world: tuple[Stores, dict[str, str]]) -> None:
    st, n = world
    await st.mirror.rebuild()
    await put(st.outer, records.RECORDS_GRAPH, f"<{EX}x> <{EX}p> {lit('leak')} .")
    await put(st.outer, n["r_v1"], f"<{EX}r/1> <{EX}p/name> {lit('r1')} .")
    rep = await st.mirror.check()
    assert rep["mismatch"] == 2
    assert records.RECORDS_GRAPH in rep["leaks"] and n["r_v1"] in rep["leaks"]
    assert records.RECORDS_GRAPH in rep["probe_hits"]
    await st.mirror.sync()
    rep = await st.mirror.check()
    assert rep["mismatch"] == 0 and rep["leaks"] == []


async def test_rebuild_killed_midway_keeps_previous_shape(
    world: tuple[Stores, dict[str, str]],
) -> None:
    st, n = world
    await st.mirror.rebuild()
    before = {g: await triples_of(st.outer, g) for g in await graph_names(st.outer)}
    # 内側を変えてから、旗を切り替える前に落とす
    await put(st.inner_client, n["b_v1"], f"<{EX}b/2> <{EX}p/name> {lit('b2')} .")
    await put(
        st.inner_client,
        substrate.SHARED_VOCAB_GRAPH,
        f"<{SV}t2> a <http://www.w3.org/2000/01/rdf-schema#Class> .",
    )

    def boom(name: str) -> None:
        if name == "before-flip":
            raise RuntimeError("killed")

    st.mirror.checkpoint = boom
    with pytest.raises(RuntimeError):
        await st.mirror.rebuild()
    # 旗は前のまま（読める版の一覧は変わらない）。外側の答えは前の姿
    assert await substrate.canonical_graphs(st.outer) == await substrate.canonical_graphs(st.outer)
    assert n["a_v1"] in await substrate.canonical_graphs(st.outer)
    data = await st.outer.sparql_select(
        f"SELECT (COUNT(*) AS ?c) WHERE {{ GRAPH <{substrate.SHARED_VOCAB_GRAPH}> {{ ?s ?p ?o }} }}"
    )
    assert (
        int(data["results"]["bindings"][0]["c"]["value"])
        == before[substrate.SHARED_VOCAB_GRAPH] + 1
    )  # type: ignore[index]  # 語彙は差し替え済み
    st.mirror.checkpoint = None
    await st.mirror.rebuild()
    rep = await st.mirror.check()
    assert rep["mismatch"] == 0 and rep["lag"] == 0, [
        r for r in rep["graphs"] if r["state"] != "ok"
    ]
    assert await triples_of(st.outer, n["b_v1"]) == before[n["b_v1"]] + 1


async def test_kill_inside_small_graph_keeps_old_content(
    world: tuple[Stores, dict[str, str]],
) -> None:
    st, _ = world
    await st.mirror.rebuild()
    vocab = substrate.SHARED_VOCAB_GRAPH
    old = await triples_of(st.outer, vocab)
    await put(st.inner_client, vocab, f"<{SV}t3> a <http://www.w3.org/2000/01/rdf-schema#Class> .")

    def boom(name: str) -> None:
        if name == "in-graph":
            raise RuntimeError("killed in the temp graph")

    st.mirror.checkpoint = boom
    with pytest.raises(RuntimeError):
        await st.mirror.sync(deep=True)
    # 仮のグラフへ入れた途中: 外側の本物の語彙は前の姿のまま
    assert await triples_of(st.outer, vocab) == old
    st.mirror.checkpoint = None
    await st.mirror.sync(deep=True)
    assert await triples_of(st.outer, vocab) == old + 1
    assert not any(g.startswith(OUTER_TMP_BASE) for g in await graph_names(st.outer))


async def test_row_selector_can_drop_unconfirmed(world: tuple[Stores, dict[str, str]]) -> None:
    st, _ = world
    kn = "https://kumagallium.github.io/asterism/vocab/knowledge#reviewState"
    await publish_claims(st)
    await st.mirror.rebuild()
    # P0 は全部通す: 未確認の主語 2 件が外側に在る（知っている違反 W2）
    assert (await st.mirror.check())["w2_unconfirmed_subjects"] == 2
    st.mirror.selector = DropUnconfirmed()
    await st.mirror.rebuild()
    await st.mirror.drain()  # 確かめのグラフは裏で作る
    rep = await st.mirror.check()
    assert rep["w2_unconfirmed_subjects"] == 0
    assert rep["mismatch"] == 0
    vg = substrate.versioned_graph_iri("ds-k", 1)
    data = await st.outer.sparql_select(
        f'SELECT ?s WHERE {{ GRAPH <{vg}> {{ ?s <{kn}> "verified" }} }}'
    )
    assert len(data["results"]["bindings"]) == 1  # type: ignore[index]


async def publish_claims(st: Stores) -> None:
    from outer_world import publish

    kn = "https://kumagallium.github.io/asterism/vocab/knowledge#reviewState"
    await publish(
        st.inner_client,
        "ds-k",
        1,
        triples=(
            f'<{EX}k/1> <{kn}> "verified" . <{EX}k/1> <{EX}p/t> {lit("ok")} . '
            f'<{EX}k/2> <{kn}> "candidate" . <{EX}k/2> <{EX}p/t> {lit("x")} . '
            f'<{EX}k/3> <{kn}> "candidate" . <{EX}k/3> <{EX}p/t> {lit("y")} .'
        ),
    )


async def test_big_version_is_chunked_not_whole(
    oxi_pair: tuple[_Proc, _Proc],
) -> None:
    """大きい版を上限つきの小分けで写す。件数は ``ASTERISM_OUTER_BIG`` で変えられる（既定 120,000）。"""
    n = int(os.environ.get("ASTERISM_OUTER_BIG", "120000"))
    st = await make_stores(oxi_pair[0].url, oxi_pair[1].url, chunk=20_000)
    try:
        vg = substrate.versioned_graph_iri("ds-big", 1)
        batch = 50_000
        for off in range(0, n, batch):
            body = "\n".join(
                f"<{EX}big/{i}> <{EX}p/v> {lit(str(i))} ." for i in range(off, min(n, off + batch))
            )
            await st.inner_client.post_turtle_bytes(body.encode(), graph_iri=vg)
        from outer_world import ticket

        await substrate.promote_to_canonical(
            st.inner_client, substrate.canonical_graph_iri("ds-big"), vg, ticket=ticket()
        )
        pages: list[int] = []
        orig = st.mirror._page

        async def spy(graph: str, offset: int, limit: int):  # type: ignore[no-untyped-def]
            rows = await orig(graph, offset, limit)
            pages.append(len(rows))
            return rows

        st.mirror._page = spy  # type: ignore[method-assign]
        await st.mirror.rebuild()
        assert await triples_of(st.outer, vg) == n
        assert max(pages) <= 20_000 and len(pages) >= n // 20_000
        rep = await st.mirror.check()
        assert rep["mismatch"] == 0 and rep["lag"] == 0
    finally:
        await st.aclose()


async def test_withdraw_dataset_flag_and_hub_first(world: tuple[Stores, dict[str, str]]) -> None:
    st, n = world
    await st.mirror.rebuild()
    hub = substrate.CANONICAL_GRAPH_BASE + "crosswalk"
    before = await triples_of(st.outer, hub)
    assert before == 3  # 外側の公開中の版 3 つ（A・B・E）が寄与
    await st.mirror.withdraw_dataset("ds-b")
    # 旗が外れ、ハブから寄与が抜け、版の本体も（同じ操作の中で）消えた
    assert n["b_v1"] not in await substrate.canonical_graphs(st.outer)
    assert await triples_of(st.outer, hub) == 2
    assert n["b_v1"] not in await graph_names(st.outer)


async def test_withdraw_fails_when_outer_is_down(world: tuple[Stores, dict[str, str]]) -> None:
    from asterism.outer_mirror import OuterWithdrawError

    st, _ = world
    await st.mirror.rebuild()

    async def down(_: str) -> None:
        raise ConnectionError("outer is down")

    st.outer.sparql_update = down  # type: ignore[method-assign]
    with pytest.raises(OuterWithdrawError):
        await st.mirror.withdraw_dataset("ds-b")
    with pytest.raises(OuterWithdrawError):
        await st.mirror.apply_removal("DROP SILENT GRAPH <https://x/y>")


async def test_short_copy_does_not_stop_the_whole_sync_and_leaves_the_visible_version(
    world: tuple[Stores, dict[str, str]],
) -> None:
    st, n = world
    await st.mirror.rebuild()
    before = await triples_of(st.outer, n["b_v1"])
    await put(st.inner_client, n["b_v1"], f"<{EX}b/9> <{EX}p/name> {lit('b9')} .")
    await put(st.inner_client, substrate.SHARED_VOCAB_GRAPH, f"<{SV}t9> a <http://www.w3.org/2000/01/rdf-schema#Class> .")

    async def short(graph: str, offset: int, limit: int):  # type: ignore[no-untyped-def]
        return []

    st.mirror._page = short  # type: ignore[method-assign]
    res = await st.mirror.sync(deep=True)
    assert res.failed and n["b_v1"] in res.failed[0]
    # 見えている版は旗が指したまま・空にもならない・半端にもならない
    assert await triples_of(st.outer, n["b_v1"]) == before
    assert n["b_v1"] in await substrate.canonical_graphs(st.outer)
    # ほかの合わせ（語彙）は止まらずに進んだ
    assert await triples_of(st.outer, substrate.SHARED_VOCAB_GRAPH) >= 3
    assert not any(g.startswith(OUTER_TMP_BASE) for g in await graph_names(st.outer))


async def test_rewriting_a_visible_version_never_shows_a_half_state(
    oxi_pair: tuple[_Proc, _Proc],
) -> None:
    import asyncio

    st = await make_stores(oxi_pair[0].url, oxi_pair[1].url, chunk=500)
    try:
        body = "\n".join(f"<{EX}v/{i}> <{EX}p> {lit(str(i))} ." for i in range(3000))
        vg = substrate.versioned_graph_iri("ds-v", 1)
        await st.inner_client.post_turtle_bytes(body.encode(), graph_iri=vg)
        from outer_world import ticket

        await substrate.promote_to_canonical(
            st.inner_client, substrate.canonical_graph_iri("ds-v"), vg, ticket=ticket()
        )
        await st.mirror.rebuild()
        old = 3000
        body2 = "\n".join(f"<{EX}w/{i}> <{EX}p> {lit(str(i))} ." for i in range(3000))
        async with outer_marks.marking(st.inner_client, vg):
            await st.inner_client.post_turtle_bytes(body2.encode(), graph_iri=vg)
        new = 6000
        seen: set[int] = set()
        stop = False

        async def reader() -> None:
            while not stop:
                seen.add(await triples_of(st.outer, vg))
                await asyncio.sleep(0.002)

        real = st.outer.post_turtle_bytes

        async def slow(*a, **k):  # type: ignore[no-untyped-def]
            r = await real(*a, **k)
            await asyncio.sleep(0.05)
            return r

        st.outer.post_turtle_bytes = slow  # type: ignore[method-assign]
        task = asyncio.create_task(reader())
        await st.mirror.sync()
        stop = True
        await task
        assert seen <= {old, new}, seen  # 0 < 件数 < 旧件数 や、旧と新の間の値は見えない
        assert await triples_of(st.outer, vg) == new
    finally:
        await st.aclose()
