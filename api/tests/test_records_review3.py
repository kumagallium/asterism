"""2 回目の反証（条件付き合格・中 4・軽い 6）で出た指摘の直し。HTTP の実際の道を通して確かめる。

契約: ``ui-redesign-2026-10-19/contracts/prP0-step2-contract.md`` §3・§4・§6・§13・§14。
"""

# ruff: noqa: E501
from __future__ import annotations

from pathlib import Path
from typing import Any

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
    client, sid, t2, aux = _chat_two_turns(tmp_path)  # ✓ 済みのテーマに、続きの提案 t2
    with client:
        assert _check(client)["mismatches"]["X4"]["count"] == 0
        first = [x for x in _line_rows(client) if x["state"] == "settled"][0]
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
    client, sid, t2, aux = _chat_two_turns(tmp_path)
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
        rows = [x for x in _line_rows(client) if x["batch"]["key"] == turn["batch"] and x["fact"]["parts"] == one[0]["fact"]["parts"]]
        assert len(rows) == 2 and all(x["state"] == "settled" for x in rows)
        # 文の位置で分ける（先頭 6 件に入る行は見て確かめた）
        assert {x["kind"] for x in rows} <= {records.KIND_SEEN_BY_PERSON, records.KIND_DECIDED_BY_PERSON}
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
