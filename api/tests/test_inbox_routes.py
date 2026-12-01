# ruff: noqa: E501
"""提案を届ける口（``POST /api/inbox/rows``・契約 §2.3・D7）。"""

from __future__ import annotations

import ast
from pathlib import Path

import httpx
import pytest
from asterism import substrate

from asterism_api import mcp_write_tools
from asterism_api.main import build_app

from .test_ingest import _AUTH, _fake_nt_materializer, _FeedOxi, _settings
from .test_mcp_append_rows import _promoted_json_dataset


def _client(app, host: str) -> httpx.AsyncClient:  # type: ignore[no-untyped-def]
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(host, 1234)),
        base_url="http://127.0.0.1",
    )


def _body(dataset_id: str, **kw) -> dict:  # type: ignore[no-untyped-def]
    return {
        "op": "append",
        "dataset_id": dataset_id,
        "file_name": "judgments.json",
        "rows": [{"id": "c"}],
        **kw,
    }


@pytest.mark.asyncio
async def test_the_inbox_is_open_without_a_key_only_for_single_user_loopback(
    tmp_path: Path, monkeypatch
) -> None:
    dataset_id, _ = _promoted_json_dataset(tmp_path)
    monkeypatch.setattr(substrate, "materialize_to_nt_file", _fake_nt_materializer(triples=2))
    oxi = _FeedOxi(substrate.versioned_graph_iri(dataset_id, 1))

    # 単一ユーザーの形
    s = _settings(tmp_path)
    s.single_user = True
    app = build_app(s, oxigraph_client=oxi.client, start_watcher=False)
    async with app.router.lifespan_context(app):
        async with _client(app, "127.0.0.1") as c:
            r = await c.post("/api/inbox/rows", json=_body(dataset_id))
            assert r.status_code == 200 and r.json()["append_seq"] == 1  # 鍵なしで通る
        async with _client(app, "10.0.0.5") as c:  # loopback でない
            assert (await c.post("/api/inbox/rows", json=_body(dataset_id))).status_code == 401
            ok = await c.post("/api/inbox/rows", json=_body(dataset_id), headers=_AUTH)
            assert ok.status_code == 200 and ok.json()["idempotent_replay"] is True

    # サーバの形（単一ユーザーでない）: loopback でも鍵が要る
    s2 = _settings(tmp_path)
    s2.single_user = False
    app2 = build_app(s2, oxigraph_client=oxi.client, start_watcher=False)
    async with app2.router.lifespan_context(app2), _client(app2, "127.0.0.1") as c:
        assert (await c.post("/api/inbox/rows", json=_body(dataset_id))).status_code == 401
        assert (
            await c.post("/api/inbox/rows", json=_body(dataset_id), headers=_AUTH)
        ).status_code == 200
    # 鍵が未設定のサーバの形は 503（開けない）
    s3 = _settings(tmp_path)
    s3.single_user = False
    s3.api_token = None
    app3 = build_app(s3, oxigraph_client=oxi.client, start_watcher=False)
    async with app3.router.lifespan_context(app3), _client(app3, "127.0.0.1") as c:
        assert (await c.post("/api/inbox/rows", json=_body(dataset_id))).status_code == 503


@pytest.mark.asyncio
async def test_the_inbox_takes_only_the_fixed_shape(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    s.single_user = True
    app = build_app(s, oxigraph_client=_FeedOxi("https://x/g").client, start_watcher=False)
    async with app.router.lifespan_context(app), _client(app, "127.0.0.1") as c:
        for bad in (
            {"op": "delete", "dataset_id": "a-00000000"},  # 知らない種類
            {**_body("a-00000000"), "sql": "DROP"},  # 余計な欄
            {"dataset_id": "a-00000000"},  # op が無い
        ):
            assert (await c.post("/api/inbox/rows", json=bad)).status_code == 422
        # 形は合うが中身が違う: 今までと同じ {dataset_id, error, status}
        r = await c.post("/api/inbox/rows", json=_body("x/retract?"))
        assert r.json()["status"] == 400


@pytest.mark.asyncio
async def test_the_sender_is_self_reported_and_defaults_to_unknown(
    tmp_path: Path, monkeypatch
) -> None:
    from asterism import record_store, records

    dataset_id, _ = _promoted_json_dataset(tmp_path)
    monkeypatch.setattr(substrate, "materialize_to_nt_file", _fake_nt_materializer(triples=2))
    seen: list[dict] = []

    async def spy(client, **kw):  # type: ignore[no-untyped-def]
        seen.append(kw)

    monkeypatch.setattr(record_store, "try_record_batch", spy)
    s = _settings(tmp_path)
    s.single_user = True
    app = build_app(
        s, oxigraph_client=_FeedOxi(substrate.versioned_graph_iri(dataset_id, 1)).client,
        start_watcher=False,
    )
    async with app.router.lifespan_context(app), _client(app, "127.0.0.1") as c:
        await c.post("/api/inbox/rows", json=_body(dataset_id))
        await c.post("/api/inbox/rows", json=_body(dataset_id, rows=[{"id": "d"}], sender="my-agent"))
    assert seen[0]["sender"] == (records.AGENT_UNKNOWN, "unknown")
    assert seen[1]["sender"] == (records.AGENT_UNKNOWN, "my-agent")
    assert all(k["self_reported"] is True and k["round_kind"] == records.ROUND_APPEND for k in seen)


def test_the_mcp_write_tools_hold_no_store_client_and_no_key() -> None:
    """``append_rows``／``resync_rows`` は、ストアのクライアントも鍵も持たない（受け口を呼ぶだけ）。"""
    src = Path(mcp_write_tools.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            imported |= {f"{node.module}.{a.name}" for a in node.names}
    banned = {
        "asterism.oxigraph_client",
        "asterism.store_inner",
        "asterism.store_copy",
        "asterism.record_store",
        "asterism_api.chat_attach",
        "asterism_api.registry",
    }
    assert not (imported & banned), imported & banned
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {
        n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)
    }
    for forbidden in ("api_token", "X-Asterism-Token", "token", "get_client", "OxigraphClient"):
        assert forbidden not in names and f'"{forbidden}"' not in src.replace("'", '"').split("def register_write_tools")[1]


@pytest.mark.asyncio
async def test_the_inbox_body_has_a_size_limit(tmp_path: Path, monkeypatch) -> None:
    import asterism_api.main as main_mod

    monkeypatch.setattr(main_mod, "_MAX_UPLOAD_BYTES", 2000)
    s = _settings(tmp_path)
    s.single_user = True
    app = build_app(s, oxigraph_client=_FeedOxi("https://x/g").client, start_watcher=False)
    async with app.router.lifespan_context(app), _client(app, "127.0.0.1") as c:
        big = _body("a-00000000", rows=[{"id": str(i), "v": "x" * 50} for i in range(100)])
        r = await c.post("/api/inbox/rows", json=big)
        assert r.status_code == 413
        small = await c.post("/api/inbox/rows", json=_body("x/retract?"))
        assert small.status_code == 200 and small.json()["status"] == 400
