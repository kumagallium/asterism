# ruff: noqa: E501, F811
"""控えありの外す向き（取り下げ・削除の主な道 ``retiring``）と確かめのグラフ。本物の Oxigraph 2 つ＋アプリ。

外した版の確かめの行を外す更新と作り直しの要求が、控えありの道にも入っている事・外す向きの窓の間に
裏の仕事が走っても外した物が外側へ戻らない事を、実際の並び（外す → 裏の仕事 → 内側を消す → drain）で固定する。
"""

from __future__ import annotations

import asyncio
import time

from asterism import record_ticket as rt
from asterism import retired_ids, substrate
from asterism import verification_graph as vg
from fastapi.testclient import TestClient

from tests.outer_real import Proc
from tests.test_retired_replace_detach import booted  # noqa: F401  （同じ起動の部品）


def _rows_of(outer: Proc, subject: str) -> list[dict]:
    return outer.select(
        f"SELECT ?o WHERE {{ GRAPH <{vg.GRAPH}> {{ <{subject}> <{vg.KIND}> ?o }} }}"
    )


def _wait_row(outer: Proc, subject: str, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _rows_of(outer, subject):
            return
        time.sleep(0.1)
    raise AssertionError("verification row was not built")


def _retract(client: TestClient, key: str):  # type: ignore[no-untyped-def]
    async def go() -> None:
        await substrate.retract_canonical(
            client.app.state.client,  # type: ignore[attr-defined]
            key,
            invalidated_at="2026-12-08T00:00:00Z",
            ticket=rt.RecordTicket(kind=rt.TICKET_MACHINE, entry=rt.ENTRY_TEST),
        )

    return go


def test_retiring_takes_out_the_verification_rows_and_asks_for_a_rebuild(booted, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    client, _inner, outer, did, key, vg1 = booted
    mirror = client.app.state.outer_mirror  # type: ignore[attr-defined]
    _wait_row(outer, vg1)
    asked: list[int] = []
    monkeypatch.setattr(mirror, "schedule_verification", lambda **kw: asked.append(1))

    async def go() -> None:
        job = mirror.retire_job_factory(retired_ids.KIND_WITHDRAWN, "2026-12-08T00:00:00Z")
        assert job is not None
        async with mirror.retiring(did, job):
            # 外す更新の中で、外した版の確かめの行も外れている（作り直しを待たずに）
            assert not await asyncio.to_thread(_rows_of, outer, vg1)
            await _retract(client, key)()

    client.portal.call(go)  # type: ignore[union-attr]
    assert asked  # 作り直しを頼んでいる


def test_a_background_build_in_the_retiring_window_does_not_bring_back_the_version(booted) -> None:  # type: ignore[no-untyped-def]
    client, _inner, outer, did, key, vg1 = booted
    mirror = client.app.state.outer_mirror  # type: ignore[attr-defined]
    _wait_row(outer, vg1)

    def flag_gone() -> bool:
        rows = outer.select(
            f"SELECT ?o WHERE {{ GRAPH <{substrate.CONTROL_GRAPH_IRI}> {{ <{key}> ?p ?o }} }}"
        )
        return not rows

    async def go() -> None:
        job = mirror.retire_job_factory(retired_ids.KIND_WITHDRAWN, "2026-12-08T00:00:00Z")
        async with mirror.retiring(did, job):
            mirror.schedule_verification(force=True)
            await mirror.drain()  # 外した後・内側を消す前に、裏の仕事が走る
            assert await asyncio.to_thread(flag_gone)  # 旗が戻っていない
            assert not await asyncio.to_thread(_rows_of, outer, vg1)
            await _retract(client, key)()
        await mirror.drain()
        assert await asyncio.to_thread(flag_gone)
        assert not await asyncio.to_thread(_rows_of, outer, vg1)

    client.portal.call(go)  # type: ignore[union-attr]
