"""記録のために足した欄が、外へ出る所に出ない事を固定する（反証の L4）。

足した欄: 手番の控えのモデル名（``turn["model"]``）・下書きの行の ``turn``・``commit.recorded``・
答えの帯の ``uses`` の ``named``／``rel``／``from``／``to``。話の API の返事（内側・鍵つき）に出るのはよい。
外へ出る所（持ち帰りの束・MCP の道具・``/demo/*``・テーマの書き出し）には出さない。
"""

# ruff: noqa: E501, RUF001
from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import httpx

from tests.test_chat_attach import _new
from tests.test_chat_scope import Q_LOWER
from tests.test_records_entries import _chat_env

ROOT = Path(__file__).resolve().parents[2]
MODEL = "leak-probe-model-9z"
_ADDED_KEYS = {"recorded", "named", "model"}  # 手番・commit・答えの帯の ``uses`` に足した欄の名前


def _walk(obj: Any, path: str = "$"):
    yield path, obj
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _walk(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _walk(v, f"{path}[{i}]")


def _leaks(obj: Any) -> list[str]:
    """外へ出る形の中に、足した欄・モデル名・下書きの行の ``turn`` があれば、その場所を返す。"""
    found = []
    for path, v in _walk(obj):
        if isinstance(v, dict):
            for k in v:
                if k in _ADDED_KEYS:
                    found.append(f"{path}.{k}")
            if {"from", "rel", "to"} <= set(v) and "turn" in v:
                found.append(f"{path}.turn")
        if isinstance(v, str) and MODEL in v:
            found.append(path)
    return found


def _confirmed_chat(tmp_path: Path):
    client, _ = _chat_env(tmp_path)
    client.__enter__()
    sid = _new(client)
    r = client.post(
        f"/api/chat/sessions/{sid}/turns", json={"text": Q_LOWER}, headers={"x-llm-model": MODEL}
    )
    assert r.status_code == 201, r.text
    turn = r.json()["turn"]
    r = client.post(f"/api/chat/sessions/{sid}/turns/{turn['id']}/confirm", json={})
    assert r.status_code == 200 and r.json()["commit"] is not None, r.text
    return client, sid, turn


def test_the_added_fields_are_in_the_inner_chat_api_only(tmp_path: Path) -> None:
    client, sid, _turn = _confirmed_chat(tmp_path)
    with client:
        inner = client.get(f"/api/chat/sessions/{sid}").json()
        # 内側（鍵つき）の話の API には出る（足した欄が実際に付いている＝下の検査が空を見ていない）
        paths = _leaks(inner)
        assert any(p.endswith(".model") for p in paths), paths
        assert any(p.endswith(".recorded") for p in paths), paths


def test_theme_listing_and_themes_file_do_not_carry_the_added_fields(tmp_path: Path) -> None:
    client, _sid, _turn = _confirmed_chat(tmp_path)
    with client:
        listing = client.get("/api/themes").json()
        assert listing["themes"], "テーマが無い（検査が空を見ている）"
        assert _leaks(listing) == []
        raw = json.loads(
            (tmp_path / "registry" / "vocab-shared" / "themes.json").read_text(encoding="utf-8")
        )
        assert _leaks(raw) == []
        # 確定した下書きの控え・テーマの書き出し（ファイル）にも出ない
        for f in (tmp_path / "registry").rglob("*.json"):
            if "chat" in f.parts or f.name == "themes.json":
                continue
            try:
                body = json.loads(f.read_text(encoding="utf-8"))
            except ValueError:
                continue
            if f.parent.name == "drafts":
                continue
            assert MODEL not in json.dumps(body, ensure_ascii=False), f


def test_the_mcp_knowledge_answer_does_not_carry_the_added_fields(tmp_path: Path) -> None:
    import asyncio

    from asterism_mcp import tools

    client, _sid, _turn = _confirmed_chat(tmp_path)
    with client:
        raw = json.loads(
            (tmp_path / "registry" / "vocab-shared" / "themes.json").read_text(encoding="utf-8")
        )
        names = [
            n
            for t in raw["themes"]
            for n, s in (t.get("selections") or {}).items()
            if isinstance(s, dict) and s.get("mode") == "knowledge"
        ]
        assert names, "知識の問いが無い（検査が空を見ている）"
        for name in names:
            out = asyncio.run(
                tools.answer_knowledge_question(
                    name, client.app.state.client, registry_root=tmp_path / "registry"
                )
            )
            assert out["found"] is True
            assert _leaks(out) == [], name


def test_the_demo_ask_payload_does_not_carry_the_added_fields() -> None:
    import asyncio

    from asterism_api import chat_turns

    session = {
        "turns": [
            {
                "id": "t1",
                "model": MODEL,
                "state": "confirmed",
                "user": {"text": "どうして？"},
                "commit": {"recorded": 3, "at": "2026-11-30T00:00:00Z"},
                "reply": {
                    "answer": {
                        "text": "格子熱伝導率が下がるからです。",
                        "uses": [{"named": True, "rel": "lowers", "from": "a", "to": "b"}],
                    }
                },
            }
        ]
    }
    history = chat_turns.ask_history(session)
    assert history and _leaks(history) == []
    seen: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.content)
        return httpx.Response(200, json={"answer": "ok"})

    out = asyncio.run(
        chat_turns.ask_remote(
            "http://demo", "質問", history, {}, transport=httpx.MockTransport(handler)
        )
    )
    assert out["ok"] and seen
    assert _leaks(json.loads(seen[0])) == []
    assert b"named" not in seen[0] and MODEL.encode() not in seen[0]


def _imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
            names.update(f"{node.module}.{a.name}" for a in node.names)
        elif isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
    return names


def test_the_takeaway_bundle_and_the_mcp_tools_do_not_read_the_chat_or_the_records() -> None:
    """持ち帰りの束・MCP の道具は、話のファイルも記録も読まない（出どころの欄に触れる口が無い）。"""
    bad_prefixes = (
        "asterism.chat_sessions",
        "asterism.records",
        "asterism.record_store",
        "asterism.record_ticket",
        "asterism_api",
    )
    files = [
        ROOT / "ingest/src/asterism/agent_bundle.py",
        *sorted((ROOT / "mcp/src/asterism_mcp").glob("*.py")),
    ]
    assert len(files) > 3
    bad = [
        f"{f.name}: {n}"
        for f in files
        for n in _imports(f)
        if n.startswith(bad_prefixes)
        or n in {"asterism.chat_sessions", "asterism.records", "asterism.record_store"}
    ]
    assert bad == [], bad
