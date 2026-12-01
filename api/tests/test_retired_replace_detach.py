# ruff: noqa: E501
"""消えた ID の控え: 公開し直し（置き換えで消えた）・線とハブを外す（取り外した）・外側を最新にする
（契約 §7.2〜§7.4・§7.7・§7.8）。本物の Oxigraph 2 つ（内側・外側）＋アプリ。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from asterism import crosswalk_runtime, retired_ids, substrate
from asterism import record_ticket as rt
from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
from fastapi.testclient import TestClient

from asterism_api.main import build_app
from tests.outer_real import Proc
from tests.test_outer_startup import EX, _seed, _settings, _wait_outer_built

_AUTH = {"X-Asterism-Token": "test-token"}
P1, P2, P3 = f"{EX}p/1", f"{EX}p/2", f"{EX}p/3"
RUN_BASE = retired_ids.RETIRED_RUN_BASE


def _app(tmp: Path, inner: Proc, outer: Proc):  # type: ignore[no-untyped-def]
    s = _settings(tmp, inner, outer)
    s.api_token = "test-token"
    s.expose_raw_sparql = True
    return build_app(s, start_watcher=False)


def _status(client: TestClient, iri: str) -> int:
    return client.get("/describe", params={"iri": iri}).status_code


def _runs(proc: Proc) -> dict[str, str]:
    rows = proc.select(
        f"SELECT ?g ?st WHERE {{ GRAPH ?g {{ ?n <{retired_ids.P_STATE}> ?st }} FILTER(STRSTARTS(STR(?g), \"{RUN_BASE}\")) }}"
    )
    out: dict[str, str] = {}
    for r in rows:
        g, st = r["g"]["value"], r["st"]["value"]
        out[g] = "pending" if (st == "pending" or out.get(g) == "pending") else st
    return out


def _kinds(proc: Proc) -> set[str]:
    rows = proc.select(
        f"SELECT DISTINCT ?k WHERE {{ GRAPH ?g {{ ?n <{retired_ids.P_KIND}> ?k }} FILTER(STRSTARTS(STR(?g), \"{RUN_BASE}\")) }}"
    )
    return {r["k"]["value"] for r in rows}


def _flag_graph(outer: Proc, key: str) -> str | None:
    rows = outer.select(
        f"SELECT ?lg WHERE {{ GRAPH <{substrate.CONTROL_GRAPH_IRI}> {{ <{key}> <{substrate.LIVE_GRAPH_PREDICATE}> ?lg }} }}"
    )
    return rows[0]["lg"]["value"] if rows else None


def _publish(inner: Proc, did: str, key: str, version: int, ids: list[str]) -> str:
    """新しい版を内側へ置いて公開する（旗は 1 回の更新・公開の時刻つき）。"""
    vg = substrate.versioned_graph_iri(did, version)
    rows = " . ".join(f'<{i}> <{EX}p/name> "v{version}"' for i in ids)
    inner.update(f"INSERT DATA {{ GRAPH <{vg}> {{ {rows} }} }}")
    inner.update(substrate._promoted_flag_update(key, live_graph=vg, clear_staged=True))
    return vg


@pytest.fixture
def booted(tmp_path: Path, real_pair: tuple[Proc, Proc]):  # type: ignore[no-untyped-def]
    inner, outer = real_pair
    did, key, vg1 = _seed(tmp_path, inner, store="promoted")
    with TestClient(_app(tmp_path, inner, outer)) as client:
        _wait_outer_built(outer)
        assert _status(client, P1) == 200
        yield client, inner, outer, did, key, vg1


def _sync(client: TestClient) -> None:
    assert client.post("/api/outer/sync", headers=_AUTH).status_code == 200


# ---------------------------------------------------------------------------
# 公開し直し（置き換えで消えた）


def test_republish_that_drops_rows_makes_a_replaced_run(booted) -> None:  # type: ignore[no-untyped-def]
    client, inner, outer, did, key, _vg1 = booted
    _publish(inner, did, key, 2, [P2, P3])
    _sync(client)
    # 消えた行（p/1）は 410・残った行（p/2）と足された行（p/3）は 200
    r = client.get("/describe", params={"iri": P1, "lang": "en"})
    assert r.status_code == 410 and "removed by an update on" in r.text
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    assert today in r.text  # 「いつ」は公開の操作の時刻
    assert _status(client, P2) == 200 and _status(client, P3) == 200
    assert _kinds(inner) == {"replaced"} and list(_runs(inner).values()) == ["settled"]
    assert list(_runs(outer).values()) == ["settled"]
    rep = client.get("/api/outer/check", headers=_AUTH).json()
    assert rep["mismatch"] == 0 and rep["lag"] == 0, [g for g in rep["graphs"] if g["state"] != "ok"]


def test_ordinary_publish_makes_no_run(booted) -> None:  # type: ignore[no-untyped-def]
    """行が消えない普通の公開は、回を作らない。"""
    client, inner, outer, did, key, _vg1 = booted
    _publish(inner, did, key, 2, [P1, P2, P3])
    _sync(client)
    assert _status(client, P1) == 200 and _status(client, P3) == 200
    assert _runs(inner) == {} and _runs(outer) == {}


def test_replaced_run_is_made_even_if_the_old_version_was_swept(booted) -> None:  # type: ignore[no-untyped-def]
    """内側の前の版が掃除で消えたあとでも、外側の前の版から差を取れる。"""
    client, inner, outer, did, key, vg1 = booted
    _publish(inner, did, key, 2, [P2])
    inner.update(f"DROP SILENT GRAPH <{vg1}>")
    _sync(client)
    assert _status(client, P1) == 410 and _status(client, P2) == 200
    assert list(_runs(outer).values()) == ["settled"]


def test_publish_stays_behind_if_the_run_cannot_be_written(booted) -> None:  # type: ignore[no-untyped-def]
    """回を内側へ書けなければ、外側を切り替えない（遅れのまま残る）。直ったら、次の合わせで切り替わる。"""
    client, inner, outer, did, key, vg1 = booted
    mirror = client.app.state.outer_mirror  # type: ignore[attr-defined]
    real = mirror.retire_job_factory

    class _Broken:
        async def write_run(self, *a, **k):  # type: ignore[no-untyped-def]
            raise RuntimeError("cannot write")

    mirror.retire_job_factory = lambda kind, at: _Broken()
    vg2 = _publish(inner, did, key, 2, [P2])
    assert client.post("/api/outer/sync", headers=_AUTH).status_code >= 400
    assert _flag_graph(outer, key) == vg1  # 外側は前の版のまま
    assert _status(client, P1) == 200 and _runs(outer) == {}
    mirror.retire_job_factory = real
    _sync(client)
    assert _flag_graph(outer, key) == vg2 and _status(client, P1) == 410


@pytest.mark.parametrize("point", ["replace-after-run", "before-flip"])
def test_a_failure_during_republish_is_never_a_false_410(booted, point: str) -> None:  # type: ignore[no-untyped-def]
    """旗の切り替えの前後で落ちても、データが在る ID（p/2）は 200。次の合わせで、回は 1 つ成り立つ。"""
    client, inner, outer, did, key, _vg1 = booted
    mirror = client.app.state.outer_mirror  # type: ignore[attr-defined]
    seen: dict[str, int] = {}
    asgi = httpx.ASGITransport(app=client.app)

    async def probe(name: str) -> None:
        if name != point:
            return
        async with httpx.AsyncClient(transport=asgi, base_url="http://t") as c:
            seen["p1"] = (await c.get("/describe", params={"iri": P1})).status_code
            seen["p2"] = (await c.get("/describe", params={"iri": P2})).status_code
        raise RuntimeError("injected")

    _publish(inner, did, key, 2, [P2])
    mirror.checkpoint = probe
    assert client.post("/api/outer/sync", headers=_AUTH).status_code >= 400
    mirror.checkpoint = None
    assert seen["p2"] == 200 and seen["p1"] in (200, 503)  # 旗が切り替わる前は 200
    _sync(client)
    assert _status(client, P1) == 410 and _status(client, P2) == 200
    assert list(_runs(inner).values()) == ["settled"] and list(_runs(outer).values()) == ["settled"]


# ---------------------------------------------------------------------------
# 線・ハブを外す（取り外した）


A_TERM, B_TERM = f"{EX}term/a", f"{EX}term/b"


def _with_line(client: TestClient, inner: Proc, outer: Proc) -> str:
    async def go() -> str:
        c = OxigraphClient(OxigraphConfig(base_url=inner.url))
        try:
            await crosswalk_runtime.assert_alignment(
                c, A_TERM, B_TERM, "lowers", at="2026-10-20T00:00:00+00:00",
                drafted_by="human", ticket=rt.RecordTicket(kind=rt.TICKET_MACHINE, entry=rt.ENTRY_TEST),
            )
        finally:
            await c.aclose()
        return crosswalk_runtime._alignment_iri(A_TERM, "lowers", B_TERM)

    node = asyncio.run(go())
    _sync(client)
    assert _status(client, A_TERM) == 200 and _status(client, node) == 200
    return node


def _remove_line(client: TestClient) -> None:
    async def go() -> None:
        await crosswalk_runtime.remove_alignment(
            client.app.state.client, A_TERM, B_TERM, "lowers",  # type: ignore[attr-defined]
            ticket=rt.RecordTicket(kind=rt.TICKET_MACHINE, entry=rt.ENTRY_TEST),
        )

    client.portal.call(go)  # type: ignore[union-attr]


def test_removing_a_line_makes_a_detached_run(booted) -> None:  # type: ignore[no-untyped-def]
    client, inner, outer, _did, _key, _vg1 = booted
    node = _with_line(client, inner, outer)
    _remove_line(client)
    for iri in (A_TERM, B_TERM, node):
        r = client.get("/describe", params={"iri": iri, "lang": "en"})
        assert r.status_code == 410, iri
    # 線のノードと、線の文の主語（A）はデータが在った側・目的語にしか出ない B は指していただけ側
    assert "The content of this ID was detached on" in client.get("/describe", params={"iri": node, "lang": "en"}).text
    assert "The content of this ID was detached on" in client.get("/describe", params={"iri": A_TERM, "lang": "en"}).text
    assert "The content that referred to this ID was detached on" in client.get("/describe", params={"iri": B_TERM, "lang": "en"}).text
    assert _kinds(inner) == {"detached"} and list(_runs(outer).values()) == ["settled"]
    assert _status(client, P1) == 200  # データは無関係
    _sync(client)  # 線が 0 本になった旗の行・空のグラフは、次の合わせが片付ける
    assert _status(client, node) == 410  # 合わせても、回は残る
    rep = client.get("/api/outer/check", headers=_AUTH).json()
    assert rep["mismatch"] == 0 and rep["lag"] == 0, [g for g in rep["graphs"] if g["state"] != "ok"]


@pytest.mark.parametrize("point", ["detach-1-after-inner-run", "detach-2-after-outer-run", "detach-3-after-outer-removal", "detach-4-after-narrow"])
def test_a_failure_while_removing_a_line_never_answers_a_false_410(booted, point: str) -> None:  # type: ignore[no-untyped-def]
    client, inner, outer, _did, _key, _vg1 = booted
    node = _with_line(client, inner, outer)
    mirror = client.app.state.outer_mirror  # type: ignore[attr-defined]

    def boom(name: str) -> None:
        if name == point:
            raise RuntimeError("injected")

    mirror.checkpoint = boom
    with pytest.raises(Exception):  # noqa: B017, PT011
        _remove_line(client)
    mirror.checkpoint = None
    # 内側の線は外れていない。外側は元へ戻り、回は残らない
    assert _status(client, node) == 200 and _status(client, A_TERM) == 200
    assert _runs(inner) == {} and _runs(outer) == {}
    rep = client.get("/api/outer/check", headers=_AUTH).json()
    assert rep["mismatch"] == 0 and rep["lag"] == 0, [g for g in rep["graphs"] if g["state"] != "ok"]


def test_the_inner_write_failing_after_the_outer_removal_restores_the_line(booted) -> None:  # type: ignore[no-untyped-def]
    client, inner, outer, _did, _key, _vg1 = booted
    node = _with_line(client, inner, outer)
    mirror = client.app.state.outer_mirror  # type: ignore[attr-defined]

    def boom(name: str) -> None:
        if name == "detach-4-after-narrow":
            raise RuntimeError("injected")

    mirror.checkpoint = boom
    with pytest.raises(Exception):  # noqa: B017, PT011
        _remove_line(client)
    mirror.checkpoint = None
    assert _status(client, node) == 200 and _runs(outer) == {}


def test_removing_a_shared_vocab_entry_or_a_catalog_row_makes_no_run(booted) -> None:  # type: ignore[no-untyped-def]
    """用語を消す・目録から消すは 0 件: /describe の引ける範囲に、共通の語彙と目録は無い。"""
    client, inner, outer, _did, _key, _vg1 = booted
    term = f"{EX}vocab/term-x"
    cat = f"{EX}catalog/row-y"
    inner.update(
        f'INSERT DATA {{ GRAPH <{substrate.SHARED_VOCAB_GRAPH}> {{ <{term}> <{EX}p/name> "t" }} '
        f'GRAPH <{substrate.RELATION_CATALOG_GRAPH}> {{ <{cat}> <{EX}p/name> "c" }} }}'
    )
    _sync(client)
    assert _status(client, term) == 404 and _status(client, cat) == 404  # もともと引けない
    mirror = client.app.state.outer_mirror  # type: ignore[attr-defined]

    async def go() -> list[str]:
        scope = await mirror._scope_graphs()
        for g, iri in ((substrate.SHARED_VOCAB_GRAPH, term), (substrate.RELATION_CATALOG_GRAPH, cat)):
            async with mirror.detaching(f"DELETE WHERE {{ GRAPH <{g}> {{ <{iri}> ?p ?o }} }}", [g]):
                inner_client = client.app.state.client  # type: ignore[attr-defined]
                await inner_client.sparql_update(f"DELETE WHERE {{ GRAPH <{g}> {{ <{iri}> ?p ?o }} }}")
        return scope

    scope = client.portal.call(go)  # type: ignore[union-attr]
    assert substrate.SHARED_VOCAB_GRAPH not in scope and substrate.RELATION_CATALOG_GRAPH not in scope
    assert _runs(inner) == {} and _runs(outer) == {}
    assert _status(client, term) == 404 and _status(client, cat) == 404


# ---------------------------------------------------------------------------
# 外側を最新にしてから差を取る（§7.3）


def test_a_lagging_outer_is_synced_before_the_diff(booted) -> None:  # type: ignore[no-untyped-def]
    """公開し直したのに外側がまだ前の版のとき、取り下げは先に合わせる。取りこぼしなく、p/1 も p/3 も 410。"""
    client, inner, outer, did, key, _vg1 = booted
    _publish(inner, did, key, 2, [P2, P3])  # 外側へはまだ合わせていない
    assert client.post(f"/api/datasets/{did}/retract", headers=_AUTH).status_code == 200
    assert _status(client, P2) == 410 and _status(client, P3) == 410
    assert _status(client, P1) == 410  # 置き換えで消えた回（先に合わせたときの物）
    assert all(v == "settled" for v in _runs(outer).values())


def test_a_pending_append_of_an_unrelated_dataset_does_not_fail_a_withdrawal(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    from tests.test_retired_lifecycle import _seed_second

    inner, outer = real_pair
    did1, _k1, _vg1 = _seed(tmp_path, inner, store="promoted")
    _did2, k2 = _seed_second(tmp_path, inner)
    with TestClient(_app(tmp_path, inner, outer)) as client:
        _wait_outer_built(outer)
        vg2 = substrate.versioned_graph_iri(_did2, 1)
        # 無関係なデータセットの版が「書いている途中」（w-）
        from asterism import outer_marks

        inner.update(outer_marks.mark_statement([vg2], "w"))
        assert _status(client, P2) == 200
        r = client.post(f"/api/datasets/{did1}/retract", headers=_AUTH)
        assert r.status_code == 200, r.text
        assert _status(client, P2) == 410 and _status(client, f"{EX}p/3") == 200
        assert k2


def test_if_the_outer_cannot_be_made_current_the_withdrawal_fails_and_nothing_changes(booted) -> None:  # type: ignore[no-untyped-def]
    client, inner, outer, did, key, _vg1 = booted
    _publish(inner, did, key, 2, [P2, P3])
    mirror = client.app.state.outer_mirror  # type: ignore[attr-defined]

    def boom(name: str) -> None:
        if name == "before-flip":
            raise RuntimeError("injected")

    mirror.checkpoint = boom
    r = client.post(f"/api/datasets/{did}/retract", headers=_AUTH)
    mirror.checkpoint = None
    assert r.status_code == 503
    # 内側は公開のまま・外側の旗も元のまま・回は無い
    assert inner.select(
        f'SELECT ?s WHERE {{ GRAPH <{substrate.CONTROL_GRAPH_IRI}> {{ <{key}> <{substrate.STATUS_PREDICATE}> "promoted" }} }}'
    )
    assert _status(client, P2) == 200 and _runs(inner) == {} and _runs(outer) == {}


def test_waiting_for_the_mirror_lock_too_long_fails_the_withdrawal(booted) -> None:  # type: ignore[no-untyped-def]
    client, inner, _outer, did, _key, _vg1 = booted
    mirror = client.app.state.outer_mirror  # type: ignore[attr-defined]
    mirror.lock_wait_s = 0.3
    client.portal.call(mirror._lock.acquire)  # type: ignore[union-attr]
    try:
        r = client.post(f"/api/datasets/{did}/retract", headers=_AUTH)
    finally:
        client.portal.call(mirror._lock.release)  # type: ignore[union-attr]
    assert r.status_code == 503 and "時間が掛かっています" in r.text
    for bad in ("口", "札", "控え", "door", "ticket"):
        assert bad not in r.text
    assert _status(client, P1) == 200 and _runs(inner) == {}
