# ruff: noqa: E501
"""起動時の旗の立て直し（取り下げの正はストアの旗）と、外側を作る起動の順の検査。本物の Oxigraph 2 つ。"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import httpx
from asterism import record_store, substrate
from asterism import record_ticket as rt
from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
from fastapi.testclient import TestClient

from asterism_api import registry
from asterism_api.main import Settings, build_app
from tests.outer_real import Proc

EX = "https://example.org/t/"


def _settings(tmp: Path, inner: Proc, outer: Proc | None) -> Settings:
    env = {
        "CSV2RDF_DROP_ROOT": str(tmp / "csv"),
        "CSV2RDF_RDF_ROOT": str(tmp / "rdf"),
        "CSV2RDF_ERROR_ROOT": str(tmp / "errors"),
        "CSV2RDF_JOBS_LOG": str(tmp / "jobs.jsonl"),
        "CSV2RDF_REGISTRY_ROOT": str(tmp / "registry"),
        # 消えた ID の控えの秘密の置き場（検査の一時フォルダの中に閉じる）
        "ASTERISM_DATA_ROOT": str(tmp / "data-root"),
        "CSV2RDF_OXIGRAPH_URL": inner.url,
        "CSV2RDF_SETTLE_S": "0.0",
        # サーバの形（ストアを URL から作る）の起動は鍵を要る（P0 Step 4c）。検査用の鍵
        "ASTERISM_API_TOKEN": "test-key-5f3a9c1e7b2d4a6e8c0b",
    }
    if outer is not None:
        env["ASTERISM_OUTER_STORE_URL"] = outer.url
    return Settings(env)


def _ticket() -> rt.RecordTicket:
    return rt.RecordTicket(kind=rt.TICKET_MACHINE, entry=rt.ENTRY_TEST)


def _seed(tmp: Path, inner: Proc, *, store: str) -> tuple[str, str, str]:
    """登録簿に公開済みのデータセットを 1 つ置き、ストアの旗を ``store`` にする。
    ``store`` は ``promoted`` / ``retracted`` / ``none``。``(id, 鍵, 版のグラフ)`` を返す。"""
    did = registry.save_dataset(
        tmp / "registry",
        "demo",
        {
            "diagram.md": "classDiagram\n  class Paper",
            "model.yaml": "- Paper:",
            "mie.yaml": "schema_info:\n  title: x",
            "mapping.rml.ttl": "",
        },
        complete=True,
        warnings=[],
        traps=[],
        exit_code=0,
        created_at="2026-06-03T00:00:00+00:00",
    )["id"]
    key = substrate.canonical_graph_iri(did)
    vg = substrate.versioned_graph_iri(did, 1)

    async def go() -> None:
        c = OxigraphClient(OxigraphConfig(base_url=inner.url))
        try:
            await c.sparql_update(
                f'INSERT DATA {{ GRAPH <{vg}> {{ <{EX}p/1> <{EX}p/name> "a" . <{EX}p/2> <{EX}p/name> "b" }} }}'
            )
            if store != "none":
                await substrate.promote_to_canonical(c, key, vg, ticket=_ticket())
                if store == "retracted":
                    await substrate.retract_canonical(
                        c, key, invalidated_at="2026-06-04T00:00:00Z", ticket=_ticket()
                    )
        finally:
            await c.aclose()

    asyncio.run(go())
    registry.mark_promoted(
        tmp / "registry",
        did,
        triples_promoted=2,
        alignment={},
        promoted_at="2026-06-03T01:00:00+00:00",
        canonical_graph=key,
        live_graph=vg,
    )
    return did, key, vg


def _meta(tmp: Path, did: str) -> dict:
    return json.loads((tmp / "registry" / did / "meta.json").read_text())


def _promoted_in(proc: Proc) -> set[str]:
    rows = proc.select(
        f'SELECT ?c ?lg WHERE {{ GRAPH <{substrate.CONTROL_GRAPH_IRI}> {{ ?c <{substrate.STATUS_PREDICATE}> "promoted" . '
        f"OPTIONAL {{ ?c <{substrate.LIVE_GRAPH_PREDICATE}> ?lg }} }} }}"
    )
    return {r["lg"]["value"] if "lg" in r else r["c"]["value"] for r in rows}


def _wait_outer_built(outer: Proc, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            rows = outer.select(
                "SELECT ?s WHERE { GRAPH <https://kumagallium.github.io/asterism/graph/outer-built> { ?s ?p ?o } } LIMIT 1"
            )
            if rows:
                _wait_startup_gate_open(deadline)
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    raise AssertionError("outer store was not built")


def _wait_startup_gate_open(deadline: float) -> None:
    """出来た印が立っても、この起動の最初の合わせが済むまで外側の口は準備中（``startup_sync``）。
    口をすぐ読む検査のために、動いている戸口の待ちが外れるまで待つ（失敗した起動で永久に待たない上限つき）。"""
    from asterism_api import outer_door

    limit = min(deadline, time.monotonic() + 30.0)
    while time.monotonic() < limit and any(d._startup_pending for d in list(outer_door._DOORS)):
        time.sleep(0.05)


def _boot(tmp: Path, inner: Proc, outer: Proc | None, *, wait: bool = True) -> dict:
    app = build_app(_settings(tmp, inner, outer), start_watcher=False)
    with TestClient(app) as client:
        if outer is not None and wait:
            _wait_outer_built(outer)
        health = client.get("/health").json()
    return health  # type: ignore[no-any-return]


def _r3(inner: Proc) -> int:
    async def go() -> int:
        c = OxigraphClient(OxigraphConfig(base_url=inner.url))
        try:
            rep = await record_store.check(c)
            r3 = rep["reports"]["R3"]
            return int(r3["count"] if isinstance(r3, dict) else len(r3))
        finally:
            await c.aclose()

    return asyncio.run(go())


def test_retract_whose_meta_write_failed_does_not_come_back(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    inner, outer = real_pair
    did, _key, vg = _seed(
        tmp_path, inner, store="retracted"
    )  # ストアの旗は取り下げ・meta は公開のまま
    assert (
        _meta(tmp_path, did)["promoted"] is True
        and _meta(tmp_path, did).get("status") != "retracted"
    )
    health = _boot(tmp_path, inner, outer)
    assert health["startup_fixes"] == 1
    # meta.json をストアの旗に合わせた（公開へは戻さない）
    assert _meta(tmp_path, did)["status"] == "retracted"
    assert vg not in _promoted_in(inner)  # 内側は公開へ戻っていない
    assert vg not in _promoted_in(outer)  # 外側にも載らない
    assert _r3(inner) == 0  # 取り下げたのに公開へ戻った版は 0
    # もう 1 回起動し直しても同じ（直す物は残っていない）
    health2 = _boot(tmp_path, inner, outer)
    assert health2["startup_fixes"] == 0
    assert vg not in _promoted_in(inner) and vg not in _promoted_in(outer)
    assert _r3(inner) == 0


def test_reinstate_whose_meta_write_failed_is_not_retracted_by_startup(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    inner, outer = real_pair
    did, _key, vg = _seed(tmp_path, inner, store="promoted")  # ストアは公開へ戻っている
    registry.mark_retracted(
        tmp_path / "registry", did, retracted_at="2026-06-04T00:00:00+00:00"
    )  # meta は取り下げのまま
    health = _boot(tmp_path, inner, outer)
    assert health["startup_fixes"] == 1
    assert _meta(tmp_path, did)["status"] == "active"
    assert vg in _promoted_in(inner)  # 取り下げられていない
    assert vg in _promoted_in(outer)


def test_store_without_flags_is_restored_from_meta_as_before(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    inner, outer = real_pair
    did, _key, vg = _seed(tmp_path, inner, store="none")  # ストアを作り直した（旗が無い）
    health = _boot(tmp_path, inner, outer)
    assert health["startup_fixes"] == 0  # 今までどおりの立て直しは「直した物」に数えない
    assert vg in _promoted_in(inner)
    assert vg in _promoted_in(outer)
    assert _meta(tmp_path, did)["promoted"] is True


def test_tombstone_with_a_published_meta_is_reported_not_deleted(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    inner, outer = real_pair
    did, key, vg = _seed(tmp_path, inner, store="promoted")

    async def tomb() -> None:
        c = OxigraphClient(OxigraphConfig(base_url=inner.url))
        try:
            await substrate.tombstone_deleted(
                c, key, deleted_at="2026-06-05T00:00:00Z", ticket=_ticket()
            )
        finally:
            await c.aclose()

    asyncio.run(tomb())
    before = (tmp_path / "registry" / did / "meta.json").read_bytes()
    health = _boot(tmp_path, inner, outer)
    assert health["startup_fixes"] == 1  # 「削除が途中」と出す
    assert (tmp_path / "registry" / did).exists()  # 登録簿は消さない
    assert (tmp_path / "registry" / did / "meta.json").read_bytes() == before
    assert vg not in _promoted_in(inner) and vg not in _promoted_in(outer)
    # 墓標は消さない
    rows = inner.select(
        f"SELECT ?o WHERE {{ GRAPH <{substrate.CONTROL_GRAPH_IRI}> {{ <{key}> <{substrate.STATUS_PREDICATE}> ?o }} }}"
    )
    assert rows[0]["o"]["value"] == "deleted"


def test_tombstone_with_an_unpublished_draft_does_nothing_and_publishing_it_flips_the_flag(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    inner, outer = real_pair
    did, key, vg = _seed(tmp_path, inner, store="promoted")
    meta_path = tmp_path / "registry" / did / "meta.json"
    m = json.loads(meta_path.read_text())
    m["promoted"] = False  # 同じ ID で取り込み直した下書き
    meta_path.write_text(json.dumps(m))

    async def go() -> None:
        c = OxigraphClient(OxigraphConfig(base_url=inner.url))
        try:
            await substrate.tombstone_deleted(
                c, key, deleted_at="2026-06-05T00:00:00Z", ticket=_ticket()
            )
        finally:
            await c.aclose()

    asyncio.run(go())
    assert _boot(tmp_path, inner, outer)["startup_fixes"] == 0
    assert (tmp_path / "registry" / did).exists()

    async def publish() -> None:
        c = OxigraphClient(OxigraphConfig(base_url=inner.url))
        try:
            await substrate.promote_to_canonical(c, key, vg, ticket=_ticket())
        finally:
            await c.aclose()

    asyncio.run(publish())  # その下書きを公開したら、旗は公開に変わる
    assert vg in _promoted_in(inner)
    rows = inner.select(
        f"SELECT ?o WHERE {{ GRAPH <{substrate.CONTROL_GRAPH_IRI}> {{ <{key}> <{substrate.STATUS_PREDICATE}> ?o }} }}"
    )
    assert [r["o"]["value"] for r in rows] == ["promoted"]


def test_startup_builds_the_outer_store_and_unset_outer_is_unchanged(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    inner, outer = real_pair
    _did, _key, vg = _seed(tmp_path, inner, store="promoted")
    health = _boot(tmp_path, inner, outer)
    assert health["outer_store"] == "ok"
    assert vg in _promoted_in(outer)
    rows = outer.select(f"SELECT (COUNT(*) AS ?c) WHERE {{ GRAPH <{vg}> {{ ?s ?p ?o }} }}")
    assert rows[0]["c"]["value"] == "2"
    # 外側が未設定の形: 今までどおり（外側を作らない・/health は unset）
    h2 = _boot(tmp_path, inner, None)
    assert h2["outer_store"] == "unset"


def test_publish_while_outer_was_down_is_caught_up_by_the_next_startup(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    """外側が止まっている間の公開（内側だけに入る）は、起動し直すと外側が追いつく。"""
    inner, outer = real_pair
    _did1, _key1, vg1 = _seed(tmp_path, inner, store="promoted")
    _boot(tmp_path, inner, outer)
    assert vg1 in _promoted_in(outer)
    # 外側を使わずに（外側が止まっている形）内側だけで 2 つ目を公開する
    _did2, _key2, vg2 = _seed(tmp_path, inner, store="promoted")
    assert vg2 in _promoted_in(inner) and vg2 not in _promoted_in(outer)
    app = build_app(_settings(tmp_path, inner, outer), start_watcher=False)
    with TestClient(app):  # 起動すると外側が追いつく（裏で走るので、出るまで待つ）
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and vg2 not in _promoted_in(outer):
            time.sleep(0.2)
        assert vg2 in _promoted_in(outer)
    assert vg1 in _promoted_in(outer)
