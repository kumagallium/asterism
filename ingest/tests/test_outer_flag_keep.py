# ruff: noqa: E501
"""新しい版の本体が写せなかった合わせで、外側の旗が、外側に無い新しい版へ切り替わらない事の検査。

本物の Oxigraph 2 つ。足す向きは遅れてよい（前の旗と版を残す）・外す向きは外側が先（旗を「残す」事にしない）。
"""

from __future__ import annotations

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
    ticket,
    toy_hub_builder,
    triples_of,
)

from asterism import substrate


@pytest.fixture
async def st(oxi_pair: tuple[_Proc, _Proc]) -> AsyncIterator[Stores]:
    s = await make_stores(oxi_pair[0].url, oxi_pair[1].url, hub_builder=toy_hub_builder)
    try:
        yield s
    finally:
        await s.aclose()


KEY = substrate.canonical_graph_iri("ds-x")
V1 = substrate.versioned_graph_iri("ds-x", 1)
V2 = substrate.versioned_graph_iri("ds-x", 2)
OLD = f"<{EX}x/old> <{EX}p/name> {lit('v1')} ."
NEW = f"<{EX}x/new1> <{EX}p/name> {lit('v2a')} . <{EX}x/new2> <{EX}p/name> {lit('v2b')} . <{EX}x/new3> <{EX}p/name> {lit('v2c')} ."


async def flag(st: Stores) -> str | None:
    return (await st.mirror._outer_control()).get(KEY)


async def readable(st: Stores) -> set[str]:
    """読み手（旗から引く）に見える版のグラフ。"""
    return set(await substrate.canonical_graphs(st.outer))


async def answers(st: Stores, subject: str) -> int:
    """旗が指す版から、その主語の文が引けるか（戸口の問いと同じ向き）。"""
    n = 0
    for g in await readable(st):
        n += await triples_of_subject(st, g, subject)
    return n


async def triples_of_subject(st: Stores, g: str, subject: str) -> int:
    data = await st.outer.sparql_select(
        f"SELECT (COUNT(*) AS ?c) WHERE {{ GRAPH <{g}> {{ <{subject}> ?p ?o }} }}"
    )
    return int(data["results"]["bindings"][0]["c"]["value"])


def break_copy(st: Stores, graph: str, *, partial: bool) -> None:
    """``graph`` の本体の写しだけを途中で止める（短い写し）。``partial`` は、1 行だけ外側へ入れて止める。"""
    real = st.mirror._page

    async def page(g: str, offset: int, limit: int):  # type: ignore[no-untyped-def]
        rows = await real(g, offset, limit)
        if g != graph:
            return rows
        return rows[:1] if partial else []

    st.mirror._page = page  # type: ignore[method-assign]
    st._real_page = real  # type: ignore[attr-defined]


def heal_copy(st: Stores) -> None:
    st.mirror._page = st._real_page  # type: ignore[attr-defined,method-assign]


async def start(st: Stores) -> None:
    """版 1 を公開して外側へ写す（もう 1 つ、並びの確かめ用のデータセットも）。"""
    await publish(st.inner_client, "ds-x", 1, triples=OLD)
    await publish(st.inner_client, "ds-y", 1, triples=f"<{EX}y/1> <{EX}p/name> {lit('y1')} .")
    res = await st.mirror.rebuild()
    assert not res.failed
    assert await flag(st) == V1


@pytest.mark.parametrize("partial", [False, True], ids=["nothing-copied", "half-copied"])
@pytest.mark.parametrize("route", ["republish", "append-after-republish"])
async def test_failed_copy_of_new_version_keeps_the_previous_flag_and_catches_up(
    st: Stores, route: str, partial: bool
) -> None:
    await start(st)
    await publish(st.inner_client, "ds-x", 2, triples=NEW)
    if route == "append-after-republish":
        await put(st.inner_client, V2, f"<{EX}x/new4> <{EX}p/name> {lit('v2d')} .")
    break_copy(st, V2, partial=partial)
    res = await st.mirror.sync()
    assert res.failed and V2 in res.failed[0]
    # 外側の旗は版 1 のまま・版 1 は残り・引ける・版 2 の答えはまだ出ない
    assert await flag(st) == V1
    assert V1 in await graph_names(st.outer)
    assert await readable(st) == {V1, substrate.versioned_graph_iri("ds-y", 1)}
    assert await answers(st, f"{EX}x/old") == 1
    assert await answers(st, f"{EX}x/new1") == 0
    # 遅れとして数える（食い違いにしない）。ほかのデータセットは何も変わらない
    rep = await st.mirror.check()
    assert rep["mismatch"] == 0 and rep["leaks"] == [], rep["graphs"]
    assert rep["lag"] == 1, [r for r in rep["graphs"] if r["state"] != "ok"]
    assert [r["graph"] for r in rep["graphs"] if r["state"] == "lag"] == [V2]
    # 写しを戻して、もう一度合わせる → 旗が版 2 へ進み、版 1 は消え、答えは版 2
    heal_copy(st)
    res = await st.mirror.sync()
    assert not res.failed
    assert await flag(st) == V2
    assert V1 not in await graph_names(st.outer)
    assert await answers(st, f"{EX}x/old") == 0
    assert await answers(st, f"{EX}x/new1") == 1
    rep = await st.mirror.check(deep=True)
    assert rep["mismatch"] == 0 and rep["lag"] == 0, [r for r in rep["graphs"] if r["state"] != "ok"]


async def test_failing_forever_keeps_the_flag_and_shows_as_lag(st: Stores) -> None:
    await start(st)
    await publish(st.inner_client, "ds-x", 2, triples=NEW)
    break_copy(st, V2, partial=True)
    for _ in range(3):
        res = await st.mirror.sync()
        assert res.failed
        assert await flag(st) == V1
        assert await answers(st, f"{EX}x/old") == 1
        rep = await st.mirror.check()
        assert rep["lag"] == 1 and rep["mismatch"] == 0
    assert st.mirror.last_error  # /health が読む口（遅れとして見える）


async def test_old_version_swept_in_inner_stays_in_outer_while_the_new_one_is_uncopied(
    st: Stores,
) -> None:
    await start(st)
    await publish(st.inner_client, "ds-x", 2, triples=NEW)
    # 内側の掃除（旗の指さない古い版を消す）
    await st.inner_client.sparql_update(f"DROP SILENT GRAPH <{V1}>")
    break_copy(st, V2, partial=False)
    res = await st.mirror.sync()
    assert res.failed
    assert await flag(st) == V1 and V1 in await graph_names(st.outer)
    assert await answers(st, f"{EX}x/old") == 1
    rep = await st.mirror.check()
    assert rep["mismatch"] == 0 and rep["lag"] == 1
    heal_copy(st)
    assert not (await st.mirror.sync()).failed
    assert await flag(st) == V2 and V1 not in await graph_names(st.outer)


async def test_first_publish_that_cannot_be_copied_gets_no_flag(st: Stores) -> None:
    await start(st)
    vz = await publish(st.inner_client, "ds-z", 1, triples=NEW)
    break_copy(st, vz, partial=True)
    res = await st.mirror.sync()
    assert res.failed
    ctl = await st.mirror._outer_control()
    assert substrate.canonical_graph_iri("ds-z") not in ctl
    assert vz not in await readable(st)
    assert await flag(st) == V1  # ほかのデータセットは今のまま
    rep = await st.mirror.check()
    assert rep["mismatch"] == 0 and rep["lag"] >= 1
    heal_copy(st)
    assert not (await st.mirror.sync()).failed
    assert (await st.mirror._outer_control()).get(substrate.canonical_graph_iri("ds-z")) == vz


@pytest.mark.parametrize("how", ["sync-after-inner-retract", "withdraw-first"])
async def test_withdrawn_dataset_is_not_kept_by_the_flag_keeping(st: Stores, how: str) -> None:
    await start(st)
    await publish(st.inner_client, "ds-x", 2, triples=NEW)
    break_copy(st, V2, partial=True)
    assert (await st.mirror.sync()).failed
    assert await flag(st) == V1
    if how == "withdraw-first":
        await st.mirror.withdraw_dataset("ds-x")  # 外側が先
        assert await flag(st) is None
    await substrate.retract_canonical(
        st.inner_client, KEY, invalidated_at="2026-12-02T00:00:00Z", ticket=ticket()
    )
    await st.mirror.sync()  # 書き込みの失敗が続いていても、外す向きは旗を残さない
    assert await flag(st) is None
    names = await graph_names(st.outer)
    assert V1 not in names and V2 not in names
    assert await answers(st, f"{EX}x/old") == 0
    rep = await st.mirror.check()
    assert rep["mismatch"] == 0, rep["graphs"]
    # 版 1 が、もう 1 つのデータセットの旗を巻き込まない
    assert await triples_of(st.outer, substrate.versioned_graph_iri("ds-y", 1)) == 1


async def test_withdrawn_dataset_flag_goes_even_when_another_copy_fails_in_the_same_sync(
    st: Stores,
) -> None:
    await start(st)
    vz = await publish(st.inner_client, "ds-z", 1, triples=NEW)
    await substrate.retract_canonical(
        st.inner_client, KEY, invalidated_at="2026-12-02T00:00:00Z", ticket=ticket()
    )
    break_copy(st, vz, partial=False)
    res = await st.mirror.sync()
    assert res.failed  # 別のデータセットの写しは失敗している
    assert await flag(st) is None and V1 not in await graph_names(st.outer)
