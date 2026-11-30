"""確かめの記録を書く入口（知識・話の 1 行の ✓・関係の目録・取り消し・追記のまとまり）。

本物の ``pyoxigraph.Store`` を差し込んで、``GET /api/records`` の行・検査を見る。例は作り物。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from asterism import pair_relations as pr
from asterism import record_store, records
from fastapi.testclient import TestClient

from asterism_api.main import build_app

from .test_ingest import _AUTH, _settings
from .test_knowledge_relations import _Env, _StubAI
from .test_upper_questions import _OxClient

ox = pytest.importorskip("pyoxigraph")
pytest.importorskip("morph_kgc", reason="the copy runs the real declarative ingest")

_URL = "/api/knowledge-copies/lab/relations"


class _RealEnv(_Env):
    """``_Env`` の、ストアを本物の Oxigraph にした版（記録を読めるように）。"""

    def __init__(self, tmp: Path) -> None:
        super().__init__(tmp, _StubAI())
        self.store = ox.Store()
        settings = _settings(tmp)
        settings.single_user = False
        self.app = build_app(
            settings, oxigraph_client=_OxClient(self.store), start_watcher=False,
            llm_resolver=lambda *a, **k: self.ai,
        )  # fmt: skip


def _ready(tmp_path: Path) -> tuple[_RealEnv, TestClient]:
    env = _RealEnv(tmp_path)
    client = TestClient(env.app, headers=_AUTH)
    client.__enter__()
    env.copy(client)
    env.go(client)
    return env, client


def _rows(client: TestClient) -> dict[str, dict]:
    body = client.get(_URL, params={"state": "all"}).json()
    return {r["key"]: r for r in body["relations"]}


def _live(client: TestClient) -> dict:
    return next(
        r for r in _rows(client).values() if r["state"] == "relation" and r["rel"] == "makes"
    )


def _shown(row: dict) -> dict:
    return {row["key"]: {"rel": row["rel"], "from": row["from"]["id"], "to": row["to"]["id"]}}


def _review(client: TestClient, action: str, keys: list[str], shown: dict | None = None) -> Any:
    body: dict[str, Any] = {"action": action, "keys": keys}
    if shown is not None:
        body["shown"] = shown
    return client.post(f"{_URL}/review", json=body)


def _records(client: TestClient, **params: Any) -> list[dict]:
    r = client.get("/api/records", params={"limit": 1000, **params})
    assert r.status_code == 200, r.text
    return r.json()["rows"]


def _check(client: TestClient) -> dict:
    r = client.get("/api/records/check")
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------------------
# 知識


def test_knowledge_confirm_with_the_shown_relation_is_seen_by_person(tmp_path: Path) -> None:
    env, client = _ready(tmp_path)
    with client:
        row = _live(client)
        r = _review(client, "confirm", [row["key"]], _shown(row))
        assert r.status_code == 200, (r.text, row)
        assert r.json()["changed"] == [row["key"]]
        rows = _records(client, entry="knowledge")
        assert len(rows) == 1
        got = rows[0]
        assert got["verb"] == "confirm" and got["kind"] == records.KIND_SEEN_BY_PERSON
        assert got["basis"] == "" and got["state"] == "settled"
        assert got["who"]["kind"] == "person" and got["fact"]["kind"] == "ledger-pair"
        assert got["proposal"]["by"] == {"kind": "ai", "name": "stub-model"}
        assert got["batch"]["sender"]["kind"] == "person"
        assert got["fact"]["display"]
        # 確かめた時刻は台帳の confirmed.at と同じ値
        led = pr.load_ledger(env.root, "lab")
        assert got["when"] == records.normalize_time(led["pairs"][row["key"]]["confirmed"]["at"])
        rep = _check(client)
        assert rep["mismatches"]["X1"]["count"] == 0 and rep["mismatches"]["X2"]["count"] == 0
        assert rep["mismatches"]["X3"]["implemented"] and rep["mismatches"]["X3"]["count"] == 0


def test_knowledge_confirm_without_the_field_is_decided_without_a_fingerprint(
    tmp_path: Path,
) -> None:
    _env, client = _ready(tmp_path)
    with client:
        row = _live(client)
        assert _review(client, "confirm", [row["key"]]).status_code == 200
        (got,) = _records(client, entry="knowledge")
        assert got["kind"] == records.KIND_DECIDED_BY_PERSON
        assert got["basis"] == records.BASIS_NO_FINGERPRINT
        assert _records(client, kind="decided-by-person") == [got]
        assert _records(client, kind="seen-by-person") == []


def test_a_changed_relation_is_not_confirmed(tmp_path: Path) -> None:
    env, client = _ready(tmp_path)
    with client:
        row = _live(client)
        stale = {row["key"]: {"rel": "affects", "from": row["from"]["id"], "to": row["to"]["id"]}}
        r = _review(client, "confirm", [row["key"]], stale)
        assert r.status_code == 200
        body = r.json()
        assert body["changed"] == [] and body["stale"] == [row["key"]]
        assert body["skipped"] == [{"key": row["key"], "reason": "changed"}]
        assert pr.load_ledger(env.root, "lab")["pairs"][row["key"]].get("confirmed") is None
        assert _records(client, entry="knowledge") == []


def test_unconfirm_reject_restore_write_the_words(tmp_path: Path) -> None:
    _env, client = _ready(tmp_path)
    with client:
        row = _live(client)
        sh = _shown(row)
        _review(client, "confirm", [row["key"]], sh)
        assert _review(client, "unconfirm", [row["key"]], sh).json()["changed"] == [row["key"]]
        assert _review(client, "reject", [row["key"]], sh).json()["changed"] == [row["key"]]
        assert _review(client, "restore", [row["key"]], sh).json()["changed"] == [row["key"]]
        verbs = sorted(r["verb"] for r in _records(client))
        assert verbs == ["confirm", "deny", "restore", "unconfirm"]
        assert all(r["kind"] == records.KIND_SEEN_BY_PERSON for r in _records(client))
        rep = _check(client)
        assert rep["mismatches"]["X1"]["count"] == 0 and rep["mismatches"]["X2"]["count"] == 0


def test_the_first_write_failing_fails_the_confirm_and_leaves_the_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env, client = _ready(tmp_path)
    with client:
        row = _live(client)

        async def boom(*a: Any, **k: Any) -> None:
            raise RuntimeError("store down")

        monkeypatch.setattr(record_store, "begin", boom)
        r = _review(client, "confirm", [row["key"]], _shown(row))
        assert r.status_code == 503
        assert pr.load_ledger(env.root, "lab")["pairs"][row["key"]].get("confirmed") is None


def test_a_failure_in_the_middle_removes_the_first_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _env, client = _ready(tmp_path)
    with client:
        row = _live(client)

        def boom(*a: Any, **k: Any) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(pr, "save_ledger", boom)
        r = _review(client, "confirm", [row["key"]], _shown(row))
        assert r.status_code == 500
        assert _records(client, entry="knowledge") == []
        assert _check(client)["mismatches"]["X2"]["count"] == 0


def test_a_failing_close_keeps_the_operation_and_the_sweep_settles_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env, client = _ready(tmp_path)
    with client:
        row = _live(client)
        real = record_store.settle
        calls = {"n": 0}

        async def boom(*a: Any, **k: Any) -> Any:
            calls["n"] += 1
            raise RuntimeError("write failed")

        monkeypatch.setattr(record_store, "settle", boom)
        assert _review(client, "confirm", [row["key"]], _shown(row)).status_code == 200
        monkeypatch.setattr(record_store, "settle", real)
        assert calls["n"] == 1
        assert [r["state"] for r in _records(client, entry="knowledge")] == ["pending"]
        # 起動時の片づけ: 台帳が言葉どおりなので閉じる（何度走らせても同じ）
        import asyncio

        sweepers = env.app.state.record_sweepers
        c = env.app.state.client
        first = asyncio.run(record_store.sweep_pending(c, sweepers))
        assert first["settled"] == 1
        second = asyncio.run(record_store.sweep_pending(c, sweepers))
        assert second["pending"] == 0
        assert [r["state"] for r in _records(client, entry="knowledge")] == ["settled"]


def test_the_sweep_removes_a_write_whose_ledger_never_changed(tmp_path: Path) -> None:
    import asyncio

    env, client = _ready(tmp_path)
    with client:
        row = _live(client)
        c = env.app.state.client
        from asterism import record_ticket as rt

        async def go() -> None:
            async with record_store.person_ticket(c, records.ENTRY_KNOWLEDGE) as t:
                t.declare(
                    rt.Declaration(
                        verb=records.VERB_CONFIRM,
                        fact=rt.ledger_pair_fact("lab", row["key"], "makes"),
                        at="2026-12-01T00:00:00+00:00",
                        says="relation",
                        proposer=(records.AGENT_AI, "m"),
                    )
                )
                await record_store.begin(c, t)
                t.leave_pending = True  # ①のあと落ちた作り物（台帳は変わっていない）

        asyncio.run(go())
        assert [r["state"] for r in _records(client, entry="knowledge")] == ["pending"]
        out = asyncio.run(record_store.sweep_pending(c, env.app.state.record_sweepers))
        assert out["aborted"] == 1
        assert _records(client, entry="knowledge") == []
        assert (
            asyncio.run(record_store.sweep_pending(c, env.app.state.record_sweepers))["pending"]
            == 0
        )


# ---------------------------------------------------------------------------
# 内部の呼びが札を運ぶ（取り込み元を外す）


def test_removing_an_import_retracts_under_the_persons_ticket(tmp_path: Path) -> None:
    env = _RealEnv(tmp_path)
    with TestClient(env.app, headers=_AUTH) as client:
        env.copy(client)
        placed = client.get(
            "/api/records/placements", params={"kind": "design", "limit": 100}
        ).json()["rows"]
        assert placed and {r["outcome"] for r in placed} == {"placed"}
        r = client.delete("/api/knowledge-imports/lab")
        assert r.status_code == 200, r.text
        rows = client.get(
            "/api/records/placements", params={"kind": "design", "limit": 100}
        ).json()["rows"]
        removed = [x for x in rows if x["outcome"] == "removed"]
        # 取り込み元を外すのは人の操作: 人の札が運ばれ、取り下げは人が外した事になる
        assert removed and all(x["by"].startswith("person:") for x in removed)
        assert not any(x["by"].startswith("machine:") for x in rows if x["outcome"] == "removed")
        assert _check(client)["mismatches"]["X1"]["count"] == 0


# ---------------------------------------------------------------------------
# 話の 1 行の ✓


def _chat_env(tmp_path: Path):
    """本物の Oxigraph を差し込んだ話の環境（``test_chat_scope`` の AI の台本を使う）。"""
    from tests.test_chat_scope import _ScopeLLM
    from tests.test_themes_api import KEY
    from tests.test_themes_api import _settings as theme_settings

    store = ox.Store()
    llm = _ScopeLLM()
    app = build_app(
        theme_settings(tmp_path),
        oxigraph_client=_OxClient(store),
        start_watcher=False,
        llm_factory=lambda key: llm,
    )
    return TestClient(app, headers={**_AUTH, **KEY}), store


def _one_row_confirm(tmp_path: Path):
    from asterism import themes

    from tests.test_chat_api import _say
    from tests.test_chat_scope import _approved_session

    client, _store = _chat_env(tmp_path)
    root = tmp_path / "registry"
    client.__enter__()
    sid, iris = _approved_session(client)
    out = _say(client, sid, "ナノ析出物を足して", scope={"node": "t|" + iris["格子熱伝導率"]})
    turn = out["turn"]
    draft = themes.load_draft(root, out["session"]["draft_id"])
    lattice = next(c["key"] for c in draft["concepts"] if c["label_ja"] == "格子熱伝導率")
    only = {"relations": [{"from": "n1", "rel": "lowers", "to": lattice}], "concepts": []}
    return client, sid, turn, only


def test_one_row_confirm_writes_a_seen_by_person_record_for_the_line(tmp_path: Path) -> None:
    client, sid, turn, only = _one_row_confirm(tmp_path)
    with client:
        r = client.post(f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm", json={"only": only})
        assert r.status_code == 200 and r.json()["commit"] is not None, r.text
        at_only = r.json()["commit"]["at"]
        rows = [
            x
            for x in _records(client, entry="chat")
            if x["fact"]["kind"] == "line" and x["when"] == records.normalize_time(at_only)
        ]
        assert len(rows) == 1  # 押した 1 行の線だけ（承認済みの話の前の手番の行は別の時刻）
        got = rows[0]
        assert got["verb"] == "confirm" and got["kind"] == records.KIND_SEEN_BY_PERSON
        assert got["state"] == "settled" and got["placed"] is True
        assert got["proposal"]["says"] == "relation"
        assert got["proposal"]["by"]["kind"] == "ai"
        # 確かめた時刻は手番の commit.at と同じ値
        from asterism import chat_sessions

        sess = chat_sessions.load_session(tmp_path / "registry", sid)
        t = next(x for x in sess["turns"] if x["id"] == turn["id"])
        assert got["when"] == records.normalize_time(t["confirmed"][0]["at"])
        # 一緒に入る両端の用語には確かめを作らない
        assert [x for x in _records(client) if x["fact"]["kind"] == "term"] == []
        rep = _check(client)
        assert rep["mismatches"]["X1"]["count"] == 0 and rep["mismatches"]["X2"]["count"] == 0
        # 用語は線の提案の前提として確認済み（R2 の前提だけ）。置かれていて確かめが無い線は無い
        assert rep["reports"]["R1"]["count"] == 0


def test_one_row_confirm_fails_when_the_first_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, sid, turn, only = _one_row_confirm(tmp_path)
    with client:

        async def boom(*a: Any, **k: Any) -> None:
            raise RuntimeError("store down")

        def n_placed() -> int:
            return len(client.get("/api/records/placements", params={"limit": 1000}).json()["rows"])

        before = n_placed()
        monkeypatch.setattr(record_store, "begin", boom)
        r = client.post(f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm", json={"only": only})
        assert r.status_code == 503, r.text
        monkeypatch.undo()
        # 今の正は変わらない: 線も用語も増えていない・手番は提案のまま
        assert n_placed() == before
        from asterism import chat_sessions

        sess = chat_sessions.load_session(tmp_path / "registry", sid)
        assert next(x for x in sess["turns"] if x["id"] == turn["id"])["state"] == "proposed"


def test_revert_of_a_confirmed_turn_writes_unconfirm_only_where_a_proposal_exists(
    tmp_path: Path,
) -> None:
    client, sid, turn, only = _one_row_confirm(tmp_path)
    with client:
        r = client.post(f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm", json={"only": only})
        assert r.status_code == 200
        # 返事全体も確認して、確認済みの手番にしてから戻す
        r2 = client.post(f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm", json={})
        assert r2.status_code == 200, r2.text
        rv = client.post(f"/api/chat/sessions/{sid}/turns/{turn['id']}/revert")
        assert rv.status_code == 200, rv.text
        rows = _records(client, entry="chat")
        verbs = sorted(x["verb"] for x in rows)
        mine = [x for x in rows if x["batch"]["key"] == turn["batch"]]
        confirms = [x for x in mine if x["verb"] == "confirm"]
        assert confirms and len([x for x in mine if x["verb"] == "unconfirm"]) == len(confirms)
        assert verbs.count("unconfirm") == len(confirms)
        un = next(x for x in rows if x["verb"] == "unconfirm")
        assert un["kind"] == records.KIND_DECIDED_BY_PERSON
        assert un["basis"] == records.BASIS_NO_FINGERPRINT
        rep = _check(client)
        assert rep["mismatches"]["X1"]["count"] == 0 and rep["mismatches"]["X2"]["count"] == 0


def test_a_batch_record_is_written_without_a_confirmation(tmp_path: Path) -> None:
    import asyncio

    store = ox.Store()
    c = _OxClient(store)

    async def go() -> None:
        await record_store.try_record_batch(
            c,
            entry=records.ENTRY_WATCH,
            batch_key="append:ds:1",
            sender=(records.AGENT_MACHINE, "watch"),
            round_kind=records.ROUND_APPEND,
            count=7,
        )

    asyncio.run(go())
    res = asyncio.run(
        c.sparql_select(
            f"SELECT ?k ?c ?e WHERE {{ GRAPH <{records.RECORDS_GRAPH}> {{ ?b a "
            f"<{records.rec('Batch')}> ; <{records.rec('roundKind')}> ?k ; "
            f"<{records.rec('count')}> ?c ; <{records.rec('entry')}> ?e }} }}"
        )
    )
    (row,) = res["results"]["bindings"]
    assert (row["k"]["value"], row["c"]["value"], row["e"]["value"]) == ("append", "7", "watch")
    assert asyncio.run(record_store.pending_confirmations(c)) == []
    # 確かめも置いた記録も作らない
    assert asyncio.run(record_store.list_confirmations(c)) == []
    assert asyncio.run(record_store.list_placements(c)) == []
    # 壊れた引数でも操作を失敗にしない（ログだけ）
    asyncio.run(
        record_store.try_record_batch(
            c, entry="x", batch_key="k", sender=("a", "b"), round_kind="bogus", count=1
        )
    )


def test_one_row_confirm_failing_in_the_middle_removes_the_first_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from asterism import themes

    client, sid, turn, only = _one_row_confirm(tmp_path)
    with client:

        async def boom(*a: Any, **k: Any) -> None:
            raise RuntimeError("write failed")

        baseline = [x for x in _records(client, entry="chat") if x["verb"] == "confirm"]
        monkeypatch.setattr(themes, "assert_alignment", boom)
        r = client.post(f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm", json={"only": only})
        assert r.status_code == 502, r.text
        monkeypatch.undo()
        assert [x for x in _records(client) if x["state"] == "pending"] == []
        now = [x for x in _records(client, entry="chat") if x["verb"] == "confirm"]
        assert len(now) == len(baseline)
        rep = _check(client)
        assert rep["mismatches"]["X1"]["count"] == 0 and rep["mismatches"]["X2"]["count"] == 0


def test_one_row_confirm_failing_to_close_succeeds_and_the_sweep_settles_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    client, sid, turn, only = _one_row_confirm(tmp_path)
    with client:
        real = record_store.settle

        async def boom(*a: Any, **k: Any) -> Any:
            raise RuntimeError("write failed")

        monkeypatch.setattr(record_store, "settle", boom)
        r = client.post(f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm", json={"only": only})
        assert r.status_code == 200 and r.json()["commit"] is not None, r.text
        monkeypatch.setattr(record_store, "settle", real)
        assert [x["state"] for x in _records(client, entry="chat")].count("pending") == 1
        app = client.app
        out = asyncio.run(record_store.sweep_pending(app.state.client, app.state.record_sweepers))
        assert out["settled"] == 1
        asyncio.run(record_store.sync_placements(app.state.client))
        assert {x["state"] for x in _records(client, entry="chat")} == {"settled"}
        assert _check(client)["mismatches"]["X1"]["count"] == 0


def test_classify_rows_tells_shown_collapsed_grounding_and_other_turn() -> None:
    from asterism_api import chat_turns

    ops = [
        {"op": "add_relation", "from": f"c{i}", "rel": "lowers", "to": "c0"} for i in range(1, 9)
    ]
    turn = {"id": "t2", "reply": {"ops": ops}}
    rels = [{"from": f"c{i}", "rel": "lowers", "to": "c0"} for i in range(1, 9)]
    rels.append({"from": "c9", "rel": "lowers", "to": "c0", "turn": "t1"})
    rels.append({"from": "c1", "rel": "isA", "to": "std:xyz"})
    rels.append({"from": "c1", "rel": "affects", "to": "c2"})
    draft = {
        "concepts": [{"key": f"c{i}"} for i in range(0, 10)],
        "relations": rels,
    }
    got = chat_turns.classify_rows(turn, draft)
    k = chat_turns.themes.draft_rel_key
    assert got[k("c1", "lowers", "c0")] == chat_turns.ROW_SENTENCE_SHOWN
    assert got[k("c6", "lowers", "c0")] == chat_turns.ROW_SENTENCE_SHOWN
    assert got[k("c7", "lowers", "c0")] == chat_turns.ROW_SENTENCE_COLLAPSED
    assert got[k("c9", "lowers", "c0")] == chat_turns.ROW_OTHER_TURN
    assert got[k("c1", "isA", "std:xyz")] == chat_turns.ROW_GROUNDING
    assert got[k("c1", "affects", "c2")] == chat_turns.ROW_UNKNOWN


def test_x3_catches_a_ledger_confirmation_that_has_no_record(tmp_path: Path) -> None:
    """台帳で確認済み（T0 より後）なのに確かめの記録が無い組を、X3 が数える（わざと壊す）。"""
    _env, client = _ready(tmp_path)
    with client:
        row = _live(client)
        # 記録を通さずに、台帳へ確認を書き込む（確認の口を通らない道の作り物）
        led = pr.load_ledger(_env.root, "lab")
        led["pairs"][row["key"]]["confirmed"] = {
            "rel": row["rel"],
            "from": row["from"]["id"],
            "to": row["to"]["id"],
            "at": "2999-01-01T00:00:00+00:00",
            "by": "user",
            "evidence": [],
        }
        pr.save_ledger(_env.root, led, at="2999-01-01T00:00:00+00:00")
        rep = _check(client)
        x3 = rep["mismatches"]["X3"]
        assert x3["count"] == 1 and x3["covers"][0] == "knowledge" and x3["unreadable_ledgers"] == 0
        assert rep["ok_so_far"] is False
        # 確認の口を通せば、X3 は 0 に戻る
        assert _review(client, "unconfirm", [row["key"]]).status_code == 200
        assert _check(client)["mismatches"]["X3"]["count"] == 0


# ---------------------------------------------------------------------------
# 表（公開・取り下げ・戻す・削除）


def test_table_publish_retract_reinstate_delete_write_decided_records(tmp_path: Path) -> None:
    from tests.test_upper_questions import _app, _dataset, _stage

    dsid = _dataset(tmp_path)
    app, store = _app(tmp_path)
    _stage(tmp_path, store, dsid)
    with TestClient(app, headers=_AUTH) as client:
        assert client.post(f"/api/datasets/{dsid}/promote").status_code == 200
        _stage(tmp_path, store, dsid, seq=2)
        assert client.post(f"/api/datasets/{dsid}/promote").status_code == 200
        assert client.post(f"/api/datasets/{dsid}/retract").status_code == 200
        assert client.post(f"/api/datasets/{dsid}/reinstate").status_code == 200
        assert client.delete(f"/api/datasets/{dsid}", params={"force": "true"}).status_code == 200
        rows = _records(client, entry="table")
        by_verb = sorted((r["verb"], r["basis"]) for r in rows)
        assert by_verb == sorted(
            [
                ("confirm", "no-fingerprint"),
                ("confirm", "no-fingerprint"),
                ("retract", "no-screen"),
                ("reinstate", "no-screen"),
                ("retract", "no-screen"),
            ]
        )
        assert all(r["kind"] == records.KIND_DECIDED_BY_PERSON for r in rows)
        assert all(r["state"] == "settled" for r in rows)
        assert {r["outcome"] for r in rows} == {"", "deleted"}
        # 新しい版の提案は、前の版の事実を置き換える
        v2 = next(
            r for r in rows if r["verb"] == "confirm" and r["fact"]["parts"][1].endswith("/v2")
        )
        detail = client.get(f"/api/records/facts/{v2['fact']['id']}").json()
        assert detail["proposals"][0]["replaces"]
        v1 = next(
            r for r in rows if r["verb"] == "confirm" and r["fact"]["parts"][1].endswith("/v1")
        )
        d1 = client.get(f"/api/records/facts/{v1['fact']['id']}").json()
        assert d1["proposals"][0]["replaces"] == []  # 最初の版は何も置き換えない
        rep = _check(client)
        assert rep["mismatches"]["X1"]["count"] == 0 and rep["mismatches"]["X2"]["count"] == 0


def test_no_screen_entries_write_decided_records(tmp_path: Path) -> None:
    """画面が無い人の入口（つながり・用語）は「人が決めた・画面なし」。誰が＝鍵を持つ呼び手。"""
    from tests.test_upper_questions import _app, _mint

    app, _ = _app(tmp_path)
    with TestClient(app, headers=_AUTH) as client:
        body = {
            "source": "https://example.org/onto#A",
            "target": "https://example.org/onto#B",
            "relation": "equivalentClass",
        }
        assert client.post("/api/crosswalk/align", json=body).status_code == 200
        assert client.post("/api/crosswalk/align", json={**body, "remove": True}).status_code == 200
        _mint(client, "specimen")
        client.put("/api/vocab/terms/specimen/role", json={"role": "material"})
        assert client.delete("/api/vocab/shared/specimen").status_code == 204
        rows = _records(client)
        got = sorted((r["entry"] if "entry" in r else r["batch"]["entry"], r["verb"]) for r in rows)
        assert ("manual-line", "confirm") in got and ("manual-line", "unconfirm") in got
        assert ("vocab", "confirm") in got and ("vocab", "unconfirm") in got
        assert all(r["kind"] == records.KIND_DECIDED_BY_PERSON for r in rows)
        assert all(r["basis"] == records.BASIS_NO_SCREEN for r in rows)
        assert {r["who"]["name"] for r in rows} == {"key-holder"}
        assert all(r["state"] == "settled" for r in rows)
        assert _check(client)["mismatches"]["X1"]["count"] == 0


def test_unconfirm_of_a_pair_confirmed_before_the_records_writes_a_word_on_the_pair(
    tmp_path: Path,
) -> None:
    """記録の無い時代に確認された組を取り消す: 前の確かめは作らず、組の事実への言葉だけを書く。"""
    env, client = _ready(tmp_path)
    with client:
        row = _live(client)
        led = pr.load_ledger(env.root, "lab")
        led["pairs"][row["key"]]["confirmed"] = {
            "rel": row["rel"],
            "from": row["from"]["id"],
            "to": row["to"]["id"],
            "at": "2020-01-01T00:00:00+00:00",
            "by": "user",
            "evidence": [],
        }
        pr.save_ledger(env.root, led, at="2020-01-01T00:00:00+00:00")
        assert _review(client, "unconfirm", [row["key"]]).json()["changed"] == [row["key"]]
        rows = _records(client, entry="knowledge")
        assert [r["verb"] for r in rows] == ["unconfirm"]
        assert rows[0]["proposal"] is None and rows[0]["fact"]["kind"] == "ledger-pair"
        assert _check(client)["mismatches"]["X2"]["count"] == 0


def test_relation_catalog_add_update_retire_delete_write_records(tmp_path: Path) -> None:
    from tests.test_upper_questions import _app

    app, _ = _app(tmp_path)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/relations",
            json={"label": {"ja": "試す"}, "definition": {"ja": "AがBを試す"}},
        )
        assert r.status_code == 201, r.text
        name = r.json()["relation"]["name"]
        assert (
            client.patch(f"/api/relations/{name}", json={"label": {"ja": "確かめる"}}).status_code
            == 200
        )
        assert client.post(f"/api/relations/{name}/retire").status_code == 200
        assert client.delete(f"/api/relations/{name}").status_code == 200
        rows = _records(client, entry="relation-catalog")
        assert sorted(x["verb"] for x in rows) == ["confirm", "confirm", "retire", "retract"]
        assert all(x["kind"] == records.KIND_SEEN_BY_PERSON for x in rows)
        assert {x["outcome"] for x in rows} == {"", "deleted"}
        rep = _check(client)
        assert rep["mismatches"]["X1"]["count"] == 0 and rep["mismatches"]["X2"]["count"] == 0


def test_confirm_from_the_answer_band_marks_unnamed_pairs(tmp_path: Path) -> None:
    """答えの帯: 名前を出していなかった組は decided・unnamed。"""
    _env, client = _ready(tmp_path)
    with client:
        row = _live(client)
        body = {"action": "confirm", "keys": [row["key"]], "unnamed": [row["key"]]}
        assert client.post(f"{_URL}/review", json=body).status_code == 200
        (got,) = _records(client, entry="knowledge")
        assert got["kind"] == records.KIND_DECIDED_BY_PERSON and got["basis"] == "unnamed"


def test_every_declaring_entry_has_a_sweep_rule(tmp_path: Path) -> None:
    """確かめを宣言する入口の全部に、片づけの決まりが登録されている（決まりの無い入口の
    ``pending`` が残らない）。"""
    from tests.test_upper_questions import _app

    app, _ = _app(tmp_path)
    with TestClient(app, headers=_AUTH):
        registered = set(app.state.record_sweepers)
        assert registered >= records.DECLARING_ENTRIES, records.DECLARING_ENTRIES - registered
        assert registered <= set(records.ENTRIES)


def test_store_state_sweep_settles_what_matches_and_aborts_what_does_not(
    tmp_path: Path,
) -> None:
    """表・つながり・用語の片づけ: 公開のあと③だけ落ちた物は閉じ、②が起きなかった物は消す。"""
    import asyncio

    from tests.test_upper_questions import _app, _dataset, _stage

    dsid = _dataset(tmp_path)
    app, store = _app(tmp_path)
    _stage(tmp_path, store, dsid)
    real = record_store.settle

    async def boom(*a: Any, **k: Any) -> Any:
        raise RuntimeError("write failed")

    with TestClient(app, headers=_AUTH) as client:
        record_store.settle = boom  # type: ignore[assignment]
        try:
            assert client.post(f"/api/datasets/{dsid}/promote").status_code == 200
        finally:
            record_store.settle = real  # type: ignore[assignment]
        assert [r["state"] for r in _records(client, entry="table")] == ["pending"]
        c = app.state.client
        out = asyncio.run(record_store.sweep_pending(c, app.state.record_sweepers))
        assert out["settled"] == 1
        assert asyncio.run(record_store.sweep_pending(c, app.state.record_sweepers))["pending"] == 0
        # 公開が起きなかった（版がストアに無い）書きかけは消す
        from asterism import record_ticket as rt

        async def go() -> None:
            async with record_store.person_ticket(c, records.ENTRY_TABLE) as t:
                t.declare(
                    rt.Declaration(
                        verb=records.VERB_CONFIRM,
                        fact=rt.design_fact("nope", "https://example.org/v1"),
                        at="2026-12-01T00:00:00+00:00",
                        says="design",
                        kind=records.KIND_DECIDED_BY_PERSON,
                        basis=records.BASIS_NO_FINGERPRINT,
                    )
                )
                await record_store.begin(c, t)
                t.leave_pending = True

        asyncio.run(go())
        out = asyncio.run(record_store.sweep_pending(c, app.state.record_sweepers))
        assert out["aborted"] == 1


def test_whole_reply_confirm_writes_seen_for_the_top_six_and_skips_one_by_one_rows(
    tmp_path: Path,
) -> None:
    """返事全体の ✓: 1 行ずつ ✓ 済みの行には確かめを重ねず、残りの行（先頭 6 件）は見て確かめた。"""
    client, sid, turn, only = _one_row_confirm(tmp_path)
    with client:
        r1 = client.post(
            f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm", json={"only": only}
        )
        assert r1.status_code == 200
        before = [x for x in _records(client, entry="chat") if x["verb"] == "confirm"]
        r2 = client.post(f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm", json={})
        assert r2.status_code == 200, r2.text
        after = [x for x in _records(client, entry="chat") if x["verb"] == "confirm"]
        # 1 行ずつ ✓ 済みの行は、確かめを重ねない
        assert len(after) == len(before)
        rep = _check(client)
        assert rep["mismatches"]["X1"]["count"] == 0 and rep["mismatches"]["X2"]["count"] == 0


def test_server_and_ui_sentence_limit_are_both_six() -> None:
    """UI とサーバの ``SENTENCE_LIMIT`` は同じ定数から来ない。両方を固定する。"""
    import re

    from asterism_api import chat_turns

    ui = (Path(__file__).resolve().parents[2] / "ui" / "src" / "chat" / "ReplyCard.tsx").read_text(
        encoding="utf-8"
    )
    m = re.search(r"export const SENTENCE_LIMIT = (\d+)", ui)
    assert m and int(m.group(1)) == chat_turns.SENTENCE_LIMIT == 6


def test_x3_covers_one_row_confirms_and_catches_a_missing_record(tmp_path: Path) -> None:
    import asyncio

    client, sid, turn, only = _one_row_confirm(tmp_path)
    with client:
        r = client.post(f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm", json={"only": only})
        assert r.status_code == 200
        x3 = _check(client)["mismatches"]["X3"]
        assert "chat-one-row" in x3["covers"] and x3["checked_chat_rows"] >= 1
        assert x3["count"] == 0
        # わざと壊す: 1 行の ✓ の確かめを消すと、X3 が数える
        from asterism import records as rc

        c = client.app.state.client
        asyncio.run(
            c.sparql_update(
                f"DELETE WHERE {{ GRAPH <{rc.RECORDS_GRAPH}> {{ ?c a <{rc.rec('Confirmation')}> ; "
                f"<{rc.rec('verb')}> ?v ; ?p ?o }} }}"
            )
        )
        assert _check(client)["mismatches"]["X3"]["count"] >= 1


def test_suggested_lines_apply_hit_directly_is_decided_without_a_screen(tmp_path: Path) -> None:
    """apply の口を直に叩く道には画面が無い（画面はこの口を呼ばない）。見て確かめたにしない。"""
    from tests.test_sky_suggestions_api import _mint as mint_labeled
    from tests.test_upper_questions import _app, _dataset, _stage

    dsid = _dataset(tmp_path)
    app, store = _app(tmp_path)
    _stage(tmp_path, store, dsid)
    with TestClient(app, headers=_AUTH) as client:
        mint_labeled(client, "specimen", "試料", "class")
        assert client.post(f"/api/datasets/{dsid}/promote").status_code == 200
        got = client.get("/api/sky/suggestions").json()["suggestions"]
        item = {k: got[0][k] for k in ("subject", "term", "relation")}
        r = client.post("/api/sky/suggestions/apply", json={"items": [item]})
        assert r.status_code == 200 and r.json()["applied"] == 1
        rows = [x for x in _records(client, entry="suggested-lines") if x["fact"]["kind"] == "line"]
        assert len(rows) == 1
        assert rows[0]["kind"] == records.KIND_DECIDED_BY_PERSON
        assert rows[0]["basis"] == records.BASIS_NO_SCREEN
        assert rows[0]["proposal"]["by"] == {"kind": "machine", "name": "suggested-lines"}
        assert _check(client)["mismatches"]["X1"]["count"] == 0


def test_suggested_lines_sentence_limit_matches_the_ui() -> None:
    import re

    from asterism_api import sky_suggestions_routes as s

    ui = (Path(__file__).resolve().parents[2] / "ui" / "src" / "chat" / "ReplyCard.tsx").read_text(
        encoding="utf-8"
    )
    assert int(re.search(r"SENTENCE_LIMIT = (\d+)", ui).group(1)) == s.SENTENCE_LIMIT
