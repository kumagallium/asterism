# ruff: noqa: E501, RUF001
"""起動の直後、最初の外側の合わせが終わるまで、外側の口は 503（準備中）で、偽の 404・古い 200 を返さない。

落ちる（SIGKILL・停電）のは、写す役の止める地点で止めて内側・外側を撮り、その姿からアプリを作り直して
再現する。起こし直した直後の窓（起動の外側の合わせが終わるまで）に、外側が「落ちる前の途中の姿」のまま
答えると、内側に在る ID が 404・内側に無い古い ID が 200 になった。本物の Oxigraph 2 つ。
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import shutil
import time
from pathlib import Path

import httpx
import pytest
from asterism import crosswalk_runtime, substrate
from asterism import outer_errors as oe
from asterism import record_ticket as rt
from asterism.outer_mirror import OuterMirror
from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
from fastapi.testclient import TestClient

from asterism_api import registry
from asterism_api.main import build_app
from tests.outer_real import Proc
from tests.test_outer_startup import EX, _seed, _settings, _wait_outer_built

HUB_KEY = substrate.CANONICAL_GRAPH_BASE + "crosswalk"
HUB0, HUB1 = f"{EX}hub/0", f"{EX}hub/1"
H = {"X-Asterism-Token": "test-token"}
#: 起動の外側の合わせを、この秒数だけ遅らせる（窓を、速い機械でも必ず見える長さにする）
SYNC_DELAY_S = 0.8


async def _toy_hub(io, perspective_id, ticket):  # type: ignore[no-untyped-def]
    await substrate.drop_graph(io, HUB_KEY)
    nt = "\n".join(f"<{i}> <{EX}fromGraph> <{EX}g> ." for i in (HUB0, HUB1))
    await io.post_turtle_bytes(nt.encode(), graph_iri=HUB_KEY)
    await substrate.mark_graph_promoted(io, HUB_KEY, ticket=ticket)
    return True


def _dump(p: Proc) -> bytes:
    r = httpx.get(p.url + "/store", headers={"Accept": "application/n-quads"}, timeout=60)
    r.raise_for_status()
    return r.content


def _load(p: Proc, data: bytes) -> None:
    p.update("DROP ALL")
    if data.strip():
        httpx.post(
            p.url + "/store",
            content=data,
            headers={"Content-Type": "application/n-quads"},
            timeout=60,
        ).raise_for_status()


def _app(tmp: Path, inner: Proc, outer: Proc):  # type: ignore[no-untyped-def]
    s = _settings(tmp, inner, outer)
    s.api_token = "test-token"
    s.expose_raw_sparql = True
    return build_app(s, start_watcher=False)


def _snapshot_dirs(tmp: Path, snap: dict) -> None:
    for d in ("registry", "data-root"):
        if (tmp / d).exists():
            shutil.copytree(tmp / d, tmp / "snap" / d, dirs_exist_ok=True)
    snap["registry_dirs"] = True


def _restore_dirs(tmp: Path) -> None:
    for d in ("registry", "data-root"):
        shutil.rmtree(tmp / d, ignore_errors=True)
        if (tmp / "snap" / d).exists():
            shutil.copytree(tmp / "snap" / d, tmp / d)


def _delay_startup_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    """起動の合わせ（``ensure_built``）の頭で、決まった秒だけ待つ（窓を長くするだけ・中身は同じ）。"""
    orig = OuterMirror.ensure_built

    async def slow(self):  # type: ignore[no-untyped-def]
        await asyncio.sleep(SYNC_DELAY_S)
        return await orig(self)

    monkeypatch.setattr(OuterMirror, "ensure_built", slow)


def _watch(client: TestClient, expect: dict[str, int], *, limit_s: float = 30.0) -> list[tuple[float, str, int]]:
    """起動の直後から ``/describe`` を短い間隔で見続け、全部が正しい値になるまでの答えを返す。
    ``expect`` は IRI → 内側から見て正しい状態（在る=200・無い=404）。"""
    out: list[tuple[float, str, int]] = []
    t0 = time.monotonic()
    while time.monotonic() - t0 < limit_s:
        done = True
        for iri, want in expect.items():
            r = client.get("/describe", params={"iri": iri})
            out.append((round(time.monotonic() - t0, 3), iri, r.status_code))
            if r.status_code != want:
                done = False
        if done:
            break
        time.sleep(0.02)
    # 終わったあとも数回、値が戻らない事を見る
    for _ in range(3):
        for iri in expect:
            out.append((round(time.monotonic() - t0, 3), iri, client.get("/describe", params={"iri": iri}).status_code))
        time.sleep(0.02)
    return out


def _assert_no_lie(timeline: list[tuple[float, str, int]], expect: dict[str, int]) -> None:
    liars = [(t, i, s) for t, i, s in timeline if s not in (503, expect[i])]
    assert not liars, f"偽の答え（秒・IRI・状態）: {liars[:5]}"
    # 窓の間は 503（準備中）が見えて、最後は正しい値に落ち着く
    assert any(s == 503 for _, _, s in timeline), "合わせが終わるまでの 503 が 1 回も見えない"
    last = {i: s for _, i, s in timeline}
    assert last == expect


def test_crash_while_removing_hub_does_not_serve_a_false_404_after_restart(
    tmp_path: Path, real_pair: tuple[Proc, Proc], monkeypatch: pytest.MonkeyPatch
) -> None:
    """ハブを外す途中（外側から外したあと・内側の正を書く前）で落ちる → 起こし直した直後、
    内側に在るハブのノードを 404 と答えない。"""
    monkeypatch.setattr("asterism_api.main.make_outer_hub_builder", lambda registry_root: _toy_hub)
    inner, outer = real_pair
    _seed(tmp_path, inner, store="promoted")
    snap: dict = {}
    with TestClient(_app(tmp_path, inner, outer)) as client:
        _wait_outer_built(outer)
        rows = " ".join(f"<{i}> <{EX}fromGraph> <{EX}g> ." for i in (HUB0, HUB1))
        inner.update(f"DROP SILENT GRAPH <{HUB_KEY}>")
        inner.update(f"INSERT DATA {{ GRAPH <{HUB_KEY}> {{ {rows} }} }}")

        async def mark() -> None:
            cl = OxigraphClient(OxigraphConfig(base_url=inner.url))
            try:
                await substrate.mark_graph_promoted(
                    cl, HUB_KEY, ticket=rt.RecordTicket(kind=rt.TICKET_MACHINE, entry=rt.ENTRY_TEST)
                )
            finally:
                await cl.aclose()

        asyncio.run(mark())
        assert client.post("/api/outer/rebuild", headers=H).status_code == 200
        assert client.get("/describe", params={"iri": HUB1}).status_code == 200
        mirror = client.app.state.outer_mirror
        orig = mirror.apply_removal

        async def wrapped(*a, **k):  # type: ignore[no-untyped-def]
            await orig(*a, **k)  # 外側から外した直後（内側の正を書く前）で落ちる
            _snapshot_dirs(tmp_path, snap)
            snap["i"], snap["o"] = _dump(inner), _dump(outer)
            raise RuntimeError("injected: killed")

        mirror.apply_removal = wrapped

        async def go() -> None:
            await crosswalk_runtime.remove_hub(client.app.state.client)

        with contextlib.suppress(Exception):
            client.portal.call(go)
    assert snap.get("i"), "落ちる地点に届かなかった"
    _restore_dirs(tmp_path)
    _load(inner, snap["i"])
    _load(outer, snap["o"])
    _delay_startup_sync(monkeypatch)
    with TestClient(_app(tmp_path, inner, outer)) as client:
        h = client.get("/health").json()
        expect = {HUB1: 200}
        _assert_no_lie(_watch(client, expect), expect)
        assert h["outer_store"] == "startup_sync"
        assert client.get("/health").json()["outer_store"] == "ok"


def test_crash_while_republishing_does_not_serve_stale_200_after_restart(
    tmp_path: Path, real_pair: tuple[Proc, Proc], monkeypatch: pytest.MonkeyPatch
) -> None:
    """公開し直しの途中（新しい版を外側へ写したあと・旗を切り替える前）で落ちる → 起こし直した直後、
    内側には無い古い版の ID を 200 と答えず、内側に在る新しい版の ID を 404 と答えない。"""
    inner, outer = real_pair
    did, key, _vg1 = _seed(tmp_path, inner, store="promoted")
    old_only, new_only = f"{EX}p/2", f"{EX}p/3"
    snap: dict = {}
    with TestClient(_app(tmp_path, inner, outer)) as client:
        _wait_outer_built(outer)
        assert client.get("/describe", params={"iri": old_only}).status_code == 200
        vg2 = substrate.versioned_graph_iri(did, 2)

        async def republish() -> None:
            c = OxigraphClient(OxigraphConfig(base_url=inner.url))
            try:
                await c.sparql_update(
                    f'INSERT DATA {{ GRAPH <{vg2}> {{ <{EX}p/1> <{EX}p/name> "a" . <{new_only}> <{EX}p/name> "c" }} }}'
                )
                await substrate.promote_to_canonical(
                    c, key, vg2, ticket=rt.RecordTicket(kind=rt.TICKET_MACHINE, entry=rt.ENTRY_TEST)
                )
            finally:
                await c.aclose()

        asyncio.run(republish())
        registry.mark_promoted(
            tmp_path / "registry", did, triples_promoted=2, alignment={},
            promoted_at="2026-06-05T00:00:00+00:00", canonical_graph=key, live_graph=vg2,
        )  # fmt: skip
        mirror = client.app.state.outer_mirror

        def boom(name: str) -> None:
            if name == "before-flip":  # 新しい版は写し終わり、外側の旗はまだ古い版を指す
                _snapshot_dirs(tmp_path, snap)
                snap["i"], snap["o"] = _dump(inner), _dump(outer)
                raise RuntimeError("injected: killed")

        mirror.checkpoint = boom
        with contextlib.suppress(Exception):
            client.portal.call(lambda: mirror.sync(deep=True))
        mirror.checkpoint = None
    assert snap.get("i"), "落ちる地点に届かなかった"
    _restore_dirs(tmp_path)
    _load(inner, snap["i"])
    _load(outer, snap["o"])
    _delay_startup_sync(monkeypatch)
    with TestClient(_app(tmp_path, inner, outer)) as client:
        expect = {old_only: 404, new_only: 200}
        _assert_no_lie(_watch(client, expect), expect)


def test_gate_answers_in_the_same_shape_as_not_ready(
    tmp_path: Path, real_pair: tuple[Proc, Proc], monkeypatch: pytest.MonkeyPatch
) -> None:
    """窓の間の 503 は、既存の ``outer_store.not_ready`` と同じ形・同じ文（Retry-After つき）で、
    戸口（``/outer/query``）・``/api/sparql`` も同じ。窓が過ぎると開く。"""
    inner, outer = real_pair
    _seed(tmp_path, inner, store="promoted")
    with TestClient(_app(tmp_path, inner, outer)) as c0:
        _wait_outer_built(outer)
        _watch(c0, {f"{EX}p/1": 200})
    _delay_startup_sync(monkeypatch)
    with TestClient(_app(tmp_path, inner, outer)) as client:
        # 出来た印は落ちる前から立っている。それでも窓の間は準備中
        assert client.get("/health").json()["outer_store"] == "startup_sync"
        for r in (
            client.get("/describe", params={"iri": f"{EX}p/1"}),
            client.post("/outer/query", content="SELECT * WHERE { ?s ?p ?o } LIMIT 1", headers={"Content-Type": "application/sparql-query"}),
            client.post("/api/sparql", json={"query": "SELECT * WHERE { ?s ?p ?o } LIMIT 1"}, headers=H),
        ):
            assert r.status_code == 503, r.request.url
            if "describe" in str(r.request.url):
                assert "準備中" in r.text  # 人が読むページ（既存の「準備中」の画面）
                continue
            assert r.headers.get("retry-after") == oe.RETRY_AFTER_S
            assert oe.CODE_NOT_READY in r.text and oe.NOT_READY_MESSAGE in r.text
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and client.get("/health").json()["outer_store"] != "ok":
            time.sleep(0.05)
        assert client.get("/describe", params={"iri": f"{EX}p/1"}).status_code == 200


def test_failed_startup_sync_stays_closed_until_a_manual_sync_succeeds(
    tmp_path: Path, real_pair: tuple[Proc, Proc], monkeypatch: pytest.MonkeyPatch
) -> None:
    """起動の合わせが失敗した起動は、準備中のまま（黙って古い姿を答えない・``/health`` に理由が出る）。
    鍵つきの手の合わせが失敗なしで終われば開く（永久に閉じたままにならない）。"""
    inner, outer = real_pair
    _seed(tmp_path, inner, store="promoted")
    with TestClient(_app(tmp_path, inner, outer)):
        _wait_outer_built(outer)

    async def fail(self):  # type: ignore[no-untyped-def]
        raise httpx.ConnectError("outer unreachable")

    monkeypatch.setattr(OuterMirror, "ensure_built", fail)
    with TestClient(_app(tmp_path, inner, outer)) as client:
        time.sleep(1.0)  # 失敗した合わせが終わるのを待つ
        h = client.get("/health").json()
        assert h["outer_store"] == "startup_sync"
        assert h["outer_sync_error"] == "unreachable"
        assert client.get("/describe", params={"iri": f"{EX}p/1"}).status_code == 503
        assert client.post("/api/outer/sync", headers=H).status_code == 200
        assert client.get("/health").json()["outer_store"] == "ok"
        assert client.get("/describe", params={"iri": f"{EX}p/1"}).status_code == 200


# ---------------------------------------------------------------------------
# 失敗した起動の自動の再試行（間隔を倍々にのばす・成功したら口を開ける）


def _app_retry(tmp: Path, inner: Proc, outer: Proc, first: float, max_: float):  # type: ignore[no-untyped-def]
    s = _settings(tmp, inner, outer)
    s.api_token = "test-token"
    s.expose_raw_sparql = True
    s.outer_sync_retry_first_s = first
    s.outer_sync_retry_max_s = max_
    return build_app(s, start_watcher=False)


def _until(cond, limit_s: float = 30.0, step: float = 0.05) -> bool:  # type: ignore[no-untyped-def]
    """条件が成り立つまで待つ（固定の sleep に頼らない）。"""
    end = time.monotonic() + limit_s
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(step)
    return False


def test_failed_startup_sync_retries_by_itself_and_opens(
    tmp_path: Path, real_pair: tuple[Proc, Proc], monkeypatch: pytest.MonkeyPatch
) -> None:
    """外側へ一時的に届かなかった起動は、人の操作なしで、次の試行で開く。待つ間は準備中で、
    ``/health`` に理由の語と次の試行までの秒数・``Retry-After`` が出る（例外の文字列は出さない）。"""
    inner, outer = real_pair
    _seed(tmp_path, inner, store="promoted")
    with TestClient(_app(tmp_path, inner, outer)):
        _wait_outer_built(outer)
    orig = OuterMirror.ensure_built
    calls = {"n": 0}

    async def flaky(self):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        if calls["n"] <= 2:
            raise httpx.ConnectError("outer not up yet")
        return await orig(self)

    monkeypatch.setattr(OuterMirror, "ensure_built", flaky)
    with TestClient(_app_retry(tmp_path, inner, outer, 0.3, 1.0)) as client:
        assert _until(lambda: client.get("/health").json().get("outer_sync_next_retry_s") is not None)
        h = client.get("/health").json()
        assert h["outer_store"] == "startup_sync" and h["outer_sync_error"] == "unreachable"
        assert "outer not up yet" not in str(h)
        r = client.post("/outer/query", content="ASK {?s ?p ?o}", headers={"Content-Type": "application/sparql-query"})
        assert r.status_code == 503 and oe.CODE_NOT_READY in r.text
        assert 1 <= int(r.headers["retry-after"]) <= 1  # 次の試行まで 1 秒未満＝最小の 1
        # 人の操作なしで開く
        assert _until(lambda: client.get("/health").json()["outer_store"] == "ok")
        assert client.get("/describe", params={"iri": f"{EX}p/1"}).status_code == 200
        chk = client.get("/api/outer/check", headers=H).json()
        assert chk["startup_sync"]["attempts"] == 2 and chk["startup_sync"]["pending"] is False
    assert calls["n"] == 3


def test_retry_backs_off_and_each_attempt_stays_light(
    tmp_path: Path, real_pair: tuple[Proc, Proc], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """写せない版が残り続ける形（外側には届く）: 間隔は伸びて上限で止まり、口は準備中のまま。
    1 回の試行の重さは回を重ねても増えない（写せている版は写し直さない）。同じ失敗の警告は 1 回だけ。"""
    inner, outer = real_pair
    did, key, _vg1 = _seed(tmp_path, inner, store="promoted")
    _did_b, _key_b, vg_b = _seed(tmp_path, inner, store="promoted")  # 写せている、別のデータセットの版
    vg2 = substrate.versioned_graph_iri(did, 2)
    with TestClient(_app(tmp_path, inner, outer)):
        _wait_outer_built(outer)

    async def republish() -> None:
        c = OxigraphClient(OxigraphConfig(base_url=inner.url))
        try:
            await c.sparql_update(f'INSERT DATA {{ GRAPH <{vg2}> {{ <{EX}p/3> <{EX}p/name> "c" }} }}')
            await substrate.promote_to_canonical(
                c, key, vg2, ticket=rt.RecordTicket(kind=rt.TICKET_MACHINE, entry=rt.ENTRY_TEST)
            )
        finally:
            await c.aclose()

    asyncio.run(republish())
    registry.mark_promoted(
        tmp_path / "registry", did, triples_promoted=1, alignment={},
        promoted_at="2026-06-05T00:00:00+00:00", canonical_graph=key, live_graph=vg2,
    )  # fmt: skip
    from asterism.outer_errors import OuterMirrorError

    orig = OuterMirror._copy_version
    stamps: list[tuple[float, str]] = []

    async def cursed(self, graph, exists):  # type: ignore[no-untyped-def]
        stamps.append((time.monotonic(), graph))
        if graph == vg2:
            raise OuterMirrorError("cannot copy this version")
        return await orig(self, graph, exists)

    monkeypatch.setattr(OuterMirror, "_copy_version", cursed)
    caplog.set_level("WARNING")
    with TestClient(_app_retry(tmp_path, inner, outer, 0.15, 0.6)) as client:
        assert _until(lambda: len(stamps) >= 6)
        assert client.get("/health").json()["outer_store"] == "startup_sync"
        assert client.get("/describe", params={"iri": f"{EX}p/1"}).status_code == 503
    times = [t for t, _ in stamps]
    gaps = [b - a for a, b in itertools.pairwise(times)]
    assert gaps[1] > gaps[0] * 1.2, gaps  # 伸びる
    assert gaps[3] >= gaps[0] * 2.2, gaps  # 上限（最初の 4 倍）まで伸びる
    assert max(gaps) < gaps[0] * 12, gaps  # 上限で止まる（際限なく伸びない）
    # 1 回の試行の重さ: 写せている版（vg1）は写し直さない。毎回触るのは写せない版だけ
    assert {g for _, g in stamps} == {vg2}
    assert vg_b not in {g for _, g in stamps}
    # 同じ失敗の警告（スタックつき）は 1 回だけ
    assert len([r for r in caplog.records if "sync failed" in r.getMessage()]) == 1


def test_manual_sync_stops_the_retry_and_opens(
    tmp_path: Path, real_pair: tuple[Proc, Proc], monkeypatch: pytest.MonkeyPatch
) -> None:
    inner, outer = real_pair
    _seed(tmp_path, inner, store="promoted")
    with TestClient(_app(tmp_path, inner, outer)):
        _wait_outer_built(outer)

    async def fail(self):  # type: ignore[no-untyped-def]
        raise httpx.ConnectError("down")

    monkeypatch.setattr(OuterMirror, "ensure_built", fail)
    with TestClient(_app_retry(tmp_path, inner, outer, 60.0, 300.0)) as client:
        assert _until(lambda: client.get("/health").json().get("outer_sync_next_retry_s") is not None)
        task = client.app.state.outer_task
        assert not task.done()
        assert client.post("/api/outer/sync", headers=H).status_code == 200
        assert _until(lambda: task.done(), 5.0)  # 60 秒の眠りを待たずに止まる
        assert client.get("/health").json()["outer_store"] == "ok"


def test_retry_task_does_not_outlive_the_app(
    tmp_path: Path, real_pair: tuple[Proc, Proc], monkeypatch: pytest.MonkeyPatch
) -> None:
    inner, outer = real_pair
    _seed(tmp_path, inner, store="promoted")
    with TestClient(_app(tmp_path, inner, outer)):
        _wait_outer_built(outer)

    async def fail(self):  # type: ignore[no-untyped-def]
        raise httpx.ConnectError("down")

    monkeypatch.setattr(OuterMirror, "ensure_built", fail)
    with TestClient(_app_retry(tmp_path, inner, outer, 60.0, 300.0)) as client:
        assert _until(lambda: client.get("/health").json().get("outer_sync_next_retry_s") is not None)
        task = client.app.state.outer_task
    assert task.done()
