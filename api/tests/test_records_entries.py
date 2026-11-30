"""確かめの記録を書く入口（知識・話の 1 行の ✓・関係の目録・取り消し・追記のまとまり）。

本物の ``pyoxigraph.Store`` を差し込んで、``GET /api/records`` の行・検査を見る。例は作り物。
"""

# ruff: noqa: RUF001, E501
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from asterism import pair_relations as pr
from asterism import record_store, records
from fastapi.testclient import TestClient

from asterism_api.main import build_app

from .test_ingest import _AUTH, _settings
from .test_knowledge_relations import _Env, _StubAI, _terms_bundle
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
    return next(r for r in _rows(client).values() if r["state"] == "relation" and r["rel"] == "makes")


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
    env, client = _ready(tmp_path)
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
    env, client = _ready(tmp_path)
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
    env, client = _ready(tmp_path)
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
        assert asyncio.run(record_store.sweep_pending(c, env.app.state.record_sweepers))["pending"] == 0


# ---------------------------------------------------------------------------
# 内部の呼びが札を運ぶ（取り込み元を外す）


def test_removing_an_import_retracts_under_a_machine_ticket(tmp_path: Path) -> None:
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
        assert removed and all(x["by"].startswith("machine:") for x in removed)
        assert not any(x["by"].startswith("person:") for x in rows if x["outcome"] == "removed")
        assert _check(client)["mismatches"]["X1"]["count"] == 0
