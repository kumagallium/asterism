# ruff: noqa: E501
"""消えた ID の控え（内側の読み書き・外側への写し・``check``）。本物の Oxigraph 2 つで走る。"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from conftest import _Proc
from outer_world import Stores, build_world, graph_names, make_stores, toy_hub_builder

from asterism import retired_ids as ri

SECRET = b"s" * 32
AT = "2026-12-02T01:02:03Z"


def _k(iri: str, secret: bytes = SECRET) -> str:
    return ri.key_of(secret, iri)


@pytest.fixture
async def world(oxi_pair: tuple[_Proc, _Proc]) -> AsyncIterator[Stores]:
    st = await make_stores(oxi_pair[0].url, oxi_pair[1].url, hub_builder=toy_hub_builder)
    await build_world(st.inner_client)
    try:
        yield st
    finally:
        await st.aclose()


def test_key_and_fingerprint_are_keyed() -> None:
    iri = "https://example.test/id/1"
    assert _k(iri) != _k(iri, b"t" * 32)  # 秘密が違えば鍵も違う（総当たりできない）
    assert _k(iri) == _k(iri)
    assert ri.is_key(_k(iri)) and iri not in _k(iri)
    fp = ri.fingerprint_of(SECRET)
    assert len(fp) == 16 and fp != ri.fingerprint_of(b"t" * 32)
    assert SECRET.hex() not in fp


async def test_write_lookup_roundtrip_two_roles(world: Stores) -> None:
    held, pointed = _k("https://e.test/a"), _k("https://e.test/b")
    g = await ri.write_run(
        world.inner_client,
        kind=ri.KIND_WITHDRAWN,
        at=AT,
        held=[held, held],
        pointed=[pointed, held],  # held に在る物は pointed に入れない（1 ID 1 文）
        fingerprint=ri.fingerprint_of(SECRET),
    )
    a = await ri.lookup(world.inner_client, held)
    b = await ri.lookup(world.inner_client, pointed)
    assert a is not None and a.role == ri.ROLE_HELD and a.kind == ri.KIND_WITHDRAWN
    assert b is not None and b.role == ri.ROLE_POINTED and b.graph == g
    assert a.state == ri.STATE_PENDING and a.at == AT
    assert await ri.lookup(world.inner_client, _k("https://e.test/none")) is None
    runs = await ri.list_runs(world.inner_client)
    assert len(runs) == 1 and (runs[0].held, runs[0].pointed) == (1, 1)
    # 内側にも、ID の値は残らない（ハッシュだけ）
    dump = await world.inner_client.sparql_select(
        f"SELECT ?s ?p ?o WHERE {{ GRAPH <{g}> {{ ?s ?p ?o }} }}"
    )
    text = str(dump)
    assert "e.test" not in text and "dataset" not in text


async def test_state_kind_rewrite_and_drop(world: Stores) -> None:
    k = _k("https://e.test/a")
    g = await ri.write_run(
        world.inner_client, kind=ri.KIND_WITHDRAWN, at=AT, held=[k], pointed=[], fingerprint="f" * 16
    )
    await ri.set_state(world.inner_client, g, ri.STATE_SETTLED)
    assert (await ri.lookup(world.inner_client, k)).state == ri.STATE_SETTLED  # type: ignore[union-attr]
    await ri.rewrite_kind(world.inner_client, g, ri.KIND_DELETED, "2026-12-03T00:00:00Z")
    r = await ri.lookup(world.inner_client, k)
    assert r is not None and (r.kind, r.at) == (ri.KIND_DELETED, "2026-12-03T00:00:00Z")
    await ri.drop_keys(world.inner_client, g, [k])
    assert await ri.lookup(world.inner_client, k) is None
    await ri.drop_run(world.inner_client, g)
    assert await ri.run_graphs(world.inner_client) == []


async def test_last_run_wins_and_pending_beats_settled_at_same_time(world: Stores) -> None:
    k = _k("https://e.test/a")
    for kind, at, st in (
        (ri.KIND_WITHDRAWN, "2026-12-01T00:00:00Z", ri.STATE_SETTLED),
        (ri.KIND_DELETED, "2026-12-02T00:00:00Z", ri.STATE_SETTLED),
    ):
        await ri.write_run(
            world.inner_client, kind=kind, at=at, held=[k], pointed=[], fingerprint="f" * 16, state=st
        )
    r = await ri.lookup(world.inner_client, k)
    assert r is not None and r.kind == ri.KIND_DELETED
    await ri.write_run(
        world.inner_client, kind=ri.KIND_REPLACED, at="2026-12-02T00:00:00Z", held=[k], pointed=[],
        fingerprint="f" * 16,
    )
    r = await ri.lookup(world.inner_client, k)
    assert r is not None and r.state == ri.STATE_PENDING


async def test_bad_input_is_refused(world: Stores) -> None:
    with pytest.raises(ValueError):
        await ri.write_run(
            world.inner_client, kind="withdrawn", at="not-a-time", held=[_k("x")], pointed=[],
            fingerprint="f" * 16,
        )
    with pytest.raises(ValueError):
        await ri.write_run(
            world.inner_client, kind="withdrawn", at=AT, held=["https://raw-iri"], pointed=[],
            fingerprint="f" * 16,
        )
    with pytest.raises(ValueError):
        await ri.drop_run(world.inner_client, "https://example.test/graph/other")


async def test_runs_are_mirrored_counted_and_survive_rebuild(world: Stores) -> None:
    k = _k("https://e.test/a")
    g = await ri.write_run(
        world.inner_client, kind=ri.KIND_WITHDRAWN, at=AT, held=[k], pointed=[_k("https://e.test/b")],
        fingerprint=ri.fingerprint_of(SECRET), state=ri.STATE_SETTLED,
    )
    res = await world.mirror.rebuild()
    assert not res.failed
    assert g in await graph_names(world.outer)
    r = await ri.lookup(world.outer, k)
    assert r is not None and r.state == ri.STATE_SETTLED
    rep = await world.mirror.check()
    assert rep["mismatch"] == 0 and rep["lag"] == 0
    assert any(row["graph"] == g and row["kind"] == "retired" and row["state"] == "ok" for row in rep["graphs"])
    # 外側を作り直しても、控えは内側から写される（外側にだけ置いた物は消える）
    await world.outer.sparql_update(f"DROP SILENT GRAPH <{g}>")
    rep = await world.mirror.check()
    assert rep["mismatch"] + rep["lag"] > 0
    await world.mirror.rebuild()
    assert (await ri.lookup(world.outer, k)) is not None
    # 内側の回を消せば、外側からも消える
    await ri.drop_run(world.inner_client, g)
    await world.mirror.sync()
    assert g not in await graph_names(world.outer)
    assert (await world.mirror.check())["mismatch"] == 0


async def test_outer_only_run_is_a_mismatch(world: Stores) -> None:
    """外側にだけ在る回（内側に無い）は食い違いに数え、合わせで消える（外側だけの物は無い）。"""
    await world.mirror.rebuild()
    g = ri.new_run_graph()
    await world.outer.sparql_update(
        f'INSERT DATA {{ GRAPH <{g}> {{ <{g}/n> <{ri.P_KEY}> "{_k("x")}" }} }}'
    )
    assert (await world.mirror.check())["mismatch"] >= 1
    await world.mirror.sync(deep=True)
    assert g not in await graph_names(world.outer)


async def test_counts_for_health(world: Stores) -> None:
    fp = ri.fingerprint_of(SECRET)
    await ri.write_run(world.inner_client, kind="withdrawn", at=AT, held=[_k("a")], pointed=[], fingerprint=fp)
    await ri.write_run(
        world.inner_client, kind="deleted", at=AT, held=[_k("b")], pointed=[],
        fingerprint=ri.fingerprint_of(b"t" * 32), state=ri.STATE_SETTLED,
    )
    c = await ri.counts(world.inner_client, fp)
    assert c == {"runs": 2, "pending": 1, "other_fingerprint": 1}
    assert await ri.runs_exist(world.inner_client)


def test_the_wait_and_not_current_messages_use_no_metaphor_or_internal_names() -> None:
    """契約 §0-2・§7.3: 画面・返事の文に、比喩と内部の名前（口・札・控え・回・door・ticket）を使わない。"""
    from asterism import outer_mirror

    from asterism import outer_errors

    for text in (
        outer_mirror.LOCK_WAIT_MESSAGE,
        outer_mirror.NOT_CURRENT_MESSAGE,
        outer_errors.NOT_READY_MESSAGE,
    ):
        for bad in USER_VISIBLE_BANNED:
            assert bad not in text, (text, bad)
        if text is not outer_errors.NOT_READY_MESSAGE:
            assert "操作は行っていません" in text


#: 利用者に見える文に使わない語（比喩・内部の名前）。数えた「利用者に見える文の定数」:
#: ``outer_mirror.LOCK_WAIT_MESSAGE``・``NOT_CURRENT_MESSAGE``・``outer_errors.NOT_READY_MESSAGE``・
#: api の ``describe.RETIRED_SENTENCES``／``CHECKING_SENTENCES``（api の検査）・削除を止める文（api の検査）
USER_VISIBLE_BANNED = (
    "口", "札", "控え", "回", "戸", "門", "外側", "写す役", "door", "ticket", "run", "gate", "outer store",
)
