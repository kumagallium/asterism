"""記録付け（Step 3）への反証の直しを、入口を通した姿で固定する。

「偽の確かめ 0」は、各入口（話の ✓・論文の ✓・添えた表の ✓・テーマを直に確定・知識の確認・公開の中の
当てはめ・写しの自動公開）を HTTP で実際に通し、Step 2 の生きた記録（＝人が決めたことの正）を控えたあと、
記録のグラフを消して最初の写しを走らせ直した姿（置いた記録だけが ``pre-model`` で在る姿）に記録付けを
走らせて、**人が決めていない物に確かめが付かない**（記録付けの確かめ ⊆ 生きた記録の確かめ）ことで確かめる。
"""

# ruff: noqa: E501
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from asterism import record_store, records, substrate
from fastapi.testclient import TestClient

from tests.test_chat_attach import KEY, PRICES, _app, _mint, _new, _run, _Stub
from tests.test_chat_paper import _confirm, _paper, _TwoStep
from tests.test_crosswalk_api import _AUTH

pytest.importorskip("pyoxigraph")
KINDS = {"line", "design", "ledger-pair"}


def _rows(client: TestClient) -> list[dict]:
    r = client.get("/api/records", params={"limit": 1000, "verb": "confirm"})
    assert r.status_code == 200, r.text
    return r.json()["rows"]


def _ids(client: TestClient) -> dict[str, dict]:
    return {x["fact"]["id"]: x for x in _rows(client) if x["fact"]["kind"] in KINDS}


def oracle(app: Any, client: TestClient, *, unlink: Path | None = None) -> dict[str, Any]:
    """Step 2 の生きた記録を控え、記録のグラフを消して最初の写しを走らせ直し、記録付けを走らせる。"""
    c = app.state.client
    truth = _ids(client)
    asyncio.run(c.sparql_update(f"DROP SILENT GRAPH <{records.RECORDS_GRAPH}>"))
    asyncio.run(record_store.first_copy(c))
    if unlink is not None:
        unlink.unlink()
    preview = client.post("/api/records/backfill", json={})
    assert preview.status_code == 200, preview.text
    out = client.post("/api/records/backfill", json={"apply": True})
    assert out.status_code == 200, out.text
    chk = client.get("/api/records/check", params={"deep": 1}).json()["mismatches"]
    return {
        "truth": truth,
        "got": _ids(client),
        "preview": preview.json(),
        "out": out.json(),
        "chk": chk,
    }


def _clean(res: dict[str, Any]) -> None:
    # 偽の確かめ 0: 記録付けが確かめを付けた線・版・組は、全部、人が決めた物（生きた記録に在る物）
    assert set(res["got"]) <= set(res["truth"]), {
        k: v["fact"]["display"] for k, v in res["got"].items() if k not in res["truth"]
    }
    assert [res["chk"][k]["count"] for k in ("X1", "X2", "X4", "X5")] == [0, 0, 0, 0], res["chk"]
    assert res["out"]["done"] is True and res["out"]["to_add"] == {
        "confirmations": 0,
        "readings": 0,
    }


def test_paper_confirm_then_backfill_adds_no_false_confirmation(tmp_path: Path) -> None:
    app, _ = _app(tmp_path, _TwoStep())
    with TestClient(app, headers=_AUTH) as client:
        sid = _new(client)
        turn = _paper(client, sid)
        assert _confirm(client, sid, turn["id"]).status_code == 200
        res = oracle(app, client)
        _clean(res)
        # 人が決めた線・版は拾える（論文の ✓ の線 3 本と版）
        assert len(res["truth"]) >= 4 and set(res["truth"]) == set(res["got"])


def test_paper_with_the_chat_file_deleted_adds_no_false_confirmation(tmp_path: Path) -> None:
    """話のファイルを消したあと。接地の線は人にしない（誰が＝AI・理由が無く端点が標準の語＝chat-gone）。"""
    app, _ = _app(tmp_path, _TwoStep())
    with TestClient(app, headers=_AUTH) as client:
        sid = _new(client)
        turn = _paper(client, sid)
        assert _confirm(client, sid, turn["id"]).status_code == 200
        path = tmp_path / "registry" / "vocab-shared" / "chat" / f"{sid}.json"
        res = oracle(app, client, unlink=path)
        _clean(res)
        # 接地の線（標準の語）は、話のファイル無しでは言えない＝見立て。確かめは付いていない
        summary = res["out"]["summary"]["line"]
        assert summary["unknown:chat-gone"] == 2 and summary["decided"] == 3


def test_attached_table_confirm_then_backfill_adds_no_false_confirmation(tmp_path: Path) -> None:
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
        res = oracle(app, client)
        _clean(res)
        assert set(res["truth"]) == set(res["got"])  # 版と結ぶ列の線


def test_attached_table_with_the_chat_file_deleted_adds_no_false_confirmation(
    tmp_path: Path,
) -> None:
    """結ぶ列の線（誰が＝機械）は、話のファイルが無いと、結べそうな線の ✓ か結ぶ列かを言えない。"""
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
        path = tmp_path / "registry" / "vocab-shared" / "chat" / f"{sid}.json"
        res = oracle(app, client, unlink=path)
        _clean(res)
        # 結ぶ列の線は確かめを付けない（話のファイルが無いので、当てはめ＝machine-added の見立て）。版は話のファイルが無くても言える（meta.json）
        kinds = {v["fact"]["kind"] for v in res["got"].values()}
        assert "line" not in kinds and res["out"]["summary"]["line"] == {"machine-added": 1}


def test_theme_direct_commit_then_backfill_adds_no_false_confirmation(tmp_path: Path) -> None:
    from tests.test_themes_api import Q_LOWER, _heat_body
    from tests.test_themes_api import _app as theme_app

    app, _ = theme_app(tmp_path)
    with TestClient(app, headers=_AUTH) as client:
        d = client.post(
            "/api/themes/drafts", json={"label": "熱電材料", "questions": [Q_LOWER]}
        ).json()
        assert client.post(f"/api/themes/{d['id']}/commit", json=_heat_body()).status_code == 201
        res = oracle(app, client)
        _clean(res)
        # 接地の線（標準の語）は機械が足した物として確かめを付けない。ほかの 5 本は人が決めた
        assert len(res["truth"]) == 5 and set(res["got"]) == set(res["truth"])


# ---------------------------------------------------------------------------
# 1 データセットを削除する口を実際に叩く（公開の副作用の当てはめの線は残る）


def _dataset_word_ir() -> tuple[str, str]:
    from tests.test_upper_questions import _IR

    ns = "https://example.org/datasets/samples/ontology#"
    return ns, _IR.replace("https://example.org/onto#", ns)


def _stage_words(tmp_path: Path, store: Any, dsid: str, ns: str) -> None:
    import pyoxigraph as ox
    from asterism import substrate as sub

    from asterism_api import registry

    graph = sub.versioned_graph_iri(dsid, 1)
    g = ox.NamedNode(graph)
    rdf_type = ox.NamedNode("http://www.w3.org/1999/02/22-rdf-syntax-ns#type")
    n = 0
    for sid, price, weight in (("s1", "10", "5"), ("s2", "30", "7")):
        s = ox.NamedNode(f"https://example.org/resource/sample/{sid}")
        for p, o in (
            (rdf_type, ox.NamedNode(ns + "Sample")),
            (ox.NamedNode(ns + "price"), ox.Literal(price)),
            (ox.NamedNode(ns + "weight"), ox.Literal(weight)),
        ):
            store.add(ox.Quad(s, p, o, g))
            n += 1
    registry.mark_ingested(
        tmp_path / "registry",
        dsid,
        graph_iri=graph,
        triple_count=n,
        ingested_at="2026-10-09T00:00:00+00:00",
        data_seq=1,
    )


def test_deleting_a_dataset_leaves_its_upper_line_and_it_is_not_a_human_line(
    tmp_path: Path,
) -> None:
    from tests.test_upper_questions import SV, _dataset, _mint
    from tests.test_upper_questions import _app as u_app

    ns, ir = _dataset_word_ir()
    dsid = _dataset(tmp_path, **{"mapping.yaml": ir})
    app, store = u_app(tmp_path)
    _stage_words(tmp_path, store, dsid, ns)
    item = {"subject": ns + "Sample", "term": SV + "specimen", "relation": "subClassOf"}
    with TestClient(app, headers=_AUTH) as client:
        _mint(client, "specimen")
        assert client.put(f"/api/datasets/{dsid}/upper", json={"upper": [item]}).status_code == 200
        assert client.post(f"/api/datasets/{dsid}/promote").status_code == 200
        # 人が、同じデータセットの語につながりを作る（人が作った線）
        human = {"source": ns + "Sample", "target": SV + "specimen", "relation": "equivalentClass"}
        assert client.post("/api/crosswalk/align", json=human).status_code == 200
        line_ids = lambda: {  # noqa: E731
            (a["source"], a["target"], a["relation"])
            for a in client.get("/api/crosswalk/alignments").json()["alignments"]
        }
        both = {
            (ns + "Sample", SV + "specimen", "subClassOf"),
            (ns + "Sample", SV + "specimen", "equivalentClass"),
        }
        assert line_ids() == both
        # データセットが在るとき: 当てはめの線は機械が足した物。人が作った線も、データセットの語を
        # 端点に持つ線は人だと言えない（当てはめの項目が置き換えで消えた線と区別が付かない）
        res = oracle(app, client)
        _clean(res)
        line = res["out"]["summary"]["line"]
        assert line == {"unknown:no-batch": 1, "machine-added": 1}
        assert set(res["got"]) <= set(res["truth"]) and len(res["got"]) == 1  # 版だけ
        # 削除の口を実際に叩く。線は残る（ontology のグラフ・registry だけが無くなる）
        r = client.delete(f"/api/datasets/{dsid}?force=true")
        assert r.status_code == 200, r.text
        assert line_ids() == both
        assert not (tmp_path / "registry" / dsid / "meta.json").exists()
        res2 = oracle(app, client)
        _clean(res2)
        # どちらの線も、まとまりが無く当てはめの控えも消えたので、人にしない（no-batch）
        assert res2["out"]["summary"]["line"] == {"unknown:no-batch": 2}
        assert res2["got"] == {}


# ---------------------------------------------------------------------------
# 4 「違う」→ 実行 → HTTP で戻す。確かめの軸で効く


def test_a_pair_rejected_before_the_run_and_restored_over_http_is_not_denied(
    tmp_path: Path,
) -> None:
    from asterism import record_ticket as rt

    from tests.test_records_entries import _live, _ready, _review, _shown

    env, kc = _ready(tmp_path)
    with kc:
        row = _live(kc)
        key = row["key"]
        assert _review(kc, "reject", [key], _shown(row)).status_code == 200
        res = oracle(env.app, kc)
        _clean(res)
        led = json.loads((env.root / "vocab-shared" / "knowledge" / "lab.json").read_text())
        rel = led["pairs"][key]["rejected"][0]["rel"]
        pair = rt.ledger_pair_fact("lab", key, rel).id
        d = kc.get(f"/api/records/facts/{pair}").json()
        assert d["axes"]["denied"] is True  # 型の前の「違う」が効いている
        assert any(c["verb"] == "deny" for c in d["confirmations"])
        # Step 2 の入口（知識の「戻す」）は restore を今の時刻で書く
        assert _review(kc, "restore", [key], _shown(row)).json()["changed"] == [key]
        d2 = kc.get(f"/api/records/facts/{pair}").json()
        assert d2["axes"]["denied"] is False
        assert [c["verb"] for c in sorted(d2["confirmations"], key=lambda c: c["at"])] == [
            "deny",
            "restore",
        ]


# ---------------------------------------------------------------------------
# 知識の入口: 機械の道（写しの自動公開・kt_ の語）に確かめが付かない


def test_knowledge_entrances_add_no_false_confirmation(tmp_path: Path) -> None:
    from tests.test_records_entries import _live, _ready, _review, _shown

    env, kc = _ready(tmp_path)
    with kc:
        row = _live(kc)
        assert _review(kc, "confirm", [row["key"]], _shown(row)).status_code == 200
        res = oracle(env.app, kc)
        _clean(res)
        s = res["out"]["summary"]
        assert s["ledger-pair"] == {"decided": 1}
        assert s["design"] == {"unreviewed-source": 1}  # 写しの自動公開は人の確認なしで入った
        assert s["term"].get("machine-added", 0) >= 1 and "decided" not in s["term"]  # kt_ の語
        assert set(res["truth"]) == set(res["got"])  # 人が確認した組と、組が結ぶ線
        rows = kc.get("/api/records", params={"limit": 1000}).json()["rows"]
        assert {r["fact"]["kind"] for r in rows} == {"ledger-pair"}  # 版・用語・目録に確かめは無い


# ---------------------------------------------------------------------------
# 6 権限の無いファイル・registry の誤り


def test_unreadable_files_are_counted_and_no_path_leaks(tmp_path: Path) -> None:
    import os

    from asterism_api import records_backfill as rb

    root = tmp_path / "registry"
    (root / "vocab-shared" / "knowledge").mkdir(parents=True)
    (root / "vocab-shared" / "chat").mkdir(parents=True)
    led = root / "vocab-shared" / "knowledge" / "lab.json"
    led.write_text(json.dumps({"version": 1, "source": "lab", "pairs": {}}))
    ds = root / "ds-a"
    ds.mkdir()
    (ds / "meta.json").write_text("{}")
    led.chmod(0)
    ds.chmod(0)
    try:
        if os.access(led, os.R_OK):
            pytest.skip("permissions are not enforced here")
        out = rb.read_inputs(root)
        assert out.unreadable_ledgers == 1
        assert "ds-a" in out.unreadable_metas or "ds-a" in out.unreadable_uppers
        assert str(tmp_path) not in repr(out.unreadable_metas) + repr(out.unreadable_uppers)
    finally:
        led.chmod(0o644)
        ds.chmod(0o755)


def test_a_missing_registry_root_is_an_error_without_the_path(tmp_path: Path) -> None:
    from asterism import record_backfill as bf

    from asterism_api import records_backfill as rb

    with pytest.raises(bf.WrongRegistry) as exc:
        rb.read_inputs(tmp_path / "nowhere")
    assert str(tmp_path) not in str(exc.value)


def test_the_route_refuses_a_wrong_registry_and_hides_the_path(tmp_path: Path) -> None:
    from tests.test_upper_questions import _app as u_app
    from tests.test_upper_questions import _dataset, _stage

    dsid = _dataset(tmp_path)
    app, store = u_app(tmp_path)
    _stage(tmp_path, store, dsid)
    import asyncio as aio

    from asterism import substrate as sub
    from asterism.records_testing import testing_ticket

    from tests.test_upper_questions import _OxClient

    aio.run(
        sub.promote_to_canonical(
            _OxClient(store),
            sub.canonical_graph_iri(dsid),
            sub.versioned_graph_iri(dsid, 1),
            ticket=testing_ticket(),
        )
    )
    with TestClient(app, headers=_AUTH) as client:
        # registry の中のデータセットを（場所が違う状態にするため）消す
        import shutil

        shutil.rmtree(tmp_path / "registry" / dsid)
        before = len(store)
        r = client.post("/api/records/backfill", json={"apply": True})
        assert r.status_code == 409 and str(tmp_path) not in r.text
        assert len(store) == before  # 何も書かない
        assert client.get("/api/records/check").status_code == 200


def test_the_check_is_fast_by_default_and_deep_runs_the_whole_preview(tmp_path: Path) -> None:
    app, _ = _app(tmp_path, _Stub())
    with TestClient(app, headers=_AUTH) as client:
        _mint(client, "price", "価格の値", "property")
        assert client.post("/api/records/backfill", json={"apply": True}).status_code == 200
        fast = client.get("/api/records/check").json()["mismatches"]["X5"]
        deep = client.get("/api/records/check", params={"deep": 1}).json()["mismatches"]["X5"]
        assert fast["to_add"] is None and deep["to_add"] == 0
        assert fast["count"] == 0 and deep["count"] == 0
        assert substrate
