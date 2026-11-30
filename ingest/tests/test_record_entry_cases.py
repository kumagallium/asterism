"""契約 §8 の例のうち、確かめを書く入口（知識・話）の分: (a)(g)(i)(j) と、①②③の失敗。

ストアは本物の ``pyoxigraph.Store``。入口の道は ``record_store`` の札と宣言で作る
（HTTP を通した検査は ``api/tests/test_records_entries.py``）。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from asterism import crosswalk_runtime as cw
from asterism import record_store as rs
from asterism import record_ticket as rt
from asterism import records as rec

pyoxigraph = pytest.importorskip("pyoxigraph")

AT = "2026-11-30T00:00:00+00:00"
A, B, C = "https://example.org/a", "https://example.org/b", "https://example.org/c"
REL = "equivalentClass"


class _Client:
    def __init__(self) -> None:
        self.store = pyoxigraph.Store()
        self.fail_on: str = ""  # この文字列を含む更新を落とす

    async def sparql_update(self, update: str) -> None:
        if self.fail_on and self.fail_on in update:
            raise RuntimeError("update lost")
        self.store.update(update)

    async def sparql_select(self, query: str) -> dict:
        result = self.store.query(query, use_default_graph_as_union=True)
        if isinstance(result, bool):
            return {"boolean": result}
        names = [v.value for v in result.variables]
        out = []
        for solution in result:
            row: dict[str, Any] = {}
            for n in names:
                t = solution[n]
                if t is None:
                    continue
                kind = "uri" if isinstance(t, pyoxigraph.NamedNode) else "literal"
                row[n] = {"type": kind, "value": t.value}
            out.append(row)
        return {"results": {"bindings": out}}

    async def sparql_ask(self, query: str) -> bool:
        return bool((await self.sparql_select(query)).get("boolean"))


def _line(a: str, b: str) -> rt.FactRef:
    s, t = cw.canonical_ends(REL, a, b)
    return rt.line_fact(s, REL, t)


def _pair(source: str, key: str = "a|b") -> rt.FactRef:
    return rt.ledger_pair_fact(source, key, REL)


def _confirm(fact: rt.FactRef, at: str = AT, **kw: Any) -> rt.Declaration:
    return rt.Declaration(
        verb=rec.VERB_CONFIRM,
        fact=fact,
        at=at,
        says="relation",
        proposer=(rec.AGENT_AI, "m"),
        **kw,
    )


async def _confirm_pair_and_place(c: _Client, pairs: list[rt.FactRef], a: str, b: str) -> None:
    """知識の確認の作り物: 組を確認し、結び先の線を置く（同期が置く形）。"""
    async with rs.person_ticket(c, rec.ENTRY_KNOWLEDGE) as t:
        for p in pairs:
            t.declare(_confirm(p))
        await rs.begin(c, t)
        with t.origin_as(rec.ORIGIN_MACHINE_ADDED):
            await cw.assert_alignment(c, a, b, REL, at=AT, ticket=t)
        for p in pairs:
            t.note_resolution(p, _line(a, b))


async def _report(c: _Client) -> dict[str, Any]:
    return await rs.check(c)


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def test_a_cycle_refused_by_the_sync_is_counted_in_r1_as_refused() -> None:
    c = _Client()
    pair = _pair("src")

    async def go() -> dict[str, Any]:
        async with rs.person_ticket(c, rec.ENTRY_KNOWLEDGE) as t:
            t.declare(_confirm(pair))
            await rs.begin(c, t)
            t.note_refused(pair, "cycle")  # 同期が「輪になる」と断った
        return await _report(c)

    rep = _run(go())
    r1 = rep["reports"]["R1"]
    assert r1["count"] == 1 and r1["by_cause"] == {"refused": 1}
    assert r1["examples"][0]["cause"] == "refused:cycle"
    assert rep["mismatches"]["X1"]["count"] == 0 and rep["mismatches"]["X2"]["count"] == 0


def test_g_two_sources_one_line_one_unreadable_ledger_the_other_unconfirm() -> None:
    c = _Client()
    p1, p2 = _pair("s1"), _pair("s2")

    async def go() -> dict[str, Any]:
        await _confirm_pair_and_place(c, [p1, p2], A, B)
        # s1 を取り消す。s2 の台帳は読めないので、同期は線を外してしまう（今の動き）
        pids = await rs.proposal_ids_of_fact(c, p1.id)
        async with rs.person_ticket(c, rec.ENTRY_KNOWLEDGE) as t:
            for pid in pids:
                t.declare(
                    rt.Declaration(
                        verb=rec.VERB_UNCONFIRM, fact=p1, at="2026-11-30T01:00:00+00:00",
                        proposal_id=pid,
                    )
                )  # fmt: skip
            await rs.begin(c, t)
            s, tt = cw.canonical_ends(REL, A, B)
            await cw.remove_alignment(c, s, tt, REL, ticket=t)
        return await _report(c)

    rep = _run(go())
    r1 = rep["reports"]["R1"]
    assert r1["count"] == 1
    assert r1["examples"][0]["fact"]["key"] == p2.key  # 読めない側の組
    assert r1["by_cause"] == {"awaiting-sync": 1}
    assert rep["mismatches"]["X1"]["count"] == 0


def test_i_deny_on_the_pair_leaves_the_line_checked_by_the_chat_proposal() -> None:
    c = _Client()
    pair, line = _pair("s1"), _line(A, B)

    async def go() -> dict[str, Any]:
        # 話が置いた線（話の確かめ）
        async with rs.person_ticket(c, rec.ENTRY_CHAT, batch_key="sess:t1") as t:
            t.declare(_confirm(line))
            await rs.begin(c, t)
            await cw.assert_alignment(c, A, B, REL, at=AT, ticket=t)
        # 知識でも確認（結び先は同じ線）
        async with rs.person_ticket(c, rec.ENTRY_KNOWLEDGE) as t:
            t.declare(_confirm(pair, at="2026-11-30T01:00:00+00:00"))
            await rs.begin(c, t)
            t.note_resolution(pair, line)
        # 知識で「違う」
        async with rs.person_ticket(c, rec.ENTRY_KNOWLEDGE) as t:
            t.declare(
                rt.Declaration(
                    verb=rec.VERB_DENY, fact=pair, at="2026-11-30T02:00:00+00:00", on="fact"
                )
            )
            await rs.begin(c, t)
        return {
            "line": await rs.fact_detail(c, line.id),
            "pair": await rs.fact_detail(c, pair.id),
            "check": await _report(c),
        }

    out = _run(go())
    assert out["line"]["axes"]["checked"] is True and out["line"]["axes"]["placed"] is True
    assert out["pair"]["axes"]["denied"] is True and out["pair"]["axes"]["checked"] is False
    assert out["check"]["mismatches"]["X1"]["count"] == 0
    assert out["check"]["reports"]["R1"]["count"] == 0


def test_j_two_concurrent_operations_one_fails_midway_makes_no_false_confirmation() -> None:
    c = _Client()
    fa, fb = _line(A, B), _line(A, C)

    async def ok() -> None:
        async with rs.person_ticket(c, rec.ENTRY_KNOWLEDGE, batch_key="ok") as t:
            t.declare(_confirm(fa))
            await rs.begin(c, t)
            await asyncio.sleep(0)
            await cw.assert_alignment(c, A, B, REL, at=AT, ticket=t)

    async def bad() -> None:
        async with rs.person_ticket(c, rec.ENTRY_CHAT, batch_key="bad") as t:
            t.declare(_confirm(fb))
            await rs.begin(c, t)
            await asyncio.sleep(0)
            await cw.assert_alignment(c, A, C, REL, at=AT, ticket=t)
            raise RuntimeError("fails after the line was written")

    async def go() -> dict[str, Any]:
        res = await asyncio.gather(ok(), bad(), return_exceptions=True)
        assert res[0] is None and isinstance(res[1], RuntimeError)
        return {"rows": await rs.list_confirmations(c), "check": await _report(c)}

    out = _run(go())
    assert [r["fact"]["id"] for r in out["rows"]] == [fa.id]  # 失敗した側の確かめは残らない
    assert out["check"]["mismatches"]["X1"]["count"] == 0
    assert out["check"]["mismatches"]["X2"]["count"] == 0


def test_first_write_failure_fails_the_operation_and_a_middle_failure_removes_it() -> None:
    c = _Client()
    fa = _line(A, B)

    async def go() -> None:
        c.fail_on = rec.RECORDS_GRAPH
        with pytest.raises(RuntimeError):
            async with rs.person_ticket(c, rec.ENTRY_KNOWLEDGE) as t:
                t.declare(_confirm(fa))
                await rs.begin(c, t)  # ①が落ちる
        c.fail_on = ""
        assert await rs.list_confirmations(c) == []
        with pytest.raises(ValueError):
            async with rs.person_ticket(c, rec.ENTRY_KNOWLEDGE) as t:
                t.declare(_confirm(fa))
                await rs.begin(c, t)
                assert [r["state"] for r in await rs.list_confirmations(c)] == ["pending"]
                raise ValueError("②の途中で落ちる")
        assert await rs.list_confirmations(c) == []  # ①が消えた
        assert (await _report(c))["mismatches"]["X2"]["count"] == 0

    _run(go())


def test_third_step_failure_keeps_the_operation_and_the_sweep_settles_it() -> None:
    c = _Client()
    fa = _line(A, B)

    async def sweeper(client: Any, items: list[rs.PendingItem]) -> dict[str, str]:
        return {
            it.id: rs.SWEEP_SETTLE
            if it.fact is not None and it.fact.id in await rs.read_store_facts(client, "lines")
            else rs.SWEEP_ABORT
            for it in items
        }

    async def go() -> None:
        async with rs.person_ticket(c, rec.ENTRY_KNOWLEDGE) as t:
            t.declare(_confirm(fa))
            await rs.begin(c, t)
            await cw.assert_alignment(c, A, B, REL, at=AT, ticket=t)
            c.fail_on = "settled"  # ③（閉じる更新）だけ落とす
        c.fail_on = ""
        assert [r["state"] for r in await rs.list_confirmations(c)] == ["pending"]
        first = await rs.sweep_pending(c, {rec.ENTRY_KNOWLEDGE: sweeper})
        assert first["settled"] == 1
        second = await rs.sweep_pending(c, {rec.ENTRY_KNOWLEDGE: sweeper})
        assert second == {"pending": 0, "settled": 0, "aborted": 0, "kept": 0}
        await rs.sync_placements(c)
        rep = await _report(c)
        assert rep["mismatches"]["X1"]["count"] == 0 and rep["mismatches"]["X2"]["count"] == 0

    _run(go())


def test_a_sweep_with_no_rule_for_the_entry_leaves_it_pending() -> None:
    c = _Client()

    async def go() -> None:
        async with rs.person_ticket(c, rec.ENTRY_KNOWLEDGE) as t:
            t.declare(_confirm(_line(A, B)))
            await rs.begin(c, t)
            t.leave_pending = True
        out = await rs.sweep_pending(c, {})
        assert out["kept"] == 1 and out["settled"] == 0 and out["aborted"] == 0
        assert await rs.pending_confirmations(c)

    _run(go())


def test_decided_by_person_needs_a_basis() -> None:
    t = rt.RecordTicket(kind=rt.TICKET_PERSON, entry=rec.ENTRY_KNOWLEDGE, confirmer=("person", "x"))
    f = _line(A, B)
    with pytest.raises(ValueError):
        t.declare(_confirm(f, kind=rec.KIND_DECIDED_BY_PERSON))
    with pytest.raises(ValueError):
        t.declare(_confirm(f, basis=rec.BASIS_NO_SCREEN))
    t.declare(_confirm(f, kind=rec.KIND_DECIDED_BY_PERSON, basis=rec.BASIS_NO_SCREEN))
