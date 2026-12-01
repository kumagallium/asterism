"""2 回目の反証（条件付き合格・中 4・軽い 6）で出た指摘の直し。HTTP の実際の道を通して確かめる。

契約: ``ui-redesign-2026-10-19/contracts/prP0-step2-contract.md`` §3・§4・§6・§13・§14。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from asterism import records
from fastapi.testclient import TestClient

from tests.test_chat_attach import _app, _Stub
from tests.test_crosswalk_api import _AUTH
from tests.test_records_entries_rest import _check, _recs
from tests.test_records_review_fixes import (
    _chat_two_turns,
    _followup_turn,
    _line_rows,
    _suggestion_rows,
)


def _no_close(monkeypatch: Any) -> None:
    """③を落とす作り物（札は書きかけのまま閉じない。落ちたプロセスと同じく、開いた札の台帳から外す）。"""
    from asterism import record_store
    from asterism import record_ticket as rt

    async def noclose(client: Any, ticket: Any, *, ok: bool) -> None:
        ticket.closed = True
        rt.unregister(ticket)

    monkeypatch.setattr(record_store, "_close", noclose)


def _confirm(client: TestClient, sid: str, turn: dict, **body: Any) -> Any:
    r = client.post(f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm", json=body)
    assert r.status_code == 200, r.text
    return r


def _remove_line(client: TestClient, parts: list[str]) -> None:
    s, t, rel = parts
    r = client.post(
        "/api/crosswalk/align", json={"source": s, "target": t, "relation": rel, "remove": True}
    )
    assert r.status_code == 200, r.text


# ---------------------------------------------------------------------------
# N1. 確定済みの線を人が手で消し、同じテーマで次の ✓ をしても、確かめが付く


def test_n1_a_seed_line_removed_by_hand_and_replaced_by_the_next_check_is_declared(
    tmp_path: Path,
) -> None:
    client, sid, t2, _aux = _chat_two_turns(tmp_path)  # ✓ 済みのテーマに、続きの提案 t2
    with client:
        assert _check(client)["mismatches"]["X4"]["count"] == 0
        first = next(x for x in _line_rows(client) if x["state"] == "settled")
        _remove_line(client, first["fact"]["parts"])
        _confirm(client, sid, t2)
        rep = _check(client)
        assert rep["mismatches"]["X4"]["count"] == 0, rep["mismatches"]["X4"]
        assert rep["mismatches"]["X1"]["count"] == 0 and rep["mismatches"]["X2"]["count"] == 0
        mine = [
            x
            for x in _line_rows(client)
            if x["fact"]["parts"] == first["fact"]["parts"] and x["batch"]["key"] == t2["batch"]
        ]
        # 種の行（別の手番の ✓ で一緒に確定）として、その線に確かめがある
        assert len(mine) == 1 and mine[0]["state"] == "settled"
        assert mine[0]["kind"] == records.KIND_DECIDED_BY_PERSON
        assert mine[0]["basis"] == records.BASIS_SWEPT_BY_OTHER_TURN


def test_n1_a_seed_line_that_is_still_in_the_store_is_not_declared_again(tmp_path: Path) -> None:
    client, sid, t2, _aux = _chat_two_turns(tmp_path)
    with client:
        before = {str(x["fact"]["parts"]) for x in _line_rows(client)}
        _confirm(client, sid, t2)
        again = [
            x
            for x in _line_rows(client)
            if x["batch"]["key"] == t2["batch"] and str(x["fact"]["parts"]) in before
        ]
        assert again == []  # 線が今も在る種の行は、確かめを重ねない


def test_n1_a_row_checked_one_by_one_then_removed_is_declared_by_its_sentence_position(
    tmp_path: Path,
) -> None:
    from tests.test_records_entries import _one_row_confirm

    client, sid, turn, only = _one_row_confirm(tmp_path)
    with client:
        _confirm(client, sid, turn, only=only)
        one = [x for x in _line_rows(client) if x["batch"]["key"] == turn["batch"]]
        assert len(one) == 1
        _remove_line(client, one[0]["fact"]["parts"])
        _confirm(client, sid, turn)  # そのあと返事全体の ✓
        rows = [
            x
            for x in _line_rows(client)
            if x["batch"]["key"] == turn["batch"] and x["fact"]["parts"] == one[0]["fact"]["parts"]
        ]
        assert len(rows) == 2 and all(x["state"] == "settled" for x in rows)
        # 文の位置で分ける（先頭 6 件に入る行は見て確かめた）
        assert {x["kind"] for x in rows} <= {
            records.KIND_SEEN_BY_PERSON,
            records.KIND_DECIDED_BY_PERSON,
        }
        assert _check(client)["mismatches"]["X4"]["count"] == 0


# ---------------------------------------------------------------------------
# N2. 結べそうな線の手番を「戻す」と、取り消しの確かめを書く


def test_n2_reverting_a_confirmed_suggestion_turn_writes_the_unconfirm(tmp_path: Path) -> None:
    app, _ = _app(tmp_path, _Stub())
    with TestClient(app, headers=_AUTH) as client:
        sid, follow = _followup_turn(client, tmp_path)
        _confirm(client, sid, follow)
        assert _suggestion_rows(client)
        r = client.post(f"/api/chat/sessions/{sid}/turns/{follow['id']}/revert")
        assert r.status_code == 200, r.text
        words = [x for x in _recs(client) if x["verb"] == records.VERB_UNCONFIRM]
        assert words and all(x["state"] == "settled" for x in words)
        rep = _check(client)
        assert rep["reports"]["R1"]["count"] == 0, rep["reports"]["R1"]
        assert rep["mismatches"]["X1"]["count"] == 0 and rep["mismatches"]["X2"]["count"] == 0


# ---------------------------------------------------------------------------
# L3. ✓ の①の中で、線がストアに在るかの読みは行の数で増えない


def _reads_in_step_one(tmp_path: Path, rows: int, monkeypatch: Any) -> tuple[int, int]:
    from asterism_api import chat_turns
    from tests.test_chat_api import _say
    from tests.test_chat_attach import _new
    from tests.test_records_review_fixes import _chain_reply
    from tests.test_themes_api import _LLM, KEY, Q_LOWER
    from tests.test_themes_api import _app as theme_app

    app, _ = theme_app(tmp_path, _LLM(_chain_reply(rows)))
    count = {"n": 0}
    real_declare = chat_turns._declare_only

    async def counting(client: Any, *a: Any, **k: Any) -> None:
        real = client.sparql_select

        async def wrapped(query: str, *aa: Any, **kk: Any) -> Any:
            count["n"] += 1
            return await real(query, *aa, **kk)

        client.sparql_select = wrapped
        try:
            return await real_declare(client, *a, **k)
        finally:
            client.sparql_select = real

    monkeypatch.setattr(chat_turns, "_declare_only", counting)
    with TestClient(app, headers={**_AUTH, **KEY}) as client:
        sid = _new(client)
        turn = _say(client, sid, Q_LOWER)["turn"]
        r = client.post(f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm", json={})
        assert r.status_code == 200 and r.json()["commit"] is not None, r.text
        got = [x for x in _recs(client, entry="chat") if x["fact"]["kind"] == "line"]
        return count["n"], len(got)


def test_l3_step_one_asks_the_store_the_same_number_of_times_for_3_and_20_rows(
    tmp_path: Path, monkeypatch: Any
) -> None:
    few, n_few = _reads_in_step_one(tmp_path / "a", 3, monkeypatch)
    many, n_many = _reads_in_step_one(tmp_path / "b", 20, monkeypatch)
    assert n_few == 3 and n_many == 20
    assert few == many, (few, many)


# ---------------------------------------------------------------------------
# N3. 「引っ込める」を書く入口


def test_n3_reverting_an_unconfirmed_reply_writes_a_withdraw(tmp_path: Path) -> None:
    from tests.test_chat_api import _say
    from tests.test_chat_attach import _new
    from tests.test_chat_scope import Q_LOWER
    from tests.test_records_entries import _chat_env

    client, _ = _chat_env(tmp_path)
    with client:
        sid = _new(client)
        turn = _say(client, sid, Q_LOWER)["turn"]
        n_ops = len(turn["reply"]["ops"])
        placed_before = client.get("/api/records/placements", params={"limit": 1000}).json()["rows"]
        r = client.post(f"/api/chat/sessions/{sid}/turns/{turn['id']}/revert")
        assert r.status_code == 200, r.text
        rows = [x for x in _recs(client) if x["verb"] == records.VERB_WITHDRAW]
        assert len(rows) == 1
        w = rows[0]
        assert w["state"] == "settled" and w["kind"] == records.KIND_DECIDED_BY_PERSON
        assert w["basis"] == records.BASIS_NO_FINGERPRINT
        assert w["count"] == n_ops and w["batch"]["entry"] == "chat"
        # ストアには触らない: 置いた記録は増えない
        after = client.get("/api/records/placements", params={"limit": 1000}).json()["rows"]
        assert len(after) == len(placed_before)
        rep = _check(client)
        assert rep["mismatches"]["X1"]["count"] == 0 and rep["mismatches"]["X2"]["count"] == 0


def test_n3_a_withdraw_left_pending_is_removed_when_the_turn_is_not_reverted_and_settled_when_it_is(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import asyncio

    from asterism import record_store

    from asterism_api import chat_turns
    from tests.test_chat_api import _say
    from tests.test_chat_attach import _new
    from tests.test_chat_scope import Q_LOWER
    from tests.test_records_entries import _chat_env

    client, _ = _chat_env(tmp_path)
    with client:
        app = client.app
        sid = _new(client)
        t1 = _say(client, sid, Q_LOWER)["turn"]
        url = f"/api/chat/sessions/{sid}/turns/{t1['id']}/revert"

        def withdraws() -> list[dict]:
            return [x for x in _recs(client) if x["verb"] == records.VERB_WITHDRAW]

        def sweep() -> dict:
            return asyncio.run(
                record_store.sweep_pending(app.state.client, app.state.record_sweepers)
            )

        # ①のあとで落とす（手番は戻っていない）→ 片づけが消す
        _no_close(monkeypatch)

        def boom(*a: Any, **k: Any) -> Any:
            raise RuntimeError("revert failed")

        monkeypatch.setattr(chat_turns, "revert", boom)
        with pytest.raises(RuntimeError):
            client.post(url)
        monkeypatch.undo()
        assert [x["state"] for x in withdraws()] == ["pending"]
        out = sweep()
        assert out["aborted"] == 1 and out["settled"] == 0, out
        assert withdraws() == []
        # ③だけ落とす（手番は戻った）→ 片づけが閉じる
        _no_close(monkeypatch)
        assert client.post(url).status_code == 200
        monkeypatch.undo()
        assert [x["state"] for x in withdraws()] == ["pending"]
        out = sweep()
        assert out["settled"] == 1 and out["aborted"] == 0, out
        assert [x["state"] for x in withdraws()] == ["settled"]


def test_n3_removing_an_import_writes_a_withdraw_and_a_retract_under_the_persons_ticket(
    tmp_path: Path,
) -> None:
    from tests.test_records_entries import _ready, _review, _rows

    _env, client = _ready(tmp_path)
    with client:
        keys = [k for k, v in _rows(client).items() if v["state"] == "relation"]
        assert keys
        assert _review(client, "confirm", keys[:1]).status_code == 200
        r = client.delete("/api/knowledge-imports/lab")
        assert r.status_code == 200, r.text
        removed = r.json()["removed"]
        rows = [x for x in _recs(client) if x["batch"] and x["batch"]["entry"] == "knowledge"]
        w = [x for x in rows if x["verb"] == records.VERB_WITHDRAW]
        assert len(w) == 1 and w[0]["state"] == "settled"
        assert w[0]["kind"] == records.KIND_DECIDED_BY_PERSON
        assert w[0]["basis"] == records.BASIS_NO_FINGERPRINT
        assert w[0]["count"] == removed["relations"] > 0
        assert w[0]["batch"]["key"] == "lab" and w[0]["who"]["kind"] == "person"
        d = [x for x in rows if x["fact"] and x["fact"]["kind"] == "design"]
        assert len(d) == 1 and d[0]["verb"] == records.VERB_RETRACT
        assert d[0]["kind"] == records.KIND_DECIDED_BY_PERSON
        assert d[0]["basis"] == records.BASIS_NO_FINGERPRINT and d[0]["state"] == "settled"
        rep = _check(client)
        for x in ("X1", "X2", "X4"):
            assert rep["mismatches"][x]["count"] == 0, (x, rep["mismatches"][x])


def test_n3_a_failing_withdraw_declaration_fails_the_removal_and_leaves_the_ledger(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from asterism import record_store

    from tests.test_records_entries import _ready, _rows

    _env, client = _ready(tmp_path)
    with client:
        before = len([k for k, v in _rows(client).items() if v["state"] == "relation"])

        async def boom(*a: Any, **k: Any) -> None:
            raise OSError("records down")

        monkeypatch.setattr(record_store, "begin", boom)
        r = client.delete("/api/knowledge-imports/lab")
        monkeypatch.undo()
        assert r.status_code == 503, r.text
        assert len([k for k, v in _rows(client).items() if v["state"] == "relation"]) == before


# ---------------------------------------------------------------------------
# N4. 片づけは「在るか」だけで閉じない（役割の札・目録の「直す」）


def _sweep(app: Any) -> dict:
    import asyncio

    from asterism import record_store

    return asyncio.run(record_store.sweep_pending(app.state.client, app.state.record_sweepers))


def _role_app(tmp_path: Path):
    from tests.test_upper_questions import _app, _mint

    app, _ = _app(tmp_path)
    return app, _mint


def test_n4_role_set_crashing_after_the_first_write_is_removed_by_the_sweep(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from asterism import shared_vocab

    app, mint = _role_app(tmp_path)
    with TestClient(app, headers=_AUTH, raise_server_exceptions=False) as client:
        mint(client, "specimen")
        _no_close(monkeypatch)

        async def crash(*a: Any, **k: Any) -> None:
            raise RuntimeError("crash")

        monkeypatch.setattr(shared_vocab, "set_term_role", crash)
        client.put("/api/vocab/terms/specimen/role", json={"role": "material"})
        monkeypatch.undo()
        pend = [x for x in _recs(client, entry="vocab") if x["state"] == "pending"]
        assert len(pend) == 1 and pend[0]["proposal"] is not None
        out = _sweep(app)  # 用語は在るが、役割は変わっていない
        assert out["aborted"] == 1 and out["settled"] == 0, out
        assert [x for x in _recs(client, entry="vocab") if x["state"] == "pending"] == []


def test_n4_role_set_crashing_before_the_close_is_settled_by_the_sweep(
    tmp_path: Path, monkeypatch: Any
) -> None:
    app, mint = _role_app(tmp_path)
    with TestClient(app, headers=_AUTH, raise_server_exceptions=False) as client:
        mint(client, "specimen")
        _no_close(monkeypatch)
        assert (
            client.put("/api/vocab/terms/specimen/role", json={"role": "material"}).status_code
            == 200
        )
        monkeypatch.undo()
        assert len([x for x in _recs(client, entry="vocab") if x["state"] == "pending"]) == 1
        out = _sweep(app)
        assert out["settled"] == 1 and out["aborted"] == 0, out
        assert _check(client)["mismatches"]["X2"]["count"] == 0


def test_n4_role_removed_is_compared_too(tmp_path: Path, monkeypatch: Any) -> None:
    """役割を外す（``role: null``）。外す前の役割が残っていれば消し・外れていれば閉じる。"""
    app, mint = _role_app(tmp_path)
    with TestClient(app, headers=_AUTH, raise_server_exceptions=False) as client:
        mint(client, "specimen")
        assert (
            client.put("/api/vocab/terms/specimen/role", json={"role": "material"}).status_code
            == 200
        )
        from asterism import shared_vocab

        _no_close(monkeypatch)

        async def crash(*a: Any, **k: Any) -> None:
            raise RuntimeError("crash")

        monkeypatch.setattr(shared_vocab, "set_term_role", crash)
        client.put("/api/vocab/terms/specimen/role", json={"role": None})
        monkeypatch.undo()
        out = _sweep(app)
        assert out["aborted"] == 1, out  # 役割は付いたまま


def test_n4_catalog_update_crashing_after_the_first_write_is_removed_by_the_sweep(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from asterism import relation_store

    from tests.test_upper_questions import _app

    app, _ = _app(tmp_path)
    with TestClient(app, headers=_AUTH, raise_server_exceptions=False) as client:
        r = client.post(
            "/api/relations", json={"label": {"ja": "試す"}, "definition": {"ja": "AがBを試す"}}
        )
        name = r.json()["relation"]["name"]
        _no_close(monkeypatch)

        async def crash(*a: Any, **k: Any) -> None:
            raise RuntimeError("crash")

        monkeypatch.setattr(relation_store, "update_relation", crash)
        client.patch(f"/api/relations/{name}", json={"label": {"ja": "確かめる"}})
        monkeypatch.undo()
        out = _sweep(app)  # 項目は在るが、直した値にはなっていない
        assert out["aborted"] == 1 and out["settled"] == 0, out


def test_n4_catalog_update_crashing_before_the_close_is_settled_by_the_sweep(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from tests.test_upper_questions import _app

    app, _ = _app(tmp_path)
    with TestClient(app, headers=_AUTH, raise_server_exceptions=False) as client:
        r = client.post(
            "/api/relations", json={"label": {"ja": "試す"}, "definition": {"ja": "AがBを試す"}}
        )
        name = r.json()["relation"]["name"]
        _no_close(monkeypatch)
        assert (
            client.patch(f"/api/relations/{name}", json={"label": {"ja": "確かめる"}}).status_code
            == 200
        )
        monkeypatch.undo()
        out = _sweep(app)
        assert out["settled"] >= 1 and out["aborted"] == 0, out


# ---------------------------------------------------------------------------
# L1. 再送で古い書きかけが残らない


def test_l1_a_resent_publish_does_not_leave_the_old_pending_record(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from asterism_api import main as main_mod
    from tests.test_upper_questions import _app, _dataset, _stage

    dsid = _dataset(tmp_path)
    app, store = _app(tmp_path)
    _stage(tmp_path, store, dsid)
    with TestClient(app, headers=_AUTH, raise_server_exceptions=False) as client:

        async def boom(*a: Any, **k: Any) -> None:
            raise OSError("meta fail")

        monkeypatch.setattr(main_mod, "_project_meta_graph", boom)
        assert client.post(f"/api/datasets/{dsid}/promote").status_code >= 500
        monkeypatch.undo()
        assert [x["state"] for x in _recs(client, entry="table")] == ["pending"]
        assert client.post(f"/api/datasets/{dsid}/promote").status_code == 200
        states = [x["state"] for x in _recs(client, entry="table") if x["verb"] == "confirm"]
        # 古い書きかけは、再送の①の前に片づく（旗は立っていたので閉じる）。pending は残らない
        assert states == ["settled", "settled"], states
        rep = _check(client)
        assert rep["mismatches"]["X2"]["count"] == 0 and rep["mismatches"]["X1"]["count"] == 0


def test_l1_the_stale_sweep_adds_no_update_when_nothing_is_stale(tmp_path: Path) -> None:
    from tests.test_records_review_fixes import _count_record_updates
    from tests.test_upper_questions import _app, _mint

    app, _ = _app(tmp_path)
    with TestClient(app, headers=_AUTH) as client:
        _mint(client, "specimen")
        with _count_record_updates(app) as n:
            assert (
                client.put("/api/vocab/terms/specimen/role", json={"role": "material"}).status_code
                == 200
            )
        assert n["updates"] == 2  # ①と③だけ（古い書きかけが無いときは、片づけの更新を足さない）


# ---------------------------------------------------------------------------
# L5. 片づけが決められない書きかけは、理由つきで見える


def test_l5_an_undecidable_pending_shows_its_reason_in_the_sweep_and_in_x2(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import asyncio

    from asterism import record_store

    from tests.test_chat_api import _say
    from tests.test_chat_attach import _new
    from tests.test_chat_scope import Q_LOWER
    from tests.test_records_entries import _chat_env

    client, _ = _chat_env(tmp_path)
    with client:
        app = client.app
        sid = _new(client)
        t1 = _say(client, sid, Q_LOWER)["turn"]
        _no_close(monkeypatch)
        assert client.post(f"/api/chat/sessions/{sid}/turns/{t1['id']}/revert").status_code == 200
        monkeypatch.undo()
        # 話のファイルが読めなくなる（片づけは、手番が戻っているか決められない）
        for f in (tmp_path / "registry").rglob(f"{sid}*"):
            if f.is_file():
                f.unlink()
        reasons: dict[str, str] = {}
        out = asyncio.run(
            record_store.sweep_pending(app.state.client, app.state.record_sweepers, reasons=reasons)
        )
        assert out["kept"] == 1 and out["undecidable"] == {"chat-turn-unreadable": 1}, out
        app.state.record_sweep_reasons = reasons
        x2 = _check(client)["mismatches"]["X2"]
        assert x2["count"] == 1
        assert [i["reason"] for i in x2["items"]] == ["undecidable: chat-turn-unreadable"]


def test_l5_an_entry_without_a_rule_is_reported_with_its_name(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import asyncio

    from asterism import record_store

    from tests.test_upper_questions import _app, _mint

    app, _ = _app(tmp_path)
    with TestClient(app, headers=_AUTH, raise_server_exceptions=False) as client:
        _mint(client, "specimen")
        _no_close(monkeypatch)
        client.put("/api/vocab/terms/specimen/role", json={"role": "material"})
        monkeypatch.undo()
        out = asyncio.run(record_store.sweep_pending(app.state.client, {}))
        assert out["undecidable"] == {"no-rule:vocab": 1}, out


# ---------------------------------------------------------------------------
# L6. 標準の語へ付け替えた行も、確かめが作られる（接地の行と見なされない）


def _retarget_env(tmp_path: Path, new_to: str):
    from asterism_api.main import build_app
    from tests.test_chat_scope import _ScopeLLM
    from tests.test_records_entries import _OxClient, ox
    from tests.test_themes_api import KEY
    from tests.test_themes_api import _settings as theme_settings

    class RetLLM(_ScopeLLM):
        def complete(self, system_prompt: str, user_message: str) -> str:
            r = self.routed(system_prompt, user_message)
            if r is not None:
                return r
            if not self.calls:
                return super(_ScopeLLM, self).complete(system_prompt, user_message)
            self.calls.append((system_prompt, user_message))
            ops = [
                {"op": "add_relation", "from": "c4", "rel": "lowers", "to": "c3", "reason": ""},
                {
                    "op": "retarget",
                    "from": "c4",
                    "rel": "lowers",
                    "to": "c2",
                    "new_to": new_to,
                    "reason": "付け替え",
                },
            ]
            return json.dumps({"reply": "付け替え", "ops": ops}, ensure_ascii=False)

    llm = RetLLM()
    app = build_app(
        theme_settings(tmp_path),
        oxigraph_client=_OxClient(ox.Store()),
        start_watcher=False,
        llm_factory=lambda k: llm,
    )
    return TestClient(app, headers={**_AUTH, **KEY})


def test_l6_a_retarget_to_a_standard_term_gets_a_record_and_the_concept_one_is_unmarked(
    tmp_path: Path,
) -> None:
    from tests.test_chat_api import _say
    from tests.test_chat_attach import _new
    from tests.test_themes_api import Q_LOWER

    client = _retarget_env(tmp_path, "cmso:hasStructure")
    with client:
        sid = _new(client)
        _say(client, sid, Q_LOWER)
        t2 = _say(client, sid, "付け替えて")["turn"]
        assert [o["op"] for o in t2["reply"]["ops"]] == ["add_relation", "retarget"]
        r = client.post(f"/api/chat/sessions/{sid}/turns/{t2['id']}/confirm", json={})
        assert r.status_code == 200 and r.json()["commit"] is not None, r.text
        rows = [x for x in _recs(client, entry="chat") if x["fact"]["kind"] == "line"]
        # 標準の語へ付け替えた線にも確かめがある（接地の線と見なして捨てない）。画面で見た付け替えは
        # 少なくとも「人が決めた」
        std = [x for x in rows if "hasStructure" in str(x["fact"]["parts"])]
        assert len(std) == 1 and std[0]["state"] == "settled"
        assert std[0]["kind"] == records.KIND_DECIDED_BY_PERSON
        assert std[0]["basis"] == records.BASIS_NO_FINGERPRINT
        rep = _check(client)
        assert rep["mismatches"]["X4"]["count"] == 0 and rep["mismatches"]["X3"]["count"] == 0
        assert rep["mismatches"]["X1"]["count"] == 0


def test_l6_a_retarget_to_a_concept_is_unmarked_not_seen(tmp_path: Path) -> None:
    from tests.test_chat_api import _say
    from tests.test_chat_attach import _new
    from tests.test_themes_api import Q_LOWER

    client = _retarget_env(tmp_path, "c6")
    with client:
        sid = _new(client)
        _say(client, sid, Q_LOWER)
        t2 = _say(client, sid, "付け替えて")["turn"]
        r = client.post(f"/api/chat/sessions/{sid}/turns/{t2['id']}/confirm", json={})
        assert r.status_code == 200 and r.json()["commit"] is not None, r.text
        rows = [x for x in _recs(client, entry="chat") if x["fact"]["kind"] == "line"]
        # 行の鍵がずれる付け替えは「印なし」（安全な側）。見て確かめたとは言わない
        assert any(
            x["kind"] == records.KIND_DECIDED_BY_PERSON
            and x["basis"] == records.BASIS_NO_FINGERPRINT
            for x in rows
        )
        assert _check(client)["mismatches"]["X4"]["count"] == 0


# ---------------------------------------------------------------------------
# D. 結べそうな線が 7 件以上のときの collapsed を、実行で確かめる


def test_d_the_7th_and_later_suggested_lines_are_decided_as_collapsed(tmp_path: Path) -> None:
    from tests.test_chat_attach import KEY, _attach_many, _drain, _mint, _new, _turn

    names = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel"]
    app, _ = _app(tmp_path, _Stub())
    with TestClient(app, headers=_AUTH) as client:
        for n in names:
            _mint(client, n, f"{n} の 1 行", "class")
        sid = _new(client)
        files = [(f"{n}.csv", f"id,val\n{n}1,1\n{n}2,2\n".encode()) for n in names]
        r = _attach_many(client, sid, files)
        assert r.status_code == 201, r.text
        _drain(client, r.json()["job_id"])
        turn = _turn(client, sid, r.json()["turn"]["id"])
        r = client.post(
            f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm",
            json={"bindings": []},  # 結ばずに公開する（名前の一致は「結べそうな線」で出る）
            headers=KEY,
        )
        assert r.status_code == 200, r.text
        follow = r.json()["followup"]
        assert follow and len(follow["reply"]["suggestions"]) == 8
        r = client.post(f"/api/chat/sessions/{sid}/turns/{follow['id']}/confirm", json={})
        assert r.status_code == 200, r.text
        rows = _suggestion_rows(client)
        assert len(rows) == 8
        seen = [x for x in rows if x["kind"] == records.KIND_SEEN_BY_PERSON]
        collapsed = [
            x
            for x in rows
            if x["kind"] == records.KIND_DECIDED_BY_PERSON and x["basis"] == records.BASIS_COLLAPSED
        ]
        assert len(seen) == 6 and len(collapsed) == 2  # 先頭 6 件＝見た・7 件目から＝collapsed
        rep = _check(client)
        assert rep["mismatches"]["X4"]["count"] == 0 and rep["mismatches"]["X2"]["count"] == 0


def test_d_a_failure_in_step_two_leaves_the_placed_line_as_aborted_and_x4_counts_it(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """②の途中で落とす（線は置かれたあとで失敗）。確かめは取りやめられ、置かれた線の
    ``rec:origin`` は ``aborted``。X4 が数える。"""
    from asterism import crosswalk_runtime

    from tests.test_upper_questions import _app

    app, _ = _app(tmp_path)
    with TestClient(app, headers=_AUTH, raise_server_exceptions=False) as client:
        real = crosswalk_runtime.assert_alignment

        async def write_then_fail(*a: Any, **k: Any) -> Any:
            await real(*a, **k)
            raise RuntimeError("fail after the line was written")

        monkeypatch.setattr(crosswalk_runtime, "assert_alignment", write_then_fail)
        body = {
            "source": "https://example.org/onto#A",
            "target": "https://example.org/onto#B",
            "relation": "equivalentClass",
        }
        assert client.post("/api/crosswalk/align", json=body).status_code == 502
        monkeypatch.undo()
        assert [x for x in _recs(client, entry="manual-line")] == []  # 確かめは取りやめられた
        placed = client.get(
            "/api/records/placements", params={"kind": "line", "limit": 100}
        ).json()["rows"]
        assert [x["outcome"] for x in placed] == ["placed"]
        assert placed[0]["origin"] == records.ORIGIN_ABORTED
        x4 = _check(client)["mismatches"]["X4"]
        assert x4["count"] == 1 and x4["by_origin"]["aborted"] == 1, x4
