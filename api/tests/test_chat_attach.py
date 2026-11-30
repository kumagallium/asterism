"""📎 でデータ — ui-redesign PR 11c（``POST /api/chat/sessions/{id}/attach`` ほか）。

ストアは本物のインメモリ ``rdflib.Dataset``。AI は注入した固定応答（ネットワークなし）で、
**本物の** staging → inspect → column-meanings → assemble → continue → materialize → source →
ingest（Morph-KGC）→ promote が通る。確かめること: 添えた表が 1 枚の返事になる（行数・1 行＝・
ID・列の意味・結ぶ列）／ID の候補が 2 つ以上なら止まって選ぶと続く／✓ ＝ 公開（``upper.json`` に
machine の線・promote・機械の手番・戻す）／``GET /api/sky`` の ``proposed_datasets``（鍵つきだけ）／
AI 未設定は 503／形式の外は ``unsupported``／走者が LLM を直接呼ばない（system prompt はかんたんの
既存のものだけ）。
"""

# ruff: noqa: RUF001
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
import rdflib
from asterism import chat_sessions
from fastapi.testclient import TestClient

from asterism_api import chat_attach
from asterism_api.main import build_app
from tests.test_crosswalk_api import _AUTH, _DatasetClient, _settings

KEY = {"X-API-Key": "test-key"}

#: かんたんの既存の呼び出し（列の意味・設計の直し・問いの提案）の system prompt の目印
_MEANINGS = "what each COLUMN of a data file MEANS"
_REFINE = "same RDF / OWL / SPARQL ontology engineer"
_QUESTIONS = "questions"

JATS = (Path(__file__).resolve().parents[2] / "datasets/papers/jats/PMC5951533.xml").read_bytes()
PRICES = "食材,価格,店\nトマト,120,A\nきゅうり,80,B\nなす,100,C\n".encode()
TWO_NUMBERS = "id,code,価格\nA1,x1,120\nA2,x2,80\nA3,x3,100\n".encode()


class _Stub:
    """固定応答の AI。列の意味は「<列>の値」（列名そのままの名前は断られるので）。"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def complete(self, system: str, user: str) -> str:
        self.calls.append(system)
        if _MEANINGS in system:
            source = re.findall(r"^## (?:CSV: )?(\S+)", user, re.M)[-1]
            cols = re.findall(r"^\| `([^`]+)` \|", user, re.M)
            return json.dumps(
                {"columns": [{"source": source, "column": c, "label": f"{c}の値"} for c in cols]},
                ensure_ascii=False,
            )
        if _QUESTIONS in system.lower():
            return json.dumps({"questions": []})
        raise AssertionError(f"unexpected LLM call: {system[:80]}")


def _app(tmp_path: Path, llm: Any = None):
    ds = rdflib.Dataset()
    app = build_app(
        _settings(tmp_path),
        oxigraph_client=_DatasetClient(ds),
        start_watcher=False,
        llm_factory=(lambda key: llm) if llm is not None else None,
    )
    return app, ds


def _new(client: TestClient) -> str:
    r = client.post("/api/chat/sessions", json={})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _mint(client: TestClient, slug: str, label: str, kind: str) -> None:
    cq = (
        {"title": f"{label}は、どのデータセットに何件あるか", "op": "count"}
        if kind == "class"
        else {"title": f"{label}の値は、どのデータセットにいくつあるか", "op": "values"}
    )
    r = client.post(
        "/api/vocab/shared", json={"slug": slug, "kind": kind, "label_ja": label, "cqs": [cq]}
    )
    assert r.status_code == 201, r.text


def _attach(client: TestClient, sid: str, name: str, data: bytes, **kw: Any):
    return client.post(
        f"/api/chat/sessions/{sid}/attach",
        files=[("files", (name, data, "text/csv"))],
        data={"lang": "ja"},
        headers=kw.get("headers", KEY),
    )


def _drain(client: TestClient, job_id: str) -> list[dict]:
    """ジョブの SSE を最後まで読む（終わるまで待つ）。"""
    events: list[dict] = []
    for line in client.get(f"/api/jobs/{job_id}/stream").text.splitlines():
        if line.startswith("data:"):
            events.append(json.loads(line[5:]))
    return events


def _turn(client: TestClient, sid: str, turn_id: str) -> dict:
    session = client.get(f"/api/chat/sessions/{sid}").json()
    return next(t for t in session["turns"] if t["id"] == turn_id)


def _run(client: TestClient, sid: str, name: str, data: bytes) -> dict:
    r = _attach(client, sid, name, data)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["turn"]["state"] == "running" and body["job_id"]
    _drain(client, body["job_id"])
    return _turn(client, sid, body["turn"]["id"])


def test_an_attached_table_becomes_one_reply(tmp_path: Path) -> None:
    llm = _Stub()
    app, _ = _app(tmp_path, llm)
    with TestClient(app, headers=_AUTH) as client:
        _mint(client, "price", "価格の値", "property")  # 列の意味と完全一致する項目
        sid = _new(client)
        r = _attach(client, sid, "価格表.csv", PRICES)
        assert r.status_code == 201, r.text
        first = r.json()
        # 人の手番: 文は空・添付の名前と大きさ・走っている間は running
        assert first["turn"]["user"] == {
            "text": "",
            "attachments": [{"name": "価格表.csv", "size": len(PRICES)}],
        }
        assert first["turn"]["state"] == "running" and first["job_id"]
        events = _drain(client, first["job_id"])
        stages = [e["stage"] for e in events if "stage" in e]
        assert stages[:3] == [1, 2, 3] and 7 in stages  # 段ごとの 1 行が流れる
        assert events[-1]["result"]["state"] == "proposed"

        turn = _turn(client, sid, first["turn"]["id"])
        assert turn["state"] == "proposed" and turn["by"] == "machine"
        att = turn["attachment"]
        assert att["rows"] == 3 and att["name"] == "価格表" and att["dataset_id"]
        assert att["kinds"] and att["kinds"][0]["count"] == 3
        assert att["id_column"]
        text = turn["reply"]["text"]
        assert "表「価格表」を読みました（3 行・1 行＝" in text
        assert "「公開」を押すと公開します" in text
        assert "価格の値（価格）" in text  # 列の意味
        # 結ぶ列: 完全一致した「価格」だけ・既定は結ぶ
        (b,) = turn["reply"]["bindings"]
        assert (b["column"], b["term_label"], b["relation"], b["decided"]) == (
            "価格",
            "価格の値",
            "eq",
            "bind",
        )
        assert b["subject"].startswith("property:")
        assert turn["reply"]["sentences"] == ["列「価格」は「価格の値」と同じもの"]
        # 言ってはいけない言葉
        for word in ("そう", "線", "ことば", "下書き", "置く"):
            assert word not in text and not any(word in s for s in turn["reply"]["sentences"])
        # 走者が AI を直接呼ばない: 呼ばれたのはかんたんの既存の呼び出しだけ
        assert llm.calls and all(_MEANINGS in c for c in llm.calls)


def test_two_id_candidates_stop_and_a_choice_continues(tmp_path: Path, monkeypatch) -> None:
    orig = chat_attach.column_rows

    def with_preamble(res):
        return [
            {**r, "origin": "preamble"} if r["column"] in ("id", "code") else r for r in orig(res)
        ]

    monkeypatch.setattr(chat_attach, "column_rows", with_preamble)
    llm = _Stub()
    app, _ = _app(tmp_path, llm)
    with TestClient(app, headers=_AUTH) as client:
        sid = _new(client)
        turn = _run(client, sid, "番号表.csv", TWO_NUMBERS)
        # 止まる: データセットはまだ無く、選択が 1 つ
        assert turn["state"] == "proposed" and not turn["attachment"]
        (note,) = turn["reply"]["notes"]
        assert note["kind"] == "choice_id"
        assert [o["value"] for o in note["choice"]["options"]] == ["id", "code"]
        assert note["choice"]["default"] == "id" and note["choice"]["label"]
        assert [c for c in llm.calls if _MEANINGS not in c] == []  # 設計はまだ
        # 選ぶ前の ✓ は断る
        r = client.post(f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm", json={})
        assert r.status_code == 409
        # 選ぶ → 同じ手番が running になり、④ から続く
        r = client.post(
            f"/api/chat/sessions/{sid}/turns",
            json={"choice": {"turn_id": turn["id"], "note_index": 0, "value": "code"}},
            headers=KEY,
        )
        assert r.status_code == 201, r.text
        assert r.json()["turn"]["state"] == "running" and r.json()["job_id"]
        _drain(client, r.json()["job_id"])
        done = _turn(client, sid, turn["id"])
        assert done["state"] == "proposed" and done["attachment"]["rows"] == 3
        assert done["attachment"]["id_column"] == "code"
        # 選んだ値は手番の記録に残る
        session = client.get(f"/api/chat/sessions/{sid}").json()
        assert len(session["turns"]) == 1


def test_choice_is_refused_for_a_value_that_is_not_an_option(tmp_path: Path, monkeypatch) -> None:
    orig = chat_attach.column_rows
    monkeypatch.setattr(
        chat_attach,
        "column_rows",
        lambda res: [
            {**r, "origin": "preamble"} if r["column"] in ("id", "code") else r for r in orig(res)
        ],
    )
    app, _ = _app(tmp_path, _Stub())
    with TestClient(app, headers=_AUTH) as client:
        sid = _new(client)
        turn = _run(client, sid, "番号表.csv", TWO_NUMBERS)
        r = client.post(
            f"/api/chat/sessions/{sid}/turns",
            json={"choice": {"turn_id": turn["id"], "note_index": 0, "value": "価格"}},
            headers=KEY,
        )
        assert r.status_code == 422


def test_id_candidates_follow_the_wizard_rule() -> None:
    def row(column: str, origin: str, examples: list[str]) -> dict:
        return {"source": "f.csv", "column": column, "origin": origin, "examples": examples}

    rows = [
        row("no", "preamble", ["03-065-2664"]),
        row("temp", "preamble", ["300.5"]),  # 測定値は番号にならない
        row("sample", "preamble", ["12"]),  # 小数点も指数も無い数 — 番号になれる
        row("price", "table", ["1", "2"]),  # 表の列は番号の候補ではない
    ]
    assert chat_attach.id_candidates(rows, "f.csv") == ["no", "sample"]
    assert chat_attach.id_candidates(rows, "other.csv") == []
    assert chat_attach.is_measurement(["1", "2.5"]) and chat_attach.is_measurement(["1e3"])
    assert not chat_attach.is_measurement(["1", "2"])
    assert not chat_attach.is_measurement(["a", "1.5"])


def test_confirm_publishes_binds_the_names_and_offers_what_matched(tmp_path: Path) -> None:
    llm = _Stub()
    app, _ = _app(tmp_path, llm)
    with TestClient(app, headers=_AUTH) as client:
        _mint(client, "price", "価格の値", "property")
        _mint(client, "row", "価格表 の 1 行", "class")  # 公開のあと、種類の名前が一致する
        sid = _new(client)
        turn = _run(client, sid, "価格表.csv", PRICES)
        dsid = turn["attachment"]["dataset_id"]
        root = tmp_path / "registry"
        assert not (json.loads((root / dsid / "meta.json").read_text()).get("promoted"))
        r = client.post(
            f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm",
            json={"bindings": [{"column": "価格", "decided": "bind"}]},
            headers=KEY,
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["turn"]["state"] == "confirmed" and body["confirmed"] == [turn["id"]]
        assert body["commit"]["dataset_id"] == dsid and body["commit"]["published_at"]
        assert json.loads((root / dsid / "meta.json").read_text())["promoted"] is True
        # upper.json に machine の線
        upper = json.loads((root / dsid / "upper.json").read_text())
        (line,) = upper["upper"]
        assert line["drafted_by"] == "machine" and line["reason"] == "名前の完全一致"
        assert line["relation"] == "equivalentProperty" and line["subject"].startswith("property:")
        assert line["batch"] == f"{sid}:{turn['id']}"
        # 公開のあと、名前が一致した関係が機械の手番に
        follow = body["followup"]
        assert follow and follow["by"] == "machine" and follow["user"] is None
        assert follow["state"] == "proposed" and follow["reply"]["suggestions"]
        assert follow["reply"]["text"].startswith("名前が一致した関係が")
        assert all("同じもの" in s for s in follow["reply"]["sentences"])
        assert {"subject", "term", "relation"} == set(follow["reply"]["suggestions"][0])
        # 機械の手番の ✓ ＝ 線になる
        r = client.post(f"/api/chat/sessions/{sid}/turns/{follow['id']}/confirm", json={})
        assert r.status_code == 200, r.text
        assert r.json()["turn"]["state"] == "confirmed" and r.json()["commit"]["applied"] >= 1
        assert client.get("/api/sky/suggestions").json()["suggestions"] == []
        # すでに ✓ した手番は、もう ✓ できない
        again = client.post(f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm", json={})
        assert again.status_code == 409


def test_a_skipped_binding_is_not_written_and_no_followup_means_null(tmp_path: Path) -> None:
    app, _ = _app(tmp_path, _Stub())
    with TestClient(app, headers=_AUTH) as client:
        _mint(client, "price", "価格の値", "property")
        sid = _new(client)
        turn = _run(client, sid, "価格表.csv", PRICES)
        dsid = turn["attachment"]["dataset_id"]
        r = client.post(
            f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm",
            json={"bindings": [{"column": "価格", "decided": "skip"}]},
            headers=KEY,
        )
        assert r.status_code == 200, r.text
        assert r.json()["followup"] is None
        upper_path = tmp_path / "registry" / dsid / "upper.json"
        written = upper_path.read_text().strip() if upper_path.exists() else ""
        assert not written or not json.loads(written).get("upper")
        # 結ばなかった決定は手番の記録に残る
        assert r.json()["turn"]["reply"]["bindings"][0]["decided"] == "skip"


def test_reverting_a_machine_turn_dismisses_the_suggestion(tmp_path: Path) -> None:
    app, _ = _app(tmp_path, _Stub())
    with TestClient(app, headers=_AUTH) as client:
        _mint(client, "row", "価格表 の 1 行", "class")
        sid = _new(client)
        turn = _run(client, sid, "価格表.csv", PRICES)
        body = client.post(f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm", json={}).json()
        follow = body["followup"]
        assert follow
        r = client.post(f"/api/chat/sessions/{sid}/turns/{follow['id']}/revert")
        assert r.status_code == 200, r.text
        assert r.json()["turn"]["state"] == "reverted"
        assert client.get("/api/sky/suggestions").json()["suggestions"] == []


def test_sky_lists_the_unpublished_table_for_a_key_only(tmp_path: Path) -> None:
    app, _ = _app(tmp_path, _Stub())
    with TestClient(app, headers=_AUTH) as client:
        sid = _new(client)
        turn = _run(client, sid, "価格表.csv", PRICES)
        dsid = turn["attachment"]["dataset_id"]
        sky = client.get("/api/sky").json()
        (row,) = sky["proposed_datasets"]
        assert row["id"] == dsid and row["label"] == "価格表" and row["session_id"] == sid
        assert row["kinds"] == turn["attachment"]["kinds"]
        assert all(d["id"] != dsid for d in sky["datasets"])  # 公開済みの欄には出ない
        # 鍵が無ければ欄ごと無い
        with TestClient(app) as anon:
            assert "proposed_datasets" not in anon.get("/api/sky").json()
        # 公開すると proposed_datasets から datasets に移る
        client.post(f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm", json={}, headers=KEY)
        after = client.get("/api/sky").json()
        assert after["proposed_datasets"] == []
        assert any(d["id"] == dsid for d in after["datasets"])


def test_attach_without_an_ai_is_503_and_the_chat_is_untouched(tmp_path: Path) -> None:
    app, _ = _app(tmp_path)  # llm_factory なし
    with TestClient(app, headers=_AUTH) as client:
        sid = _new(client)
        r = client.post(
            f"/api/chat/sessions/{sid}/attach",
            files=[("files", ("価格表.csv", PRICES, "text/csv"))],
        )
        assert r.status_code == 503 and r.json()["detail"] == "AI が設定されていません"
        assert client.get(f"/api/chat/sessions/{sid}").json()["turns"] == []


def test_an_unknown_format_is_unsupported_without_running_anything(tmp_path: Path) -> None:
    llm = _Stub()
    app, _ = _app(tmp_path, llm)
    with TestClient(app, headers=_AUTH) as client:
        sid = _new(client)
        r = client.post(
            f"/api/chat/sessions/{sid}/attach",
            files=[("files", ("メモ.md", b"hello", "text/markdown"))],
            headers=KEY,
        )
        assert r.status_code == 201, r.text
        turn = r.json()["turn"]
        assert turn["state"] == "none" and r.json()["job_id"] is None
        (note,) = turn["reply"]["notes"]
        assert note["kind"] == "unsupported"
        assert note["text"] == (
            "この形式は添えられません（表は CSV・Excel・JSON・装置が出力したテキスト"
            "〔.txt / .dat / .asc〕、論文は PDF・Word・JATS XML）"
        )
        assert turn["user"]["attachments"][0]["name"] == "メモ.md"
        assert llm.calls == []


def _attach_many(client: TestClient, sid: str, files: list[tuple[str, bytes]], headers=KEY):
    return client.post(
        f"/api/chat/sessions/{sid}/attach",
        files=[("files", (n, d, "application/octet-stream")) for n, d in files],
        data={"lang": "ja"},
        headers=headers,
    )


def _run_paper(client: TestClient, sid: str) -> dict:
    r = _attach_many(client, sid, [("論文.xml", JATS)], headers={})  # AI のヘッダ無し
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["turn"]["state"] == "running" and body["job_id"]
    _drain(client, body["job_id"])
    return _turn(client, sid, body["turn"]["id"])


def test_an_attached_paper_becomes_one_reply_without_an_ai(tmp_path: Path) -> None:
    app, _ = _app(tmp_path)  # llm_factory なし = AI 未設定
    with TestClient(app, headers=_AUTH) as client:
        sid = _new(client)
        turn = _run_paper(client, sid)
        assert turn["state"] == "proposed"
        att = turn["attachment"]
        assert att["kind"] == "document" and att["name"] == "論文"
        assert att["sections"] > 0 and att["paragraphs"] > 0 and att["sentences"] > 0
        assert f"節 {att['sections']}・文 {att['sentences']}" in turn["reply"]["text"]
        assert turn["reply"]["bindings"] == []


def test_confirming_a_paper_only_promotes_and_asks_for_paper_questions(tmp_path: Path) -> None:
    """承認 ＝ promote だけ（結ぶ列・公開する名前・値の一致の関係は無い）。問いは ``paper``。"""
    seen: list[dict] = []
    real = chat_attach.suggest_questions

    async def spy(*a: Any, **kw: Any):
        seen.append(kw)
        return []

    app, ds = _app(tmp_path)
    with TestClient(app, headers=_AUTH) as client:
        sid = _new(client)
        turn = _run_paper(client, sid)
        dsid = turn["attachment"]["dataset_id"]
        chat_attach.suggest_questions = spy  # type: ignore[assignment]
        try:
            r = client.post(
                f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm", json={}, headers=KEY
            )
        finally:
            chat_attach.suggest_questions = real  # type: ignore[assignment]
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["turn"]["state"] == "confirmed" and body["followup"] is None
        root = tmp_path / "registry"
        assert json.loads((root / dsid / "meta.json").read_text())["promoted"] is True
        upper = root / dsid / "upper.json"  # 結ぶ列の線は書かない
        assert "machine" not in (upper.read_text() if upper.exists() else "")
        assert seen and seen[0]["screen"] == "paper"
        # 公開した版の graph に文が載っている（下書きの graph にあるだけでは通らない）
        meta = json.loads((root / dsid / "meta.json").read_text())
        live = meta.get("live_graph")
        assert live and not meta.get("graph_iri")
        sentence = rdflib.URIRef("http://purl.org/spar/doco/Sentence")
        assert any(True for _ in ds.quads((None, rdflib.RDF.type, sentence, rdflib.URIRef(live))))


def test_tables_and_papers_do_not_mix(tmp_path: Path) -> None:
    app, _ = _app(tmp_path, _Stub())
    with TestClient(app, headers=_AUTH) as client:
        sid = _new(client)
        r = _attach_many(client, sid, [("価格表.csv", PRICES), ("論文.xml", JATS)])
        turn = r.json()["turn"]
        assert turn["state"] == "none" and r.json()["job_id"] is None
        assert turn["reply"]["notes"][0]["kind"] == "mixed"
        assert turn["reply"]["notes"][0]["text"] == "表と論文は別々に添えてください"


def test_a_pdf_without_the_converter_is_told_before_anything_is_made(tmp_path: Path) -> None:
    app, _ = _app(tmp_path, _Stub())  # docling_url なし
    with TestClient(app, headers=_AUTH) as client:
        sid = _new(client)
        root = tmp_path / "registry"
        r = _attach_many(client, sid, [("論文.pdf", b"%PDF-1.4")])
        turn = r.json()["turn"]
        assert turn["state"] == "none" and r.json()["job_id"] is None
        (note,) = turn["reply"]["notes"]
        assert note["kind"] == "pdf_unavailable"
        assert "管理者" in note["text"]  # サーバ版（app_version なし）の文
        assert not list(root.glob("*/meta.json"))  # データセットは作られない


def test_the_desktop_pdf_message_and_a_missing_pandoc_stop_before_anything_is_made(
    tmp_path: Path, monkeypatch
) -> None:
    settings = _settings(tmp_path)
    settings.app_version = "0.0.0"  # デスクトップ版
    ds = rdflib.Dataset()
    app = build_app(
        settings, oxigraph_client=_DatasetClient(ds), start_watcher=False, llm_factory=None
    )
    monkeypatch.setattr("asterism_api.main.can_convert_docx", lambda: False)
    with TestClient(app, headers=_AUTH) as client:
        sid = _new(client)
        r = _attach_many(client, sid, [("論文.pdf", b"%PDF-1.4")])
        (note,) = r.json()["turn"]["reply"]["notes"]
        assert note["kind"] == "pdf_unavailable"
        assert note["text"].startswith("PDF を読み取る部品がまだ使えません。")
        assert "「PDF の読み取り」" in note["text"]
        r = _attach_many(client, sid, [("議事録.docx", b"PK")])
        turn = r.json()["turn"]
        assert turn["state"] == "none" and r.json()["job_id"] is None
        (note,) = turn["reply"]["notes"]
        assert note["kind"] == "docx_unavailable" and "pandoc" in note["text"]
        assert not list((tmp_path / "registry").glob("*/meta.json"))


def test_a_paper_with_no_sentences_leaves_nothing_behind(tmp_path: Path) -> None:
    app, _ = _app(tmp_path)
    empty = b"<?xml version='1.0'?><article><front/><body/></article>"
    with TestClient(app, headers=_AUTH) as client:
        sid = _new(client)
        r = _attach_many(client, sid, [("空.xml", empty)], headers={})
        assert r.status_code == 201, r.text
        _drain(client, r.json()["job_id"])
        turn = _turn(client, sid, r.json()["turn"]["id"])
        assert turn["state"] == "none" and turn.get("attachment") is None
        (note,) = turn["reply"]["notes"]
        assert note["kind"] == "document_empty"
        assert note["text"] == "論文から文を読み取れませんでした（画像だけの PDF などは読めません）"
        root = tmp_path / "registry"
        assert not [p for p in root.glob("*/meta.json")]


def test_document_exts_match_the_ingest_engine() -> None:
    from asterism_api.main import _DOCUMENT_SOURCE_SUFFIXES

    assert set(chat_attach.DOCUMENT_EXTS) == set(_DOCUMENT_SOURCE_SUFFIXES)
    assert chat_attach.kind_of(["a.csv", "b.xlsx"]) == "table"
    assert chat_attach.kind_of(["a.PDF", "b.docx"]) == "document"
    assert chat_attach.kind_of(["a.csv", "b.pdf"]) is None
    assert chat_attach.kind_of(["a.md"]) is None
    # 装置が出力したテキストは表（読めるかどうかは読んでみて決める）
    assert chat_attach.kind_of(["a.txt", "b.DAT", "c.asc"]) == "table"
    assert chat_attach.kind_of(["a.txt", "b.pdf"]) is None


def test_text_table_exts_match_the_ingest_engine() -> None:
    from asterism.dialect import LEGACY_SUFFIXES

    assert set(chat_attach.TEXT_TABLE_EXTS) == set(LEGACY_SUFFIXES)
    assert set(chat_attach.TEXT_TABLE_EXTS) <= set(chat_attach.TABLE_EXTS)


# ---- 装置が出力したテキスト（.txt・.dat・.asc） ----------------------------------------

#: Shift-JIS・CRLF・タブ区切りで、1 行目が前置き（test_source_dialect の XRD と同じ形）
XRD_CP932 = (
    "サンプル名: 試料A\r\n2θ (deg)\t強度 (cps)\r\n"
    + "".join(f"{10 + i * 0.02:.2f}\t{100 + i}\r\n" for i in range(40))
).encode("cp932")
_MEASURED = [(300 + i * 5, 1.2e-5 + i * 1e-7, 210 - i * 0.5) for i in range(40)]
#: 空白でそろえた列（見出しあり）
SEEBECK_WS = (
    "T(K)  rho(ohm.m)  S(uV/K)\n" + "".join(f"{t:.1f}  {r:.3e}  {s:.1f}\n" for t, r, s in _MEASURED)
).encode()
#: 見出しの無い測定値だけのファイル
NO_HEADER = "".join(f"{t:.1f} {r:.3e} {s:.1f}\n" for t, r, s in _MEASURED).encode()
#: 表でないテキスト
PROSE = ("今日の打ち合わせの内容です。\n次回は来週の月曜日、10時から。\n" * 6).encode()


def test_an_instrument_text_file_is_read_through_its_own_dialect(tmp_path: Path) -> None:
    app, _ = _app(tmp_path, _Stub())
    with TestClient(app, headers=_AUTH) as client:
        sid = _new(client)
        turn = _run(client, sid, "xrd_測定結果.txt", XRD_CP932)
        assert turn["state"] == "proposed", turn["reply"]
        att = turn["attachment"]
        # 文字コード（Shift-JIS）・区切り（タブ）・前置きの 1 行を見分けて、列名と行数が合う
        assert [m["column"] for m in att["meanings"]] == ["2θ (deg)", "強度 (cps)"]
        assert att["rows"] == 40 and att["kinds"][0]["count"] == 40
        assert "40 行" in turn["reply"]["text"] and not turn["reply"]["notes"]

        turn = _run(client, sid, "seebeck.dat", SEEBECK_WS)
        assert turn["state"] == "proposed", turn["reply"]
        att = turn["attachment"]
        assert [m["column"] for m in att["meanings"]] == ["T(K)", "rho(ohm.m)", "S(uV/K)"]
        assert att["rows"] == 40 and att["kinds"][0]["count"] == 40


def test_text_that_is_not_a_table_is_refused_by_name_and_leaves_nothing(tmp_path: Path) -> None:
    llm = _Stub()
    app, _ = _app(tmp_path, llm)
    with TestClient(app, headers=_AUTH) as client:
        sid = _new(client)
        turn = _run(client, sid, "議事録.txt", PROSE)
        assert turn["state"] == "none" and not turn.get("attachment")
        (note,) = turn["reply"]["notes"]
        assert note["kind"] == "attach_failed"
        assert note["text"].startswith("「議事録.txt」は表として読めませんでした")
        assert llm.calls == []  # 列の意味を AI に聞く前に止まる
        # 1 列の CSV は今までどおり通す（人が表として作った物）
        one = _run(client, sid, "名前.csv", "名前\nトマト\nきゅうり\nなす\n".encode())
        assert one["state"] == "proposed", one["reply"]


def test_a_numeric_header_row_is_told_without_stopping(tmp_path: Path) -> None:
    app, _ = _app(tmp_path, _Stub())
    with TestClient(app, headers=_AUTH) as client:
        sid = _new(client)
        turn = _run(client, sid, "seebeck2.asc", NO_HEADER)
        assert turn["state"] == "proposed"
        texts = [n["text"] for n in turn["reply"]["notes"] if n["kind"] == "shape"]
        assert any(
            t.startswith("「seebeck2.asc」の見出しの行が数値に見えます（300.0・1.200e-05・210.0）")
            for t in texts
        ), texts


def test_refusal_and_header_rules() -> None:
    def row(source: str, column: str, origin: str = "table") -> dict:
        return {"source": source, "column": column, "origin": origin, "examples": ["x"]}

    shown = {"a.txt": "メモ.txt", "b.csv": "名前.csv"}
    rows = [row("a.txt", "1 行目"), row("a.txt", "no", "preamble"), row("b.csv", "名前")]
    with pytest.raises(chat_attach.AttachError) as err:  # 前置きの列は数えない
        chat_attach.refuse_text_that_is_not_a_table(rows, shown)
    assert err.value.kind == "not_a_table" and err.value.name == "メモ.txt"
    chat_attach.refuse_text_that_is_not_a_table(
        [*rows, row("a.txt", "2 列目")], shown
    )  # 2 列あれば通す
    assert chat_attach.numeric_headers(
        [row("a.txt", "300.0"), row("a.txt", "1e-5"), row("b.csv", "名前")], shown
    ) == [("メモ.txt", ["300.0", "1e-5"])]
    # 1 つでも名前らしい列があれば、見出しとして扱う
    assert chat_attach.numeric_headers([row("a.txt", "300.0"), row("a.txt", "T")], shown) == []
    # nan・inf・1_000 は数ではない（float() はどれも数と読む）
    for name in ("nan", "inf", "1_000"):
        assert chat_attach.numeric_headers([row("a.txt", name), row("a.txt", "2")], shown) == []
    # CSV・Excel には出さない（年を列名にした横持ちの表は、見出しが数値で正しい）
    assert chat_attach.numeric_headers([row("b.csv", "2020"), row("b.csv", "2021")], shown) == []


def test_a_server_failure_while_reading_is_not_called_not_a_table(
    tmp_path: Path, monkeypatch
) -> None:
    """422（読めない）だけを「表として読めませんでした」と言う。ほかの失敗は今までどおりの文。"""
    orig = chat_attach._req

    async def boom(ctx, method, path, **kw):
        if path == "/api/inspect":
            raise chat_attach.AttachError("failed", f"{method} {path} -> 500: boom")
        return await orig(ctx, method, path, **kw)

    monkeypatch.setattr(chat_attach, "_req", boom)
    app, _ = _app(tmp_path, _Stub())
    with TestClient(app, headers=_AUTH) as client:
        turn = _run(client, _new(client), "xrd.txt", XRD_CP932)
        (note,) = turn["reply"]["notes"]
        assert note["kind"] == "attach_failed" and note["text"].startswith("表を読み取れません")


def test_attach_needs_the_token_and_a_file(tmp_path: Path) -> None:
    app, _ = _app(tmp_path, _Stub())
    with TestClient(app, headers=_AUTH) as client:
        sid = _new(client)
        assert client.post(f"/api/chat/sessions/{sid}/attach", headers=KEY).status_code == 422
        assert (
            client.post(
                "/api/chat/sessions/cabcdefghij/attach",
                files=[("files", ("a.csv", PRICES, "text/csv"))],
                headers=KEY,
            ).status_code
            == 404
        )
    with TestClient(app) as anon:
        r = anon.post(
            f"/api/chat/sessions/{sid}/attach", files=[("files", ("a.csv", PRICES, "text/csv"))]
        )
        assert r.status_code == 401


def test_a_file_the_reader_cannot_use_ends_as_attach_failed(tmp_path: Path) -> None:
    app, _ = _app(tmp_path, _Stub())
    with TestClient(app, headers=_AUTH) as client:
        sid = _new(client)
        turn = _run(client, sid, "壊れた.xlsx", b"not a workbook")
        assert turn["state"] == "none" and not turn.get("attachment")
        (note,) = turn["reply"]["notes"]
        assert note["kind"] == "attach_failed" and "もう一度" in note["text"]
        assert "job_id" not in turn


def test_the_theme_confirm_and_undo_ignore_table_turns(tmp_path: Path) -> None:
    """未確認の表の返事があっても、テーマの ✓ と「戻して」はテーマの返事だけを数える。"""
    app, _ = _app(tmp_path, _Stub())
    with TestClient(app, headers=_AUTH) as client:
        sid = _new(client)
        turn = _run(client, sid, "価格表.csv", PRICES)
        r = client.post(
            f"/api/chat/sessions/{sid}/turns", json={"text": "さっきのを戻して"}, headers=KEY
        )
        assert r.status_code == 201, r.text
        assert "取り消すものがありません" in r.json()["turn"]["reply"]["text"]
        assert _turn(client, sid, turn["id"])["state"] == "proposed"
        session = chat_sessions.load_session(tmp_path / "registry", sid)
        assert session is not None


def test_the_row_kind_is_the_designs_name_and_the_id_says_when_it_is_provisional(
    tmp_path: Path,
) -> None:
    app, _ = _app(tmp_path, _Stub())
    with TestClient(app, headers=_AUTH) as client:
        sid = _new(client)
        turn = _run(client, sid, "価格表.csv", PRICES)
        text = turn["reply"]["text"]
        assert "1 行＝価格表 の 1 行）" in text and "Record" not in text
        att = turn["attachment"]
        assert att["kinds"][0]["label"] == "価格表 の 1 行"
        # 行の種類は件数が最大の 1 つだけ
        assert "、" not in text.split("1 行＝")[1].split("）")[0]
        if "機械の仮置き" in text:
            assert any(
                n["kind"] == "shape" and "機械が仮に" in n["text"] for n in turn["reply"]["notes"]
            )
        else:
            assert not any("機械が仮に" in n["text"] for n in turn["reply"]["notes"])


def test_an_ai_failure_is_told_apart_from_a_reading_failure(tmp_path: Path) -> None:
    class _Down:
        def complete(self, system: str, user: str) -> str:
            raise RuntimeError("AI down")

    app, _ = _app(tmp_path, _Down())
    with TestClient(app, headers=_AUTH) as client:
        sid = _new(client)
        turn = _run(client, sid, "価格表.csv", PRICES)
        assert turn["state"] == "none" and not turn.get("attachment")
        (note,) = turn["reply"]["notes"]
        assert note["kind"] == "ai_failed" and "設定 › AI" in note["text"]
        assert "job_id" not in turn


def test_a_running_turn_without_a_job_is_closed_when_read(tmp_path: Path) -> None:
    app, _ = _app(tmp_path, _Stub())
    with TestClient(app, headers=_AUTH) as client:
        sid = _new(client)
        session = chat_sessions.load_session(tmp_path / "registry", sid)
        from asterism_api import chat_turns

        turn = chat_turns._append_turn(
            session,
            at="2026-01-01T00:00:00+00:00",
            user={"text": "", "attachments": [{"name": "a.csv", "size": 1}]},
            reply=chat_turns._reply(""),
            state="running",
            before=None,
            by="machine",
        )
        turn["job_id"] = "gone-job"
        chat_sessions.save_session(tmp_path / "registry", session)
        got = client.get(f"/api/chat/sessions/{sid}").json()
        t = got["turns"][0]
        assert t["state"] == "none" and t["job_id"] is None
        (note,) = t["reply"]["notes"]
        assert note["kind"] == "attach_failed" and "途中で止まりました" in note["text"]
        saved = chat_sessions.load_session(tmp_path / "registry", sid)
        assert saved["turns"][0]["state"] == "none"  # 保存もされている


def test_reverting_or_deleting_removes_the_unpublished_dataset(tmp_path: Path) -> None:
    app, _ = _app(tmp_path, _Stub())
    with TestClient(app, headers=_AUTH) as client:
        root = tmp_path / "registry"
        sid = _new(client)
        turn = _run(client, sid, "価格表.csv", PRICES)
        dsid = turn["attachment"]["dataset_id"]
        assert (root / dsid / "meta.json").exists()
        r = client.post(f"/api/chat/sessions/{sid}/turns/{turn['id']}/revert")
        assert r.status_code == 200 and r.json()["turn"]["state"] == "reverted"
        assert not (root / dsid / "meta.json").exists()
        # 話ごと消すときも
        sid2 = _new(client)
        turn2 = _run(client, sid2, "価格表.csv", PRICES)
        dsid2 = turn2["attachment"]["dataset_id"]
        assert (root / dsid2 / "meta.json").exists()
        assert client.delete(f"/api/chat/sessions/{sid2}").status_code == 204
        assert not (root / dsid2 / "meta.json").exists()


def test_attach_to_a_missing_session_is_404(tmp_path: Path) -> None:
    app, _ = _app(tmp_path, _Stub())
    with TestClient(app, headers=_AUTH) as client:
        r = _attach(client, "no-such-session", "価格表.csv", PRICES)
        assert r.status_code == 404


def test_provisional_id_is_only_the_machines_placement() -> None:
    f = chat_attach._provisional_ids
    assert f("No", {"cards.csv": "No"}, {}) is True  # 機械の仮置き
    assert f("No", {"cards.csv": "No"}, {"cards.csv": "No"}) is False  # 人が選んだ
    assert f("食材", {}, {}) is False
    text = chat_attach.text("ja", "id_provisional", id="No")
    assert text == "No（機械の仮置き）"


# --- 13c: 論文の表を、表ごとにデータとして取り込む ---------------------------------------

TABLE_PAPER = b"""<article><front><article-meta><title-group><article-title>Tiny</article-title>
</title-group></article-meta></front><body><sec id="s1"><title>Results</title>
<p>The Seebeck coefficient was measured at 300 K for two samples.</p>
<table-wrap id="t1"><label>Table 1</label><caption><p>Seebeck coefficient and ZT.</p></caption>
<table><thead><tr><th>Sample</th><th>Seebeck</th><th>ZT</th></tr></thead><tbody>
<tr><td>ZrNiSn</td><td>-210</td><td>0.4</td></tr><tr><td>HfNiSn</td><td>-190</td><td>0.3</td></tr>
<tr><td>TiNiSn</td><td>-180</td><td>0.2</td></tr></tbody></table></table-wrap>
<table-wrap id="t2"><label>Table 2</label><caption><p>Too small.</p></caption>
<table><thead><tr><th>A</th><th>B</th></tr></thead><tbody><tr><td>1</td><td>2</td></tr></tbody>
</table></table-wrap></sec></body></article>"""


def _run_table_paper(client: TestClient, sid: str) -> dict:
    r = _attach_many(client, sid, [("論文.xml", TABLE_PAPER)], headers={})
    assert r.status_code == 201, r.text
    _drain(client, r.json()["job_id"])
    return _turn(client, sid, r.json()["turn"]["id"])


def _import(client: TestClient, sid: str, tid: str, table_id: str, headers=KEY):
    return client.post(
        f"/api/chat/sessions/{sid}/turns/{tid}/import-table",
        json={"table_id": table_id, "lang": "ja"},
        headers=headers,
    )


def test_a_paper_lists_its_importable_tables_without_the_cells(tmp_path: Path) -> None:
    app, _ = _app(tmp_path)  # AI が無くても提案は出る
    with TestClient(app, headers=_AUTH) as client:
        sid = _new(client)
        turn = _run_table_paper(client, sid)
        assert turn["state"] == "proposed"
        (t,) = turn["reply"]["tables"]  # 行が 1 つの表 2 は出ない
        assert t == {
            "id": "t1",
            "label": "Table 1",
            "caption": "Seebeck coefficient and ZT.",
            "n_rows": 3,
            "n_cols": 3,
            "header": ["Sample", "Seebeck", "ZT"],
        }
        assert "ZrNiSn" not in json.dumps(turn["reply"])  # 行の中身は返事に入れない
        assert any("1 件除きました" in n["text"] for n in turn["reply"]["notes"])


def test_importing_a_paper_table_runs_a_new_table_turn_with_its_source(tmp_path: Path) -> None:
    app, _ = _app(tmp_path, _Stub())
    with TestClient(app, headers=_AUTH) as client:
        sid = _new(client)
        paper = _run_table_paper(client, sid)
        r = _import(client, sid, paper["id"], "t1")
        assert r.status_code == 201, r.text
        body = r.json()
        new = body["turn"]
        assert new["id"] != paper["id"] and new["state"] == "running"
        assert new["user"]["attachments"][0]["name"] == "論文_Table_1.csv"
        assert new["source_paper"]["table_id"] == "t1" and new["source_paper"]["name"] == "論文"
        _drain(client, body["job_id"])
        done = _turn(client, sid, new["id"])
        assert done["state"] == "proposed"
        att = done["attachment"]
        assert att["kind"] == "table" and att["rows"] == 3
        assert att["source_paper"]["label"] == "Table 1"
        assert done["source_paper"]["table_id"] == "t1"  # 終わったあとの読み直しにも出所が残る
        # 出所は meta に・論文の表の欄は「取り込んだ手番」を指す
        root = tmp_path / "registry"
        meta = json.loads((root / att["dataset_id"] / "meta.json").read_text())
        assert meta["source_paper"]["dataset_id"] == paper["attachment"]["dataset_id"]
        got = meta["source_paper"]
        assert (got["table_id"], got["label"]) == ("t1", "Table 1")
        assert meta["source_paper"]["caption"] == "Seebeck coefficient and ZT."
        assert _turn(client, sid, paper["id"])["reply"]["tables"][0]["imported"] == new["id"]
        # CSV の中身は表と一致する（取り込み元として保存された）
        csv_files = [p for p in (root / att["dataset_id"] / "source").glob("*.csv")]
        assert csv_files
        assert csv_files[0].read_text("utf-8").splitlines() == [
            "Sample,Seebeck,ZT",
            "ZrNiSn,-210,0.4",
            "HfNiSn,-190,0.3",
            "TiNiSn,-180,0.2",
        ]
        # もう一度押すと 409（取り込んだ手番が生きている）
        assert _import(client, sid, paper["id"], "t1").status_code == 409


def test_import_is_refused_for_a_reverted_paper_unknown_table_or_no_ai(tmp_path: Path) -> None:
    app, _ = _app(tmp_path, _Stub())
    with TestClient(app, headers=_AUTH) as client:
        sid = _new(client)
        paper = _run_table_paper(client, sid)
        assert _import(client, sid, paper["id"], "nope").status_code == 404
        assert _import(client, sid, paper["id"], "t1", headers={}).status_code == 503
        r = client.post(f"/api/chat/sessions/{sid}/turns/{paper['id']}/revert", headers=KEY)
        assert r.status_code == 200, r.text
        assert _import(client, sid, paper["id"], "t1").status_code == 409
        assert _import(client, sid, "no-such-turn", "t1").status_code == 404


def test_a_table_turn_is_not_a_paper_for_import(tmp_path: Path) -> None:
    app, _ = _app(tmp_path, _Stub())
    with TestClient(app, headers=_AUTH) as client:
        sid = _new(client)
        turn = _run(client, sid, "価格表.csv", PRICES)
        assert _import(client, sid, turn["id"], "t1").status_code == 422


def test_table_file_name_cuts_a_long_paper_name_and_stays_safe() -> None:
    name = chat_attach.table_file_name("長" * 200, {"id": "t1", "label": "Table 1"})
    assert len(name.encode("utf-8")) < 160 and name.endswith("_Table_1.csv")
    assert "/" not in chat_attach.table_file_name("a/b", {"id": "t1", "label": ""})


def test_import_is_409_when_the_paper_was_read_again_and_tables_changed(tmp_path: Path) -> None:
    app, _ = _app(tmp_path, _Stub())
    with TestClient(app, headers=_AUTH) as client:
        sid = _new(client)
        paper = _run_table_paper(client, sid)
        root = tmp_path / "registry"
        src = next((root / paper["attachment"]["dataset_id"] / "source").glob("*.xml"))
        src.write_text(src.read_text("utf-8").replace("<th>Seebeck</th>", "<th>S2</th>"), "utf-8")
        r = _import(client, sid, paper["id"], "t1")
        assert r.status_code == 409 and "読み直されて" in r.text
