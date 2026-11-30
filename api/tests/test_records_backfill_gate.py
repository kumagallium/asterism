"""記録付け（Step 3）の「偽の確かめ 0」を、人の操作の入口を HTTP で通した姿で固定する（2 回目の反証の直し）。

* F1 公開の副作用の当てはめの線が、``PUT .../upper`` の置き換えで項目から外れても、人にしない。
  まとまりの無い、データセットの語を端点に持つ線は、人がつながりを作った線でも「分からない」
* F2 データセットの側の相談（まとまり ``chat-<ID>``）が置いた項目は、当てはめの判定が先に当たる。
  当てはめの控えと合わない ``chat-`` の線も、データセットの語を持つなら人にしない
* F3 権限の無いディレクトリは「読めない」に数える（済んだ印を付けない）
* 話の 1 行の ✓・返事全体の ✓・機械の手番の ✓・相談の図（ホーム）・結べそうな線の口・人がつながりを作る口を
  通したあと、記録のグラフを消して最初の写しから走らせ直しても、付いた確かめは生きた記録の部分集合
"""

# ruff: noqa: E501
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.test_crosswalk_api import _AUTH
from tests.test_records_backfill_review import (
    _dataset_word_ir,
    _stage_words,
    oracle,
)

pytest.importorskip("pyoxigraph")


def _no_false(res: dict[str, Any]) -> None:
    """記録付けが確かめを付けた線・版・組は、全部、人が決めた物（生きた記録に在る物）。"""
    assert set(res["got"]) <= set(res["truth"]), {
        k: v["fact"]["display"] for k, v in res["got"].items() if k not in res["truth"]
    }
    chk = res["chk"]
    assert [chk[k]["count"] for k in ("X1", "X2", "X4", "X5")] == [0, 0, 0, 0], chk


# ---------------------------------------------------------------------------
# F1・F2 データセットの語を端点に持つ線


def _published(tmp_path: Path, item_extra: dict[str, Any] | None = None):
    """データセットの語（ontology の語）の当てはめを 1 件置いて公開する。"""
    from tests.test_upper_questions import SV, _dataset, _mint
    from tests.test_upper_questions import _app as u_app

    ns, ir = _dataset_word_ir()
    dsid = _dataset(tmp_path, **{"mapping.yaml": ir})
    app, store = u_app(tmp_path)
    _stage_words(tmp_path, store, dsid, ns)
    item = {
        "subject": ns + "Sample",
        "term": SV + "specimen",
        "relation": "subClassOf",
        **(item_extra or {}),
    }
    return app, dsid, ns, item, _mint


def test_f1_a_replaced_upper_does_not_turn_an_applied_line_into_a_human_one(
    tmp_path: Path,
) -> None:
    app, dsid, _ns, item, mint = _published(tmp_path)
    with TestClient(app, headers=_AUTH) as client:
        mint(client, "specimen")
        assert client.put(f"/api/datasets/{dsid}/upper", json={"upper": [item]}).status_code == 200
        assert client.post(f"/api/datasets/{dsid}/promote").status_code == 200
        # 当てはめの項目を置き換えて空にする（当てはめ済みの項目も upper.json から消える）
        assert client.put(f"/api/datasets/{dsid}/upper", json={"upper": []}).status_code == 200
        res = oracle(app, client)
        _no_false(res)
        assert res["out"]["summary"]["line"] == {"unknown:no-batch": 1}


def test_f1_a_line_a_human_made_on_a_dataset_word_is_not_a_human_one_either(
    tmp_path: Path,
) -> None:
    from tests.test_upper_questions import SV

    app, dsid, ns, item, mint = _published(tmp_path)
    with TestClient(app, headers=_AUTH) as client:
        mint(client, "specimen")
        assert client.put(f"/api/datasets/{dsid}/upper", json={"upper": [item]}).status_code == 200
        assert client.post(f"/api/datasets/{dsid}/promote").status_code == 200
        human = {"source": ns + "Sample", "target": SV + "specimen", "relation": "equivalentClass"}
        assert client.post("/api/crosswalk/align", json=human).status_code == 200
        assert client.put(f"/api/datasets/{dsid}/upper", json={"upper": []}).status_code == 200
        res = oracle(app, client)
        _no_false(res)
        # 当てはめの線も人が作った線も、データセットの語を端点に持ち、まとまりが無い＝人にしない
        assert res["out"]["summary"]["line"] == {"unknown:no-batch": 2}
        assert "line" not in {v["fact"]["kind"] for v in res["got"].values()}


def test_f1_a_line_between_two_common_vocabulary_terms_is_not_a_human_one_either(
    tmp_path: Path,
) -> None:
    from tests.test_upper_questions import SV, _mint
    from tests.test_upper_questions import _app as u_app

    app, _store = u_app(tmp_path)
    with TestClient(app, headers=_AUTH) as client:
        _mint(client, "specimen")
        _mint(client, "material")
        line = {
            "source": SV + "specimen",
            "target": SV + "material",
            "relation": "subClassOf",
        }
        assert client.post("/api/crosswalk/align", json=line).status_code == 200
        res = oracle(app, client)
        _no_false(res)
        # 人がつながりを作った線も、当てはめの項目が同じ欄の形を作れるので「分からない」
        # （偽ではないが、人が決めたのに付かない＝残す穴）
        assert res["out"]["summary"]["line"] == {"unknown:no-batch": 1}
        assert "line" not in {v["fact"]["kind"] for v in res["got"].values()}
        assert len(res["truth"]) == 1  # Step 2 の生きた記録は区別している


def test_f2_an_item_a_dataset_side_consult_put_is_a_machine_line_when_applied(
    tmp_path: Path,
) -> None:
    app, dsid, _ns, item, mint = _published(
        tmp_path, {"drafted_by": "ai", "batch": "chat-p9", "reason": "相談で"}
    )
    with TestClient(app, headers=_AUTH) as client:
        mint(client, "specimen")
        assert client.put(f"/api/datasets/{dsid}/upper", json={"upper": [item]}).status_code == 200
        assert client.post(f"/api/datasets/{dsid}/promote").status_code == 200
        res = oracle(app, client)
        _no_false(res)
        assert res["out"]["summary"]["line"] == {"machine-added": 1}


def test_f2_a_consult_line_on_a_dataset_word_without_a_matching_apply_is_not_a_human_one(
    tmp_path: Path,
) -> None:
    app, dsid, _ns, item, mint = _published(
        tmp_path, {"drafted_by": "ai", "batch": "chat-p9", "reason": "相談で"}
    )
    with TestClient(app, headers=_AUTH) as client:
        mint(client, "specimen")
        assert client.put(f"/api/datasets/{dsid}/upper", json={"upper": [item]}).status_code == 200
        assert client.post(f"/api/datasets/{dsid}/promote").status_code == 200
        assert client.put(f"/api/datasets/{dsid}/upper", json={"upper": []}).status_code == 200
        res = oracle(app, client)
        _no_false(res)
        assert res["out"]["summary"]["line"] == {"unknown:consult-or-applied": 1}


# ---------------------------------------------------------------------------
# F3 権限の無いディレクトリは「読めない」


def _skip_if_enforced_off(path: Path) -> None:
    if os.access(path, os.R_OK) or os.geteuid() == 0:
        pytest.skip("permissions are not enforced here")


@pytest.mark.parametrize("which", ["knowledge", "chat"])
def test_f3_an_unreadable_shared_folder_is_counted_as_unreadable(
    tmp_path: Path, which: str
) -> None:
    from asterism_api import records_backfill as rb

    root = tmp_path / "registry"
    folder = root / "vocab-shared" / which
    folder.mkdir(parents=True)
    folder.chmod(0)
    try:
        _skip_if_enforced_off(folder)
        out = rb.read_inputs(root)
        assert (out.unreadable_ledgers if which == "knowledge" else out.unreadable_chats) == 1
    finally:
        folder.chmod(0o755)


def test_f3_an_unreadable_registry_root_is_unreadable_not_a_wrong_place(tmp_path: Path) -> None:
    from asterism_api import records_backfill as rb

    root = tmp_path / "registry"
    (root / "ds-a").mkdir(parents=True)
    root.chmod(0)
    try:
        _skip_if_enforced_off(root)
        out = rb.read_inputs(root)  # 「場所が違う」の例外ではなく、読めない物として数える
        assert out.unreadable_root is True
        assert str(tmp_path) not in repr(out.unreadable_metas)
    finally:
        root.chmod(0o755)


def test_f3_an_unreadable_registry_root_through_the_route_is_not_done_and_not_409(
    tmp_path: Path,
) -> None:
    app, dsid, _ns, item, mint = _published(tmp_path)
    with TestClient(app, headers=_AUTH) as client:
        mint(client, "specimen")
        assert client.put(f"/api/datasets/{dsid}/upper", json={"upper": [item]}).status_code == 200
        assert client.post(f"/api/datasets/{dsid}/promote").status_code == 200
        import asyncio

        from asterism import record_store, records

        c = app.state.client
        asyncio.run(c.sparql_update(f"DROP SILENT GRAPH <{records.RECORDS_GRAPH}>"))
        asyncio.run(record_store.first_copy(c))
        root = tmp_path / "registry"
        root.chmod(0)
        try:
            _skip_if_enforced_off(root)
            r = client.post("/api/records/backfill", json={"apply": True})
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["done"] is False and body["unreadable"]["metas"] >= 1
            assert str(tmp_path) not in r.text
            # 読めないあいだ、版・線に「分からない」の見立てを書かない（保留）
            assert body["summary"].get("design", {}) == {} and body["pending"] >= 1
        finally:
            root.chmod(0o755)


# ---------------------------------------------------------------------------
# 偽の確かめ 0: 人の操作の入口を通す


def _lines(res: dict[str, Any]) -> int:
    return sum(1 for v in res["got"].values() if v["fact"]["kind"] == "line")


def test_gate_one_row_confirm_in_a_chat(tmp_path: Path) -> None:
    from tests.test_records_entries import _one_row_confirm

    client, sid, turn, only = _one_row_confirm(tmp_path)
    with client:
        r = client.post(f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm", json={"only": only})
        assert r.status_code == 200, r.text
        res = oracle(client.app, client)
        _no_false(res)
        assert res["truth"] and _lines(res) >= 1


def test_gate_whole_reply_confirm_in_a_chat(tmp_path: Path) -> None:
    from tests.test_records_entries import _one_row_confirm

    client, sid, turn, _only = _one_row_confirm(tmp_path)
    with client:
        r = client.post(f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm", json={})
        assert r.status_code == 200, r.text
        res = oracle(client.app, client)
        _no_false(res)
        assert res["truth"] and _lines(res) >= 1


def test_gate_the_machines_suggested_lines_turn_confirm(tmp_path: Path) -> None:
    from tests.test_chat_attach import _app, _Stub
    from tests.test_records_review_fixes import _followup_turn

    app, _ = _app(tmp_path, _Stub())
    with TestClient(app, headers=_AUTH) as client:
        sid, follow = _followup_turn(client, tmp_path)
        r = client.post(f"/api/chat/sessions/{sid}/turns/{follow['id']}/confirm", json={})
        assert r.status_code == 200, r.text
        res = oracle(app, client)
        _no_false(res)
        assert res["truth"]


def test_gate_the_home_consult_figure(tmp_path: Path) -> None:
    from tests.test_consult_graph_api import KEY as CKEY
    from tests.test_consult_graph_api import _app as consult_app
    from tests.test_consult_graph_api import _home_terms

    app, _ = consult_app(tmp_path)
    ops = [
        {"op": "add_relation", "from": "lattice", "rel": "part", "to": "thermal", "reason": "一部"}
    ]
    with TestClient(app, headers={**_AUTH, **CKEY}) as client:
        _home_terms(client)
        res_ = client.post(
            "/api/consult/graph/apply",
            json={"screen": "home", "context": {}, "ops": ops, "batch": "", "proposal_id": "p9"},
        )
        assert res_.status_code == 200 and res_.json()["applied"] == 1, res_.text
        res = oracle(app, client)
        _no_false(res)
        # ホームの相談の図か、データセットの側の相談の当てはめかを、線の欄からは言えない
        assert _lines(res) == 0
        assert res["out"]["summary"]["line"] == {"unknown:consult-or-applied": 1}


def test_gate_the_suggested_lines_apply_door_called_directly(tmp_path: Path) -> None:
    from tests.test_sky_suggestions_api import _mint as mint_labeled
    from tests.test_upper_questions import _app as u_app
    from tests.test_upper_questions import _dataset, _stage

    dsid = _dataset(tmp_path)
    app, store = u_app(tmp_path)
    _stage(tmp_path, store, dsid)
    with TestClient(app, headers=_AUTH) as client:
        mint_labeled(client, "specimen", "試料", "class")
        assert client.post(f"/api/datasets/{dsid}/promote").status_code == 200
        got = client.get("/api/sky/suggestions").json()["suggestions"]
        item = {k: got[0][k] for k in ("subject", "term", "relation")}
        r = client.post("/api/sky/suggestions/apply", json={"items": [item]})
        assert r.status_code == 200 and r.json()["applied"] == 1
        res = oracle(app, client)
        _no_false(res)
        assert res["truth"]


# ---------------------------------------------------------------------------
# F4 台帳を消したあとの再実行・F5 Step 3 のあとに人が確かめを書く・F6 既定の検査が見ていない物


def _deep_x5(client: TestClient) -> dict[str, Any]:
    r = client.get("/api/records/check", params={"deep": 1})
    assert r.status_code == 200, r.text
    return r.json()["mismatches"]["X5"]


def test_f4_rerun_after_the_ledger_is_gone_adds_no_reading_to_a_covered_line(
    tmp_path: Path,
) -> None:
    from tests.test_records_entries import _live, _ready, _review, _shown

    env, kc = _ready(tmp_path)
    with kc:
        row = _live(kc)
        assert _review(kc, "confirm", [row["key"]], _shown(row)).status_code == 200
        res = oracle(env.app, kc)
        _no_false(res)
        assert res["out"]["summary"]["ledger-pair"] == {"decided": 1}
        # 台帳を消して、もう一度実行する。台帳の組の確かめが結びで覆う線に見立ては付かない
        (env.root / "vocab-shared" / "knowledge" / "lab.json").unlink()
        again = kc.post("/api/records/backfill", json={"apply": True})
        assert again.status_code == 200, again.text
        body = again.json()
        assert "unknown:ledger-gone" not in body["summary"].get("line", {}), body["summary"]
        assert body["to_add"] == {"confirmations": 0, "readings": 0}
        assert _deep_x5(kc)["count"] == 0


def test_f5_a_confirmation_written_after_step3_does_not_make_x5_red(tmp_path: Path) -> None:
    from tests.test_upper_questions import SV

    app, dsid, ns, item, mint = _published(tmp_path)
    with TestClient(app, headers=_AUTH) as client:
        mint(client, "specimen")
        assert client.put(f"/api/datasets/{dsid}/upper", json={"upper": [item]}).status_code == 200
        assert client.post(f"/api/datasets/{dsid}/promote").status_code == 200
        # データセットを削除すると、語の線は残り、見立ては「分からない（dataset-gone）」になる
        assert client.delete(f"/api/datasets/{dsid}?force=true").status_code == 200
        res = oracle(app, client)
        _no_false(res)
        assert res["out"]["summary"]["line"] == {"unknown:no-batch": 1}
        # Step 3 のあと、人がその線につながりを作り直す（型の前の事実への、普通の確かめ）
        again = {"source": ns + "Sample", "target": SV + "specimen", "relation": "subClassOf"}
        r = client.post("/api/crosswalk/align", json=again)
        assert r.status_code == 200, r.text
        assert _deep_x5(client)["count"] == 0
        # 確かめを取り消しても、型の前（pre-model）の出どころには戻らない
        r2 = client.get("/api/records/check").json()["reports"]["R2"]
        assert "pre-model" not in {o for v in r2["by_kind"].values() for o in v}


def test_f6_the_default_check_says_it_did_not_look_at_x5_c(tmp_path: Path) -> None:
    app, dsid, _ns, item, mint = _published(tmp_path)
    with TestClient(app, headers=_AUTH) as client:
        mint(client, "specimen")
        assert client.put(f"/api/datasets/{dsid}/upper", json={"upper": [item]}).status_code == 200
        assert client.post(f"/api/datasets/{dsid}/promote").status_code == 200
        res = oracle(app, client)
        default = client.get("/api/records/check").json()["mismatches"]["X5"]
        assert default["applies"] is True and default["deep"] is False
        assert default["c_checked"] is False
        deep = res["chk"]["X5"]
        assert deep["deep"] is True and deep["c_checked"] is True


# ---------------------------------------------------------------------------
# 3 回目の反証: 「データセットの語かどうか」（IRI の形）に頼らない。
# 設計の IRI が共通の語彙の名前空間・自前（example.org）のどちらでも、当てはめの線は人にならない


def oracle_full(app: Any, client: TestClient) -> dict[str, Any]:
    """``oracle`` に、用語と目録の項目の比べを足す。用語は Step 2 が「線の提案の前提」として持つので、
    Step 2 の生きた記録を畳んだとき確かめの軸で効いている用語（前提を含む）と比べる。目録の項目は
    確かめの行で比べる。"""
    import asyncio

    from asterism import record_store, records

    c = app.state.client

    async def folded_terms() -> set[str]:
        proposals, confirmations, placements, resolutions = await record_store.load_for_fold(c)
        folded = records.fold(proposals, confirmations, placements, resolutions)
        index = await record_store._fact_index(c)
        return {f for f in folded.checked if (index.get(f) or {}).get("kind") == records.FACT_TERM}

    def catalog_rows() -> set[str]:
        r = client.get("/api/records", params={"limit": 1000, "verb": "confirm"})
        return {
            x["fact"]["id"]
            for x in r.json()["rows"]
            if x["fact"]["kind"] == records.FACT_CATALOG_ITEM
        }

    term_truth, cat_truth = asyncio.run(folded_terms()), catalog_rows()
    res = oracle(app, client)
    rows = client.get("/api/records", params={"limit": 1000, "verb": "confirm"}).json()["rows"]
    got_terms = {x["fact"]["id"] for x in rows if x["fact"]["kind"] == records.FACT_TERM}
    got_cat = {x["fact"]["id"] for x in rows if x["fact"]["kind"] == records.FACT_CATALOG_ITEM}
    res["extra_terms"] = sorted(got_terms - term_truth)
    res["extra_catalog"] = sorted(got_cat - cat_truth)
    return res


def _no_false_full(res: dict[str, Any]) -> None:
    _no_false(res)
    assert res["extra_terms"] == [] and res["extra_catalog"] == [], (
        res["extra_terms"],
        res["extra_catalog"],
    )


def _own_ir(tmp_path: Path, subject_in_vocab: bool, item_extra: dict[str, Any]):
    """設計の IRI が自前（example.org）か、共通の語彙の名前空間のデータセットに、当てはめを 1 件置く。"""
    from tests.test_upper_questions import _IR, EX, SV, _dataset, _mint, _stage
    from tests.test_upper_questions import _app as u_app

    if subject_in_vocab:
        ir = _IR.replace("https://example.org/onto#", SV).replace("ex:Sample", "ex:specimen")
        subject = SV + "specimen"
    else:
        ir, subject = _IR, EX + "Sample"
    dsid = _dataset(tmp_path, **{"mapping.yaml": ir})
    app, store = u_app(tmp_path)
    _stage(tmp_path, store, dsid)
    item = {
        "subject": subject,
        "term": SV + ("material" if subject_in_vocab else "specimen"),
        "relation": "subClassOf",
        **item_extra,
    }

    def setup(client: TestClient) -> None:
        _mint(client, "specimen")
        if subject_in_vocab:
            _mint(client, "material")
        assert client.put(f"/api/datasets/{dsid}/upper", json={"upper": [item]}).status_code == 200
        assert client.post(f"/api/datasets/{dsid}/promote").status_code == 200

    return app, dsid, setup


_CONSULT = {"drafted_by": "ai", "batch": "chat-p9", "reason": "相談で"}


@pytest.mark.parametrize("subject_in_vocab", [True, False], ids=["sv-subject", "own-iri"])
@pytest.mark.parametrize("item_extra", [{}, _CONSULT], ids=["plain", "consult"])
@pytest.mark.parametrize("after", ["none", "replace", "delete"])
def test_d_an_applied_line_is_never_a_human_one_whatever_the_iri_shape(
    tmp_path: Path, subject_in_vocab: bool, item_extra: dict[str, Any], after: str
) -> None:
    app, dsid, setup = _own_ir(tmp_path, subject_in_vocab, item_extra)
    with TestClient(app, headers=_AUTH) as client:
        setup(client)
        if after == "replace":
            assert client.put(f"/api/datasets/{dsid}/upper", json={"upper": []}).status_code == 200
        elif after == "delete":
            assert client.delete(f"/api/datasets/{dsid}?force=true").status_code == 200
        res = oracle_full(app, client)
        _no_false_full(res)
        line = res["out"]["summary"]["line"]
        if after == "none":
            assert line == {"machine-added": 1}
        else:  # 当てはめの控えが消えた。人にならず、理由はまとまりの有無だけで分ける
            key = "unknown:consult-or-applied" if item_extra else "unknown:no-batch"
            assert line == {key: 1}
        assert "line" not in {v["fact"]["kind"] for v in res["got"].values()}


def test_d_a_line_a_person_made_is_unknown_even_when_both_ends_are_common_vocabulary(
    tmp_path: Path,
) -> None:
    from tests.test_upper_questions import SV, _mint
    from tests.test_upper_questions import _app as u_app

    app, _store = u_app(tmp_path)
    with TestClient(app, headers=_AUTH) as client:
        _mint(client, "specimen")
        _mint(client, "material")
        line = {"source": SV + "specimen", "target": SV + "material", "relation": "subClassOf"}
        assert client.post("/api/crosswalk/align", json=line).status_code == 200
        res = oracle_full(app, client)
        _no_false_full(res)
        assert res["out"]["summary"]["line"] == {"unknown:no-batch": 1}
        assert len(res["truth"]) == 1 and res["got"] == {}  # 偽ではないが付かない＝残す穴


@pytest.mark.parametrize("which", ["one-row", "whole"])
def test_d_chat_confirms_keep_their_terms_inside_what_step2_holds(
    tmp_path: Path, which: str
) -> None:
    from tests.test_records_entries import _one_row_confirm

    client, sid, turn, only = _one_row_confirm(tmp_path)
    with client:
        body = {"only": only} if which == "one-row" else {}
        r = client.post(f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm", json=body)
        assert r.status_code == 200, r.text
        res = oracle_full(client.app, client)
        _no_false_full(res)
        assert _lines(res) >= 1


def test_d_a_catalog_item_a_person_added_is_inside_what_step2_holds(tmp_path: Path) -> None:
    from tests.test_upper_questions import _app as u_app

    (tmp_path / "registry").mkdir(exist_ok=True)
    app, _store = u_app(tmp_path)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/relations",
            json={"label": {"ja": "試す"}, "definition": {"ja": "AがBを試す"}},
        )
        assert r.status_code == 201, r.text
        res = oracle_full(app, client)
        _no_false_full(res)
        assert res["out"]["summary"]["catalog-item"].get("decided") == 1
