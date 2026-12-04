# ruff: noqa: E501
"""足す向き（札を閉じるとき・直に書く関数の最後）と、変わった印の同時の書き手の検査。本物の Oxigraph 2 つ。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest
from conftest import _Proc
from outer_world import (
    EX,
    Stores,
    graph_names,
    lit,
    make_stores,
    publish,
    put,
    toy_hub_builder,
    triples_of,
)

from asterism import outer_marks, substrate
from asterism import record_store as rs
from asterism import record_ticket as rt
from asterism.outer_mirror import OuterWithdrawError


@pytest.fixture
async def st(oxi_pair: tuple[_Proc, _Proc]) -> AsyncIterator[Stores]:
    s = await make_stores(oxi_pair[0].url, oxi_pair[1].url, hub_builder=toy_hub_builder)
    outer_marks.attach_mirror(s.inner_client, s.mirror)
    await s.mirror.rebuild()
    try:
        yield s
    finally:
        await s.aclose()


def _machine(st: Stores):  # type: ignore[no-untyped-def]
    return rs.machine_ticket(st.inner_client, rt.ENTRY_TEST)


async def _clean(st: Stores) -> None:
    await st.mirror.drain()  # 裏の仕事（確かめのグラフ・ハブ・追い付き）が済むのを待ってから見る
    rep = await st.mirror.check()
    bad = [r for r in rep["graphs"] if r["state"] != "ok"]
    assert rep["mismatch"] == 0 and rep["lag"] == 0, bad


async def test_publish_closes_the_ticket_and_outer_follows(st: Stores) -> None:
    async with _machine(st) as t:
        vg = substrate.versioned_graph_iri("ds-p", 1)
        await put(st.inner_client, vg, f"<{EX}p/1> <{EX}p/name> {lit('p')} .")
        await substrate.promote_to_canonical(
            st.inner_client, substrate.canonical_graph_iri("ds-p"), vg, ticket=t
        )
        # 札を閉じる前は、外側にまだ無い
        assert vg not in await graph_names(st.outer)
    assert vg in await substrate.canonical_graphs(st.outer)
    await _clean(st)


async def test_retract_withdraws_first_then_ticket_close_removes_body(st: Stores) -> None:
    vg = await publish(st.inner_client, "ds-x", 1, triples=f"<{EX}x/1> <{EX}p/name> {lit('x')} .")
    await st.mirror.sync()
    assert vg in await substrate.canonical_graphs(st.outer)
    await st.mirror.withdraw_dataset("ds-x")  # 外す向き: 外側が先
    assert vg not in await substrate.canonical_graphs(st.outer)
    # 旗を外した直後に、版の本体の削除まで試みている（あとの合わせを待たない）
    assert vg not in await graph_names(st.outer)
    async with _machine(st) as t:
        await substrate.retract_canonical(
            st.inner_client,
            substrate.canonical_graph_iri("ds-x"),
            invalidated_at="2026-03-01T00:00:00Z",
            ticket=t,
        )
    assert vg not in await graph_names(st.outer)  # 本体も、合わせが消した
    await _clean(st)
    async with _machine(st) as t:
        await substrate.reinstate_canonical(
            st.inner_client, substrate.canonical_graph_iri("ds-x"), ticket=t
        )
    await st.mirror.drain()  # 裏の仕事が錠を握っていた間の合わせは、裏で追い付く
    assert vg in await substrate.canonical_graphs(st.outer)
    await _clean(st)


async def test_withdraw_failure_leaves_inner_untouched(st: Stores) -> None:
    vg = await publish(st.inner_client, "ds-y", 1, triples=f"<{EX}y/1> <{EX}p/name> {lit('y')} .")
    await st.mirror.sync()

    async def down(_: str) -> None:
        raise ConnectionError("outer down")

    real = st.outer.sparql_update
    st.outer.sparql_update = down  # type: ignore[method-assign]
    with pytest.raises(OuterWithdrawError):
        await st.mirror.withdraw_dataset("ds-y")
    st.outer.sparql_update = real  # type: ignore[method-assign]
    # 内側は変わっていない（まだ公開中）・外側も公開中のまま
    assert vg in await substrate.canonical_graphs(st.inner_client)
    assert vg in await substrate.canonical_graphs(st.outer)


async def test_outer_down_on_add_direction_keeps_operation_and_leaves_lag(st: Stores) -> None:
    real_u, real_p = st.outer.sparql_update, st.outer.post_turtle_bytes

    async def down(*_a: object, **_k: object) -> None:
        raise ConnectionError("outer down")

    st.outer.sparql_update = down  # type: ignore[method-assign]
    st.outer.post_turtle_bytes = down  # type: ignore[method-assign]
    vg = await publish(st.inner_client, "ds-q", 1, triples=f"<{EX}q/1> <{EX}p/name> {lit('q')} .")
    async with _machine(st) as t:  # 札を閉じる → 外側へ足せないが、操作は成功のまま
        await substrate.mark_graph_promoted(
            st.inner_client, substrate.canonical_graph_iri("ds-q"), live_graph=vg, ticket=t
        )
    st.outer.sparql_update, st.outer.post_turtle_bytes = real_u, real_p  # type: ignore[method-assign]
    rep = await st.mirror.check()
    assert rep["lag"] >= 1 and vg not in await graph_names(st.outer)
    await st.mirror.sync()
    await _clean(st)
    assert vg in await substrate.canonical_graphs(st.outer)


async def test_append_follows_into_the_same_version_and_failure_is_a_lag(st: Stores) -> None:
    vg = await publish(st.inner_client, "ds-a2", 1, triples=f"<{EX}a/1> <{EX}p/name> {lit('a')} .")
    await st.mirror.sync()
    async with st.mirror.appending(st.inner_client, vg) as tee:
        await tee.post_turtle_bytes(f"<{EX}a/2> <{EX}p/name> {lit('b')} .".encode(), graph_iri=vg)
    assert await triples_of(st.outer, vg) == 2
    await _clean(st)  # 足したあと、控えも更新されている（遅れ 0）
    # 外側へ足せない追記: 成功のまま、遅れ。合わせで追いつく
    real = st.outer.post_turtle_bytes

    async def down(*_a: object, **_k: object) -> int:
        raise ConnectionError("outer down")

    st.outer.post_turtle_bytes = down  # type: ignore[method-assign]
    async with st.mirror.appending(st.inner_client, vg) as tee:
        await tee.post_turtle_bytes(f"<{EX}a/3> <{EX}p/name> {lit('c')} .".encode(), graph_iri=vg)
    st.outer.post_turtle_bytes = real  # type: ignore[method-assign]
    assert (await st.mirror.check())["lag"] == 1
    await st.mirror.sync()
    assert await triples_of(st.outer, vg) == 3
    await _clean(st)


async def test_ontology_writer_marks_and_syncs(st: Stores) -> None:
    vg = await publish(st.inner_client, "ds-o", 1, triples=f"<{EX}o/1> <{EX}p/name> {lit('o')} .")
    await st.mirror.sync()
    og = substrate.ontology_graph_iri("ds-o")
    async with outer_marks.writing(st.inner_client, og):
        await put(
            st.inner_client, og, f"<{EX}term/o> a <http://www.w3.org/2000/01/rdf-schema#Class> ."
        )
    assert await triples_of(st.outer, og) == 1  # 書き終えたら、外側も合わせた
    assert vg in await graph_names(st.outer)
    await _clean(st)


async def test_forty_concurrent_writers_do_not_lose_the_lag(st: Stores) -> None:
    """印は乱数の値。40 並列で書いても、遅れを取りこぼさない（最後は外側 == 内側）。"""
    await publish(st.inner_client, "ds-c", 1, triples=f"<{EX}c/0> <{EX}p/name> {lit('c')} .")
    await st.mirror.sync()
    og = substrate.ontology_graph_iri("ds-c")

    async def one(i: int) -> None:
        async with outer_marks.marking(st.inner_client, og):
            await put(
                st.inner_client,
                og,
                f"<{EX}term/c{i}> a <http://www.w3.org/2000/01/rdf-schema#Class> .",
            )

    async def syncer() -> None:
        for _ in range(6):
            await st.mirror.sync()
            await asyncio.sleep(0)

    await asyncio.gather(syncer(), *(one(i) for i in range(40)), syncer())
    # 全部が落ち着いたあとの 1 回の合わせで追いつく
    await st.mirror.sync()
    assert await triples_of(st.inner_client, og) == 40
    assert await triples_of(st.outer, og) == 40
    await _clean(st)


async def test_mark_functions_do_not_write_to_the_outer_store(st: Stores) -> None:
    await outer_marks.mark_writing(st.outer, ["https://x/y"])
    assert outer_marks.MARKS_GRAPH not in await graph_names(st.outer)


async def test_require_outer_passes_when_up_and_fails_when_down(st: Stores) -> None:
    await outer_marks.require_outer(st.inner_client)  # 届く: 何も起きない

    async def dead() -> bool:
        return False

    real = st.outer.ping
    st.outer.ping = dead  # type: ignore[method-assign]
    with pytest.raises(OuterWithdrawError):
        await outer_marks.require_outer(st.inner_client)
    st.outer.ping = real  # type: ignore[method-assign]

    # 外側が未設定の形: 今までどおり通す
    class _Bare: ...

    await outer_marks.require_outer(_Bare())


async def test_remove_alignment_goes_outer_first_and_fails_with_inner_untouched(st: Stores) -> None:
    from asterism import crosswalk_runtime as cr
    from asterism import relation_catalog

    rel = sorted(relation_catalog.align_relations())[0]
    src, tgt = cr.canonical_ends(rel, f"{EX}term/zzz-a", f"{EX}term/zzz-b")
    rel_iri = relation_catalog.align_relations()[rel]
    align = substrate.ALIGNMENT_GRAPH
    triple = f"<{src}> <{rel_iri}> <{tgt}>"
    await put(st.inner_client, align, f"{triple} .")
    await substrate.mark_graph_promoted(
        st.inner_client, align, ticket=__import__("outer_world").ticket()
    )
    await st.mirror.sync(deep=True)
    assert await triples_of(st.outer, align) == 1

    async def down(_: str) -> None:
        raise ConnectionError("outer down")

    real = st.outer.sparql_update
    st.outer.sparql_update = down  # type: ignore[method-assign]
    with pytest.raises(OuterWithdrawError):
        async with _machine(st) as t:
            await cr.remove_alignment(st.inner_client, src, tgt, rel, ticket=t)
    st.outer.sparql_update = real  # type: ignore[method-assign]
    assert await triples_of(st.inner_client, align) == 1  # 内側は変わっていない
    async with _machine(st) as t:
        await cr.remove_alignment(st.inner_client, src, tgt, rel, ticket=t)
    assert await triples_of(st.inner_client, align) == 0
    assert await triples_of(st.outer, align) == 0
    await _clean(st)


async def test_heavy_hub_is_rebuilt_in_the_background_but_withdraw_never_is(st: Stores) -> None:
    """ハブが重ければ（直近の実測）足す向きの合わせでは裏で作り直す。取り下げの寄与を抜く向きは先に済む。"""
    hub = substrate.CANONICAL_GRAPH_BASE + "crosswalk"
    await put(st.inner_client, hub, f"<{EX}hub/x> <{EX}fromGraph> <{EX}x> .")
    async with _machine(st) as t:
        await substrate.mark_graph_promoted(st.inner_client, hub, ticket=t)
    await publish(st.inner_client, "ds-h1", 1, triples=f"<{EX}h/1> <{EX}p/name> {lit('h')} .")
    await st.mirror.sync()
    st.mirror.last_hub_seconds = 99.0  # 重いと実測された
    await publish(st.inner_client, "ds-h2", 1, triples=f"<{EX}h/2> <{EX}p/name> {lit('h2')} .")
    res = await st.mirror.sync_after()
    assert res is not None and res.deferred_hub is True and res.hubs_rebuilt == []
    await st.mirror.drain()
    assert (await st.mirror.check())["lag"] == 0
    assert await triples_of(st.outer, hub) == 2  # 外側に在る公開中の版（2 つ）から作り直した
    # 取り下げの寄与は、重くても先に（その場で）抜く
    st.mirror.last_hub_seconds = 99.0
    before = await triples_of(st.outer, hub)
    await st.mirror.withdraw_dataset("ds-h2")
    assert await triples_of(st.outer, hub) == before - 1


async def test_a_writing_mark_is_never_recorded_and_startup_settles_it(st: Stores) -> None:
    """``w-`` の印のままなら控えない（遅れのまま）。起動で ``s-`` に置き換えると写し直される。"""
    og = substrate.ontology_graph_iri("ds-w")
    await publish(st.inner_client, "ds-w", 1, triples=f"<{EX}w/1> <{EX}p/name> {lit('w')} .")
    await st.mirror.sync()
    await outer_marks.mark_writing(st.inner_client, [og])  # 書いている途中で落ちた形
    await put(st.inner_client, og, f"<{EX}term/w> a <http://www.w3.org/2000/01/rdf-schema#Class> .")
    await st.mirror.sync(deep=True)
    rep = await st.mirror.check(deep=False)
    assert rep["lag"] >= 1  # 控えていない（遅れのまま）
    assert await outer_marks.settle_stale_writing(st.inner_client) == [og]
    await st.mirror.sync()
    await _clean(st)
    assert await triples_of(st.outer, og) == 1


async def test_pure_add_update_is_not_sent_to_the_outer_store_first(st: Stores) -> None:
    """外側へ先に流すのは消す文だけ。純粋な足す更新（INSERT DATA）は外側が先にしない。"""
    sent: list[str] = []
    real = st.outer.sparql_update

    async def spy(q: str) -> None:
        sent.append(q)
        await real(q)

    st.outer.sparql_update = spy  # type: ignore[method-assign]
    g = substrate.SHARED_VOCAB_GRAPH
    await outer_marks.write_update(
        st.inner_client, f"INSERT DATA {{ GRAPH <{g}> {{ <{EX}a> <{EX}b> <{EX}c> }} }}", [g]
    )
    assert sent == []
    # 消すと足すが混ざる更新は、消す部分だけを外側が先に
    await outer_marks.write_update(
        st.inner_client,
        f"DELETE WHERE {{ GRAPH <{g}> {{ <{EX}a> ?p ?o }} }} ; "
        f"INSERT DATA {{ GRAPH <{g}> {{ <{EX}a> <{EX}b> <{EX}d> }} }}",
        [g],
        outer_removal=f"DELETE WHERE {{ GRAPH <{g}> {{ <{EX}a> ?p ?o }} }}",
    )
    # 外側には消す文の 1 回だけ（足す文は入っていない）
    assert len(sent) == 1 and "INSERT" not in sent[0] and "DELETE WHERE" in sent[0]


async def test_outer_first_removal_drops_the_synced_record_so_an_inner_failure_is_a_lag(
    st: Stores,
) -> None:
    from asterism import crosswalk_runtime as cr
    from asterism import relation_catalog

    rel = sorted(relation_catalog.align_relations())[0]
    src, tgt = cr.canonical_ends(rel, f"{EX}term/q-a", f"{EX}term/q-b")
    rel_iri = relation_catalog.align_relations()[rel]
    align = substrate.ALIGNMENT_GRAPH
    await put(st.inner_client, align, f"<{src}> <{rel_iri}> <{tgt}> .")
    async with _machine(st) as t:
        await substrate.mark_graph_promoted(st.inner_client, align, ticket=t)
    await st.mirror.sync(deep=True)
    assert await triples_of(st.outer, align) == 1
    real = st.inner_client.sparql_update

    async def inner_fails(q: str) -> None:
        if "DELETE DATA" in q and align in q:
            raise ConnectionError("inner failed after the outer step")
        await real(q)

    st.inner_client.sparql_update = inner_fails  # type: ignore[method-assign]
    with pytest.raises(ConnectionError):  # 札を閉じる合わせが走らない形（直の書き込み）
        await outer_marks.write_update(
            st.inner_client,
            f"DELETE DATA {{ GRAPH <{align}> {{ <{src}> <{rel_iri}> <{tgt}> }} }}",
            [align],
            outer_first=True,
        )
    st.inner_client.sparql_update = real  # type: ignore[method-assign]
    assert await triples_of(st.outer, align) == 0  # 外側は先に外れた
    assert await triples_of(st.inner_client, align) == 1  # 内側は残っている
    assert (await st.mirror.check(deep=False))[
        "lag"
    ] >= 1  # 控えが消えたので、遅れとして必ず見つかる
    await outer_marks.settle_stale_writing(
        st.inner_client
    )  # 失敗した書き込みの w- は起動で落ち着かせる
    await st.mirror.sync()
    assert await triples_of(st.outer, align) == 1
    await _clean(st)


async def test_withdraw_drops_ontology_meta_moved_and_lines_before_any_sync(
    st: Stores,
) -> None:
    from outer_world import build_world

    n = await build_world(st.inner_client)
    await st.mirror.rebuild()
    alg = substrate.ALIGNMENT_GRAPH
    reasons = f"SELECT ?r WHERE {{ GRAPH <{alg}> {{ ?a <https://kumagallium.github.io/asterism/crosswalk/vocab#reason> ?r }} }}"
    before = {
        b["r"]["value"] for b in (await st.outer.sparql_select(reasons))["results"]["bindings"]
    }  # type: ignore[index]
    assert "l_ok" in before
    await st.mirror.withdraw_dataset("ds-b")  # 合わせは走らせない
    names = await graph_names(st.outer)
    for g in (
        substrate.ontology_graph_iri("ds-b"),
        substrate.meta_graph_iri("ds-b"),
        substrate.moved_graph_iri("ds-b"),
    ):
        assert g not in names
    after = {
        b["r"]["value"] for b in (await st.outer.sparql_select(reasons))["results"]["bindings"]
    }  # type: ignore[index]
    assert "l_ok" not in after and "l_std" in after  # ds-b の語に掛かる線だけ外れた
    assert n["b_v1"] not in await substrate.canonical_graphs(st.outer)


async def test_a_skipped_sync_is_caught_up_in_the_background_after_every_lock_release(
    st: Stores,
) -> None:
    await publish(st.inner_client, "ds-pd", 1, triples=f"<{EX}pd/1> <{EX}p/name> {lit('x')} .")
    async with st.mirror._lock:  # 錠が塞がっている間に来た合わせは飛ばされる
        assert await st.mirror.sync_after() is None
    assert st.mirror._pending
    await st.mirror.apply_removal("DROP SILENT GRAPH <https://example.org/nothing>")
    await st.mirror.drain()
    assert not st.mirror._pending
    await _clean(st)


async def test_default_graph_statements_are_a_mismatch_and_sync_clears_them(st: Stores) -> None:
    await st.outer.sparql_update(f'INSERT DATA {{ <{EX}leak> <{EX}p> "x" }}')
    rep = await st.mirror.check()
    assert rep["mismatch"] >= 1 and "(default graph)" in rep["leaks"]
    await st.mirror.sync()
    assert (await st.mirror.check())["mismatch"] == 0
    assert not (await st.outer.sparql_ask("ASK { ?s ?p ?o }"))


async def test_an_outer_store_without_the_built_mark_is_built_in_the_background_later(
    oxi_pair: tuple[_Proc, _Proc],
) -> None:
    s = await make_stores(oxi_pair[0].url, oxi_pair[1].url, hub_builder=toy_hub_builder)
    try:
        outer_marks.attach_mirror(s.inner_client, s.mirror)
        vg = await publish(
            s.inner_client, "ds-late", 1, triples=f"<{EX}l/1> <{EX}p/name> {lit('x')} ."
        )
        assert await s.mirror.built_info() is None  # 起動のとき作れなかった形
        res = await s.mirror.sync_after()
        assert res is None  # 今回は裏へ回す
        await s.mirror.drain()
        assert await s.mirror.built_info() is not None
        assert vg in await substrate.canonical_graphs(s.outer)
        rep = await s.mirror.check()
        assert rep["mismatch"] == 0 and rep["lag"] == 0
    finally:
        await s.aclose()


async def test_hub_contribution_returns_when_the_inner_step_of_a_withdraw_failed(
    st: Stores,
) -> None:
    """取り下げは外側で成功・内側が失敗 → 次の合わせで外側のハブの寄与が戻る（f3）。"""
    hub = substrate.CANONICAL_GRAPH_BASE + "crosswalk"
    await put(st.inner_client, hub, f"<{EX}hub/x> <{EX}fromGraph> <{EX}x> .")
    async with _machine(st) as t:
        await substrate.mark_graph_promoted(st.inner_client, hub, ticket=t)
    await publish(st.inner_client, "ds-h1", 1, triples=f"<{EX}h/1> <{EX}p/name> {lit('a')} .")
    await publish(st.inner_client, "ds-h2", 1, triples=f"<{EX}h/2> <{EX}p/name> {lit('b')} .")
    await st.mirror.sync()
    await st.mirror.drain()
    assert await triples_of(st.outer, hub) == 2
    await st.mirror.withdraw_dataset("ds-h2")  # 外側は成功。内側は（失敗した形で）公開のまま
    assert await triples_of(st.outer, hub) == 1
    await st.mirror.sync()
    await st.mirror.drain()
    assert await triples_of(st.outer, hub) == 2  # 寄与が戻った
    await _clean(st)


async def test_a_hub_rebuild_that_died_midway_is_a_lag_and_the_next_sync_fixes_it(
    st: Stores,
) -> None:
    """ハブの作り直しの途中で落ちる（旗は在るがハブが空）→ 合わせで遅れ 0（f2c）。"""
    hub = substrate.CANONICAL_GRAPH_BASE + "crosswalk"
    await put(st.inner_client, hub, f"<{EX}hub/x> <{EX}fromGraph> <{EX}x> .")
    async with _machine(st) as t:
        await substrate.mark_graph_promoted(st.inner_client, hub, ticket=t)
    await publish(st.inner_client, "ds-h1", 1, triples=f"<{EX}h/1> <{EX}p/name> {lit('a')} .")
    await st.mirror.sync()
    await st.mirror.drain()
    good = st.mirror.hub_builder

    async def dying(io, pid, ticket):  # type: ignore[no-untyped-def]
        await substrate.drop_graph(io, hub)
        raise ConnectionError("died after dropping the hub")

    st.mirror.hub_builder = dying
    with pytest.raises(ConnectionError):
        await st.mirror._rebuild_hubs(
            await st.mirror.plan(),
            __import__("asterism.outer_mirror", fromlist=["x"]).SyncResult(),
            only=None,
        )
    st.mirror.hub_builder = good
    # 作り直しは仮のグラフへ作ってから 1 回で差し替える: 途中で落ちても、読み手の見るハブは前の姿のまま
    # （空にならない）・仮のグラフは残らない
    assert await triples_of(st.outer, hub) == 1
    assert not [g for g in await graph_names(st.outer) if "/outer-tmp/" in g]
    await st.mirror.sync()
    await st.mirror.drain()
    assert await triples_of(st.outer, hub) == 1
    await _clean(st)


async def test_a_hub_rebuild_never_shows_an_empty_hub_to_readers(st: Stores) -> None:
    """作っている間、外側のハブは前の姿のまま読める（空・半端を見せない）。作り終えたら 1 回で替わる。"""
    import asyncio

    hub = substrate.CANONICAL_GRAPH_BASE + "crosswalk"
    await put(st.inner_client, hub, f"<{EX}hub/x> <{EX}fromGraph> <{EX}x> .")
    async with _machine(st) as t:
        await substrate.mark_graph_promoted(st.inner_client, hub, ticket=t)
    await publish(st.inner_client, "ds-h2", 1, triples=f"<{EX}h/1> <{EX}p/name> {lit('a')} .")
    await st.mirror.sync()
    await st.mirror.drain()
    before = await triples_of(st.outer, hub)
    assert before >= 1
    gate, started = asyncio.Event(), asyncio.Event()
    seen: list[int] = []

    async def slow(io, pid, ticket):  # type: ignore[no-untyped-def]
        await substrate.drop_graph(io, hub)
        await io.post_turtle_bytes(f"<{EX}hub/new> <{EX}fromGraph> <{EX}n> .".encode(), graph_iri=hub)
        started.set()
        await gate.wait()
        await substrate.mark_graph_promoted(io, hub, ticket=ticket)

    st.mirror.hub_builder = slow
    from asterism.outer_mirror import SyncResult

    task = asyncio.create_task(st.mirror._rebuild_hubs(await st.mirror.plan(), SyncResult(), only=None))
    await started.wait()
    seen.append(await triples_of(st.outer, hub))  # 作っている間
    gate.set()
    await task
    after = await triples_of(st.outer, hub)
    assert seen == [before] and after == 1
    assert not [g for g in await graph_names(st.outer) if "/outer-tmp/" in g]
    await _clean(st)


async def test_built_mark_is_set_even_if_only_the_hub_fails_and_the_hub_failure_is_visible(
    oxi_pair: tuple[_Proc, _Proc],
) -> None:
    async def bad_hub(io, pid, ticket):  # type: ignore[no-untyped-def]
        raise ConnectionError("hub builder failed")

    s = await make_stores(oxi_pair[0].url, oxi_pair[1].url, hub_builder=bad_hub)
    try:
        hub = substrate.CANONICAL_GRAPH_BASE + "crosswalk"
        await put(s.inner_client, hub, f"<{EX}hub/x> <{EX}fromGraph> <{EX}x> .")
        await substrate.mark_graph_promoted(
            s.inner_client, hub, ticket=rt.RecordTicket(kind=rt.TICKET_MACHINE, entry=rt.ENTRY_TEST)
        )
        await publish(s.inner_client, "ds-bh", 1, triples=f"<{EX}b/1> <{EX}p> {lit('x')} .")
        res = await s.mirror.rebuild()
        assert res.hub_error and not res.failed
        assert await s.mirror.built_info() is not None  # ハブ以外は合ったので、印は立つ
        assert (await s.mirror.check(deep=False))["lag"] >= 1  # ハブは遅れとして出る
        assert s.mirror.last_error and "hub" in s.mirror.last_error
    finally:
        await s.aclose()


async def test_a_failing_full_build_waits_before_the_next_attempt(
    oxi_pair: tuple[_Proc, _Proc],
) -> None:
    s = await make_stores(oxi_pair[0].url, oxi_pair[1].url, hub_builder=toy_hub_builder)
    try:
        outer_marks.attach_mirror(s.inner_client, s.mirror)
        await publish(s.inner_client, "ds-bl", 1, triples=f"<{EX}b/1> <{EX}p> {lit('x')} .")
        attempts = 0

        async def short(graph: str, offset: int, limit: int):  # type: ignore[no-untyped-def]
            nonlocal attempts
            attempts += 1
            return []

        s.mirror._page = short  # type: ignore[method-assign]
        s.mirror.build_retry_s = 3600.0
        for _ in range(5):
            await s.mirror.sync_after()
            await s.mirror.drain()
        assert attempts == 1  # 失敗した直後は、書き込みのたびに全部を作り直さない
        assert await s.mirror.built_info() is None  # 版が写せていないので、印は立たない
        s.mirror.build_retry_s = 0.0
        await s.mirror.sync_after()
        await s.mirror.drain()
        assert attempts >= 2
    finally:
        await s.aclose()


async def test_aclose_stops_and_waits_for_the_background_work(st: Stores) -> None:
    import asyncio

    started = asyncio.Event()

    async def slow(io, pid, ticket):  # type: ignore[no-untyped-def]
        started.set()
        await asyncio.sleep(30)

    hub = substrate.CANONICAL_GRAPH_BASE + "crosswalk"
    await put(st.inner_client, hub, f"<{EX}hub/x> <{EX}fromGraph> <{EX}x> .")
    async with _machine(st) as t:
        await substrate.mark_graph_promoted(st.inner_client, hub, ticket=t)
    st.mirror.hub_builder = slow
    st.mirror.schedule_hub()
    await asyncio.wait_for(started.wait(), 5)
    await st.mirror.aclose()  # 止めて待つ（終わっていない仕事を残さない）
    assert st.mirror._hub_task is not None and st.mirror._hub_task.done()
    assert not st.mirror._bg_tasks


async def test_a_hub_without_a_config_is_skipped_with_a_reason_and_not_retried(
    oxi_pair: tuple[_Proc, _Proc],
) -> None:
    calls: list[str] = []

    async def no_config(io, pid, ticket):  # type: ignore[no-untyped-def]
        calls.append(pid)
        return False  # 作る物が無い

    s = await make_stores(oxi_pair[0].url, oxi_pair[1].url, hub_builder=no_config)
    try:
        hub = substrate.CANONICAL_GRAPH_BASE + "crosswalk"
        await put(s.inner_client, hub, f"<{EX}hub/x> <{EX}fromGraph> <{EX}x> .")
        await substrate.mark_graph_promoted(
            s.inner_client, hub, ticket=rt.RecordTicket(kind=rt.TICKET_MACHINE, entry=rt.ENTRY_TEST)
        )
        await publish(s.inner_client, "ds-nc", 1, triples=f"<{EX}n/1> <{EX}p> {lit('x')} .")
        await s.mirror.rebuild()
        rep = await s.mirror.check()
        assert rep["lag"] == 0 and rep["mismatch"] == 0
        assert len(rep["skipped"]) == 1 and rep["skipped"][0]["reason"]
        n = len(calls)
        await s.mirror.sync(deep=True)
        await s.mirror.sync(deep=True)
        assert len(calls) == n  # 深い合わせのたびに作り直しを試みない
    finally:
        await s.aclose()


async def test_a_deep_sync_that_ends_clean_sets_the_built_mark_if_missing(
    oxi_pair: tuple[_Proc, _Proc],
) -> None:
    s = await make_stores(oxi_pair[0].url, oxi_pair[1].url, hub_builder=toy_hub_builder)
    try:
        vg = await publish(s.inner_client, "ds-g5", 1, triples=f"<{EX}g/1> <{EX}p> {lit('x')} .")

        async def short(graph: str, offset: int, limit: int):  # type: ignore[no-untyped-def]
            return []

        real = s.mirror._page
        s.mirror._page = short  # type: ignore[method-assign]
        res = await s.mirror.sync(deep=True)
        assert res.failed and await s.mirror.built_info() is None  # 失敗があれば立てない
        s.mirror._page = real  # type: ignore[method-assign]
        res = await s.mirror.sync(deep=True)
        assert not res.failed
        assert await s.mirror.built_info() is not None  # 失敗 0・合っていれば立つ
        assert vg in await substrate.canonical_graphs(s.outer)
    finally:
        await s.aclose()


async def _with_hub(st: Stores) -> str:
    hub = substrate.CANONICAL_GRAPH_BASE + "crosswalk"
    await put(st.inner_client, hub, f"<{EX}hub/x> <{EX}fromGraph> <{EX}x> .")
    async with _machine(st) as t:
        await substrate.mark_graph_promoted(st.inner_client, hub, ticket=t)
    await publish(st.inner_client, "ds-hs", 1, triples=f"<{EX}h/1> <{EX}p/name> {lit('a')} .")
    await st.mirror.sync()
    await st.mirror.drain()
    assert (await st.mirror.check())["lag"] == 0
    return hub


async def test_hub_signature_includes_the_outer_flags(st: Stores) -> None:
    # 変異: ハブの署名から外側の旗を外す → 旗だけが変わってもハブが遅れに数えられない
    await _with_hub(st)
    key = substrate.canonical_graph_iri("ds-hs")
    await st.outer.sparql_update(
        f"DELETE WHERE {{ GRAPH <{substrate.CONTROL_GRAPH_IRI}> {{ <{key}> ?p ?o }} }}"
    )
    rep = await st.mirror.check(deep=False)
    assert any(r["kind"] == "hub" and r["state"] == "lag" for r in rep["graphs"])


async def test_an_empty_outer_hub_is_a_lag_even_if_the_signature_matches(st: Stores) -> None:
    # 変異: check の「ハブが空なら遅れ」を外す → 空のハブが ok に見える
    hub = await _with_hub(st)
    await st.outer.sparql_update(f"CLEAR GRAPH <{hub}>")
    rep = await st.mirror.check(deep=False)
    assert any(r["kind"] == "hub" and r["state"] == "lag" for r in rep["graphs"])
