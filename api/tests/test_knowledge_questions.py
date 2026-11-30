# ruff: noqa: E501
"""取り込み元の答えられる問いを読む口（PR「問いの入口」）。

結果の 1 枚の ``questions_total`` と同じ数になること・``store_name`` の付く／付かない・取り下げた
取り込み元は出ない・読むだけ（台帳のファイルが変わらない）を縛る。``/api/sky`` の欄は
``test_sky_view.py``・``test_cards_api.py`` が固定している。
"""

from __future__ import annotations

import json
from pathlib import Path

from asterism import ledger_answer as la
from asterism import pair_relations as pr
from asterism.themes import knowledge_tool_name
from fastapi.testclient import TestClient

from tests.test_chat_attach import _app
from tests.test_chat_ledger import _install
from tests.test_crosswalk_api import _AUTH
from tests.test_knowledge_import import _go
from tests.test_knowledge_relations import _env


def _client(tmp_path: Path) -> tuple[TestClient, Path]:
    app, _ = _app(tmp_path)
    root = tmp_path / "registry"
    return TestClient(app, headers=_AUTH), root


def test_the_total_is_the_same_as_the_import_result(tmp_path: Path) -> None:
    """同じ台帳で、取り込みの結果の ``questions_total`` と必ず同じ数・同じ並び。"""
    env = _env(tmp_path)
    with TestClient(env.app, headers=_AUTH) as client:
        out = _go(client)
        body = client.get("/api/knowledge-questions").json()
    assert out["questions_total"] > 0
    assert body["total"] == out["questions_total"]
    (src,) = body["sources"]
    assert src["source"] == "lab" and src["title"] == "Lab"
    assert src["total"] == len(src["questions"]) == out["questions_total"]
    # 切らない（結果の 1 枚は 20 件まで）・並びは結果と同じ
    head = [q["name"] for q in src["questions"][: len(out["questions"])]]
    assert head == [q["name"] for q in out["questions"]]
    assert len({q["name"] for q in src["questions"]}) == len(src["questions"])


def test_the_shape_and_english(tmp_path: Path) -> None:
    client, root = _client(tmp_path)
    _install(root)
    with client:
        body = client.get("/api/knowledge-questions").json()
        en = client.get("/api/knowledge-questions?lang=en").json()
    assert set(body) == {"total", "sources"} and body["total"] == 1
    (src,) = body["sources"]
    assert set(src) == {"source", "title", "total", "questions"}
    assert src["source"] == "lab" and src["title"] == "lab"  # 写しに題が無ければ取り込み元の名前
    q = src["questions"][0]
    assert q["name"].startswith("lq_") and q["source"] == "lab"
    assert set(q) >= {"name", "source", "op", "term", "text", "count"}
    assert "store_name" not in q  # ストアに置いていない語には欄ごと出さない
    assert en["total"] == 1 and en["sources"][0]["questions"][0]["text"] != q["text"]


def test_store_name_only_for_terms_placed_in_the_store(tmp_path: Path) -> None:
    client, root = _client(tmp_path)
    _install(root)
    ledger = pr.load_ledger(root, "lab")
    ledger["stored_terms"] = {"b": {"slug": "otsu", "minted": False}}
    pr.save_ledger(root, ledger, at="2026-11-30T00:00:00+00:00")
    with client:
        qs = client.get("/api/knowledge-questions").json()["sources"][0]["questions"]
    by_term = {q["term"]["id"]: q for q in qs}
    assert by_term["b"]["store_name"] == knowledge_tool_name("otsu", by_term["b"]["op"], None)
    assert all("store_name" not in q for q in qs if q["term"]["id"] != "b")


def test_a_retracted_or_broken_source_is_skipped_and_the_rest_stay(tmp_path: Path) -> None:
    client, root = _client(tmp_path)
    _install(root, "lab", "ds-lab")
    _install(root, "zeta", "ds-zeta")
    _install(root, "bad", "ds-bad")
    (root / "ds-zeta" / "meta.json").write_text(
        json.dumps({"id": "ds-zeta", "status": "retracted"}), encoding="utf-8"
    )
    pr.ledger_path(root, "bad").write_text("{not json", encoding="utf-8")
    with client:
        body = client.get("/api/knowledge-questions").json()
    assert [s["source"] for s in body["sources"]] == ["lab"]
    assert body["total"] == body["sources"][0]["total"]


def test_no_sources_is_empty_and_it_needs_the_token(tmp_path: Path) -> None:
    client, _root = _client(tmp_path)
    with client:
        assert client.get("/api/knowledge-questions").json() == {"total": 0, "sources": []}
        assert client.get("/api/knowledge-questions", headers={"X-Asterism-Token": "x"}).status_code in (401, 403)


def test_reading_writes_nothing_and_matches_the_chat_reader(tmp_path: Path) -> None:
    client, root = _client(tmp_path)
    _install(root)
    files = sorted(p for p in root.rglob("*") if p.is_file())
    before = {p: p.read_bytes() for p in files}
    with client:
        body = client.get("/api/knowledge-questions").json()
    assert sorted(p for p in root.rglob("*") if p.is_file()) == files
    assert {p: p.read_bytes() for p in files} == before
    loaded = la.load_source(root, "lab")
    assert loaded is not None
    want = la.ledger_questions(*loaded)
    assert [q["name"] for q in body["sources"][0]["questions"]] == [q["name"] for q in want]
