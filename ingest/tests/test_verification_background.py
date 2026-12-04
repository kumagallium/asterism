# ruff: noqa: E501
"""確かめのグラフを裏で作る形（Step 6a・裁定 §4）の検査。本物の Oxigraph 2 つ。

作るのは裏の仕事（呼び手を待たせない）・要求は寄せる・失敗は状態に出て次で作り直す・遅れが外から
読める・記録だけが変わる確かめでも作り直しを頼む・外す向きで外した主語の行が消える・線・版が外側に
揃ってから作る。時間で判定する検査は無い（待つときは、上限つきで条件を待つ）。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
from conftest import _Proc
from outer_world import EX, SV, Stores, build_world, lit, make_stores, put, toy_hub_builder

from asterism import crosswalk_runtime as cw
from asterism import outer_marks, relation_store, substrate
from asterism import record_store as rs
from asterism import record_ticket as rt
from asterism import records as rec
from asterism import verification_graph as vg
from asterism.outer_mirror import KN_REVIEW_STATE
from asterism.records_testing import RecordBuilder

KN = "https://kumagallium.github.io/asterism/knowledge/"
XW = "https://kumagallium.github.io/asterism/crosswalk/vocab#"
A, B = f"{EX}term/a", f"{EX}term/b"
WAIT_S = 60.0  # 条件を待つ上限（固定の待ちではない。混んでも落ちない大きさ）


async def _until(cond: Callable[[], Awaitable[bool]]) -> None:
    async def _loop() -> None:
        while not await cond():
            await asyncio.sleep(0.02)

    await asyncio.wait_for(_loop(), WAIT_S)


async def _node(client: Any, rel: str, src: str = A, tgt: str = B) -> str:
    src, tgt = cw.canonical_ends(rel, src, tgt)
    node = cw._alignment_iri(src, rel, tgt)
    await put(
        client,
        substrate.ALIGNMENT_GRAPH,
        f"<{src}> <http://www.w3.org/2000/01/rdf-schema#subClassOf> <{tgt}> . "
        f"<{node}> a <{XW}Alignment> ; <{XW}alignSource> <{src}> ; <{XW}alignTarget> <{tgt}> ; "
        f"<{XW}alignRelation> {lit(rel)} .",
    )
    return node


async def _rows(st: Stores) -> dict[str, dict[str, list[str]]]:
    data = await st.outer.sparql_select(
        f"SELECT ?s ?p ?o WHERE {{ GRAPH <{vg.GRAPH}> {{ ?s ?p ?o }} }}"
    )
    out: dict[str, dict[str, list[str]]] = {}
    for b in data["results"]["bindings"]:  # type: ignore[index]
        out.setdefault(b["s"]["value"], {}).setdefault(b["p"]["value"], []).append(b["o"]["value"])
    return out


def _kind(rows: dict[str, dict[str, list[str]]], subject: str) -> str | None:
    vals = rows.get(subject, {}).get(vg.KIND, [])
    return vals[0].removeprefix(vg.NS) if vals else None


@pytest.fixture
async def world(oxi_pair: tuple[_Proc, _Proc]) -> AsyncIterator[tuple[Stores, dict[str, Any]]]:
    st = await make_stores(oxi_pair[0].url, oxi_pair[1].url, hub_builder=toy_hub_builder)
    n = await build_world(st.inner_client)
    outer_marks.attach_mirror(st.inner_client, st.mirror)
    n["node"] = await _node(st.inner_client, "subClassOf")
    n["node2"] = await _node(st.inner_client, "hasProperty")
    await put(st.inner_client, relation_store.CATALOG_GRAPH, f"<{EX}rel/2> a <{relation_store.RELATION_ENTRY}> .")
    try:
        yield st, n
    finally:
        await st.mirror.aclose()
        await st.aclose()


def _line(rel: str) -> rt.FactRef:
    return rt.line_fact(A, rel, B)


async def _base_records(st: Stores, n: dict[str, Any]) -> None:
    rb = RecordBuilder()
    rb.confirm(_line("subClassOf"), at="2026-12-01T09:00:00Z")
    rb.placement(_line("subClassOf"), at="2026-11-30T00:00:00Z")
    rb.placement(_line("hasProperty"), origin=rec.ORIGIN_MACHINE_ADDED)
    await rb.write(st.inner_client)


async def _build(st: Stores) -> None:
    await st.mirror.rebuild()
    await st.mirror.drain()


async def test_as_of_and_generation_make_the_lag_readable(world: tuple[Stores, dict[str, Any]]) -> None:
    st, n = world
    await _base_records(st, n)
    await _build(st)
    rows = await _rows(st)
    g = rows[vg.GRAPH]
    assert g[vg.AS_OF] == ["2026-12-01T09:00:00Z"]  # 読んだ記録の最も新しい時刻（記録から決まる値）
    assert g[vg.RECORD_GENERATION][0] == await st.mirror._records_signature()
    status = await st.mirror.verification_status()
    assert status["state"] == "ok" and status["generation_gap"] == 0 and status["lag_seconds"] == 0
    assert status["as_of"] == "2026-12-01T09:00:00Z"
    # 記録が増えたが、まだ作り直していない: 世代の差が見える（取り消しだけ・違うだけでも署名は変わる）
    sig0 = await st.mirror._records_signature()
    rb = RecordBuilder()
    rb.confirmation(rec.VERB_UNCONFIRM, fact=_line("subClassOf"), at="2026-12-02T00:00:00Z")
    await rb.write(st.inner_client)
    sig1 = await st.mirror._records_signature()
    assert sig1 != sig0
    status = await st.mirror.verification_status()
    assert status["state"] == "lag" and status["generation_gap"] >= 1
    rb = RecordBuilder()
    rb.confirmation(rec.VERB_DENY, fact=_line("hasProperty"), at="2026-12-03T00:00:00Z")
    await rb.write(st.inner_client)
    assert await st.mirror._records_signature() not in (sig0, sig1)
    # 作り直す（裏）と、世代の差が 0 に戻る
    st.mirror.schedule_verification()
    await st.mirror.drain()
    status = await st.mirror.verification_status()
    assert status["state"] == "ok" and status["generation_gap"] == 0
    assert (await _rows(st))[vg.GRAPH][vg.AS_OF] == ["2026-12-03T00:00:00Z"]


async def test_sync_after_does_not_wait_for_the_verification_build(
    world: tuple[Stores, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    st, n = world
    await _base_records(st, n)
    await _build(st)
    gate = asyncio.Event()
    started = asyncio.Event()
    real = rs.load_verifications

    async def slow(client: Any) -> Any:
        started.set()
        await gate.wait()  # 作る読みを止めておく
        return await real(client)

    monkeypatch.setattr(rs, "load_verifications", slow)
    rb = RecordBuilder()
    rb.confirm(_line("hasProperty"), at="2026-12-04T00:00:00Z")
    await rb.write(st.inner_client)
    # 操作のあとの合わせが、作りの終わりを待たずに返る（止めたまま返れば待っていない）
    await asyncio.wait_for(st.mirror.sync_after(), WAIT_S)
    await asyncio.wait_for(started.wait(), WAIT_S)
    status = await st.mirror.verification_status()
    assert status["state"] == "building"
    gate.set()
    await st.mirror.drain()
    assert _kind(await _rows(st), n["node2"]) == "seenByPerson"


async def test_requests_are_coalesced_into_one_rebuild(
    world: tuple[Stores, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    st, n = world
    await _base_records(st, n)
    await _build(st)
    calls = 0
    gate = asyncio.Event()
    started = asyncio.Event()
    real = rs.load_verifications

    async def counting(client: Any) -> Any:
        nonlocal calls
        calls += 1
        started.set()
        if calls == 1:
            await gate.wait()
        return await real(client)

    monkeypatch.setattr(rs, "load_verifications", counting)
    rb = RecordBuilder()
    rb.confirmation(rec.VERB_UNCONFIRM, fact=_line("subClassOf"), at="2026-12-05T00:00:00Z")
    await rb.write(st.inner_client)
    for _ in range(20):  # 走り出す前の要求は、1 回にまとまる
        st.mirror.schedule_verification()
    await asyncio.wait_for(started.wait(), WAIT_S)
    for _ in range(20):  # 作っている間の要求も、最後の 1 回にまとまる
        st.mirror.schedule_verification()
    gate.set()
    await st.mirror.drain()
    assert calls == 2
    status = await st.mirror.verification_status()
    assert status["state"] == "ok" and status["generation_gap"] == 0


async def test_a_failure_shows_in_the_status_and_the_next_request_rebuilds(
    world: tuple[Stores, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    st, n = world
    await _base_records(st, n)
    await _build(st)
    real = rs.load_verifications

    async def boom(client: Any) -> Any:
        raise RuntimeError("secret detail")

    monkeypatch.setattr(rs, "load_verifications", boom)
    rb = RecordBuilder()
    rb.confirm(_line("hasProperty"), at="2026-12-04T00:00:00Z")
    await rb.write(st.inner_client)
    st.mirror.schedule_verification(force=True)
    await st.mirror.drain()
    status = await st.mirror.verification_status()
    assert status["state"] == "failed" and status["error"] == "RuntimeError"
    assert "secret" not in str(status)  # 例外の文字列は出さない
    # 失敗の直後に書き込みが来ても、間引く（間引きの長さを大きくして固定。実時間に頼らない）。
    # 間引いた要求は覚え、次の合わせ（深い合わせ）か、間引きが明けたあとに 1 回拾う
    st.mirror.verif_retry_s = 3600.0
    st.mirror.verif_retry_max_s = 3600.0
    monkeypatch.setattr(rs, "load_verifications", real)
    st.mirror.schedule_verification()
    await st.mirror.drain()
    assert (await st.mirror.verification_status())["state"] == "failed"
    assert st.mirror._verif_timer is not None  # 覚えている
    st.mirror.verif_retry_s = 0.0  # 間引きが明けた
    st.mirror._verif_wake()  # 明けたあとの拾い
    await st.mirror.drain()
    assert (await st.mirror.verification_status())["state"] == "ok"
    assert _kind(await _rows(st), n["node2"]) == "seenByPerson"


async def test_a_deep_sync_is_not_throttled_by_a_recent_failure(
    world: tuple[Stores, dict[str, Any]],
) -> None:
    st, n = world
    await _base_records(st, n)
    await _build(st)
    st.mirror.verif_retry_s = 3600.0
    st.mirror.verif_retry_max_s = 3600.0
    st.mirror._verif_failed_at = time.monotonic()  # 失敗した直後（間引きの長さが大きいので実時間は進めない）
    rb = RecordBuilder()
    rb.confirm(_line("hasProperty"), at="2026-12-04T00:00:00Z")
    await rb.write(st.inner_client)
    await st.mirror.sync()  # 深くない合わせ: 間引かれる
    await st.mirror.drain()
    assert _kind(await _rows(st), n["node2"]) == "unverified"
    await st.mirror.sync(deep=True)  # 深い合わせ（起動・作り直し）は間引かない
    await st.mirror.drain()
    assert _kind(await _rows(st), n["node2"]) == "seenByPerson"


async def test_a_confirmation_alone_without_placing_or_removing_rebuilds(
    world: tuple[Stores, dict[str, Any]],
) -> None:
    """機械が足した線に、人の確認だけを足す（置く・外すを伴わない）。札を閉じると、外側が seen になる。"""
    st, n = world
    await _base_records(st, n)
    await _build(st)
    assert _kind(await _rows(st), n["node2"]) == "unverified"
    line = _line("hasProperty")
    async with rs.person_ticket(st.inner_client, rt.ENTRY_TEST) as t:
        t.declare(rt.Declaration(verb=rec.VERB_CONFIRM, fact=line, at="2026-12-04T10:00:00Z", says="relation"))
        await rs.begin(st.inner_client, t)
    await st.mirror.drain()

    async def seen() -> bool:
        return _kind(await _rows(st), n["node2"]) == "seenByPerson"

    await _until(seen)
    # 取り消し（事実へ）も同じ: 確かめなしに戻る
    async with rs.person_ticket(st.inner_client, rt.ENTRY_TEST) as t:
        t.declare(rt.Declaration(verb=rec.VERB_UNCONFIRM, fact=line, at="2026-12-04T11:00:00Z", on="fact"))
        await rs.begin(st.inner_client, t)
    await st.mirror.drain()

    async def back() -> bool:
        return _kind(await _rows(st), n["node2"]) == "unverified"

    await _until(back)


async def test_withdraw_removes_the_verification_rows_of_what_it_took_out(
    world: tuple[Stores, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    st, n = world
    # ds-b の版（確かめた）・ds-b の語を端点にする線（確かめた）・その線を求める前提の語 t1・ds-b の束の行
    await put(st.inner_client, n["b_v1"], f"<{KN}c1> <{KN_REVIEW_STATE}> {lit('candidate')} .")
    bnode = await _node(st.inner_client, "isPartOf", f"{EX}term/b", f"{EX}term/b2")
    await put(st.inner_client, substrate.ontology_graph_iri("ds-b"), f"<{EX}term/b2> a <http://www.w3.org/2000/01/rdf-schema#Class> .")
    rb = RecordBuilder()
    t1 = rt.term_fact(f"{SV}t1")
    rb.confirm(rt.line_fact(f"{EX}term/b", "isPartOf", f"{EX}term/b2"), at="2026-12-01T00:00:00Z", presupposes=(t1,))
    rb.placement(rt.line_fact(f"{EX}term/b", "isPartOf", f"{EX}term/b2"))
    rb.placement(t1)
    rb.confirm(rt.design_fact("ds-b", n["b_v1"]), at="2026-11-20T00:00:00Z", kind=rec.KIND_DECIDED_BY_PERSON, basis=rec.BASIS_NO_FINGERPRINT, says="design")
    await rb.write(st.inner_client)
    await _build(st)
    rows = await _rows(st)
    assert n["b_v1"] in rows and f"{KN}c1" in rows and bnode in rows
    assert rows[f"{SV}t1"][vg.VIA] == [bnode]
    # 取り下げの前に作り直しを頼まれても、外す側の更新だけで消えている事を見るため、頼みを止める
    monkeypatch.setattr(st.mirror, "schedule_verification", lambda **kw: None)
    await st.mirror.withdraw_dataset("ds-b")
    rows = await _rows(st)
    assert n["b_v1"] not in rows  # 外した版
    assert f"{KN}c1" not in rows  # 外した版の束の行
    assert bnode not in rows  # 線のグラフから外れた線
    assert vg.VIA not in rows.get(f"{SV}t1", {})  # 外れた線を指す via
    assert vg.GRAPH in rows  # 語の自己記述・as-of は残る


async def test_the_build_never_writes_outside_its_graph_and_follows_the_sync(
    world: tuple[Stores, dict[str, Any]],
) -> None:
    """裏の仕事は、確かめのグラフ以外を書かない（外側の線を追いつかせるのは合わせの役）。外側の線が
    遅れている間は、その線に確かめは付かず、合わせが線を写したら、署名が変わって作り直しが頼まれる。"""
    st, n = world
    await _base_records(st, n)
    await _build(st)
    async with outer_marks.marking(st.inner_client, substrate.ALIGNMENT_GRAPH):
        late = await _node(st.inner_client, "lowers")
    rb = RecordBuilder()
    rb.confirm(_line("lowers"), at="2026-12-06T00:00:00Z")
    await rb.write(st.inner_client)

    async def outer_nodes() -> set[str]:
        data = await st.outer.sparql_select(
            f"SELECT ?s WHERE {{ GRAPH <{substrate.ALIGNMENT_GRAPH}> {{ ?s a <{XW}Alignment> }} }}"
        )
        return {b["s"]["value"] for b in data["results"]["bindings"]}  # type: ignore[index]

    st.mirror.schedule_verification()
    await st.mirror.drain()
    assert late not in await outer_nodes()  # 裏の仕事は、線のグラフを書いていない
    assert _kind(await _rows(st), late) is None  # 外側に無い線には添えない
    await st.mirror.sync()  # 線が外側へ写る → 署名が変わる → 作り直しが頼まれる
    await st.mirror.drain()
    assert late in await outer_nodes()
    assert _kind(await _rows(st), late) == "seenByPerson"
    rep = await st.mirror.check()
    assert rep["mismatch"] == 0 and rep["verification_lag"] is False


async def test_rebuild_repairs_a_broken_verification_graph_and_deep_check_finds_it(
    world: tuple[Stores, dict[str, Any]],
) -> None:
    st, n = world
    await _base_records(st, n)
    await _build(st)
    node = n["node"]
    assert _kind(await _rows(st), node) == "seenByPerson"
    # 外側の行を手で消す（署名は変わらない）
    await st.outer.sparql_update(
        f"DELETE WHERE {{ GRAPH <{vg.GRAPH}> {{ <{node}> <{vg.KIND}> ?o }} }}"
    )
    rep = await st.mirror.check(deep=True)
    row = next(r for r in rep["graphs"] if r["kind"] == "verification")
    assert row["state"] == "mismatch" and rep["mismatch"] >= 1
    await st.mirror.rebuild()  # 深い・full の合わせは、署名が同じでも作り直す
    await st.mirror.drain()
    assert _kind(await _rows(st), node) == "seenByPerson"
    rep = await st.mirror.check(deep=True)
    assert next(r for r in rep["graphs"] if r["kind"] == "verification")["state"] == "ok"


class _Stalled:
    """応答しない外側（止めた・詰まった物の作り物）。読みが来た数を数える。"""

    def __init__(self) -> None:
        self.calls = 0

    async def sparql_select(self, query: str) -> Any:
        self.calls += 1
        await asyncio.Event().wait()


async def test_health_status_does_not_wait_for_a_stalled_outer_store(
    world: tuple[Stores, dict[str, Any]],
) -> None:
    st, n = world
    await _base_records(st, n)
    await _build(st)
    stalled = _Stalled()
    st.mirror.outer = stalled  # type: ignore[assignment]
    st.mirror.health_read_timeout_s = 0.05
    # 裏の仕事が書いたときに控えた値で答える: 外側へは読みを打たない
    status = await asyncio.wait_for(st.mirror.verification_status(), 30)
    assert status["state"] == "ok" and status["generation_gap"] == 0 and status["as_of"]
    assert stalled.calls == 0
    # 再起動直後（控えが無い）: 上限つきで 1 回だけ読み、読めなければ「分からない」。繰り返さない
    st.mirror._verif_built = None
    st.mirror._verif_probed = False
    status = await asyncio.wait_for(st.mirror.verification_status(), 30)
    assert status["state"] == "unknown" and status["generation_gap"] is None and status["as_of"] is None
    assert stalled.calls == 1
    await asyncio.wait_for(st.mirror.verification_status(), 30)
    assert stalled.calls == 1
    # 内側の数えが詰まっても、すぐ返る（上限つき）
    hang = asyncio.Event()

    async def stuck() -> Any:
        await hang.wait()

    st.mirror._records_signature = stuck  # type: ignore[method-assign]
    status = await asyncio.wait_for(st.mirror.verification_status(), 30)
    assert status["generation_gap"] is None and status["state"] == "unknown"


async def test_failed_is_reported_before_none_and_unknown_seconds_are_null(
    world: tuple[Stores, dict[str, Any]],
) -> None:
    st, n = world
    await _base_records(st, n)
    await _build(st)
    # 要求が立っていないのに記録が増えた（起動の合わせが失敗して要求が一度も立たない形）: 秒は分からない
    rb = RecordBuilder()
    rb.confirm(_line("hasProperty"), at="2026-12-04T00:00:00Z")
    await rb.write(st.inner_client)
    status = await st.mirror.verification_status()
    assert status["state"] == "lag" and status["generation_gap"] >= 1 and status["lag_seconds"] is None
    # 失敗は、記録が無い（none）より先に言う
    st.mirror.verification_error = "RuntimeError"
    st.mirror._verif_built = (None, {})
    await st.inner_client.sparql_update(
        f"DROP SILENT GRAPH <{rec.RECORDS_GRAPH}>"
    )
    assert (await st.mirror.verification_status())["state"] == "failed"


async def test_retry_gaps_double_up_to_a_cap_and_success_resets(
    world: tuple[Stores, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    st, n = world
    await _base_records(st, n)
    await _build(st)
    st.mirror.verif_retry_s = 5.0
    st.mirror.verif_retry_max_s = 30.0
    real = rs.load_verifications

    async def boom(client: Any) -> Any:
        raise RuntimeError("x")

    monkeypatch.setattr(rs, "load_verifications", boom)
    gaps = []
    for _ in range(5):
        st.mirror.schedule_verification(force=True)
        await st.mirror.drain()
        gaps.append(st.mirror._verif_backoff_s())
    assert gaps == [5.0, 10.0, 20.0, 30.0, 30.0]  # 倍々・上限
    monkeypatch.setattr(rs, "load_verifications", real)
    st.mirror.schedule_verification(force=True)
    await st.mirror.drain()
    assert st.mirror._verif_backoff_s() == 5.0 and st.mirror._verif_failures == 0


async def test_a_failing_build_still_releases_a_skipped_sync(
    world: tuple[Stores, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    st, n = world
    await _base_records(st, n)
    await _build(st)

    async def boom(client: Any) -> Any:
        raise RuntimeError("x")

    monkeypatch.setattr(rs, "load_verifications", boom)
    st.mirror._pending = True  # 錠が塞がっていて飛ばした合わせ
    st.mirror.schedule_verification(force=True)
    await st.mirror.drain()
    assert st.mirror._pending is False


async def test_the_signature_follows_the_outer_flags_and_the_relation_catalog_generation(
    world: tuple[Stores, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from asterism import relation_catalog

    st, n = world
    await _base_records(st, n)
    plan = await st.mirror.plan()
    synced = await st.mirror._synced()
    base = st.mirror._verification_full_scope(plan, synced, {"https://k/a": None})
    assert st.mirror._verification_full_scope(plan, synced, {"https://k/a": "https://k/a/v1"}) != base
    assert st.mirror._verification_full_scope(plan, synced, {}) != base
    monkeypatch.setattr(relation_catalog, "generation", lambda: relation_catalog._GENERATION + 99)
    assert st.mirror._verification_full_scope(plan, synced, {"https://k/a": None}) != base


async def test_the_removal_generation_goes_up_after_the_removal_update(
    world: tuple[Stores, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    st, n = world
    await _base_records(st, n)
    await _build(st)
    upd = f"DELETE WHERE {{ GRAPH <{substrate.ALIGNMENT_GRAPH}> {{ <{n['node']}> ?p ?o }} }}"
    g0 = st.mirror._verif_gen
    real = st.mirror.outer.sparql_update

    async def failing(update: str) -> None:
        raise RuntimeError("down")

    monkeypatch.setattr(st.mirror.outer, "sparql_update", failing)
    with pytest.raises(Exception):  # noqa: B017
        await st.mirror.apply_removal(upd, [substrate.ALIGNMENT_GRAPH])
    assert st.mirror._verif_gen == g0  # 外す更新が失敗したら上げない
    monkeypatch.setattr(st.mirror.outer, "sparql_update", real)
    await st.mirror.apply_removal(upd, [substrate.ALIGNMENT_GRAPH])
    assert st.mirror._verif_gen == g0 + 1


async def _withdrawn_world(st: Stores, n: dict[str, Any]) -> tuple[str, str]:
    """ds-b の語を端点にする確かめた線と、ds-b の版の確かめを置いて作る。(線のノード, 旗の鍵) を返す。"""
    bnode = await _node(st.inner_client, "isPartOf", f"{EX}term/b", f"{EX}term/b2")
    await put(
        st.inner_client,
        substrate.ontology_graph_iri("ds-b"),
        f"<{EX}term/b2> a <http://www.w3.org/2000/01/rdf-schema#Class> .",
    )
    rb = RecordBuilder()
    line = rt.line_fact(f"{EX}term/b", "isPartOf", f"{EX}term/b2")
    rb.confirm(line, at="2026-12-01T00:00:00Z")
    rb.placement(line)
    rb.confirm(
        rt.design_fact("ds-b", n["b_v1"]),
        at="2026-11-20T00:00:00Z",
        kind=rec.KIND_DECIDED_BY_PERSON,
        basis=rec.BASIS_NO_FINGERPRINT,
        says="design",
    )
    await rb.write(st.inner_client)
    await _build(st)
    rows = await _rows(st)
    assert n["b_v1"] in rows and bnode in rows
    return bnode, substrate.canonical_graph_iri("ds-b")


async def _assert_stays_out(st: Stores, n: dict[str, Any], bnode: str, key: str) -> None:
    ctl = await st.mirror._outer_control()
    assert key not in ctl  # 旗が戻っていない
    data = await st.outer.sparql_select(
        f"SELECT ?s WHERE {{ GRAPH <{substrate.ALIGNMENT_GRAPH}> {{ ?s a <{XW}Alignment> }} }}"
    )
    assert bnode not in {b["s"]["value"] for b in data["results"]["bindings"]}  # type: ignore[index]
    rows = await _rows(st)
    assert n["b_v1"] not in rows and bnode not in rows  # 確かめの行も戻っていない


async def test_a_background_build_in_the_withdraw_window_does_not_bring_back_what_was_taken_out(
    world: tuple[Stores, dict[str, Any]],
) -> None:
    """外す向き（外側が先）→ 裏の仕事が走る → 内側を消す → drain の並びで、外した物が外側に戻らない
    （控えの書き手が無い形の withdraw_dataset）。"""
    st, n = world
    bnode, key = await _withdrawn_world(st, n)
    await st.mirror.withdraw_dataset("ds-b")
    st.mirror.schedule_verification(force=True)
    await st.mirror.drain()  # 内側はまだ消していない
    await _assert_stays_out(st, n, bnode, key)
    async with rs.machine_ticket(st.inner_client, rt.ENTRY_TEST) as t:
        await substrate.retract_canonical(
            st.inner_client, key, invalidated_at="2026-12-07T00:00:00Z", ticket=t
        )
    await st.mirror.drain()
    await _assert_stays_out(st, n, bnode, key)


async def test_a_background_build_in_the_removal_window_does_not_bring_back_a_line(
    world: tuple[Stores, dict[str, Any]],
) -> None:
    """apply_removal と detaching（控えの書き手が無い形）。外側が先に線を外したあと、内側を消す前に
    裏の仕事が走っても、線が外側へ戻らない。"""
    st, n = world
    bnode, _key = await _withdrawn_world(st, n)

    def delete_node(node: str) -> str:
        return (
            f"DELETE WHERE {{ GRAPH <{substrate.ALIGNMENT_GRAPH}> {{ <{node}> ?p ?o }} }}"
        )

    async def in_outer(node: str) -> bool:
        data = await st.outer.sparql_select(
            f"ASK {{ GRAPH <{substrate.ALIGNMENT_GRAPH}> {{ <{node}> ?p ?o }} }}"
        )
        return bool(data.get("boolean"))

    # apply_removal
    await st.mirror.apply_removal(delete_node(bnode), [substrate.ALIGNMENT_GRAPH])
    st.mirror.schedule_verification(force=True)
    await st.mirror.drain()
    assert not await in_outer(bnode) and bnode not in await _rows(st)
    await st.inner_client.sparql_update(delete_node(bnode))
    await st.mirror.drain()
    assert not await in_outer(bnode) and bnode not in await _rows(st)
    # detaching
    node2 = n["node2"]
    async with st.mirror.detaching(delete_node(node2), [substrate.ALIGNMENT_GRAPH]):
        st.mirror.schedule_verification(force=True)
        await st.mirror.drain()
        assert not await in_outer(node2) and node2 not in await _rows(st)
        await st.inner_client.sparql_update(delete_node(node2))
    await st.mirror.drain()
    assert not await in_outer(node2) and node2 not in await _rows(st)


async def test_a_read_older_than_a_removal_is_not_written(
    world: tuple[Stores, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """読んだあと・書く前に外す向きが入ったら、古い読みで外した主語の行を戻さず、やり直す（世代）。"""
    st, n = world
    await _base_records(st, n)
    await _build(st)
    node = n["node"]
    assert _kind(await _rows(st), node) == "seenByPerson"
    gate, read_done = asyncio.Event(), asyncio.Event()
    real = st.mirror._verification_rows
    first = True

    async def stale_read(versions: dict[str, str], generation: str) -> Any:
        nonlocal first
        rows = await real(versions, generation)
        if first:
            first = False
            read_done.set()
            await gate.wait()  # 読んだあと・書く前で止める
        return rows

    monkeypatch.setattr(st.mirror, "_verification_rows", stale_read)
    st.mirror.schedule_verification(force=True)
    await asyncio.wait_for(read_done.wait(), WAIT_S)
    upd = f"DELETE WHERE {{ GRAPH <{substrate.ALIGNMENT_GRAPH}> {{ <{node}> ?p ?o }} }}"
    # 外す向きが頼む作り直しに助けられないよう、頼みは止める（世代の確認だけで守られる事を見る）
    monkeypatch.setattr(st.mirror, "schedule_verification", lambda **kw: None)
    await st.mirror.apply_removal(upd, [substrate.ALIGNMENT_GRAPH])  # 外す向きが、読みと書きの間に入る
    gate.set()
    await st.mirror.drain()
    assert node not in await _rows(st)  # 古い読み（線あり）が書かれていない
