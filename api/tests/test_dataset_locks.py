# ruff: noqa: E501, RUF001
"""同じデータセットを変える操作は、同時に 1 つだけ（ADR §17.13）。

* 台帳 ``DatasetLocks`` の単体（断る・待つ・例外／取り消しのあとに残らない・順に取る・別の鍵は待たない）
* 全部の route が、最初に錠を取る（錠を持たせたまま送ると、409 ``dataset.busy``・何も変わらない）
* 実物の Oxigraph で、操作を途中の地点で止めて、同じデータセットの 2 つ目の操作を送る（全部の組）
* 別のデータセットどうしは待たない・失敗したあとに錠が残らない
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import rdflib
from asterism import substrate
from fastapi.testclient import TestClient

from asterism_api import dataset_locks as dl
from asterism_api import main as main_mod
from asterism_api.main import build_app
from tests.outer_real import real_pair  # noqa: F401  (fixture)
from tests.test_crosswalk_api import _AUTH as _CW_AUTH
from tests.test_crosswalk_api import (
    _config_body,
    _DatasetClient,
    _seed_promoted,
)
from tests.test_crosswalk_api import _settings as _cw_settings
from tests.test_outer_startup import _seed, _wait_outer_built
from tests.test_retired_lifecycle import _seed_second
from tests.test_retired_points_matrix import _app, _runs, _status
from tests.test_retired_replace_detach import P1, P2, P3

AUTH = {"X-Asterism-Token": "test-token"}


# ---------------------------------------------------------------------------
# 台帳の単体


def test_hold_is_refused_at_once_when_the_wait_is_zero() -> None:
    async def go() -> None:
        locks = dl.DatasetLocks(wait_s=0)
        async with locks.hold("a"):
            with pytest.raises(dl.DatasetBusy):
                async with locks.hold("a"):
                    raise AssertionError("入れてはいけない")
            async with locks.hold("b"):  # 別の鍵は待たない
                pass
        async with locks.hold("a"):  # 放したあとは通る
            pass
        assert locks._locks == {} and locks._users == {}  # 使い終えた鍵は台帳に残らない

    asyncio.run(go())


@pytest.mark.timing  # 時間で判定する（CI では単独の段）
def test_hold_waits_up_to_the_limit_then_refuses() -> None:
    async def go() -> None:
        locks = dl.DatasetLocks(wait_s=0.2)
        async with locks.hold("a"):
            t0 = time.monotonic()
            with pytest.raises(dl.DatasetBusy):
                async with locks.hold("a"):
                    pass
            assert 0.15 <= time.monotonic() - t0 < 1.5

        async def later() -> None:
            await asyncio.sleep(0.05)

        async def waiter() -> str:
            async with locks.hold("a", wait_s=2):
                return "ran"

        async with locks.hold("a"):
            w = asyncio.create_task(waiter())
            await later()
        assert await w == "ran"  # 待っている間に放されたら、通る

    asyncio.run(go())


def test_the_lock_does_not_remain_after_an_exception_or_a_cancel() -> None:
    async def go() -> None:
        locks = dl.DatasetLocks(wait_s=0)
        with pytest.raises(RuntimeError):
            async with locks.hold("a", "b"):
                raise RuntimeError("操作が失敗した")
        assert not locks.held("a") and not locks.held("b")

        async def long() -> None:
            async with locks.hold("a"):
                await asyncio.sleep(30)

        t = asyncio.create_task(long())
        await asyncio.sleep(0.05)
        assert locks.held("a")
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        assert not locks.held("a")
        async with locks.hold("a"):  # 取り消しのあとに、次の操作が通る
            pass

        # 待っている最中に取り消されても、待っていた分は残らない
        async with locks.hold("a", wait_s=5):
            w = asyncio.create_task(_acquire_wait(locks))
            await asyncio.sleep(0.05)
            w.cancel()
            with pytest.raises(asyncio.CancelledError):
                await w
        assert locks._locks == {} and locks._users == {}

    asyncio.run(go())


async def _acquire_wait(locks: dl.DatasetLocks) -> None:
    async with locks.hold("a", wait_s=5):
        pass


def test_holding_two_in_opposite_orders_does_not_deadlock() -> None:
    async def go() -> None:
        locks = dl.DatasetLocks(wait_s=5)
        order: list[str] = []

        async def op(name: str, *keys: str) -> None:
            async with locks.hold(*keys):
                order.append(name + ":in")
                await asyncio.sleep(0.05)
                order.append(name + ":out")

        await asyncio.wait_for(
            asyncio.gather(op("x", "a", "b"), op("y", "b", "a"), op("z", "a", "b")), timeout=10
        )
        # 入ったら出てから次（入り交じらない）
        for i in range(0, len(order), 2):
            assert order[i].endswith(":in") and order[i + 1].endswith(":out")
            assert order[i][0] == order[i + 1][0]

    asyncio.run(go())


def test_the_busy_sentence_has_no_internal_names() -> None:
    for bad in ("錠", "回", "控え", "外側", "戸口", "lock", "outer"):
        assert bad not in dl.BUSY_MESSAGE, bad
    assert dl.BUSY_MESSAGE == "このデータセットは、別の操作の途中です。少し待ってから、もう一度押してください（操作は行っていません）"
    assert dl.BUSY_CODE == "dataset.busy"


# ---------------------------------------------------------------------------
# 全部の route が、最初に錠を取る（錠を持たせて送ると 409・何も変わらない）


def _hold_and_send(client: TestClient, dataset_id: str, send: Any) -> httpx.Response:
    locks = client.app.state.dataset_locks  # type: ignore[attr-defined]
    locks.wait_s = 0
    asgi = httpx.ASGITransport(app=client.app, raise_app_exceptions=False)

    async def go() -> httpx.Response:
        async with (
            locks.hold(dataset_id),
            httpx.AsyncClient(transport=asgi, base_url="http://t", timeout=30) as hc,
        ):
            # 上限を付ける: 「409 で断らず待ち続ける」壊れ方でも、検査は固まらず落ちる
            return await asyncio.wait_for(send(hc), timeout=20)

    return client.portal.call(go)  # type: ignore[union-attr,no-any-return]


ROUTES: dict[str, Any] = {
    "retract": lambda d: lambda hc: hc.post(f"/api/datasets/{d}/retract", headers=AUTH),
    "reinstate": lambda d: lambda hc: hc.post(f"/api/datasets/{d}/reinstate", headers=AUTH),
    "delete": lambda d: lambda hc: hc.delete(f"/api/datasets/{d}?force=true", headers=AUTH),
    "promote": lambda d: lambda hc: hc.post(f"/api/datasets/{d}/promote", headers=AUTH),
    "publish-names": lambda d: lambda hc: hc.post(f"/api/datasets/{d}/publish-names", headers=AUTH),
    "append": lambda d: lambda hc: hc.post(
        f"/api/datasets/{d}/append", headers=AUTH, files=[("files", ("a.csv", b"x\n1\n", "text/csv"))]
    ),
    # 文書の追記（錠を外す変異が、前は検査に見つからなかった）
    "append-document": lambda d: lambda hc: hc.post(
        f"/api/datasets/{d}/documents", headers=AUTH, files=[("file", ("a.xml", b"<article/>", "application/xml"))]
    ),
    # 名前の変更も、同じデータセットの錠を取る（かんたんの公開は、先に名前を変えてから公開する）
    "rename": lambda d: lambda hc: hc.post(f"/api/datasets/{d}/rename", headers=AUTH, json={"name": "別の名前"}),
}


@pytest.mark.parametrize("name", sorted(ROUTES))
def test_every_route_takes_the_lock_first(name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(main_mod, "_APPEND_BUSY_WAIT_S", 0.05)
    ds = rdflib.Dataset()
    _seed_promoted(ds, tmp_path / "registry", "ds-a", [("urn:a1", "Bi2Te3")])
    before = (tmp_path / "registry" / "ds-a" / "meta.json").read_text()
    app = build_app(_cw_settings(tmp_path), oxigraph_client=_DatasetClient(ds), start_watcher=False)
    with TestClient(app, headers=_CW_AUTH) as client:
        r = _hold_and_send(client, "ds-a", ROUTES[name]("ds-a"))
        assert r.status_code == 409, (name, r.text)
        # 追記・文書の追記も、ほかの操作と同じ形（code・message・Retry-After）
        assert r.json()["detail"] == {"code": "dataset.busy", "message": dl.BUSY_MESSAGE}
        assert r.headers.get("retry-after") == "5"
    assert (tmp_path / "registry" / "ds-a" / "meta.json").read_text() == before  # 何も変わらない
    assert len(ds.graph(rdflib.URIRef(substrate.canonical_graph_iri("ds-a")))) == 1


def test_the_machine_callers_get_the_same_busy_shape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """MCP の ``append_rows``・受け口 ``/api/inbox/rows`` は ``{error, status: 409, code: "dataset.busy"}``。
    ファイルの監視が使う ``AppendError`` も、``code`` を持つ（``detail`` は今までどおり文）。"""
    monkeypatch.setattr(main_mod, "_APPEND_BUSY_WAIT_S", 0.05)
    ds = rdflib.Dataset()
    _seed_promoted(ds, tmp_path / "registry", "ds-a", [("urn:a1", "Bi2Te3")])
    app = build_app(_cw_settings(tmp_path), oxigraph_client=_DatasetClient(ds), start_watcher=False)
    with TestClient(app, headers=_CW_AUTH) as client:
        send = lambda hc: hc.post(  # noqa: E731
            "/api/inbox/rows",
            headers=AUTH,
            json={"op": "append", "dataset_id": "ds-a", "file_name": "a.json", "rows": [{"id": "1"}]},
        )
        r = _hold_and_send(client, "ds-a", send)
        assert r.status_code == 200, r.text  # 受け口は、失敗も決まった形で返す
        body = r.json()
        assert (body["status"], body["code"], body["error"]) == (409, "dataset.busy", dl.BUSY_MESSAGE)

        async def direct() -> None:
            locks = client.app.state.dataset_locks  # type: ignore[attr-defined]
            async with locks.hold("ds-a"):
                with pytest.raises(main_mod.AppendError) as e:
                    await main_mod._append_batch_to_dataset(
                        tmp_path / "registry", client.app.state.client, "ds-a", [("a.json", b"[]")]
                    )
                assert (e.value.status, e.value.code, e.value.detail) == (409, "dataset.busy", dl.BUSY_MESSAGE)

        client.portal.call(direct)  # type: ignore[union-attr]


def test_the_hub_removal_takes_every_participant_lock_in_order(tmp_path: Path) -> None:
    ds = rdflib.Dataset()
    _seed_promoted(ds, tmp_path / "registry", "ds-a", [("urn:a1", "Bi2Te3")])
    _seed_promoted(ds, tmp_path / "registry", "ds-b", [("urn:b1", "Bi2Te3")])
    app = build_app(_cw_settings(tmp_path), oxigraph_client=_DatasetClient(ds), start_watcher=False)
    with TestClient(app, headers=_CW_AUTH) as client:
        r = client.post(
            "/api/crosswalk/crystal/build", json={**_config_body(["ds-a", "ds-b"]), "name": "結晶構造"}
        )
        assert r.status_code == 200, r.text
        for held in ("ds-a", "ds-b"):  # どちらの参加者が塞がっていても断る
            r = _hold_and_send(
                client, held, lambda hc: hc.delete("/api/crosswalk/crystal", headers=_CW_AUTH)
            )
            assert r.status_code == 409, (held, r.text)
            assert r.json()["detail"]["code"] == "dataset.busy"
            assert (tmp_path / "registry" / "crosswalk-crystal").exists()  # 何も消えていない
        client.app.state.dataset_locks.wait_s = 0
        assert client.delete("/api/crosswalk/crystal").status_code == 200  # 塞がっていなければ通る
        assert not client.app.state.dataset_locks._locks  # 全部放した


# ---------------------------------------------------------------------------
# 実物の Oxigraph: 途中で止めて、同じデータセットへ 2 つ目の操作を送る


def _ready(c: TestClient) -> None:
    for _ in range(40):
        if _status(c, P2) != 503:
            return
        time.sleep(0.4)


FIRSTS = {
    # 名前: (止める地点, 公開の旗の初期, 最初の操作, 1 つだけ行った姿 {P1, P2 の返事・成り立った回の数})
    "retract": ("retire-gap-after-begin", "promoted", "retract", (410, 410, 1)),
    "delete": ("retire-gap-after-begin", "promoted", "delete", (410, 410, 1)),
    "reinstate": ("restore-1-after-outer-pending", "retracted", "reinstate", (200, 200, 0)),
}


def _second_request(kind: str, did: str) -> Any:
    return ROUTES[kind](did)


@pytest.mark.parametrize("second", ["retract", "reinstate", "delete", "promote", "publish-names", "append"])
@pytest.mark.parametrize("first", sorted(FIRSTS))
def test_a_second_operation_on_the_same_dataset_is_refused_while_the_first_is_stopped(
    first: str, second: str, tmp_path: Path, real_pair, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    monkeypatch.setattr(main_mod, "_APPEND_BUSY_WAIT_S", 0.05)
    inner, outer = real_pair
    gap, store, op, (e1, e2, n_runs) = FIRSTS[first]
    did, _key, _vg = _seed(tmp_path, inner, store=store)
    with TestClient(_app(tmp_path, inner, outer)) as c:
        _wait_outer_built(outer)
        _ready(c)
        c.app.state.dataset_locks.wait_s = 0
        m = c.app.state.outer_mirror
        asgi = httpx.ASGITransport(app=c.app, raise_app_exceptions=False)
        got: dict[str, Any] = {}
        done: list[int] = []

        async def cp(n: str) -> None:
            if n == gap and not done:
                done.append(1)
                async with httpx.AsyncClient(transport=asgi, base_url="http://t", timeout=15) as hc:
                    r = await _second_request(second, did)(hc)
                    got["status"], got["body"] = r.status_code, r.text

        m.checkpoint = cp
        if op == "delete":
            r1 = c.delete(f"/api/datasets/{did}?force=true", headers=AUTH)
        else:
            r1 = c.post(f"/api/datasets/{did}/{op}", headers=AUTH)
        m.checkpoint = None
        assert r1.status_code == 200, r1.text
        assert done, "止める地点を通っていない"
        # 2 つ目は断られた（何も変えない）。理由の分からない 404・偽の 410 ではない
        assert got["status"] == 409, got
        assert "別の操作の途中" in got["body"], got
        time.sleep(1)
        # 最終の姿は、最初の操作だけを行った姿
        assert (_status(c, P1), _status(c, P2), _status(c, P3)) == (e1, e2, 404)
        runs = _runs(inner)
        assert sum(1 for v in runs.values() if v == "settled") == n_runs, runs
        assert sum(1 for v in runs.values() if v != "settled") == 0, runs  # 書きかけが残らない
        assert c.get("/health").json()["retired_ids"]["unrecorded_operations"] == 0
        c.post("/api/outer/sync", headers=AUTH)
        time.sleep(1)
        assert (_status(c, P1), _status(c, P2)) == (e1, e2)
        assert len(_runs(outer)) == n_runs
        # 終わったあとの 2 つ目は、順に走る（通る）。取り下げ → 削除は、削除の姿に 1 つの回
        if first == "retract" and second == "delete":
            r2 = c.delete(f"/api/datasets/{did}?force=true", headers=AUTH)
            assert r2.status_code == 200, r2.text
            time.sleep(1)
            assert (_status(c, P1), _status(c, P2)) == (410, 410)
            assert list(_runs(inner).values()) == ["settled"]
        if first == "retract" and second == "reinstate":
            r2 = c.post(f"/api/datasets/{did}/reinstate", headers=AUTH)
            assert r2.status_code == 200, r2.text
            c.post("/api/outer/sync", headers=AUTH)
            time.sleep(1)
            assert (_status(c, P1), _status(c, P2)) == (200, 200)
            assert _runs(inner) == {}


def test_the_hole_the_reviewer_found_is_closed_and_the_lock_is_what_closes_it(
    tmp_path: Path, real_pair, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """取り下げが外側の旗を外したあとに、同じデータセットの削除が割り込む。錠が在れば 409（ID は 410・控えは 1 つ）。
    錠を外す変異（``hold`` が何もしない）では、取り下げも削除も 200 のまま、控えが 0 件になる。"""
    inner, outer = real_pair
    did, _key, _vg = _seed(tmp_path, inner, store="promoted")
    with TestClient(_app(tmp_path, inner, outer)) as c:
        _wait_outer_built(outer)
        _ready(c)
        m = c.app.state.outer_mirror
        asgi = httpx.ASGITransport(app=c.app, raise_app_exceptions=False)
        got: dict[str, Any] = {}
        done: list[int] = []

        async def cp(n: str) -> None:
            if n == "retire-gap-after-begin" and not done:
                done.append(1)
                async with httpx.AsyncClient(transport=asgi, base_url="http://t", timeout=15) as hc:
                    r = await hc.delete(f"/api/datasets/{did}?force=true", headers=AUTH)
                    got["delete"] = r.status_code

        m.checkpoint = cp
        r1 = c.post(f"/api/datasets/{did}/retract", headers=AUTH)
        m.checkpoint = None
        time.sleep(1)
        assert r1.status_code == 200
        assert got["delete"] == 409
        assert (_status(c, P1), _status(c, P2)) == (410, 410)
        assert list(_runs(inner).values()) == ["settled"]
        assert c.get("/health").json()["retired_ids"]["unrecorded_operations"] == 0


def test_two_different_datasets_do_not_wait_for_each_other(
    tmp_path: Path, real_pair  # noqa: F811
) -> None:
    inner, outer = real_pair
    did, _k, _v = _seed(tmp_path, inner, store="promoted")
    did2, _k2 = _seed_second(tmp_path, inner)
    with TestClient(_app(tmp_path, inner, outer)) as c:
        _wait_outer_built(outer)
        _ready(c)
        c.app.state.dataset_locks.wait_s = 0
        m = c.app.state.outer_mirror
        asgi = httpx.ASGITransport(app=c.app, raise_app_exceptions=False)
        got: dict[str, int] = {}
        done: list[int] = []

        async def cp(n: str) -> None:
            if n == "retire-gap-after-begin" and not done:
                done.append(1)
                async with httpx.AsyncClient(transport=asgi, base_url="http://t", timeout=15) as hc:
                    got["other"] = (await hc.post(f"/api/datasets/{did2}/retract", headers=AUTH)).status_code
                    got["same"] = (await hc.post(f"/api/datasets/{did}/retract", headers=AUTH)).status_code

        m.checkpoint = cp
        r1 = c.post(f"/api/datasets/{did}/retract", headers=AUTH)
        m.checkpoint = None
        assert r1.status_code == 200
        assert got == {"other": 200, "same": 409}
        time.sleep(1)
        assert (_status(c, P1), _status(c, P2), _status(c, P3)) == (410, 410, 410)


def test_the_lock_is_released_after_a_failed_operation(tmp_path: Path, real_pair) -> None:  # noqa: F811
    inner, outer = real_pair
    did, _k, _v = _seed(tmp_path, inner, store="promoted")
    with TestClient(_app(tmp_path, inner, outer)) as c:
        _wait_outer_built(outer)
        _ready(c)
        c.app.state.dataset_locks.wait_s = 0
        m = c.app.state.outer_mirror
        failed: list[int] = []

        async def cp(n: str) -> None:
            if n == "retire-1-after-inner-run" and not failed:
                failed.append(1)
                raise RuntimeError("途中で失敗")

        m.checkpoint = cp
        r1 = c.post(f"/api/datasets/{did}/retract", headers=AUTH)
        m.checkpoint = None
        assert r1.status_code >= 400 and failed
        assert not c.app.state.dataset_locks._locks  # 残っていない
        r2 = c.post(f"/api/datasets/{did}/retract", headers=AUTH)  # 次の操作は通る
        assert r2.status_code == 200, r2.text
        assert json.loads(r2.text)["status"] == "retracted"
