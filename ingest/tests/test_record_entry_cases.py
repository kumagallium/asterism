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
        assert second == {"pending": 0, "settled": 0, "aborted": 0, "kept": 0, "undecidable": {}}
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


# ---------------------------------------------------------------------------
# 契約 §8 の例の残り（b）（c）（d）（e）。作り物の入口を record_store の札と宣言で作る


async def _place_by_sync(c: _Client, pair: rt.FactRef, a: str, b: str) -> None:
    """知識の同期（機械の札）が、確認済みの組の結び先の線を置き直す形。"""
    async with rs.machine_ticket(c, rt.ENTRY_KNOWLEDGE_SYNC) as t:
        with t.origin_as(rec.ORIGIN_MACHINE_ADDED):
            await cw.assert_alignment(c, a, b, REL, at=AT, ticket=t)
        t.note_resolution(pair, _line(a, b))


async def _person_removes_line(c: _Client, line: rt.FactRef, a: str, b: str) -> None:
    """つながりを人が消す: その線の事実への ``unconfirm`` ＋ 線を外す。"""
    async with rs.person_ticket(c, rec.ENTRY_MANUAL_LINE) as t:
        t.declare(
            rt.Declaration(
                verb=rec.VERB_UNCONFIRM,
                fact=line,
                at="2026-11-30T03:00:00+00:00",
                on="fact",
                kind=rec.KIND_DECIDED_BY_PERSON,
                basis=rec.BASIS_NO_SCREEN,
            )
        )
        await rs.begin(c, t)
        s, tt = cw.canonical_ends(REL, a, b)
        await cw.remove_alignment(c, s, tt, REL, ticket=t)


def test_b_a_line_the_person_removed_is_awaiting_sync_until_the_sync_places_it_again() -> None:
    c = _Client()
    pair, line = _pair("s1"), _line(A, B)

    async def go() -> dict[str, Any]:
        # 話の ✓ が線を置く（話の確かめ）
        async with rs.person_ticket(c, rec.ENTRY_CHAT, batch_key="sess:t1") as t:
            t.declare(_confirm(line))
            await rs.begin(c, t)
            await cw.assert_alignment(c, A, B, REL, at=AT, ticket=t)
        # 同じ線を知識でも確認（結び先は同じ線）
        async with rs.person_ticket(c, rec.ENTRY_KNOWLEDGE) as t:
            t.declare(_confirm(pair, at="2026-11-30T01:00:00+00:00"))
            await rs.begin(c, t)
            t.note_resolution(pair, line)
        # 人が線を消す（台帳では確認済みのまま）
        await _person_removes_line(c, line, A, B)
        mid = await _report(c)
        # 次の同期が置き直す
        await _place_by_sync(c, pair, A, B)
        return {"mid": mid, "after": await _report(c)}

    out = _run(go())
    r1 = out["mid"]["reports"]["R1"]
    assert r1["count"] == 1 and r1["by_cause"] == {"awaiting-sync": 1}
    assert r1["examples"][0]["fact"]["key"] == pair.key
    assert out["after"]["reports"]["R1"]["count"] == 0
    assert out["after"]["mismatches"]["X1"]["count"] == 0
    assert out["after"]["mismatches"]["X2"]["count"] == 0


def test_c_unconfirming_the_knowledge_that_placed_the_line_counts_the_chat_check_in_r1() -> (
    None
):
    """契約 §8 (c): 知識が置いた線に話の ✓ → 知識を取り消す → 線が消え、話の確かめが R1
    「別の入口の操作で外れた」。結んだ組の確かめが取り消されたので、結び先の線を候補から除かない。"""
    c = _Client()
    pair, line = _pair("s1"), _line(A, B)

    async def go() -> dict[str, Any]:
        await _confirm_pair_and_place(c, [pair], A, B)  # 知識が線を置く
        # 話の ✓ が、既にある線に根拠を足す（話の確かめ）
        async with rs.person_ticket(c, rec.ENTRY_CHAT, batch_key="sess:t1") as t:
            t.declare(_confirm(line, at="2026-11-30T01:00:00+00:00"))
            await rs.begin(c, t)
        # 知識を取り消す → 同期が線を外す
        pids = await rs.proposal_ids_of_fact(c, pair.id)
        async with rs.person_ticket(c, rec.ENTRY_KNOWLEDGE) as t:
            for pid in pids:
                t.declare(
                    rt.Declaration(
                        verb=rec.VERB_UNCONFIRM, fact=pair, at="2026-11-30T02:00:00+00:00",
                        proposal_id=pid,
                    )
                )  # fmt: skip
            await rs.begin(c, t)
            s, tt = cw.canonical_ends(REL, A, B)
            await cw.remove_alignment(c, s, tt, REL, ticket=t)
        return {"check": await _report(c), "line": await rs.fact_detail(c, line.id)}

    out = _run(go())
    assert out["line"]["axes"]["checked"] is True and out["line"]["axes"]["placed"] is False
    r1 = out["check"]["reports"]["R1"]
    assert r1["count"] == 1 and r1["by_cause"] == {"removed-by-other-entry": 1}
    assert out["check"]["mismatches"]["X1"]["count"] == 0
    assert out["check"]["mismatches"]["X2"]["count"] == 0


def test_d_reverting_the_first_turn_after_the_session_with_the_evidence_turn_was_deleted() -> None:
    c = _Client()
    line = _line(A, B)

    async def go() -> dict[str, Any]:
        # 最初の手番が線を置く
        async with rs.person_ticket(c, rec.ENTRY_CHAT, batch_key="sess:t1") as t:
            t.declare(_confirm(line))
            await rs.begin(c, t)
            await cw.assert_alignment(c, A, B, REL, at=AT, ticket=t)
        # 2 番目の手番が根拠を足す（この手番の話はあとで消える。確かめは残る）
        async with rs.person_ticket(c, rec.ENTRY_CHAT, batch_key="sess:t2") as t:
            t.declare(
                _confirm(
                    line, at="2026-11-30T01:00:00+00:00", evidence=("https://example.org/sent/1",)
                )
            )
            await rs.begin(c, t)
        # 話を消したので、最初の手番の取り消しは、支える手番を見つけられず線を外す
        pids = await rs.confirmed_proposals_in_batch_key(c, "sess:t1")
        async with rs.person_ticket(c, rec.ENTRY_CHAT, batch_key="sess:t1") as t:
            for pid in pids:
                t.declare(
                    rt.Declaration(
                        verb=rec.VERB_UNCONFIRM, fact=None, at="2026-11-30T02:00:00+00:00",
                        proposal_id=pid, kind=rec.KIND_DECIDED_BY_PERSON,
                        basis=rec.BASIS_NO_FINGERPRINT, intent=rt.INTENT_REMOVE,
                    )
                )  # fmt: skip
            await rs.begin(c, t)
            s, tt = cw.canonical_ends(REL, A, B)
            await cw.remove_alignment(c, s, tt, REL, ticket=t)
        return await _report(c)

    rep = _run(go())
    r1 = rep["reports"]["R1"]
    assert r1["count"] == 1 and r1["by_cause"] == {"removed-by-other-entry": 1}
    assert r1["examples"][0]["fact"]["key"] == line.key
    assert rep["mismatches"]["X1"]["count"] == 0 and rep["mismatches"]["X2"]["count"] == 0


def test_e_a_line_a_turn_before_the_records_supports_stays_and_is_reported_as_pre_model() -> None:
    c = _Client()
    line = _line(A, B)

    async def go() -> dict[str, Any]:
        # この PR より前から在る線（記録の前に置かれた物）
        async with rs.machine_ticket(c, rec.ENTRY_SCRIPT) as t:
            await cw.assert_alignment(c, A, B, REL, at=AT, ticket=t)
        await rs.first_copy(c)
        # あとの手番が、その線に根拠を足す → その手番を取り消す（前の手番が支えるので線は残る）
        async with rs.person_ticket(c, rec.ENTRY_CHAT, batch_key="sess:t2") as t:
            t.declare(_confirm(line, at="2026-11-30T01:00:00+00:00"))
            await rs.begin(c, t)
        pids = await rs.confirmed_proposals_in_batch_key(c, "sess:t2")
        async with rs.person_ticket(c, rec.ENTRY_CHAT, batch_key="sess:t2") as t:
            for pid in pids:
                t.declare(
                    rt.Declaration(
                        verb=rec.VERB_UNCONFIRM, fact=None, at="2026-11-30T02:00:00+00:00",
                        proposal_id=pid, kind=rec.KIND_DECIDED_BY_PERSON,
                        basis=rec.BASIS_NO_FINGERPRINT, intent=rt.INTENT_MOVE,
                    )
                )  # fmt: skip
            await rs.begin(c, t)  # 線は外さない（来歴だけ引き継ぐ）
        return await _report(c)

    rep = _run(go())
    assert rep["reports"]["R1"]["count"] == 0
    r2 = rep["reports"]["R2"]
    assert r2["by_kind"]["line"] == {"pre-model": 1}
    assert rep["mismatches"]["X1"]["count"] == 0 and rep["mismatches"]["X2"]["count"] == 0


# ---------------------------------------------------------------------------
# begin を札ごとに複数回・取りやめ・取り下げの片づけ


def test_begin_can_be_called_twice_and_discard_removes_only_the_named_ones() -> None:
    c = _Client()
    f1, f2 = _line(A, B), _line(A, C)

    async def go() -> dict[str, Any]:
        async with rs.person_ticket(c, rec.ENTRY_PAPER, batch_key="b") as t:
            t.declare(_confirm(f1))
            await rs.begin(c, t)
            first = list(t.written_confirmations)
            t.declare(_confirm(f2, at="2026-11-30T01:00:00+00:00"))
            await rs.begin(c, t)
            await rs.begin(c, t)  # 書いた物は重ねない
            assert len(t.written_confirmations) == 2 and t.written_confirmations[0] == first[0]
            await rs.discard_written(c, t, first)  # 1 つ目だけ取りやめる
            await cw.assert_alignment(c, A, C, REL, at=AT, ticket=t)
        return {"rows": await rs.list_confirmations(c), "check": await _report(c)}

    out = _run(go())
    assert [r["fact"]["id"] for r in out["rows"]] == [f2.id]
    assert out["rows"][0]["state"] == "settled"
    assert out["check"]["mismatches"]["X2"]["count"] == 0


def test_the_sweep_tells_a_retract_the_rebuild_put_back_from_one_that_never_happened() -> None:
    c = _Client()
    fact = rt.design_fact("ds", "https://example.org/g/ds/v1")

    async def go() -> dict[str, str]:
        # 取り下げが meta.json だけ落ちた形: 書きかけ・旗は外れ（removed）→ 立て直しが戻した
        async with rs.person_ticket(c, rec.ENTRY_TABLE, batch_key="r") as t:
            t.declare(
                rt.Declaration(
                    verb=rec.VERB_RETRACT, fact=fact, at="2026-11-30T05:00:00+00:00", on="fact",
                    kind=rec.KIND_DECIDED_BY_PERSON, basis=rec.BASIS_NO_SCREEN,
                )
            )  # fmt: skip
            await rs.begin(c, t)
            t.leave_pending = True
        items = await rs.pending_details(c)
        assert len(items) == 1
        out: dict[str, str] = {}
        # 履歴: 取り下げのあと「外れた」→「置かれた」
        for outcome, at in ((rec.REMOVED, "2026-11-30T05:00:01+00:00"),
                            (rec.PLACED, "2026-11-30T06:00:00+00:00")):  # fmt: skip
            p = rs._placement_triples(fact, outcome, at, by="x", reason="", origin="observed")
            body = f"{rs._fact_triples(fact)} {p[1]}"
            await c.sparql_update(f"INSERT DATA {{ GRAPH <{rec.RECORDS_GRAPH}> {{ {body} }} }}")
        out["rebuilt"] = str(await rs._rebuilt_after(c, fact.id, items[0].at))
        # 「外れた」の履歴が無ければ（取り下げは起きなかった）立て直しの結果ではない
        out["never"] = str(await rs._rebuilt_after(c, fact.id, "2026-11-30T07:00:00+00:00"))
        return out

    got = _run(go())
    assert got == {"rebuilt": "True", "never": "False"}


# ---------------------------------------------------------------------------
# R1: 結んだ組が今も確かめで効いている線だけを、線として数えない（反証 3）


async def _chat_check_on_line(c: _Client, line: rt.FactRef) -> None:
    async with rs.person_ticket(c, rec.ENTRY_CHAT, batch_key="sess:t1") as t:
        t.declare(_confirm(line, at="2026-11-30T01:00:00+00:00"))
        await rs.begin(c, t)


async def _drop_line(c: _Client) -> None:
    async with rs.machine_ticket(c, rt.ENTRY_KNOWLEDGE_SYNC) as t:
        s, tt = cw.canonical_ends(REL, A, B)
        await cw.remove_alignment(c, s, tt, REL, ticket=t)


def test_r1_counts_the_chat_check_when_the_pair_was_denied() -> None:
    """組への「違う」: 組の確かめが効かなくなるので、結び先の線の話の確かめを R1 に数える。"""
    c = _Client()
    pair, line = _pair("s1"), _line(A, B)

    async def go() -> dict[str, Any]:
        await _confirm_pair_and_place(c, [pair], A, B)
        await _chat_check_on_line(c, line)
        async with rs.person_ticket(c, rec.ENTRY_KNOWLEDGE) as t:
            t.declare(
                rt.Declaration(
                    verb=rec.VERB_DENY, fact=pair, at="2026-11-30T02:00:00+00:00", on="fact"
                )
            )
            await rs.begin(c, t)
        await _drop_line(c)
        return await _report(c)

    r1 = _run(go())["reports"]["R1"]
    assert r1["count"] == 1 and r1["by_cause"] == {"removed-by-other-entry": 1}


def test_r1_counts_both_when_the_import_was_removed_but_the_chat_also_checked_the_line() -> None:
    """取り込み元を外した（組の確かめは残り、線が外れた）。話も確かめた線は、組とは別に数える。"""
    c = _Client()
    pair, line = _pair("s1"), _line(A, B)

    async def go() -> dict[str, Any]:
        await _confirm_pair_and_place(c, [pair], A, B)
        await _chat_check_on_line(c, line)
        await _drop_line(c)
        return await _report(c)

    r1 = _run(go())["reports"]["R1"]
    assert r1["count"] == 2
    assert r1["by_cause"] == {"awaiting-sync": 1, "removed-by-other-entry": 1}


def test_r1_does_not_double_count_a_line_checked_only_through_its_pair() -> None:
    c = _Client()
    pair = _pair("s1")

    async def go() -> dict[str, Any]:
        await _confirm_pair_and_place(c, [pair], A, B)
        await _drop_line(c)
        return await _report(c)

    r1 = _run(go())["reports"]["R1"]
    assert r1["count"] == 1 and r1["by_cause"] == {"awaiting-sync": 1}


# ---------------------------------------------------------------------------
# X4: 人の操作の札が置いたのに、確かめの宣言が無い事実（反証 5・15）


def test_x4_counts_a_line_a_person_ticket_placed_without_declaring() -> None:
    c = _Client()

    async def go() -> dict[str, Any]:
        await rs.first_copy(c)  # 最初の写しが済んだあと（T0 より後の置いた物だけを見る）
        async with rs.person_ticket(c, rec.ENTRY_SUGGESTED_LINES) as t:
            await cw.assert_alignment(c, A, B, REL, at=AT, ticket=t)  # 宣言しない
        return await _report(c)

    out = _run(go())
    x4 = out["mismatches"]["X4"]
    assert x4["count"] == 1 and x4["by_origin"]["undeclared"] == 1
    assert rec.ENTRY_SUGGESTED_LINES in x4["watches"]
    assert out["ok_so_far"] is False
    assert "covers" in out["mismatches"]["X3"]


def test_x4_is_zero_when_the_ticket_declares() -> None:
    c = _Client()

    async def go() -> dict[str, Any]:
        await rs.first_copy(c)  # 最初の写しが済んだあと（T0 より後の置いた物だけを見る）
        async with rs.person_ticket(c, rec.ENTRY_SUGGESTED_LINES) as t:
            t.declare(_confirm(_line(A, B)))
            await rs.begin(c, t)
            await cw.assert_alignment(c, A, B, REL, at=AT, ticket=t)
        return await _report(c)

    assert _run(go())["mismatches"]["X4"]["count"] == 0


def test_an_aborted_ticket_marks_the_placed_line_as_aborted_and_x4_counts_it() -> None:
    """②が途中で失敗し、確かめは取りやめたが物は置かれた: ``declared`` でなく ``aborted``。"""
    c = _Client()

    async def go() -> dict[str, Any]:
        await rs.first_copy(c)  # 最初の写しが済んだあと（T0 より後の置いた物だけを見る）
        with pytest.raises(RuntimeError):
            async with rs.person_ticket(c, rec.ENTRY_SUGGESTED_LINES) as t:
                t.declare(_confirm(_line(A, B)))
                await rs.begin(c, t)
                await cw.assert_alignment(c, A, B, REL, at=AT, ticket=t)
                raise RuntimeError("boom")
        return await _report(c)

    out = _run(go())
    r2 = out["reports"]["R2"]["by_kind"]["line"]
    assert r2.get("aborted") == 1 and "declared" not in r2
    assert out["mismatches"]["X4"]["count"] == 1
    assert out["mismatches"]["X4"]["by_origin"]["aborted"] == 1
