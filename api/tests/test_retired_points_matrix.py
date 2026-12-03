# ruff: noqa: E501
"""消えた ID の控え: 操作の途中の各地点で落として、`/describe` の値を見る表（契約 §6.9-2・§7.1・§7.7）。

地点（`OuterMirror` の名前つきの止める地点の何回目）× 失敗の種類を、操作ごとに表で回す。

* ``raise``: その地点で例外を投げる。操作が失敗したあと（呼び手の片付けが走ったあと）の値を見る
* ``crash``: その地点でプロセスが落ちたとする。地点の瞬間の 2 つのストアと登録簿・データの根を撮っておき、
  操作の片付けが走ったあと**その姿へ戻し**、アプリを作り直して起動の片付けを通したあとの値を見る

見る値（`/describe` を**直列で**叩く。内側の今の正に対して）:

* 在る ID は 200 か 503（410・404 にならない）
* 無い ID は 410 か 503（404 にならない）。公開し直しだけは、外側がまだ前の版のまま（遅れ）なら 200 も許す
* そのあと外側を合わせると、在る ID は 200・無い ID は 410 に落ち着く
"""

from __future__ import annotations

import asyncio
import contextlib
import shutil
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from asterism import crosswalk_runtime, retired_ids, substrate
from asterism import record_ticket as rt
from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
from fastapi.testclient import TestClient

from asterism_api import registry
from asterism_api.main import build_app
from tests.outer_real import Proc
from tests.test_outer_startup import EX, _promoted_in, _seed, _settings, _wait_outer_built
from tests.test_retired_replace_detach import (
    A_TERM,
    B_TERM,
    P1,
    P2,
    P3,
    SENT,
    _publish,
    _remove_line,
    _runs,
    _with_line,
)

_AUTH = {"X-Asterism-Token": "test-token"}
RUN_BASE = retired_ids.RETIRED_RUN_BASE
HUB_KEY = substrate.CANONICAL_GRAPH_BASE + "crosswalk"
C_TERM, D_TERM = f"{EX}term/c", f"{EX}term/d"
HUB0, HUB1 = f"{EX}hub/0", f"{EX}hub/1"
HUB_ITEMS: list[str] = [HUB0, HUB1]


def _app(tmp: Path, inner: Proc, outer: Proc):  # type: ignore[no-untyped-def]
    s = _settings(tmp, inner, outer)
    s.api_token = "test-token"
    s.expose_raw_sparql = True
    return build_app(s, start_watcher=False)


@contextlib.contextmanager
def _running(tmp: Path, inner: Proc, outer: Proc) -> Iterator[TestClient]:
    with TestClient(_app(tmp, inner, outer)) as client:
        _wait_outer_built(outer)
        yield client


def _status(client: TestClient, iri: str) -> int:
    return client.get("/describe", params={"iri": iri}).status_code


# ---------------------------------------------------------------------------
# 撮る・戻す（プロセスが落ちた姿の模し）


def _dump(proc: Proc) -> bytes:
    r = httpx.get(proc.url + "/store", headers={"Accept": "application/n-quads"}, timeout=60)
    r.raise_for_status()
    return r.content


def _load(proc: Proc, data: bytes) -> None:
    proc.update("DROP ALL")
    if data.strip():
        httpx.post(
            proc.url + "/store", content=data, headers={"Content-Type": "application/n-quads"}, timeout=60
        ).raise_for_status()


_DIRS = ("registry", "data-root")


@dataclass
class Snapshot:
    inner: bytes
    outer: bytes
    root: Path


def _take(tmp: Path, inner: Proc, outer: Proc) -> Snapshot:
    root = tmp / "snap"
    shutil.rmtree(root, ignore_errors=True)
    for d in _DIRS:
        if (tmp / d).exists():
            shutil.copytree(tmp / d, root / d)
    return Snapshot(_dump(inner), _dump(outer), root)


def _restore(tmp: Path, inner: Proc, outer: Proc, snap: Snapshot) -> None:
    for d in _DIRS:
        shutil.rmtree(tmp / d, ignore_errors=True)
        if (snap.root / d).exists():
            shutil.copytree(snap.root / d, tmp / d)
    _load(inner, snap.inner)
    _load(outer, snap.outer)


# ---------------------------------------------------------------------------
# 内側の今の正・外側の中身


def _inner_has(inner: Proc, promoted: set[str], iri: str) -> bool:
    if not promoted:
        return False
    values = " ".join(f"<{g}>" for g in sorted(promoted))
    rows = inner.select(
        f"SELECT ?g WHERE {{ VALUES ?g {{ {values} }} GRAPH ?g {{ {{ <{iri}> ?p ?o }} UNION {{ ?s ?p <{iri}> }} }} }} LIMIT 1"
    )
    return bool(rows)


def _outer_has(outer: Proc, iri: str) -> bool:
    rows = outer.select(
        f'SELECT ?g WHERE {{ GRAPH ?g {{ {{ <{iri}> ?p ?o }} UNION {{ ?s ?p <{iri}> }} }} FILTER(!STRSTARTS(STR(?g), "{RUN_BASE}")) }} LIMIT 1'
    )
    return bool(rows)


# ---------------------------------------------------------------------------
# 操作


@dataclass
class Ctx:
    client: TestClient
    tmp: Path
    inner: Proc
    outer: Proc
    did: str
    key: str
    vg1: str
    extra: dict[str, Any] = field(default_factory=dict)


def _sync(c: Ctx, path: str = "/api/outer/sync") -> None:
    r = c.client.post(path, headers=_AUTH)
    assert r.status_code == 200, r.text


def _do_sync(c: Ctx) -> None:
    c.client.post("/api/outer/sync", headers=_AUTH)


def _do_rebuild(c: Ctx) -> None:
    c.client.post("/api/outer/rebuild", headers=_AUTH)


def _inner_run(c: Ctx, coro_fn: Callable[[OxigraphClient], Any]) -> None:
    async def go() -> None:
        cl = OxigraphClient(OxigraphConfig(base_url=c.inner.url))
        try:
            await coro_fn(cl)
        finally:
            await cl.aclose()

    asyncio.run(go())


# retract
def _op_retract(c: Ctx) -> None:
    c.client.post(f"/api/datasets/{c.did}/retract", headers=_AUTH)


# delete（根拠の外しで外側の更新が 2 回に分かれる形）
def _prep_delete(c: Ctx) -> None:
    c.inner.update(f"INSERT DATA {{ GRAPH <{c.vg1}> {{ <{SENT}> a <http://purl.org/spar/doco/Sentence> }} }}")

    async def line(cl: OxigraphClient) -> None:
        await crosswalk_runtime.assert_alignment(
            cl, A_TERM, B_TERM, "lowers", at="2026-10-20T00:00:00+00:00", drafted_by="human",
            evidence=[SENT], ticket=rt.RecordTicket(kind=rt.TICKET_MACHINE, entry=rt.ENTRY_TEST),
        )

    _inner_run(c, line)
    _sync(c)
    assert _status(c.client, SENT) == 200


def _op_delete(c: Ctx) -> None:
    c.client.delete(f"/api/datasets/{c.did}?force=true", headers=_AUTH)


# reinstate（取り下げたあとの、公開へ戻す）
def _prep_reinstate(c: Ctx) -> None:
    assert c.client.post(f"/api/datasets/{c.did}/retract", headers=_AUTH).status_code == 200
    assert _status(c.client, P1) == 410


def _op_reinstate(c: Ctx) -> None:
    c.client.post(f"/api/datasets/{c.did}/reinstate", headers=_AUTH)


# 線を外す
def _prep_line(c: Ctx) -> None:
    c.extra["node"] = _with_line(c.client, c.inner, c.outer)


def _op_remove_line(c: Ctx) -> None:
    _remove_line(c.client)


# 公開し直し: 旗の切り替え
def _op_republish_flip(c: Ctx) -> None:
    vg2 = _publish(c.inner, c.did, c.key, 2, [P2, P3])
    # 登録簿も同じ版を指す（起動の旗の立て直しが、内側を前の版へ戻さないように）
    registry.mark_promoted(
        c.tmp / "registry", c.did, triples_promoted=2, alignment={}, promoted_at="2026-06-05T01:00:00+00:00",
        canonical_graph=c.key, live_graph=vg2,
    )
    _do_sync(c)


# 公開し直し: 同じ名前の版の差し替え（旗は動かず、版の中身だけが変わる）
def _op_republish_move(c: Ctx) -> None:
    c.inner.update(f'DELETE DATA {{ GRAPH <{c.vg1}> {{ <{P1}> <{EX}p/name> "a" }} }}')
    _do_sync(c)


# 公開し直し: 小さいグラフ（線）の差し替え
def _prep_two_lines(c: Ctx) -> None:
    """線を 2 本置く（1 本目が消えても線のグラフは残る＝旗は動かず、小さいグラフの差し替えだけが起きる）。"""
    async def second(cl: OxigraphClient) -> None:
        await crosswalk_runtime.assert_alignment(
            cl, C_TERM, D_TERM, "lowers", at="2026-10-20T00:00:00+00:00", drafted_by="human",
            ticket=rt.RecordTicket(kind=rt.TICKET_MACHINE, entry=rt.ENTRY_TEST),
        )

    _inner_run(c, second)
    _prep_line(c)


def _op_republish_small(c: Ctx) -> None:
    node = c.extra["node"]
    c.inner.update(
        f"DELETE {{ GRAPH <{substrate.ALIGNMENT_GRAPH}> {{ ?s ?p ?o }} }} WHERE {{ GRAPH <{substrate.ALIGNMENT_GRAPH}> {{ ?s ?p ?o "
        f"FILTER(?s IN (<{node}>, <{A_TERM}>) || ?o IN (<{B_TERM}>, <{A_TERM}>)) }} }}"
    )
    _do_sync(c)


# 公開し直し: ハブの作り直し
async def _toy_hub_builder(io: Any, perspective_id: str, t: rt.RecordTicket) -> bool:
    await substrate.drop_graph(io, HUB_KEY)
    nt = "\n".join(f"<{i}> <{EX}fromGraph> <{EX}g> ." for i in HUB_ITEMS)
    if nt:
        await io.post_turtle_bytes(nt.encode(), graph_iri=HUB_KEY)
    await substrate.mark_graph_promoted(io, HUB_KEY, ticket=t)
    return True


def _set_inner_hub(c: Ctx) -> None:
    rows = " ".join(f"<{i}> <{EX}fromGraph> <{EX}g> ." for i in HUB_ITEMS)

    async def go(cl: OxigraphClient) -> None:
        await cl.sparql_update(f"DROP SILENT GRAPH <{HUB_KEY}>")
        await cl.sparql_update(f"INSERT DATA {{ GRAPH <{HUB_KEY}> {{ {rows} }} }}")
        await substrate.mark_graph_promoted(
            cl, HUB_KEY, ticket=rt.RecordTicket(kind=rt.TICKET_MACHINE, entry=rt.ENTRY_TEST)
        )

    _inner_run(c, go)


def _prep_hub(c: Ctx) -> None:
    HUB_ITEMS[:] = [HUB0, HUB1]
    _set_inner_hub(c)
    assert c.client.post("/api/outer/rebuild", headers=_AUTH).status_code == 200
    assert _status(c.client, HUB1) == 200 and _status(c.client, HUB0) == 200


def _op_republish_hub(c: Ctx) -> None:
    HUB_ITEMS[:] = [HUB0]
    _set_inner_hub(c)
    _do_rebuild(c)


def _op_remove_hub(c: Ctx) -> None:
    async def go() -> None:
        await crosswalk_runtime.remove_hub(c.client.app.state.client)  # type: ignore[attr-defined]

    with contextlib.suppress(Exception):
        c.client.portal.call(go)  # type: ignore[union-attr]


@dataclass
class Sc:
    name: str
    points: list[tuple[str, int]]
    operate: Callable[[Ctx], None]
    probes: Callable[[Ctx], list[str]]
    prepare: Callable[[Ctx], None] | None = None
    lag_ok: bool = False
    #: 操作で新しく現れる ID（外側にまだ無い間は、在っても 404 でよい）。合わせたあとだけ見る
    new_ids: tuple[str, ...] = ()
    #: 落ち着かせる道（既定は /api/outer/sync。ハブは署名が変わらないので rebuild）
    settle: str = "/api/outer/sync"
    #: 割り込む合わせの地点（錠が覆っていない区間。そこから sync を 1 回走らせて操作を続ける）
    gaps: tuple[tuple[str, int], ...] = ()
    #: 割り込みのあと、成り立った回の数（取り下げ・削除・線を外す＝1・公開へ戻す＝0）
    runs_after: int = 0


RETIRE_ALL = [
    ("retire-gap-after-begin", 1),  # 錠の外（外側の旗を外したあと、内側の正を書くまで）
    ("retire-1-after-inner-run", 1),
    ("retire-2-after-outer-run", 1),
    ("retire-2-after-flag", 1),
    ("retire-3-after-rebuild", 1),
    ("retire-4-after-narrow", 1),
    ("retire-5-after-inner-settled", 1),
]
DELETE_ALL = [
    *RETIRE_ALL[:6],
    ("detach-1-after-inner-run", 1),  # 削除の中の根拠の外し（外側の更新の 2 回目）
    ("detach-2-after-outer-run", 1),
    ("detach-3-after-outer-removal", 1),
    ("detach-4-after-narrow", 1),
    ("retire-5-after-inner-settled", 1),
]
RESTORE_ALL = [
    ("restore-gap-after-body", 1),  # 錠の外（内側の旗を書いたあと）
    ("restore-1-after-pending", 1),
    ("restore-1-after-outer-pending", 1),
    ("restore-2-after-flag", 1),
]
DETACH_ALL = [
    ("detach-gap-before-inner-write", 1),  # 錠の外
    ("detach-1-after-inner-run", 1),
    ("detach-2-after-outer-run", 1),
    ("detach-3-after-outer-removal", 1),
    ("detach-4-after-narrow", 1),
    ("detach-5-after-inner-settled", 1),
]

SCENARIOS: dict[str, Sc] = {
    "retract": Sc("retract", RETIRE_ALL, _op_retract, lambda c: [P1, P2], gaps=(("retire-gap-after-begin", 1), ("retire-5-after-inner-settled", 1)), runs_after=1),
    "delete": Sc("delete", DELETE_ALL, _op_delete, lambda c: [P1, P2, SENT, A_TERM], prepare=_prep_delete, gaps=(("retire-gap-after-begin", 1), ("retire-5-after-inner-settled", 1)), runs_after=1),
    "reinstate": Sc("reinstate", RESTORE_ALL, _op_reinstate, lambda c: [P1, P2], prepare=_prep_reinstate, gaps=tuple(RESTORE_ALL), runs_after=0),
    "remove-line": Sc("remove-line", DETACH_ALL, _op_remove_line, lambda c: [A_TERM, B_TERM, c.extra["node"], P1], prepare=_prep_line, gaps=(("detach-gap-before-inner-write", 1), ("detach-5-after-inner-settled", 1)), runs_after=1),
    "remove-hub": Sc("remove-hub", DETACH_ALL, _op_remove_hub, lambda c: [HUB0, HUB1, P1], prepare=_prep_hub, gaps=(("detach-gap-before-inner-write", 1), ("detach-5-after-inner-settled", 1)), runs_after=1),
    "republish-flip": Sc("republish-flip", [("replace-after-run", 1)], _op_republish_flip, lambda c: [P1, P2, P3], lag_ok=True, new_ids=(P3,)),
    "republish-move": Sc("republish-move", [("before-move", 1), ("replace-after-run", 1)], _op_republish_move, lambda c: [P1, P2], lag_ok=True),
    "republish-small": Sc("republish-small", [("replace-after-run", 1)], _op_republish_small, lambda c: [A_TERM, B_TERM, c.extra["node"], P1], prepare=_prep_two_lines, lag_ok=True),
    "republish-hub": Sc("republish-hub", [("before-move", 1), ("replace-after-run", 1)], _op_republish_hub, lambda c: [HUB0, HUB1, P1], prepare=_prep_hub, lag_ok=True, settle="/api/outer/rebuild"),
}


# ---------------------------------------------------------------------------
# 見る・回す


def _check(c: Ctx, sc: Sc, where: str, *, final: bool = False, lag: bool = False) -> None:
    promoted = _promoted_in(c.inner)
    for iri in sc.probes(c):
        present = _inner_has(c.inner, promoted, iri)
        if iri in sc.new_ids and not final:
            continue
        if iri in sc.new_ids and not present:
            continue  # 外側にも前から無い ID は、404 のまま（消えたのではない）
        code = _status(c.client, iri)  # 直列
        if final:
            ok = {200} if present else {410}
        elif present:
            ok = {200, 503}
        else:
            ok = {410, 503} | ({200} if (sc.lag_ok or lag) and _outer_has(c.outer, iri) else set())
        assert code in ok, (sc.name, where, iri, "inner-has" if present else "inner-lacks", code, sorted(ok))
    if final:  # 落ち着いたあとに、書きかけの回が残らない（消えたか、成り立った）
        assert "pending" not in _runs(c.inner).values(), (sc.name, where, "内側に書きかけの回が残った")
        assert "pending" not in _runs(c.outer).values(), (sc.name, where, "外側に書きかけの回が残った")


def _ctx(client: TestClient, tmp: Path, inner: Proc, outer: Proc, did: str, key: str, vg1: str, extra: dict[str, Any]) -> Ctx:
    return Ctx(client, tmp, inner, outer, did, key, vg1, extra)


def fired(tmp: Path, inner: Proc, outer: Proc, sc: Sc) -> list[tuple[str, int]]:
    """落とさずに操作を 1 回通して、通った地点（名前・何回目）を順に返す。"""
    did, key, vg1 = _seed(tmp, inner, store="promoted")
    seen: list[tuple[str, int]] = []
    count: Counter[str] = Counter()
    with _running(tmp, inner, outer) as client:
        c = _ctx(client, tmp, inner, outer, did, key, vg1, {})
        if sc.prepare:
            sc.prepare(c)
        mirror = client.app.state.outer_mirror  # type: ignore[attr-defined]

        def cp(n: str) -> None:
            count[n] += 1
            seen.append((n, count[n]))

        mirror.checkpoint = cp
        sc.operate(c)
        mirror.checkpoint = None
    return seen


def run_case(tmp: Path, inner: Proc, outer: Proc, sc: Sc, point: tuple[str, int], mode: str) -> None:
    name, k = point
    did, key, vg1 = _seed(tmp, inner, store="promoted")
    extra: dict[str, Any] = {}
    snap: Snapshot | None = None
    with _running(tmp, inner, outer) as client:
        c = _ctx(client, tmp, inner, outer, did, key, vg1, extra)
        if sc.prepare:
            sc.prepare(c)
        mirror = client.app.state.outer_mirror  # type: ignore[attr-defined]
        count: Counter[str] = Counter()
        hit: list[bool] = []

        def cp(n: str) -> None:
            nonlocal snap
            count[n] += 1
            if n == name and count[n] == k and not hit:
                hit.append(True)
                if mode == "crash":
                    snap = _take(tmp, inner, outer)
                raise RuntimeError("injected")

        async def interrupt(n: str) -> None:
            count[n] += 1
            if n == name and count[n] == k and not hit:
                hit.append(True)
                res = await mirror.sync(deep=False)  # 操作の途中に、別の合わせが割り込む
                assert not res.failed, res.failed

        mirror.checkpoint = interrupt if mode == "interrupt" else cp
        with contextlib.suppress(Exception):
            sc.operate(c)
        mirror.checkpoint = None
        assert hit, f"地点が通らなかった: {point}"
        if mode == "interrupt":
            # 割り込んだ合わせが、まだ内側に在る物を外側へ戻した分は、次の合わせまで外側に残りうる（遅れ）
            _check(c, sc, f"{point} / 割り込みのあと", lag=True)
            _sync(c, sc.settle)
            _check(c, sc, f"{point} / 割り込みのあとに合わせた", final=True)
            assert list(_runs(c.inner).values()) == ["settled"] * sc.runs_after, (point, _runs(c.inner))
            assert list(_runs(c.outer).values()) == ["settled"] * sc.runs_after, (point, _runs(c.outer))
            h = client.get("/health").json()["retired_ids"]
            assert h["unrecorded_operations"] == 0 and h.get("pending_runs") in (0, None), h
        if mode == "raise":
            _check(c, sc, f"{point} / 失敗のあと")
            _sync(c, sc.settle)
            _check(c, sc, f"{point} / 合わせたあと", final=True)
    if mode == "crash":
        assert snap is not None
        _restore(tmp, inner, outer, snap)
        with _running(tmp, inner, outer) as client:
            c = _ctx(client, tmp, inner, outer, did, key, vg1, extra)
            _check(c, sc, f"{point} / 作り直して起動したあと")
            _sync(c, sc.settle)
            _check(c, sc, f"{point} / 起動のあとに合わせた", final=True)


def _cases() -> list[Any]:
    out = []
    for sc in SCENARIOS.values():
        for p in sc.points:
            for mode in ("raise", "crash"):
                out.append(pytest.param(sc.name, p, mode, id=f"{sc.name}:{p[0]}#{p[1]}:{mode}"))
        for p in sc.gaps:
            out.append(pytest.param(sc.name, p, "interrupt", id=f"{sc.name}:{p[0]}#{p[1]}:interrupt"))
    return out


@pytest.fixture
def _toy_hub(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("asterism_api.main.make_outer_hub_builder", lambda registry_root: _toy_hub_builder)
    HUB_ITEMS[:] = [HUB0, HUB1]


@pytest.mark.parametrize(("scname", "point", "mode"), _cases())
def test_describe_values_at_every_point(
    tmp_path: Path, real_pair: tuple[Proc, Proc], _toy_hub, scname: str, point: tuple[str, int], mode: str
) -> None:
    inner, outer = real_pair
    run_case(tmp_path, inner, outer, SCENARIOS[scname], point, mode)


@pytest.mark.parametrize("scname", list(SCENARIOS))
def test_the_listed_points_are_exactly_what_fires(
    tmp_path: Path, real_pair: tuple[Proc, Proc], _toy_hub, scname: str
) -> None:
    """表の地点が、実際に通る地点と同じ（地点を足したのに表へ入れ忘れる事を検出する）。"""
    inner, outer = real_pair
    sc = SCENARIOS[scname]
    seen = fired(tmp_path, inner, outer, sc)
    # 「旗の切り替えの前」は、裏の合わせとの前後で回数が揺れる（表に入れない。公開し直しの旗の切り替えの落としは
    # test_retired_replace_detach.py が見る）。「in-graph」は版の大きさで回数が変わる
    interesting = [p for p in seen if p[0] not in {"in-graph", "before-flip"}]
    print(scname, interesting)
    assert sorted(set(interesting)) == sorted(set(sc.points)), (scname, interesting)
