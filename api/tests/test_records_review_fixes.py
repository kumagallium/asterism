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
