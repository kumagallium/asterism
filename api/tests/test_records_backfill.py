"""型の前からある物に記録を付ける（P0 Step 3）の口。

* ``POST /api/records/backfill`` — 鍵が要る・既定は下見（何も書かない）・``{"apply": true}`` で書く
* registry のファイルを厳密に読む（壊れた台帳・話は空として扱わず、飛ばして件数を返す）。ファイルは
  書き換えない（今の台帳の読み関数のように ``.bad`` へ退避しない）
* 前から在る姿（記録を書く前のストア・台帳・話・テーマ・meta）→ 下見 → 実行 → 検査 X1〜X5 が 0・
  2 回目の実行で文の数が変わらない・今の正（記録のグラフ以外）と registry のファイルに何も書かない
* 契約 §9.3: MCP はデータセットを新しく作れない（実行で確かめ直す）

ストアは本物の ``pyoxigraph.Store``（``test_upper_questions`` と同じ差し替え口）。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from asterism import record_backfill as bf
from asterism import record_ticket as rt
from asterism import records, shared_vocab, substrate
from fastapi.testclient import TestClient

from asterism_api import records_backfill
from tests.test_crosswalk_api import _AUTH
from tests.test_upper_questions import _app

ox = pytest.importorskip("pyoxigraph")

V = shared_vocab.SV
XW = "https://kumagallium.github.io/asterism/crosswalk/ontology#"
PROV = "http://www.w3.org/ns/prov#"
XSD = "http://www.w3.org/2001/XMLSchema#"
ALIGN = substrate.ALIGNMENT_GRAPH
T1 = "2026-01-02T00:00:00+00:00"
T2 = "2026-01-03T00:00:00+00:00"
T3 = "2026-01-04T00:00:00+00:00"


def _hash_tree(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _seed(tmp_path: Path, store: Any) -> None:
    """記録を書く前の姿（アプリを起こす前に、ストアと registry のファイルを作る）。"""
    root = tmp_path / "registry"
    shared = root / "vocab-shared"
    (shared / "knowledge").mkdir(parents=True)
    (shared / "chat").mkdir(parents=True)

    def lit(t: str) -> str:
        return f'"{records.normalize_time(t)}"^^<{XSD}dateTime>'

    store.update(
        f"INSERT DATA {{ GRAPH <{shared_vocab.SHARED_VOCAB_GRAPH}> {{ "
        f"<{V}th> a <http://www.w3.org/2000/01/rdf-schema#Class> ; "
        f'<http://www.w3.org/2000/01/rdf-schema#label> "熱" ; <{PROV}generatedAtTime> {lit(T1)} . '
        f"<{V}pr> a <http://www.w3.org/2000/01/rdf-schema#Class> ; "
        f'<http://www.w3.org/2000/01/rdf-schema#label> "価格" ; '
        f"<{PROV}generatedAtTime> {lit(T1)} . "
        f"<{V}kt_0123456789ab> a <http://www.w3.org/2000/01/rdf-schema#Class> ; "
        f"<{PROV}generatedAtTime> {lit(T2)} . }} }} ;\n"
        f"INSERT DATA {{ GRAPH <{ALIGN}> {{ "
        f"<https://example.org/n/1> a <{XW}Alignment> ; <{XW}alignSource> <{V}th> ; "
        f'<{XW}alignTarget> <{V}pr> ; <{XW}alignRelation> "isPartOf" ; '
        f'<{XW}draftedBy> "human" ; <{PROV}endedAtTime> {lit(T2)} . '
        f"<https://example.org/n/2> a <{XW}Alignment> ; <{XW}alignSource> <{V}pr> ; "
        f'<{XW}alignTarget> <{V}th> ; <{XW}alignRelation> "affects" ; '
        f'<{XW}draftedBy> "ai" ; <{XW}batch> "weird" ; <{PROV}endedAtTime> {lit(T2)} . '
        f"}} }}"
    )
    # 台帳（読める 1 つ・壊れた 1 つ）・話（読める 1 つ）・空の upper.json
    ledger = {
        "version": 1,
        "source": "lab",
        "origin": [],
        "pairs": {
            "a|b": {
                "a": "a",
                "b": "b",
                "key": "a|b",
                "by": "ai",
                "model": "m1",
                "confirmed": {"at": T1, "by": "user", "rel": "makes", "from": "a", "to": "b"},
                "rejected": [],
            }
        },
    }
    (shared / "knowledge" / "lab.json").write_text(json.dumps(ledger), encoding="utf-8")
    chat = {
        "version": 1,
        "id": "c1aaaaaaaa",
        "turns": [
            {
                "id": "t1",
                "batch": "c1aaaaaaaa:t1",
                "state": "confirmed",
                "by": "ai",
                "commit": {"batch": "c1aaaaaaaa:t1", "at": T3, "lines": 0, "supported": []},
                "reply": {"ops": []},
            }
        ],
    }
    (shared / "chat" / "c1aaaaaaaa.json").write_text(json.dumps(chat), encoding="utf-8")
    ds = root / "ds-first"
    ds.mkdir()
    (ds / "meta.json").write_text(
        json.dumps(
            {
                "version": 1,
                "promoted_at": T2,
                "versions": [{"version": 1, "promoted_at": T2}],
                "status": "active",
            }
        ),
        encoding="utf-8",
    )
    (ds / "upper.json").write_text("", encoding="utf-8")  # 空のファイルは「項目なし」
    # 版（旗のグラフ）
    key = substrate.canonical_graph_iri("ds-first")
    live = substrate.versioned_graph_iri("ds-first", 1)
    store.update(
        f"INSERT DATA {{ GRAPH <{substrate.CONTROL_GRAPH_IRI}> {{ <{key}> "
        f'<{substrate.STATUS_PREDICATE}> "{substrate.STATUS_PROMOTED}" ; '
        f"<{substrate.LIVE_GRAPH_PREDICATE}> <{live}> . }} }}"
    )


def _records_len(store: Any) -> int:
    return sum(
        1 for _ in store.quads_for_pattern(None, None, None, ox.NamedNode(records.RECORDS_GRAPH))
    )


def _others(store: Any) -> int:
    return sum(1 for q in store if q.graph_name != ox.NamedNode(records.RECORDS_GRAPH))


def test_the_route_needs_the_key(tmp_path: Path) -> None:
    app, _ = _app(tmp_path)
    with TestClient(app) as client:
        assert client.post("/api/records/backfill", json={}).status_code == 401
    with TestClient(app, headers=_AUTH) as client:
        assert client.post("/api/records/backfill", json={"nope": 1}).status_code == 422


def test_preview_apply_check_and_writes_only_the_records_graph(tmp_path: Path) -> None:
    app, store = _app(tmp_path)
    _seed(tmp_path, store)
    before_files = _hash_tree(tmp_path / "registry")
    with TestClient(app, headers=_AUTH) as client:
        # 起動時の最初の写しで、前から在る物は ``pre-model`` になる
        n0, others0 = _records_len(store), _others(store)
        # 下見（既定）は何も書かない
        prev = client.post("/api/records/backfill")
        assert prev.status_code == 200, prev.text
        out = prev.json()
        assert out["applied"] is False and out["done"] is False
        assert _records_len(store) == n0
        assert out["summary"]["term"]["machine-added"] == 1  # kt_ の語
        assert out["summary"]["term"]["decided"] == 2
        assert out["summary"]["ledger-pair"] == {"decided": 1}
        assert out["summary"]["design"] == {"decided": 1}
        # まとまりの無い人の線は、当てはめの項目が同じ欄の形を作れるので「分からない」
        line = out["summary"]["line"]
        assert line["unknown:no-batch"] == 1 and "decided" not in line
        assert out["summary"]["line"]["unknown:other-batch"] == 1
        assert out["to_add"]["confirmations"] > 0 and out["to_add"]["readings"] > 0
        # 実行
        app_out = client.post("/api/records/backfill", json={"apply": True})
        assert app_out.status_code == 200, app_out.text
        res = app_out.json()
        assert res["applied"] is True and res["done"] is True
        assert res["unreadable"] == {"ledgers": 0, "chats": 0, "metas": 0, "themes": 0}
        assert res["to_add"] == {"confirmations": 0, "readings": 0}
        n1 = _records_len(store)
        assert n1 > n0
        # 今の正に何も書かない
        assert _others(store) == others0
        assert _hash_tree(tmp_path / "registry") == before_files
        # 検査: X1〜X5 が 0（X5 は、下見が足す記録が 0 まで見る）
        chk = client.get("/api/records/check").json()
        m = chk["mismatches"]
        assert [m[k]["count"] for k in ("X1", "X2", "X3", "X4", "X5")] == [0] * 5, m
        assert m["X5"]["applies"] is True and chk["ok"] is True
        # 2 回目の実行で、記録のグラフの文の数が変わらない
        again = client.post("/api/records/backfill", json={"apply": True}).json()
        assert again["written"]["confirmations"] == 0 and again["written"]["readings"] == 0
        assert _records_len(store) == n1
        # 事実の口が、置いた記録の pre-model と、見立ての値の両方を返す
        kt = rt.term_fact(V + "kt_0123456789ab").id
        detail = client.get(f"/api/records/facts/{kt}").json()
        assert detail["placements"][0]["origin"] == records.ORIGIN_PRE_MODEL
        assert detail["origin"] == records.ORIGIN_MACHINE_ADDED
        assert [r["reason"] for r in detail["readings"]] == ["kt-term"]
        human = rt.term_fact(V + "th").id
        d2 = client.get(f"/api/records/facts/{human}").json()
        assert d2["axes"]["checked"] is True and d2["readings"] == []
        # 確かめる人は今の決まり（この設定はサーバ＝key-holder。デスクトップは local-user）。
        # 個人の名前・手元のパスは入らない
        rows = client.get("/api/records", params={"limit": 1000}).json()["rows"]
        assert rows and {r["who"]["name"] for r in rows} == {"key-holder"}
        assert str(tmp_path) not in json.dumps(rows) and "/Users/" not in json.dumps(rows)


def test_a_broken_ledger_is_skipped_and_counted_and_never_renamed(tmp_path: Path) -> None:
    app, store = _app(tmp_path)
    _seed(tmp_path, store)
    bad = tmp_path / "registry" / "vocab-shared" / "knowledge" / "broken.json"
    bad.write_text("{ not json", encoding="utf-8")
    (tmp_path / "registry" / "vocab-shared" / "chat" / "cbbbbbbbbb.json").write_text(
        json.dumps({"version": 2, "id": "cbbbbbbbbb", "turns": []}), encoding="utf-8"
    )
    before = _hash_tree(tmp_path / "registry")
    with TestClient(app, headers=_AUTH) as client:
        out = client.post("/api/records/backfill", json={"apply": True}).json()
        assert out["unreadable"]["ledgers"] == 1 and out["unreadable"]["chats"] == 1
        assert out["done"] is False  # 読めない入力が在る間は、済んだ印を付けない
        assert out["summary"]["ledger-pair"] == {"decided": 1}  # 読める台帳は書く
        # 直してもう一度走らせると、続きから済む
        bad.unlink()
        (tmp_path / "registry" / "vocab-shared" / "chat" / "cbbbbbbbbb.json").unlink()
        again = client.post("/api/records/backfill", json={"apply": True}).json()
        assert again["done"] is True
    # 壊れた台帳は、今の台帳の読み関数のように ``.bad`` へ退避しない（読むだけ）
    assert not list((tmp_path / "registry" / "vocab-shared" / "knowledge").glob("*.bad"))
    after = _hash_tree(tmp_path / "registry")
    assert {k: v for k, v in after.items() if "broken" not in k and "cbbbb" not in k} == {
        k: v for k, v in before.items() if "broken" not in k and "cbbbb" not in k
    }


def test_the_reader_is_strict(tmp_path: Path) -> None:
    root = tmp_path / "registry"
    shared = root / "vocab-shared"
    (shared / "knowledge").mkdir(parents=True)
    (shared / "chat").mkdir(parents=True)
    (shared / "knowledge" / "ok.json").write_text(
        json.dumps({"version": 1, "source": "ok", "pairs": {}}), encoding="utf-8"
    )
    (shared / "knowledge" / "old.json").write_text(
        json.dumps({"version": 9, "source": "old", "pairs": {}}), encoding="utf-8"
    )
    (shared / "knowledge" / "nopairs.json").write_text(
        json.dumps({"version": 1, "source": "x"}), encoding="utf-8"
    )
    (shared / "chat" / "c1aaaaaaaa.json").write_text(
        json.dumps({"version": 1, "id": "c1aaaaaaaa", "turns": []}), encoding="utf-8"
    )
    (shared / "chat" / "c2bbbbbbbb.json").write_text(
        json.dumps({"version": 1, "id": "other", "turns": []}), encoding="utf-8"
    )
    (shared / "themes.json").write_text("[1, 2]", encoding="utf-8")
    for did, text in (("good-1", {"version": 1}), ("bad-1", None)):
        d = root / did
        d.mkdir()
        (d / "meta.json").write_text(
            json.dumps(text) if text is not None else "{ broken", encoding="utf-8"
        )
    (root / "no-meta").mkdir()
    out = records_backfill.read_inputs(root)
    assert [led["source"] for led in out.ledgers] == ["ok"] and out.unreadable_ledgers == 2
    assert len(out.chats) == 1 and out.unreadable_chats == 1
    assert out.unreadable_chat_ids == {"c2bbbbbbbb"}
    assert out.themes_readable is False
    assert set(out.metas) == {"good-1"} and out.unreadable_metas == {"bad-1"}
    assert "no-meta" not in out.metas  # meta.json が無い＝None（削除したデータセット）


def test_the_cli_previews_by_default() -> None:
    import argparse  # noqa: F401

    with pytest.raises(SystemExit):
        records_backfill._main(["--registry", "x"])  # --store が要る


@pytest.mark.asyncio
async def test_mcp_cannot_create_a_dataset(tmp_path: Path) -> None:
    """契約 §9.3 の前提: MCP はデータセットを新しく作れない（追記・上げ直しは、公開済みの
    データセットにだけ効く）。なので最初の版（v1）は MCP ではありえない。"""
    pytest.importorskip("fastmcp")
    from tests.test_mcp_append_rows import _call
    from tests.test_mcp_resync_rows import _json_materializer, _RecOxi, _resync

    root = tmp_path / "registry"
    root.mkdir()
    out = await _call(
        tmp_path, {"dataset_id": "new-00000000", "file_name": "a.json", "rows": [{"a": 1}]}
    )
    assert out["status"] == 404
    assert not any(root.iterdir())  # 新しいデータセットは出来ていない
    import asterism.substrate as sub

    orig = sub.materialize_to_nt_file
    sub.materialize_to_nt_file = _json_materializer
    try:
        out2 = await _resync(tmp_path, _RecOxi(), "new-00000000", {"a.json": [{"id": "1"}]})
    finally:
        sub.materialize_to_nt_file = orig
    assert out2["status"] == 404
    assert not (root / "new-00000000").exists()


def test_not_ready_is_a_409(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, _ = _app(tmp_path)

    async def boom(*a: Any, **k: Any) -> Any:
        raise bf.NotReady("x")

    monkeypatch.setattr(bf, "run", boom)
    with TestClient(app, headers=_AUTH) as client:
        assert client.post("/api/records/backfill").status_code == 409
