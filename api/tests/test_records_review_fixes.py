"""反証（Step 2 後半）で出た指摘の直し。HTTP の実際の道を通して、記録の形を確かめる。

契約: ``ui-redesign-2026-10-19/contracts/prP0-step2-contract.md`` §3・§4・§6・§13。
"""

# ruff: noqa: E501
from __future__ import annotations

from pathlib import Path
from typing import Any

from asterism import records
from fastapi.testclient import TestClient

from tests.test_chat_attach import KEY, PRICES, _app, _mint, _new, _run, _Stub
from tests.test_crosswalk_api import _AUTH
from tests.test_records_entries_rest import _check, _recs, _undeclared


def _followup_turn(client: TestClient, tmp_path: Path) -> tuple[str, dict]:
    """表を添えて公開し、機械の「結べそうな線」の手番（followup）を返す。"""
    _mint(client, "price", "価格の値", "property")
    _mint(client, "row", "価格表 の 1 行", "class")
    sid = _new(client)
    turn = _run(client, sid, "価格表.csv", PRICES)
    r = client.post(
        f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm",
        json={"bindings": [{"column": "価格", "decided": "bind"}]},
        headers=KEY,
    )
    assert r.status_code == 200, r.text
    follow = r.json()["followup"]
    assert follow and follow["reply"]["suggestions"]
    return sid, follow


# ---------------------------------------------------------------------------
# 1. 結べそうな線の確定（話の機械の手番の ✓）が確かめを書く


def test_suggestion_turn_confirm_writes_the_confirmation(tmp_path: Path) -> None:
    app, _ = _app(tmp_path, _Stub())
    with TestClient(app, headers=_AUTH) as client:
        sid, follow = _followup_turn(client, tmp_path)
        before = {x["id"] if "id" in x else str(x) for x in _recs(client)}
        r = client.post(f"/api/chat/sessions/{sid}/turns/{follow['id']}/confirm", json={})
        assert r.status_code == 200, r.text
        assert r.json()["commit"]["applied"] >= 1
        rows = [
            x
            for x in _recs(client)
            if x["proposal"]
            and x["proposal"]["by"] == {"kind": "machine", "name": "suggested-lines"}
        ]
        assert rows, "結べそうな線の確定の確かめが書かれていない"
        assert all(x["verb"] == "confirm" and x["state"] == "settled" for x in rows)
        assert all(x["kind"] == records.KIND_SEEN_BY_PERSON for x in rows)  # 先頭 6 件以内
        assert before is not None
        assert _undeclared(client).get("line", 0) == 0
        assert _check(client)["mismatches"]["X2"]["count"] == 0


def _suggestion_rows(client: TestClient) -> list[dict]:
    return [
        x
        for x in _recs(client)
        if x["proposal"] and x["proposal"]["by"] == {"kind": "machine", "name": "suggested-lines"}
    ]


def test_suggestion_turn_confirm_drops_a_line_that_was_not_applied(tmp_path: Path) -> None:
    """候補に無くて落とされた線の確かめは取りやめる（確かめだけが残らない）。"""
    app, _ = _app(tmp_path, _Stub())
    with TestClient(app, headers=_AUTH) as client:
        sid, follow = _followup_turn(client, tmp_path)
        items = follow["reply"]["suggestions"]
        # 画面を出したあとで、同じ線が却下された（候補から消えた）
        assert client.post("/api/sky/suggestions/dismiss", json={"items": items}).status_code == 200
        r = client.post(f"/api/chat/sessions/{sid}/turns/{follow['id']}/confirm", json={})
        assert r.status_code == 200, r.text
        assert r.json()["commit"] is None
        assert _suggestion_rows(client) == []
        assert _check(client)["mismatches"]["X2"]["count"] == 0


def test_suggestion_turn_confirm_failing_to_write_fails_with_503(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from asterism import record_store

    app, _ = _app(tmp_path, _Stub())
    with TestClient(app, headers=_AUTH) as client:
        sid, follow = _followup_turn(client, tmp_path)

        async def boom(*a: Any, **k: Any) -> None:
            raise RuntimeError("store down")

        monkeypatch.setattr(record_store, "begin", boom)
        r = client.post(f"/api/chat/sessions/{sid}/turns/{follow['id']}/confirm", json={})
        assert r.status_code == 503, r.text
        monkeypatch.undo()
        assert _suggestion_rows(client) == []


# ---------------------------------------------------------------------------
# 2. 返事全体の ✓ の「前に確かめがある行は重ねない」は、この手番のまとまりの、取り消されていない確かめだけ


def _chat_two_turns(tmp_path: Path) -> tuple[TestClient, str, dict, dict]:
    from tests.test_chat_api import _say
    from tests.test_chat_scope import _approved_session
    from tests.test_records_entries import _chat_env

    client, _store = _chat_env(tmp_path)
    client.__enter__()
    sid, iris = _approved_session(client)
    scope = {"node": "t|" + iris["格子熱伝導率"]}
    t1 = _say(client, sid, "ナノ析出物を足して", scope=scope)["turn"]
    return client, sid, t1, {"scope": scope, "say": _say}


def _line_rows(client: TestClient, verb: str = "confirm") -> list[dict]:
    return [
        x for x in _recs(client, entry="chat") if x["fact"]["kind"] == "line" and x["verb"] == verb
    ]


def test_whole_reply_confirm_writes_again_after_an_earlier_turns_check_was_withdrawn(
    tmp_path: Path,
) -> None:
    client, sid, t1, aux = _chat_two_turns(tmp_path)
    with client:
        assert (
            client.post(f"/api/chat/sessions/{sid}/turns/{t1['id']}/confirm", json={}).status_code
            == 200
        )
        n1 = len(_line_rows(client))
        assert n1 >= 1
        assert client.post(f"/api/chat/sessions/{sid}/turns/{t1['id']}/revert").status_code == 200
        t2 = aux["say"](client, sid, "ナノ析出物を足して", scope=aux["scope"])["turn"]
        assert (
            client.post(f"/api/chat/sessions/{sid}/turns/{t2['id']}/confirm", json={}).status_code
            == 200
        )
        mine = [x for x in _line_rows(client) if x["batch"]["key"] == t2["batch"]]
        # T2 のまとまりに、取り消されていない確かめがある（T1 の確かめの有無に引きずられない）
        assert mine and all(x["state"] == "settled" for x in mine)
        assert len(mine) >= 1
        rep = _check(client)
        assert rep["mismatches"]["X3"]["count"] == 0 and rep["mismatches"]["X2"]["count"] == 0


def test_whole_reply_confirm_still_skips_a_row_already_checked_in_the_same_turn(
    tmp_path: Path,
) -> None:
    from asterism import themes

    client, sid, turn, only = __import__(
        "tests.test_records_entries", fromlist=["_one_row_confirm"]
    )._one_row_confirm(tmp_path)
    with client:
        r = client.post(f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm", json={"only": only})
        assert r.status_code == 200
        before = len(_line_rows(client))
        r = client.post(f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm", json={})
        assert r.status_code == 200, r.text
        rows = _line_rows(client)
        # 1 行ずつ ✓ 済みの行には、同じ手番で重ねて書かない（行ごとに 1 件）
        per_fact: dict[str, int] = {}
        for x in rows:
            if x["batch"]["key"] == turn["batch"]:
                key = str(x["fact"])
                per_fact[key] = per_fact.get(key, 0) + 1
        assert per_fact and max(per_fact.values()) == 1
        assert len(rows) >= before
        assert themes is not None


# ---------------------------------------------------------------------------
# 4. X3 は、複数行の手番で確かめを 1 件消しても数える


def test_x3_counts_one_confirmation_missing_from_a_multi_row_turn(tmp_path: Path) -> None:
    import asyncio

    from asterism import records as rc

    from tests.test_chat_scope import _approved_session
    from tests.test_records_entries import _chat_env

    client, _store = _chat_env(tmp_path)
    with client:
        _approved_session(client)
        rows = _line_rows(client)
        assert len(rows) >= 2, "複数行の手番が要る"
        assert _check(client)["mismatches"]["X3"]["count"] == 0
        victim = rows[0]
        q = (
            f"DELETE {{ GRAPH <{rc.RECORDS_GRAPH}> {{ ?c ?p ?o }} }} WHERE {{ GRAPH <{rc.RECORDS_GRAPH}> {{ "
            f"?c a <{rc.rec('Confirmation')}> ; <{rc.rec('of')}> ?pr ; ?p ?o . "
            f'?pr <{rc.rec("fact")}> ?f . FILTER(STRENDS(STR(?f), "{victim["fact"]["id"]}")) }} }}'
        )
        asyncio.run(client.app.state.client.sparql_update(q))
        assert len(_line_rows(client)) == len(rows) - 1
        rep = _check(client)
        assert rep["mismatches"]["X3"]["count"] == 1
        assert "chat-turn" in rep["mismatches"]["X3"]["covers"]


# ---------------------------------------------------------------------------
# 6. 公開で、ストアの旗を書いたあとの失敗は、確かめを書きかけで残す


def test_publish_failing_after_the_flag_but_before_meta_json_stays_pending_then_settles(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import asyncio

    from asterism import record_store

    from asterism_api import main as main_mod
    from tests.test_upper_questions import _app, _dataset, _stage

    dsid = _dataset(tmp_path)
    app, store = _app(tmp_path)
    _stage(tmp_path, store, dsid)
    with TestClient(app, headers=_AUTH, raise_server_exceptions=False) as client:

        async def boom(*a: Any, **k: Any) -> Any:
            raise OSError("meta graph write failed")

        monkeypatch.setattr(main_mod, "_project_meta_graph", boom)
        r = client.post(f"/api/datasets/{dsid}/promote")
        assert r.status_code == 500
        monkeypatch.undo()
        rows = [x for x in _recs(client, entry="table") if x["verb"] == "confirm"]
        assert [x["state"] for x in rows] == ["pending"]  # 消えずに書きかけで残る
        out = asyncio.run(record_store.sweep_pending(app.state.client, app.state.record_sweepers))
        assert out["settled"] == 1 and out["aborted"] == 0  # 旗が版を公開中にしているので閉じる
        rows = [x for x in _recs(client, entry="table") if x["verb"] == "confirm"]
        assert [x["state"] for x in rows] == ["settled"]
        rep = _check(client)
        assert rep["mismatches"]["X4"]["count"] == 0 and rep["mismatches"]["X2"]["count"] == 0
        assert rep["mismatches"]["X1"]["count"] == 0


# ---------------------------------------------------------------------------
# 7. テーマを直に確定する道で、「何も足さない」だけの札が、片づけで決まる


def _nothing_only_theme_commit(tmp_path: Path, monkeypatch: Any):
    from asterism import record_store

    from tests.test_themes_api import Q_LOWER, _heat_body
    from tests.test_themes_api import _app as theme_app

    app, _ = theme_app(tmp_path)
    client = TestClient(app, headers=_AUTH)
    client.__enter__()
    a = client.post("/api/themes/drafts", json={"label": "A", "questions": [Q_LOWER]}).json()
    assert client.post(f"/api/themes/{a['id']}/commit", json=_heat_body()).status_code == 201
    b = a  # 同じテーマに、同じ線をもう一度確定する（何も足さない確定）

    async def boom(*args: Any, **kw: Any) -> Any:
        raise RuntimeError("close failed")

    real = record_store.settle
    monkeypatch.setattr(record_store, "settle", boom)
    body = _heat_body(extend=a["id"], batch="batch-2", questions=[])
    for c in body["concepts"]:  # 用語は既にある物を使う（新しく鋳造しない）
        c["use"] = f"existing:{c.pop('slug')}"
    r = client.post(f"/api/themes/{b['id']}/commit", json=body)
    monkeypatch.setattr(record_store, "settle", real)
    return client, app, b, r


def test_a_nothing_only_theme_commit_is_settled_by_the_sweep_when_the_theme_exists(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import asyncio

    from asterism import record_store

    client, app, _b, r = _nothing_only_theme_commit(tmp_path, monkeypatch)
    assert r.status_code == 201, r.text
    pend = [x for x in _recs(client, entry="chat") if x["state"] == "pending"]
    assert pend and all(x["verb"] == "confirm" for x in pend)
    out = asyncio.run(record_store.sweep_pending(app.state.client, app.state.record_sweepers))
    assert out["pending"] == len(pend) and out["kept"] == 0
    assert out["settled"] == len(pend)
    again = asyncio.run(record_store.sweep_pending(app.state.client, app.state.record_sweepers))
    assert again["pending"] == 0
    assert _check(client)["mismatches"]["X2"]["count"] == 0


def test_a_nothing_only_theme_commit_is_removed_by_the_sweep_when_the_theme_is_gone(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import asyncio

    from asterism import record_store, themes

    _client, app, b, r = _nothing_only_theme_commit(tmp_path, monkeypatch)
    assert r.status_code == 201, r.text
    root = tmp_path / "registry"
    data = themes.load_themes_file(root)
    data["themes"] = [t for t in data["themes"] if t["id"] != b["id"]]
    themes._save_themes(root, data)
    out = asyncio.run(record_store.sweep_pending(app.state.client, app.state.record_sweepers))
    assert out["kept"] == 0 and out["aborted"] >= 1
    again = asyncio.run(record_store.sweep_pending(app.state.client, app.state.record_sweepers))
    assert again["pending"] == 0


# ---------------------------------------------------------------------------
# 9・10. 向きの無い関係の ``shown`` は、両端を並べ替えてから比べる


def test_shown_of_a_directionless_relation_is_compared_after_ordering_the_ends(
    tmp_path: Path,
) -> None:
    from tests.test_records_entries import _ready, _review, _rows

    _env, client = _ready(tmp_path)
    with client:
        eq = next(
            r for r in _rows(client).values() if r["state"] == "relation" and r["rel"] == "eq"
        )
        a, b = eq["from"]["id"], eq["to"]["id"]
        # 画面が逆向きで出していても、向きの無い関係は同じ関係（確認が断られず、見て確かめた）
        shown = {eq["key"]: {"rel": "eq", "from": b, "to": a}}
        r = _review(client, "confirm", [eq["key"]], shown)
        assert r.status_code == 200, r.text
        assert r.json()["changed"] == [eq["key"]] and r.json()["stale"] == []
        got = [x for x in _recs(client, entry="knowledge") if x["verb"] == "confirm"]
        assert [x["kind"] for x in got] == [records.KIND_SEEN_BY_PERSON]


def test_assign_with_the_subject_on_the_later_term_is_still_seen_by_person(tmp_path: Path) -> None:
    from tests.test_records_entries import _ready, _rows

    _env, client = _ready(tmp_path)
    with client:
        cand = next(r for r in _rows(client).values() if r["state"] == "none")
        key = cand["key"]
        t1, t2 = key.split("|")
        a, b = sorted([t1, t2])
        # 主語を b（後ろの語）にして付け、画面も b → a で出していた
        r = client.post(
            "/api/knowledge-copies/lab/relations/assign",
            json={
                "key": key,
                "rel": "eq",
                "subject": "b",
                "shown": {"rel": "eq", "from": b, "to": a},
            },
        )
        assert r.status_code == 200, r.text
        if not r.json().get("changed"):
            import pytest

            pytest.skip(f"この候補には eq を付けられない: {r.json()}")
        got = [x for x in _recs(client, entry="knowledge") if x["verb"] == "confirm"]
        assert got and got[-1]["kind"] == records.KIND_SEEN_BY_PERSON


# ---------------------------------------------------------------------------
# 11. 知識の取り消しで、記録への読みが鍵の数で増えない


def _count_record_reads(app: Any):
    """記録のグラフを読む問い（SELECT）の数を数える（``with`` で囲む）。"""
    import contextlib

    from asterism import records as rc

    @contextlib.contextmanager
    def cm():
        c = app.state.client
        real = c.sparql_select
        n = {"reads": 0}

        async def counting(query: str, *a: Any, **k: Any) -> Any:
            if rc.RECORDS_GRAPH in query:
                n["reads"] += 1
            return await real(query, *a, **k)

        c.sparql_select = counting
        try:
            yield n
        finally:
            c.sparql_select = real

    return cm()


def test_knowledge_unconfirm_reads_the_records_once_however_many_keys(tmp_path: Path) -> None:
    from tests.test_records_entries import _ready, _review, _rows

    env, client = _ready(tmp_path)
    with client:
        keys = [k for k, v in _rows(client).items() if v["state"] == "relation"]
        assert len(keys) >= 3
        assert _review(client, "confirm", keys).status_code == 200
        with _count_record_reads(env.app) as one:
            assert _review(client, "unconfirm", keys[:1]).status_code == 200
        with _count_record_reads(env.app) as many:
            assert _review(client, "unconfirm", keys[1:]).status_code == 200
        assert one["reads"] > 0
        assert many["reads"] == one["reads"], (one, many)


# ---------------------------------------------------------------------------
# 12. 記録のグラフへの更新の回数は、行・鍵の数で増えない


def _count_record_updates(app: Any):
    import contextlib

    from asterism import records as rc

    @contextlib.contextmanager
    def cm():
        c = app.state.client
        real = c.sparql_update
        n = {"updates": 0}

        async def counting(update: str, *a: Any, **k: Any) -> Any:
            if rc.RECORDS_GRAPH in update:
                n["updates"] += 1
            return await real(update, *a, **k)

        c.sparql_update = counting
        try:
            yield n
        finally:
            c.sparql_update = real

    return cm()


def _chain_reply(n: int) -> str:
    import json

    from tests.test_themes_api import Q_LOWER

    concepts = [
        {
            "key": f"c{i}",
            "label_ja": f"概念{i}",
            "label_en": f"concept {i}",
            "aliases": [],
            "kind": "property",
            "use": "new",
            "reason": "",
        }
        for i in range(1, n + 2)
    ]
    relations = [
        {"from": f"c{i}", "rel": "part", "to": f"c{i + 1}", "reason": ""} for i in range(1, n + 1)
    ]
    return json.dumps(
        {
            "theme_label": "鎖",
            "concepts": concepts,
            "relations": relations,
            "answers": [
                {
                    "question": Q_LOWER,
                    "mode": "knowledge",
                    "op": "factors",
                    "target": "c1",
                    "direction": "lowers",
                    "kind": None,
                    "property": None,
                    "wanted_data": "表",
                    "reason": "",
                }
            ],
            "suggested_questions": [],
        },
        ensure_ascii=False,
    )


def _whole_reply_updates(tmp_path: Path, rows: int) -> tuple[int, int]:
    from tests.test_chat_api import _say
    from tests.test_themes_api import _LLM, KEY, Q_LOWER
    from tests.test_themes_api import _app as theme_app

    app, _ = theme_app(tmp_path, _LLM(_chain_reply(rows)))
    with TestClient(app, headers={**_AUTH, **KEY}) as client:
        sid = _new(client)
        turn = _say(client, sid, Q_LOWER)["turn"]
        with _count_record_updates(app) as n:
            r = client.post(f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm", json={})
        assert r.status_code == 200 and r.json()["commit"] is not None, r.text
        got = [x for x in _recs(client, entry="chat") if x["fact"]["kind"] == "line"]
        return n["updates"], len(got)


def test_whole_reply_confirm_updates_the_records_the_same_number_of_times_for_20_rows(
    tmp_path: Path,
) -> None:
    few, n_few = _whole_reply_updates(tmp_path / "a", 3)
    many, n_many = _whole_reply_updates(tmp_path / "b", 20)
    assert n_few == 3 and n_many == 20  # 20 行の確かめが書かれている
    assert few == many, (few, many)  # 行の数で更新の回数は増えない
    assert many <= 3  # ①（確かめ）と③（閉じる＋置いた記録）。写しの読みは更新ではない


def test_knowledge_confirm_updates_the_records_the_same_number_of_times_for_any_keys(
    tmp_path: Path,
) -> None:
    from tests.test_records_entries import _ready, _review, _rows

    env, client = _ready(tmp_path)
    with client:
        keys = [k for k, v in _rows(client).items() if v["state"] == "relation"]
        assert len(keys) >= 3
        with _count_record_updates(env.app) as one:
            assert _review(client, "confirm", keys[:1]).status_code == 200
        with _count_record_updates(env.app) as many:
            assert _review(client, "confirm", keys[1:]).status_code == 200
        assert one["updates"] == many["updates"] and many["updates"] <= 3


def test_paper_confirm_updates_the_records_three_times(tmp_path: Path) -> None:
    """論文の ✓ は、版の①・行の①・③の計 3 回（行・鍵の数では増えない。ADR §11.6）。"""
    from tests.test_chat_paper import _confirm, _paper, _TwoStep

    app, _ = _app(tmp_path, _TwoStep())
    with TestClient(app, headers=_AUTH) as client:
        sid = _new(client)
        turn = _paper(client, sid)
        with _count_record_updates(app) as n:
            r = _confirm(client, sid, turn["id"])
        assert r.status_code == 200, r.text
        assert n["updates"] == 3


# ---------------------------------------------------------------------------
# 13. 存在しない線を人が消しても、取り消しの確かめを書かない


def test_removing_a_line_that_does_not_exist_writes_no_unconfirm(tmp_path: Path) -> None:
    from tests.test_upper_questions import _app as t_app

    app, _store = t_app(tmp_path)
    with TestClient(app, headers=_AUTH) as client:
        body = {
            "source": "https://example.org/onto#A",
            "target": "https://example.org/onto#B",
            "relation": "equivalentClass",
        }
        r = client.post("/api/crosswalk/align", json={**body, "remove": True})
        assert r.status_code == 200 and r.json()["removed"] is True  # 返事は今のまま
        assert [x for x in _recs(client) if x["verb"] == "unconfirm"] == []
        # 在る線を消したときは、今までどおり取り消しが書かれる
        assert client.post("/api/crosswalk/align", json=body).status_code == 200
        assert client.post("/api/crosswalk/align", json={**body, "remove": True}).status_code == 200
        un = [x for x in _recs(client) if x["verb"] == "unconfirm"]
        assert len(un) == 1 and un[0]["state"] == "settled"


# ---------------------------------------------------------------------------
# 14. 確かめの取りやめ（drop）に失敗したら、札を書きかけで残し、片づけがストアの姿で決める


def _failing_discard(monkeypatch: Any) -> None:
    from asterism import record_store

    async def boom(*a: Any, **k: Any) -> None:
        raise RuntimeError("discard failed")

    monkeypatch.setattr(record_store, "discard_written", boom)


def test_drop_leaves_the_ticket_pending_when_the_discard_fails(monkeypatch: Any) -> None:
    """``drop`` を使う全部の入口（テーマを取り除く・相談の図・結べそうな線）に効く土台。"""
    import asyncio

    from asterism import record_store
    from asterism import record_ticket as rt
    from asterism import records as rc

    from asterism_api import record_tickets

    t = rt.RecordTicket(kind=rt.TICKET_PERSON, entry=rc.ENTRY_CONSULT)
    t.written_confirmations = ["c1"]
    _failing_discard(monkeypatch)
    asyncio.run(record_tickets.drop(object(), t, ["c1"]))  # 失敗を握る
    assert t.leave_pending is True
    monkeypatch.undo()
    t2 = rt.RecordTicket(kind=rt.TICKET_PERSON, entry=rc.ENTRY_CONSULT)

    async def ok(*a: Any, **k: Any) -> None:
        return None

    monkeypatch.setattr(record_store, "discard_written", ok)
    asyncio.run(record_tickets.drop(object(), t2, ["c1"]))
    assert t2.leave_pending is False


def test_a_failing_drop_in_the_chat_suggestion_turn_is_swept_per_line(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import asyncio

    from asterism import record_store

    app, _ = _app(tmp_path, _Stub())
    with TestClient(app, headers=_AUTH) as client:
        sid, follow = _followup_turn(client, tmp_path)
        items = follow["reply"]["suggestions"]
        # 1 件を却下して候補から外す → その線は結ばれず、確かめの取りやめが要る
        assert (
            client.post("/api/sky/suggestions/dismiss", json={"items": items[:1]}).status_code
            == 200
        )
        _failing_discard(monkeypatch)
        r = client.post(f"/api/chat/sessions/{sid}/turns/{follow['id']}/confirm", json={})
        monkeypatch.undo()
        assert r.status_code == 200, r.text
        rows = _suggestion_rows(client)
        assert rows and all(x["state"] == "pending" for x in rows)  # 閉じない
        n_before = len(rows)
        out = asyncio.run(record_store.sweep_pending(app.state.client, app.state.record_sweepers))
        # 置かれていない線の確かめは消す・置かれた線の確かめは閉じる（札ごとには決めない）
        assert out["aborted"] >= 1 and out["settled"] == n_before - out["aborted"]
        rows = _suggestion_rows(client)
        assert all(x["state"] == "settled" and x["placed"] for x in rows)
