"""確かめの記録を書く入口の残り（論文の ✓・添えた表の ✓・テーマ・相談の図・置き場・取り消しの片づけ）。

作り物の話・表・論文で API を通し、``GET /api/records``・``/api/records/check`` から見る。
契約: ``ui-redesign-2026-10-19/contracts/prP0-step2-contract.md`` §3.3・§4・§6・§8・§13。
"""

# ruff: noqa: E501
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from asterism import chat_sessions, record_store, records
from fastapi.testclient import TestClient

from tests.test_chat_attach import KEY, PRICES, _app, _mint, _new, _run, _Stub, _turn
from tests.test_chat_paper import _confirm, _paper, _TwoStep
from tests.test_crosswalk_api import _AUTH


def _recs(client: TestClient, **params: Any) -> list[dict]:
    r = client.get("/api/records", params={"limit": 1000, **params})
    assert r.status_code == 200, r.text
    return r.json()["rows"]


def _check(client: TestClient) -> dict:
    r = client.get("/api/records/check")
    assert r.status_code == 200, r.text
    return r.json()


def _undeclared(client: TestClient) -> dict[str, int]:
    """R2 の ``undeclared``（人の操作の札が置いたが、確かめを宣言していない）を種類ごとに。"""
    by_kind = _check(client)["reports"]["R2"]["by_kind"]
    return {k: v["undeclared"] for k, v in by_kind.items() if v.get("undeclared")}


# ---------------------------------------------------------------------------
# 論文の ✓


def test_paper_confirm_writes_the_version_and_the_paper_rows(tmp_path: Path) -> None:
    """論文の ✓: 論文の表の公開（版）＝決めた（指紋なし）／論文の手番の行＝返事全体と同じ分け方。"""
    app, _ = _app(tmp_path, _TwoStep())
    with TestClient(app, headers=_AUTH) as client:
        sid = _new(client)
        turn = _paper(client, sid)
        # 行に手番の印が入っている（論文の手番の行を見分ける足すだけの欄）
        draft = chat_sessions.load_session(tmp_path / "registry", sid)["draft_id"]
        from asterism import themes

        rels = themes.load_draft(tmp_path / "registry", draft)["relations"]
        assert rels and all(r.get("turn") == turn["id"] for r in rels)
        r = _confirm(client, sid, turn["id"])
        assert r.status_code == 200 and r.json()["turn"]["state"] == "confirmed", r.text
        rows = _recs(client, entry="paper")
        ver = [x for x in rows if x["fact"]["kind"] == "design"]
        assert len(ver) == 1
        assert ver[0]["kind"] == records.KIND_DECIDED_BY_PERSON
        assert ver[0]["basis"] == records.BASIS_NO_FINGERPRINT and ver[0]["state"] == "settled"
        lines = [x for x in rows if x["fact"]["kind"] == "line"]
        assert len(lines) == 3 and all(x["verb"] == "confirm" for x in lines)
        # 返事の文は用語 4 件＋関係 3 件。先頭 6 件に入る関係 2 件は見た・7 件目は折りたたみの中
        got = sorted((x["kind"], x["basis"]) for x in lines)
        assert got == [
            (records.KIND_DECIDED_BY_PERSON, records.BASIS_COLLAPSED),
            (records.KIND_SEEN_BY_PERSON, ""),
            (records.KIND_SEEN_BY_PERSON, ""),
        ]
        assert all(x["state"] == "settled" for x in rows)
        rep = _check(client)
        assert rep["mismatches"]["X1"]["count"] == 0 and rep["mismatches"]["X2"]["count"] == 0
        assert rep["mismatches"]["X3"]["count"] == 0
        assert _undeclared(client) == {}
        # 接地の線・用語には確かめを作らない
        assert [x for x in rows if x["fact"]["kind"] == "term"] == []


def test_paper_confirm_sweeps_another_turns_rows_as_decided(tmp_path: Path) -> None:
    """論文より前の未確認の手番の行（別の手番の印）は、巻き込まれた物＝決めた（swept）。"""
    from asterism_api import chat_turns

    paper_turn = {"id": "p1"}
    draft = {
        "concepts": [{"key": "a"}, {"key": "b"}, {"key": "c"}],
        "relations": [
            {"from": "a", "rel": "affects", "to": "b", "turn": "p1"},
            {"from": "b", "rel": "affects", "to": "c", "turn": "other"},
            {"from": "a", "rel": "affects", "to": "c"},  # 印が無い古い行
        ],
    }
    got = chat_turns.classify_rows(paper_turn, draft)
    cls = {k[0] + k[2]: v for k, v in got.items()}
    assert cls["ab"] == chat_turns.ROW_UNKNOWN  # この手番の印はあるが、返事の文に当たらない
    assert cls["bc"] == chat_turns.ROW_OTHER_TURN
    assert cls["ac"] == chat_turns.ROW_UNKNOWN  # 印が無い行は decided・no-fingerprint
    assert (
        chat_turns._BASIS_OF_CLASS[chat_turns.ROW_OTHER_TURN] == records.BASIS_SWEPT_BY_OTHER_TURN
    )
    assert chat_turns._BASIS_OF_CLASS[chat_turns.ROW_UNKNOWN] == records.BASIS_NO_FINGERPRINT


def test_paper_confirm_failing_in_the_first_write_fails_with_503(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _ = _app(tmp_path, _TwoStep())
    with TestClient(app, headers=_AUTH) as client:
        sid = _new(client)
        turn = _paper(client, sid)
        dsid = turn["attachment"]["dataset_id"]

        async def boom(*a: Any, **k: Any) -> None:
            raise RuntimeError("store down")

        monkeypatch.setattr(record_store, "begin", boom)
        r = _confirm(client, sid, turn["id"])
        assert r.status_code == 503, r.text
        monkeypatch.undo()
        meta = json.loads((tmp_path / "registry" / dsid / "meta.json").read_text())
        assert not meta.get("promoted")  # 今の正は変わらない（公開していない）
        assert _turn(client, sid, turn["id"])["state"] == "proposed"
        assert _check(client)["mismatches"]["X2"]["count"] == 0


# ---------------------------------------------------------------------------
# 話に添えた表の ✓


def test_attached_table_confirm_writes_the_version_and_the_chosen_binding_line(
    tmp_path: Path,
) -> None:
    app, _ = _app(tmp_path, _Stub())
    with TestClient(app, headers=_AUTH) as client:
        _mint(client, "price", "価格の値", "property")
        sid = _new(client)
        turn = _run(client, sid, "価格表.csv", PRICES)
        r = client.post(
            f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm",
            json={"bindings": [{"column": "価格", "decided": "bind"}]},
            headers=KEY,
        )
        assert r.status_code == 200, r.text
        rows = _recs(client, entry="chat")
        ver = [x for x in rows if x["fact"]["kind"] == "design"]
        assert len(ver) == 1 and ver[0]["kind"] == records.KIND_DECIDED_BY_PERSON
        assert ver[0]["basis"] == records.BASIS_NO_FINGERPRINT
        lines = [x for x in rows if x["fact"]["kind"] == "line"]
        assert len(lines) == 1 and lines[0]["kind"] == records.KIND_SEEN_BY_PERSON
        assert lines[0]["proposal"]["by"] == {"kind": "machine", "name": "name-match"}
        assert lines[0]["placed"] is True  # 公開の中の当てはめで線が置かれた
        assert all(x["state"] == "settled" for x in rows)
        rep = _check(client)
        assert rep["mismatches"]["X1"]["count"] == 0 and rep["mismatches"]["X2"]["count"] == 0
        assert _undeclared(client) == {}


def test_attached_table_binding_the_request_did_not_carry_gets_no_confirmation(
    tmp_path: Path,
) -> None:
    """要求の bindings に載っていない結ぶ列（機械の既定のまま）には確かめを作らない。"""
    app, _ = _app(tmp_path, _Stub())
    with TestClient(app, headers=_AUTH) as client:
        _mint(client, "price", "価格の値", "property")
        sid = _new(client)
        turn = _run(client, sid, "価格表.csv", PRICES)
        r = client.post(
            f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm", json={}, headers=KEY
        )
        assert r.status_code == 200, r.text
        rows = _recs(client, entry="chat")
        assert [x for x in rows if x["fact"]["kind"] == "line"] == []
        assert len([x for x in rows if x["fact"]["kind"] == "design"]) == 1


def test_attached_table_confirm_failing_in_the_first_write_fails_with_503(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _ = _app(tmp_path, _Stub())
    with TestClient(app, headers=_AUTH) as client:
        sid = _new(client)
        turn = _run(client, sid, "価格表.csv", PRICES)
        dsid = turn["attachment"]["dataset_id"]

        async def boom(*a: Any, **k: Any) -> None:
            raise RuntimeError("store down")

        monkeypatch.setattr(record_store, "begin", boom)
        r = client.post(
            f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm", json={}, headers=KEY
        )
        assert r.status_code == 503, r.text
        monkeypatch.undo()
        assert not json.loads((tmp_path / "registry" / dsid / "meta.json").read_text()).get(
            "promoted"
        )


def _run_sync(coro: Any) -> Any:
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# テーマ・相談の図（ホーム）・置き場


def test_theme_direct_commit_and_removal_write_decided_no_screen_records(tmp_path: Path) -> None:
    from tests.test_themes_api import Q_LOWER, _heat_body
    from tests.test_themes_api import _app as theme_app

    app, _ = theme_app(tmp_path)
    with TestClient(app, headers=_AUTH) as client:
        d = client.post(
            "/api/themes/drafts", json={"label": "熱電材料", "questions": [Q_LOWER]}
        ).json()
        r = client.post(f"/api/themes/{d['id']}/commit", json=_heat_body())
        assert r.status_code == 201, r.text
        lines = [x for x in _recs(client, entry="chat") if x["fact"]["kind"] == "line"]
        # 6 本のうち、標準の語への接地の線（機械が足す）には確かめを作らない
        assert len(lines) == r.json()["lines"] - 1 == 5
        assert {(x["kind"], x["basis"]) for x in lines} == {
            (records.KIND_DECIDED_BY_PERSON, records.BASIS_NO_SCREEN)
        }
        assert {x["proposal"]["by"]["kind"] for x in lines} == {"ai"}  # ai_drafted の下書き
        assert _check(client)["mismatches"]["X2"]["count"] == 0
        assert _undeclared(client) == {}  # 用語は線の提案の前提として確認済み
        # テーマを取り除く: 実際に外した線・用語だけ（ほかのテーマが持つ物は何も書かない）
        rm = client.delete(f"/api/themes/{d['id']}")
        assert rm.status_code == 200, rm.text
        removed = rm.json()
        un = [x for x in _recs(client, entry="chat") if x["verb"] == "unconfirm"]
        n_lines = len(removed["removed_relations"])
        n_terms = len(removed["removed_concepts"])
        assert n_lines > 0 and n_terms > 0
        # 外れた 6 本のうち、確かめのある 5 本（接地の線は確かめが無いので何も書かない）
        assert len([x for x in un if x["fact"]["kind"] == "line"]) == n_lines - 1 == 5
        assert len([x for x in un if x["fact"]["kind"] == "term"]) == n_terms
        assert all(x["kind"] == records.KIND_DECIDED_BY_PERSON for x in un)
        assert all(x["basis"] == records.BASIS_NO_SCREEN for x in un)
        rep = _check(client)
        assert rep["mismatches"]["X1"]["count"] == 0 and rep["mismatches"]["X2"]["count"] == 0


def test_theme_removal_writes_nothing_for_a_line_another_theme_keeps(tmp_path: Path) -> None:
    from asterism import themes

    from tests.test_themes_api import Q_LOWER, _heat_body
    from tests.test_themes_api import _app as theme_app

    app, _ = theme_app(tmp_path)
    with TestClient(app, headers=_AUTH) as client:
        a = client.post("/api/themes/drafts", json={"label": "A", "questions": [Q_LOWER]}).json()
        assert client.post(f"/api/themes/{a['id']}/commit", json=_heat_body()).status_code == 201
        # 同じ線・用語をもう 1 つのテーマも持つ
        root = tmp_path / "registry"
        data = themes.load_themes_file(root)
        mine = next(t for t in data["themes"] if t["id"] == a["id"])
        data["themes"].append({**mine, "id": "other", "label": "別", "questions": []})
        themes._save_themes(root, data)
        rm = client.delete(f"/api/themes/{a['id']}")
        assert rm.status_code == 200, rm.text
        out = rm.json()
        assert out["kept_relations"] and out["removed_relations"] == []
        un = [x for x in _recs(client, entry="chat") if x["verb"] == "unconfirm"]
        assert un == []  # 外れなかった線・用語の確かめは何も書かない（①のあと取りやめる）
        rep = _check(client)
        assert rep["mismatches"]["X2"]["count"] == 0 and rep["mismatches"]["X1"]["count"] == 0


def test_home_consult_apply_writes_decided_no_screen_for_lines_that_were_applied(
    tmp_path: Path,
) -> None:
    from tests.test_consult_graph_api import KEY as CKEY
    from tests.test_consult_graph_api import _app as consult_app
    from tests.test_consult_graph_api import _home_terms

    app, _ = consult_app(tmp_path)
    ops = [
        {"op": "add_relation", "from": "lattice", "rel": "part", "to": "thermal", "reason": "一部"},
        # 閉じた規則（種類の食い違い）で落ちる行の確かめは残らない
        {"op": "add_relation", "from": "scatter", "rel": "part", "to": "lattice", "reason": ""},
    ]
    with TestClient(app, headers={**_AUTH, **CKEY}) as client:
        _home_terms(client)
        res = client.post(
            "/api/consult/graph/apply",
            json={
                "screen": "home",
                "context": {},
                "ops": ops,
                "batch": "b-home",
                "proposal_id": "p",
            },
        ).json()
        assert res["applied"] == 1 and [d["reason"] for d in res["dropped"]] == ["mixed"]
        rows = [x for x in _recs(client, entry="consult") if x["fact"]["kind"] == "line"]
        assert len(rows) == 1 and rows[0]["verb"] == "confirm"
        assert rows[0]["kind"] == records.KIND_DECIDED_BY_PERSON
        assert rows[0]["basis"] == records.BASIS_NO_SCREEN and rows[0]["placed"] is True
        assert _undeclared(client) == {}
        rep = _check(client)
        assert rep["mismatches"]["X1"]["count"] == 0 and rep["mismatches"]["X2"]["count"] == 0


# ---------------------------------------------------------------------------
# 話の確認済みの手番の取り消しの片づけ（控え: 何を外すつもりか）


def _confirm_whole(tmp_path: Path):
    from tests.test_records_entries import _one_row_confirm

    client, sid, turn, only = _one_row_confirm(tmp_path)
    client.__enter__()
    r = client.post(f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm", json={"only": only})
    assert r.status_code == 200, r.text
    r2 = client.post(f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm", json={})
    assert r2.status_code == 200, r2.text
    return client, sid, turn


def test_revert_declares_what_it_will_remove_and_a_crash_after_removal_keeps_the_unconfirm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from asterism import themes

    client, sid, turn = _confirm_whole(tmp_path)
    with client:
        confirms = [x for x in _recs(client, entry="chat") if x["verb"] == "confirm"]
        assert confirms
        real = themes._save_themes

        def boom(*a: Any, **k: Any) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(themes, "_save_themes", boom)
        r = client.post(f"/api/chat/sessions/{sid}/turns/{turn['id']}/revert")
        assert r.status_code == 502, r.text
        monkeypatch.setattr(themes, "_save_themes", real)
        # 線は外れたあとで落ちた: 取り消しの確かめは消さず書きかけで残る（控えに「外す」がある）
        un = [x for x in _recs(client, entry="chat") if x["verb"] == "unconfirm"]
        assert un and all(x["state"] == "pending" for x in un)
        app = client.app
        out = asyncio.run(record_store.sweep_pending(app.state.client, app.state.record_sweepers))
        assert out["settled"] == len(un) and out["aborted"] == 0
        un2 = [x for x in _recs(client, entry="chat") if x["verb"] == "unconfirm"]
        assert un2 and all(x["state"] == "settled" for x in un2)
        # 何度走らせても同じ
        again = asyncio.run(record_store.sweep_pending(app.state.client, app.state.record_sweepers))
        assert again["pending"] == 0
        asyncio.run(record_store.sync_placements(app.state.client))
        rep = _check(client)
        assert rep["mismatches"]["X1"]["count"] == 0 and rep["mismatches"]["X2"]["count"] == 0


def test_revert_whose_removal_never_happened_is_swept_away(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """控えは「外す」だが、①のあと何も外す前に落ちた（線は元のまま）→ 片づけが消す。"""
    from asterism_api import chat_turns

    client, sid, turn = _confirm_whole(tmp_path)
    with client:

        async def boom(*a: Any, **k: Any) -> Any:
            raise OSError("killed before the first removal")

        monkeypatch.setattr(chat_turns, "revert_confirmed", boom)
        r = client.post(f"/api/chat/sessions/{sid}/turns/{turn['id']}/revert")
        assert r.status_code == 502, r.text
        monkeypatch.undo()
        un = [x for x in _recs(client, entry="chat") if x["verb"] == "unconfirm"]
        assert un and all(x["state"] == "pending" for x in un)
        app = client.app
        out = asyncio.run(record_store.sweep_pending(app.state.client, app.state.record_sweepers))
        assert out["aborted"] == len(un) and out["settled"] == 0
        assert [x for x in _recs(client, entry="chat") if x["verb"] == "unconfirm"] == []


def test_whole_reply_confirm_killed_after_the_write_is_settled_by_the_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """返事全体の ✓: ②のあと③の前に落ちた作り物。新しく書くつもりだった線がストアにあれば札ごと閉じる。"""
    from tests.test_records_entries import _one_row_confirm

    client, sid, turn, _only = _one_row_confirm(tmp_path)
    with client:
        real = record_store.settle

        async def boom(*a: Any, **k: Any) -> Any:
            raise RuntimeError("write failed")

        monkeypatch.setattr(record_store, "settle", boom)
        r = client.post(f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm", json={})
        assert r.status_code == 200, r.text
        monkeypatch.setattr(record_store, "settle", real)
        pend = [x for x in _recs(client, entry="chat") if x["state"] == "pending"]
        assert pend
        app = client.app
        out = asyncio.run(record_store.sweep_pending(app.state.client, app.state.record_sweepers))
        assert out["settled"] == len(pend) and out["aborted"] == 0
        assert _check(client)["mismatches"]["X2"]["count"] == 0


# ---------------------------------------------------------------------------
# 契約 §8 (f): 取り下げが meta.json の書き込みだけ落ちる → 再起動 → R3


def test_retract_failing_only_in_meta_json_stays_pending_and_the_restart_keeps_it_retracted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from asterism_api import registry
    from asterism_api.main import build_app
    from tests.test_upper_questions import _app, _dataset, _OxClient, _settings, _stage

    dsid = _dataset(tmp_path)
    app, store = _app(tmp_path)
    _stage(tmp_path, store, dsid)
    with TestClient(app, headers=_AUTH, raise_server_exceptions=False) as client:
        assert client.post(f"/api/datasets/{dsid}/promote").status_code == 200

        def boom(*a: Any, **k: Any) -> Any:
            raise OSError("meta.json is read-only")

        monkeypatch.setattr(registry, "mark_retracted", boom)
        r = client.post(f"/api/datasets/{dsid}/retract")
        assert r.status_code == 500
        monkeypatch.undo()
        rows = [x for x in _recs(client, entry="table") if x["verb"] == "retract"]
        assert [x["state"] for x in rows] == ["pending"]  # 書きかけで残る
        # 置かれているかの写しは行われる（旗は外れた）
        placed = client.get(
            "/api/records/placements", params={"kind": "design", "limit": 100}
        ).json()["rows"]
        assert placed[0]["outcome"] == "removed"
    # 再起動: meta.json は「公開中」のままだが、取り下げの正はストアの旗（H6 の解消・契約 §8.6 D6）。
    # 旗の立て直しは公開へ戻さず、meta.json を旗に合わせる（R3＝取り下げたのに公開へ戻った版は 0 のまま）
    app2 = build_app(_settings(tmp_path), oxigraph_client=_OxClient(store), start_watcher=False)
    with TestClient(app2, headers=_AUTH) as client2:
        rows = [x for x in _recs(client2, entry="table") if x["verb"] == "retract"]
        assert [x["state"] for x in rows] == ["settled"]
        rep = _check(client2)
        assert rep["reports"]["R3"]["count"] == 0
        assert rep["mismatches"]["X1"]["count"] == 0 and rep["mismatches"]["X2"]["count"] == 0
        assert client2.get("/health").json()["startup_fixes"] == 1
        meta = registry.load_dataset(tmp_path / "registry", dsid)["meta"]  # type: ignore[index]
        assert meta["status"] == "retracted"


def test_retract_that_never_wrote_the_flag_is_swept_away(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """①のあと旗を書く前に落ちた（旗は公開のまま・meta.json も公開中）→ 片づけが確かめを消す。"""
    from asterism import substrate

    from tests.test_upper_questions import _app, _dataset, _stage

    dsid = _dataset(tmp_path)
    app, store = _app(tmp_path)
    _stage(tmp_path, store, dsid)
    with TestClient(app, headers=_AUTH, raise_server_exceptions=False) as client:
        assert client.post(f"/api/datasets/{dsid}/promote").status_code == 200

        async def boom(*a: Any, **k: Any) -> Any:
            raise OSError("store down before the flag")

        monkeypatch.setattr(substrate, "retract_canonical", boom)
        assert client.post(f"/api/datasets/{dsid}/retract").status_code == 500
        monkeypatch.undo()
        # 旗が書けなかった → 札は取りやめ（確かめは消える）
        assert [x for x in _recs(client, entry="table") if x["verb"] == "retract"] == []
        rep = _check(client)
        assert rep["mismatches"]["X2"]["count"] == 0 and rep["reports"]["R3"]["count"] == 0


# ---------------------------------------------------------------------------
# 契約 §8: 4 本の入口が同じ形・(h) 新しい版の公開


def _shape(row: dict) -> set[str]:
    """行の形（鍵の集合）。入れ子の鍵も ``a.b`` で数える。"""
    out: set[str] = set()
    for k, v in row.items():
        out.add(k)
        if isinstance(v, dict):
            out |= {f"{k}.{kk}" for kk in v}
    return out


def _ox_app(tmp_path: Path, llm: Any):
    import pyoxigraph as ox
    from asterism.oxigraph_client import OxigraphClient  # noqa: F401

    from asterism_api.main import build_app
    from tests.test_crosswalk_api import _settings
    from tests.test_upper_questions import _OxClient

    store = ox.Store()
    app = build_app(
        _settings(tmp_path),
        oxigraph_client=_OxClient(store),
        start_watcher=False,
        llm_factory=lambda key: llm,
    )
    return app


def test_four_entries_confirm_once_each_and_come_back_in_the_same_shape(tmp_path: Path) -> None:
    """知識・話・論文・表で確認を 1 回ずつ。どれも ``GET /api/records`` から同じ形で引ける
    （4 本とも本物の Oxigraph）。表は「人が決めた（指紋なし）」で満たす。"""
    from tests.test_records_entries import _live, _one_row_confirm, _ready, _review, _shown

    shapes: dict[str, set[str]] = {}
    # 知識
    _env, kc = _ready(tmp_path / "k")
    with kc:
        row = _live(kc)
        assert _review(kc, "confirm", [row["key"]], _shown(row)).status_code == 200
        (got,) = _recs(kc, entry="knowledge")
        shapes["knowledge"] = _shape(got)
        assert got["state"] == "settled" and got["placed"] is not None
    # 話（1 行の ✓）
    cc, sid, turn, only = _one_row_confirm(tmp_path / "c")
    with cc:
        r = cc.post(f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm", json={"only": only})
        assert r.status_code == 200, r.text
        lines = [x for x in _recs(cc, entry="chat") if x["fact"]["kind"] == "line"]
        shapes["chat"] = _shape(lines[0])
    # 論文
    app = _ox_app(tmp_path / "p", _TwoStep())
    with TestClient(app, headers=_AUTH) as pc:
        psid = _new(pc)
        pturn = _paper(pc, psid)
        assert _confirm(pc, psid, pturn["id"]).status_code == 200
        pl = [x for x in _recs(pc, entry="paper") if x["fact"]["kind"] == "line"]
        shapes["paper"] = _shape(pl[0])
    # 表（話に添えた表）
    app = _ox_app(tmp_path / "t", _Stub())
    with TestClient(app, headers=_AUTH) as tc:
        tsid = _new(tc)
        tturn = _run(tc, tsid, "価格表.csv", PRICES)
        r = tc.post(f"/api/chat/sessions/{tsid}/turns/{tturn['id']}/confirm", json={}, headers=KEY)
        assert r.status_code == 200, r.text
        (tv,) = [x for x in _recs(tc, entry="chat") if x["fact"]["kind"] == "design"]
        shapes["table"] = _shape(tv)
        assert tv["kind"] == records.KIND_DECIDED_BY_PERSON
    first = shapes["knowledge"]
    assert all(s == first for s in shapes.values()), {
        k: sorted(v ^ first) for k, v in shapes.items()
    }


def test_h_a_new_version_replaces_the_old_one_without_counting_it_in_r1(tmp_path: Path) -> None:
    from tests.test_upper_questions import _app as t_app
    from tests.test_upper_questions import _dataset, _stage

    dsid = _dataset(tmp_path)
    app, store = t_app(tmp_path)
    _stage(tmp_path, store, dsid)
    with TestClient(app, headers=_AUTH) as client:
        assert client.post(f"/api/datasets/{dsid}/promote").status_code == 200
        _stage(tmp_path, store, dsid, seq=2)
        assert client.post(f"/api/datasets/{dsid}/promote").status_code == 200
        pl = client.get("/api/records/placements", params={"kind": "design", "limit": 100}).json()[
            "rows"
        ]
        v1 = [x for x in pl if x["fact"]["parts"][1].endswith("/v1")]
        assert v1[0]["outcome"] == "removed"  # 前の版は「外れた」
        rep = _check(client)
        assert rep["reports"]["R1"]["count"] == 0  # 確かめの軸では置き換え（R1 に数えない）
        v2 = next(x for x in _recs(client, entry="table") if x["fact"]["parts"][1].endswith("/v2"))
        detail = client.get(f"/api/records/facts/{v2['fact']['id']}").json()
        assert detail["proposals"][0]["replaces"]
        assert rep["mismatches"]["X1"]["count"] == 0 and rep["mismatches"]["X2"]["count"] == 0


# ---------------------------------------------------------------------------
# 残った undeclared の実測（人の入口を全部 1 回ずつ通す）


def test_knowledge_assign_confirm_and_band_leave_no_undeclared_fact(tmp_path: Path) -> None:
    """人が関係を付ける・確認・答えの帯: 置かれた線・語に、宣言の無い物が残らない。"""
    from asterism import pair_relations as pr

    from tests.test_records_entries import _URL, _ready, _review

    env, client = _ready(tmp_path)
    with client:
        led = pr.load_ledger(env.root, "lab")
        key = next(
            k for k, e in led["pairs"].items() if e["state"] == "relation" and e["rel"] == "eq"
        )
        _review(client, "reject", [key])
        _review(client, "unconfirm", [key])
        r = client.post(f"{_URL}/assign", json={"key": key, "rel": "competes", "subject": "a"})
        assert r.status_code == 200, r.text
        rows = [x for x in _recs(client, entry="knowledge") if x["verb"] == "confirm"]
        assert rows and rows[-1]["proposal"]["by"]["kind"] == "person"
        assert _undeclared(client) == {}
        rep = _check(client)
        assert rep["mismatches"]["X1"]["count"] == 0 and rep["mismatches"]["X2"]["count"] == 0
        assert rep["mismatches"]["X3"]["count"] == 0


def test_place_commit_opens_its_ticket_with_auto_decide() -> None:
    """置き場からの公開（と帯「そのまま追加」）は、自分で開いた札で公開を呼ぶ。札が
    ``auto_decide`` でないと、公開の中の「人が決めた」確かめが宣言されない（AST で固定）。"""
    import ast

    src = (Path(__file__).resolve().parents[1] / "src/asterism_api/place_routes.py").read_text(
        encoding="utf-8"
    )
    calls = [
        n
        for n in ast.walk(ast.parse(src))
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "person"
        and isinstance(n.func.value, ast.Name)
        and n.func.value.id == "record_tickets"
    ]
    assert calls
    for c in calls:
        kw = {k.arg: k.value for k in c.keywords}
        assert isinstance(kw.get("auto_decide"), ast.Constant) and kw["auto_decide"].value is True


#: 「人の操作で入るのに、確かめの形がまだ無い入口」の一覧（``undeclared`` が残る入口 → 種類ごとの件数）。
#: 後半の宣言が全部入った今は空。増えたら（新しい入口が確かめを宣言し忘れたら）下のテストが落ちる。
#: 確認の副作用で機械が足す物は ``origin_as(machine-added)``（R2 の ``machine-added``）に出る。
UNDECLARED_ENTRIES: dict[str, dict[str, int]] = {}


def test_undeclared_stays_empty_across_every_human_entry(tmp_path: Path) -> None:
    from tests.test_sky_suggestions_api import _mint as mint_labeled
    from tests.test_upper_questions import _app as t_app
    from tests.test_upper_questions import _dataset, _stage
    from tests.test_upper_questions import _mint as umint

    def step(name: str, client: TestClient) -> None:
        assert _undeclared(client) == UNDECLARED_ENTRIES.get(name, {}), name

    # 表の公開・つながり・用語・役割・目録・結べそうな線・取り下げ・戻す・削除
    dsid = _dataset(tmp_path / "a")
    app, store = t_app(tmp_path / "a")
    _stage(tmp_path / "a", store, dsid)
    with TestClient(app, headers=_AUTH) as client:
        mint_labeled(client, "specimen2", "試料", "class")
        assert client.post(f"/api/datasets/{dsid}/promote").status_code == 200
        step("table:promote", client)
        body = {
            "source": "https://example.org/onto#A",
            "target": "https://example.org/onto#B",
            "relation": "equivalentClass",
        }
        assert client.post("/api/crosswalk/align", json=body).status_code == 200
        step("manual-line:align", client)
        assert client.post("/api/crosswalk/align", json={**body, "remove": True}).status_code == 200
        umint(client, "specimen")
        step("vocab:mint", client)
        client.put("/api/vocab/terms/specimen/role", json={"role": "material"})
        step("vocab:role", client)
        r = client.post("/api/relations", json={"label": {"ja": "試す"}, "definition": {"ja": "x"}})
        name = r.json()["relation"]["name"]
        client.patch(f"/api/relations/{name}", json={"label": {"ja": "確かめる"}})
        step("relation-catalog:add-update", client)
        client.post(f"/api/relations/{name}/retire")
        client.delete(f"/api/relations/{name}")
        got = client.get("/api/sky/suggestions").json()["suggestions"]
        if got:
            item = {k: got[0][k] for k in ("subject", "term", "relation")}
            assert (
                client.post("/api/sky/suggestions/apply", json={"items": [item]}).status_code == 200
            )
            step("suggested-lines:apply", client)
        client.post(f"/api/datasets/{dsid}/retract")
        client.post(f"/api/datasets/{dsid}/reinstate")
        client.delete(f"/api/datasets/{dsid}", params={"force": "true"})
        step("table:retract-reinstate-delete", client)


def test_undeclared_check_catches_an_entry_that_forgets_to_declare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """わざと壊す: 公開が確かめを宣言しないと、R2 の ``undeclared`` に版が出る。"""
    from asterism_api import record_tickets
    from tests.test_upper_questions import _app as t_app
    from tests.test_upper_questions import _dataset, _stage

    async def skip(*a: Any, **k: Any) -> list[str]:
        return []

    monkeypatch.setattr(record_tickets, "decide", skip)
    dsid = _dataset(tmp_path)
    app, store = t_app(tmp_path)
    _stage(tmp_path, store, dsid)
    with TestClient(app, headers=_AUTH) as client:
        assert client.post(f"/api/datasets/{dsid}/promote").status_code == 200
        assert _undeclared(client) == {"design": 1}


def test_x3_covers_whole_reply_turns_and_the_check_says_ok_when_everything_is_implemented(
    tmp_path: Path,
) -> None:
    from asterism import records as rc

    client, _sid, _turn = _confirm_whole(tmp_path)
    with client:
        rep = _check(client)
        x3 = rep["mismatches"]["X3"]
        assert "chat-turn" in x3["covers"] and x3["count"] == 0
        assert rep["implemented_all"] is True and rep["ok"] is True
        # わざと壊す: 確かめを全部消すと、返事全体の ✓ の手番が X3 に数えられ、全体の合否が落ちる
        c = client.app.state.client
        asyncio.run(
            c.sparql_update(
                f"DELETE WHERE {{ GRAPH <{rc.RECORDS_GRAPH}> {{ ?c a <{rc.rec('Confirmation')}> ; "
                f"<{rc.rec('verb')}> ?v ; ?p ?o }} }}"
            )
        )
        broken = _check(client)
        assert broken["mismatches"]["X3"]["count"] >= 2  # 1 行の ✓ と返事全体の ✓
        assert broken["ok"] is False
