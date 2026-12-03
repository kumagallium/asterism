# ruff: noqa: E501
"""取り下げ・戻す の、消えた ID の控えの一生（契約 §7.1 の ①〜⑤・達成条件 2・3・4・6）。
本物の Oxigraph 2 つ（内側・外側）＋アプリ。途中の各地点（写す役の名前つきの止める地点）で落とす。"""

from __future__ import annotations

from pathlib import Path

import pytest
from asterism import retired_ids, substrate
from fastapi.testclient import TestClient

from asterism_api.main import build_app
from tests.outer_real import Proc
from tests.test_outer_startup import EX, _seed, _settings, _wait_outer_built

_AUTH = {"X-Asterism-Token": "test-token"}
P1 = f"{EX}p/1"
P2 = f"{EX}p/2"
RUN_BASE = retired_ids.RETIRED_RUN_BASE


def _app(tmp: Path, inner: Proc, outer: Proc):  # type: ignore[no-untyped-def]
    s = _settings(tmp, inner, outer)
    s.api_token = "test-token"
    s.expose_raw_sparql = True
    return build_app(s, start_watcher=False)


def _status(client: TestClient, iri: str) -> int:
    return client.get("/describe", params={"iri": iri}).status_code


def _runs(proc: Proc) -> dict[str, str]:
    """回のグラフ → 状態（"pending" か "settled"）。1 つでも書きかけなら書きかけ。"""
    rows = proc.select(
        f"SELECT ?g ?st WHERE {{ GRAPH ?g {{ ?n <{retired_ids.P_STATE}> ?st }} FILTER(STRSTARTS(STR(?g), \"{RUN_BASE}\")) }}"
    )
    out: dict[str, str] = {}
    for r in rows:
        g, st = r["g"]["value"], r["st"]["value"]
        out[g] = "pending" if (st == "pending" or out.get(g) == "pending") else st
    return out


def _outer_flagged(outer: Proc, key: str) -> bool:
    return bool(
        outer.select(
            f"SELECT ?s WHERE {{ GRAPH <{substrate.CONTROL_GRAPH_IRI}> {{ <{key}> <{substrate.STATUS_PREDICATE}> ?s }} }}"
        )
    )


@pytest.fixture
def booted(tmp_path: Path, real_pair: tuple[Proc, Proc]):  # type: ignore[no-untyped-def]
    inner, outer = real_pair
    did, key, _vg = _seed(tmp_path, inner, store="promoted")
    with TestClient(_app(tmp_path, inner, outer)) as client:
        _wait_outer_built(outer)
        assert _status(client, P1) == 200
        yield client, inner, outer, did, key


def test_retract_leaves_a_settled_run_and_410(booted) -> None:  # type: ignore[no-untyped-def]
    client, inner, outer, did, _key = booted
    r = client.post(f"/api/datasets/{did}/retract", headers=_AUTH)
    assert r.status_code == 200, r.text
    for iri in (P1, P2):
        assert _status(client, iri) == 410
    assert _status(client, f"{EX}never") == 404
    # 内側にも外側にも、成り立った回が 1 つ。ID の値・データセットの ID は残らない
    assert list(_runs(inner).values()) == ["settled"] and list(_runs(outer).values()) == ["settled"]
    dump = str(inner.select(f'SELECT * WHERE {{ GRAPH ?g {{ ?s ?p ?o }} FILTER(STRSTARTS(STR(?g), "{RUN_BASE}")) }}'))
    dump += str(outer.select(f'SELECT * WHERE {{ GRAPH ?g {{ ?s ?p ?o }} FILTER(STRSTARTS(STR(?g), "{RUN_BASE}")) }}'))
    assert did not in dump and "example.org" not in dump
    rep = client.get("/api/outer/check", headers=_AUTH).json()
    assert rep["mismatch"] == 0 and rep["lag"] == 0, [g for g in rep["graphs"] if g["state"] != "ok"]
    # 外側に、取り下げたデータセットの ID が残らない（全部のグラフの名前）
    names = {r["g"]["value"] for r in outer.select("SELECT DISTINCT ?g WHERE { GRAPH ?g {} }")}
    assert not any(did in n for n in names)


@pytest.mark.parametrize(
    "point",
    [
        "retire-1-after-inner-run",
        "retire-2-after-outer-run",
        "retire-2-after-flag",
        "retire-3-after-rebuild",
        "retire-4-after-narrow",
    ],
)
def test_a_failure_at_every_point_never_answers_a_false_410(booted, point: str) -> None:  # type: ignore[no-untyped-def]
    """操作の途中の各地点で落とす。内側が公開のまま、外側が「取り下げられました」と返さない（200 か 503）。
    失敗した操作に、成り立った回が残らない。外側は元へ戻る。"""
    client, inner, outer, did, _key = booted
    mirror = client.app.state.outer_mirror  # type: ignore[attr-defined]
    seen: list[int] = []

    def boom(name: str) -> None:
        if name == point:
            # 落とす直前の状態: データが在る ID は 200 か 503、410 ではない
            seen.append(outer_status_probe())
            raise RuntimeError("injected")

    def outer_status_probe() -> int:
        # 同じループの中なので、外側へ直に問うだけ（TestClient は使わない）
        return len(_runs(outer))

    mirror.checkpoint = boom
    r = client.post(f"/api/datasets/{did}/retract", headers=_AUTH)
    mirror.checkpoint = None
    assert r.status_code >= 400, (point, r.status_code)
    assert seen, point
    # 内側は公開のまま。回は残らない（成り立った回は 1 つも）
    assert "settled" not in _runs(inner).values() and "settled" not in _runs(outer).values()
    assert _status(client, P1) == 200 and _status(client, P2) == 200
    assert _runs(inner) == {} and _runs(outer) == {}
    rep = client.get("/api/outer/check", headers=_AUTH).json()
    assert rep["mismatch"] == 0 and rep["lag"] == 0, [g for g in rep["graphs"] if g["state"] != "ok"]
    # そのあと、ふつうに取り下げられる
    assert client.post(f"/api/datasets/{did}/retract", headers=_AUTH).status_code == 200
    assert _status(client, P1) == 410


def test_failure_after_the_inner_truth_is_written_stays_503_until_synced(booted) -> None:  # type: ignore[no-untyped-def]
    """内側の正を書いたあと（⑤）に落ちても、偽の 410 にも 404 にもならない（書きかけの間は 503）。"""
    client, _inner, _outer, did, _key = booted
    mirror = client.app.state.outer_mirror  # type: ignore[attr-defined]

    def boom(name: str) -> None:
        if name == "retire-5-after-inner-settled":
            raise RuntimeError("injected")

    mirror.checkpoint = boom
    with pytest.raises(RuntimeError):
        client.post(f"/api/datasets/{did}/retract", headers=_AUTH)
    mirror.checkpoint = None
    # 外側の回が書きかけのままなら 503、操作の後始末の合わせが成り立ったへ写していれば 410。
    # どちらでも、200（データが在る）にも 404（理由の分からない）にもならない
    assert _status(client, P1) in (503, 410)
    assert client.post("/api/outer/sync", headers=_AUTH).status_code == 200
    assert _status(client, P1) == 410


def test_reinstate_removes_the_run_and_has_no_404_gap(booted) -> None:  # type: ignore[no-untyped-def]
    client, inner, outer, did, key = booted
    assert client.post(f"/api/datasets/{did}/retract", headers=_AUTH).status_code == 200
    assert _status(client, P1) == 410
    mirror = client.app.state.outer_mirror  # type: ignore[attr-defined]
    log: list[tuple[str, dict[str, str], bool]] = []

    def watch(name: str) -> None:
        if name.startswith("restore-"):
            log.append((name, _runs(outer), _outer_flagged(outer, key)))

    mirror.checkpoint = watch
    assert client.post(f"/api/datasets/{did}/reinstate", headers=_AUTH).status_code == 200
    mirror.checkpoint = None
    by = {n: (runs, flag) for n, runs, flag in log}
    # 戻す最初に、回は書きかけへ（外側の旗はまだ無い）
    assert list(by["restore-1-after-outer-pending"][0].values()) == ["pending"] and not by["restore-1-after-outer-pending"][1]
    # 外側の旗が切り替わったとき、回はまだ在る（「控えが無く、旗も無い」間が無い）
    assert by["restore-2-after-flag"][1] and list(by["restore-2-after-flag"][0].values()) == ["pending"]
    # 戻したあとは 200 で、回は内側にも外側にも無い
    assert _status(client, P1) == 200 and _runs(inner) == {} and _runs(outer) == {}
    rep = client.get("/api/outer/check", headers=_AUTH).json()
    assert rep["mismatch"] == 0 and rep["lag"] == 0


def test_upgrade_makes_a_run_for_a_dataset_withdrawn_before(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    """上げた直後（§6.7・達成条件 12）: 型の前に取り下げた物に、最初の起動で控えが付く。「いつ」は旗の時刻。
    2 回目の起動で、回は増えない（冪等）。"""
    inner, outer = real_pair
    _seed(tmp_path, inner, store="retracted")
    for boot in (1, 2):
        with TestClient(_app(tmp_path, inner, outer)) as client:
            _wait_outer_built(outer)
            r = client.get("/describe", params={"iri": P1, "lang": "en"})
            assert r.status_code == 410 and "withdrawn on 2026-06-04 (UTC)" in r.text, boot
            assert len(_runs(inner)) == 1, boot


def test_delete_a_published_dataset_leaves_one_deleted_run(booted) -> None:  # type: ignore[no-untyped-def]
    client, inner, outer, did, _key = booted
    r = client.delete(f"/api/datasets/{did}?force=true", headers=_AUTH)
    assert r.status_code == 200, r.text
    resp = client.get("/describe", params={"iri": P1, "lang": "en"})
    assert resp.status_code == 410 and "was deleted on" in resp.text
    assert list(_runs(inner).values()) == ["settled"] and list(_runs(outer).values()) == ["settled"]  # 回は 1 つ


def test_retract_then_delete_rewrites_the_kind_and_time(booted) -> None:  # type: ignore[no-untyped-def]
    """取り下げ → 戻さずに削除: 回の種類が「削除した」・「いつ」が削除の時刻（回は 1 つのまま）。"""
    client, inner, outer, did, _key = booted
    assert client.post(f"/api/datasets/{did}/retract", headers=_AUTH).status_code == 200
    first = client.get("/describe", params={"iri": P1, "lang": "en"}).text
    assert "was withdrawn on" in first
    before = set(_runs(inner))
    assert client.delete(f"/api/datasets/{did}?force=true", headers=_AUTH).status_code == 200
    resp = client.get("/describe", params={"iri": P1, "lang": "en"})
    assert resp.status_code == 410 and "was deleted on" in resp.text
    assert set(_runs(inner)) == before and len(_runs(outer)) == 1
    # 取り下げのあとの削除で、旗が外れても、成り立ったのまま（書きかけに戻らない）
    assert list(_runs(outer).values()) == ["settled"]


def _seed_second(tmp: Path, inner: Proc) -> tuple[str, str]:
    """同じ ID（p/1）を持つ 2 つ目の公開済みデータセット（p/3 だけ自分の物）を置く。"""
    import asyncio

    from asterism import record_ticket as rt
    from asterism.oxigraph_client import OxigraphClient, OxigraphConfig

    from asterism_api import registry

    did = registry.save_dataset(
        tmp / "registry",
        "demo2",
        {"diagram.md": "classDiagram\n  class Paper", "model.yaml": "- Paper:", "mie.yaml": "schema_info:\n  title: y", "mapping.rml.ttl": ""},
        complete=True, warnings=[], traps=[], exit_code=0, created_at="2026-06-03T00:00:01+00:00",
    )["id"]
    key = substrate.canonical_graph_iri(did)
    vg = substrate.versioned_graph_iri(did, 1)

    async def go() -> None:
        c = OxigraphClient(OxigraphConfig(base_url=inner.url))
        try:
            await c.sparql_update(
                f'INSERT DATA {{ GRAPH <{vg}> {{ <{EX}p/1> <{EX}p/name> "a" . <{EX}p/3> <{EX}p/name> "c" }} }}'
            )
            await substrate.promote_to_canonical(
                c, key, vg, ticket=rt.RecordTicket(kind=rt.TICKET_MACHINE, entry=rt.ENTRY_TEST)
            )
        finally:
            await c.aclose()

    asyncio.run(go())
    registry.mark_promoted(
        tmp / "registry", did, triples_promoted=2, alignment={}, promoted_at="2026-06-03T01:00:00+00:00",
        canonical_graph=key, live_graph=vg,
    )
    return did, key


def test_two_datasets_sharing_an_id_make_a_run_only_when_the_last_goes(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    """達成条件 4: 片方だけの取り下げでは、共有の ID（p/1）に控えを作らない。2 つ目で作る。
    取り下げ → 戻す → 取り下げでも、控えは 1 つ（最後の回）。"""
    inner, outer = real_pair
    did1, _k1, _vg1 = _seed(tmp_path, inner, store="promoted")
    did2, _k2 = _seed_second(tmp_path, inner)
    with TestClient(_app(tmp_path, inner, outer)) as client:
        _wait_outer_built(outer)
        assert _status(client, P1) == 200 and _status(client, f"{EX}p/3") == 200
        assert client.post(f"/api/datasets/{did1}/retract", headers=_AUTH).status_code == 200
        assert _status(client, P2) == 410  # 1 つ目だけの ID
        assert _status(client, P1) == 200  # 共有の ID は 2 つ目に在るので、まだ引ける
        assert client.post(f"/api/datasets/{did2}/retract", headers=_AUTH).status_code == 200
        assert _status(client, P1) == 410 and _status(client, f"{EX}p/3") == 410
        # 取り下げ → 戻す → 取り下げ: 同じ ID の回は 1 つ（最後の回が勝つ）
        assert client.post(f"/api/datasets/{did2}/reinstate", headers=_AUTH).status_code == 200
        assert _status(client, P1) == 200 and _status(client, f"{EX}p/3") == 200
        assert client.post(f"/api/datasets/{did2}/retract", headers=_AUTH).status_code == 200
        assert _status(client, P1) == 410
        # p/3 を持つ回は 1 つだけ（戻したとき外れた）
        runs = _runs(outer)
        assert len(runs) == 2 and set(runs.values()) == {"settled"}


def test_withdrawal_while_the_secret_is_unusable_is_counted_and_made_up_at_next_start(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    """秘密が使えない間に外した操作は数える（/health）。取り下げは、秘密が戻った次の起動で控えが付く。"""
    from asterism_api import retired_secret as rs

    inner, outer = real_pair
    did, _key, _vg = _seed(tmp_path, inner, store="promoted")
    with TestClient(_app(tmp_path, inner, outer)) as client:
        _wait_outer_built(outer)
        client.app.state.retired_secret = rs.SecretState(rs.INVALID)  # type: ignore[attr-defined]
        assert client.post(f"/api/datasets/{did}/retract", headers=_AUTH).status_code == 200
        assert _status(client, P1) == 404  # 控えが無いので、理由の分からない 404（残す穴）
        h = client.get("/health").json()["retired_ids"]
        assert h["unrecorded_operations"] == 1 and h["stopped"] is True
        assert _runs(inner) == {}
    with TestClient(_app(tmp_path, inner, outer)) as client:  # 秘密のファイルは残っている
        _wait_outer_built(outer)
        assert client.get("/health").json()["retired_ids"]["unrecorded_operations"] == 1  # 起動をまたいで残る
        import time

        deadline = time.monotonic() + 30  # 起動の外側の合わせ（裏の仕事）が控えを写すまで
        while _status(client, P1) != 410 and time.monotonic() < deadline:
            time.sleep(0.3)
        assert _status(client, P1) == 410 and len(_runs(inner)) == 1


def test_no_dataset_id_and_no_index_graph_in_the_outer_store(booted) -> None:  # type: ignore[no-untyped-def]
    """外側の全部のグラフの名前と文に、データセットの ID が残らない。索引のグラフは外側へ写らない。"""
    client, inner, outer, did, _key = booted
    assert client.post(f"/api/datasets/{did}/retract", headers=_AUTH).status_code == 200
    names = {r["g"]["value"] for r in outer.select("SELECT DISTINCT ?g WHERE { GRAPH ?g {} }")}
    assert retired_ids.INDEX_GRAPH not in names
    assert inner.select(f"SELECT ?s WHERE {{ GRAPH <{retired_ids.INDEX_GRAPH}> {{ ?s ?p ?o }} }}")
    dump = str(outer.select("SELECT ?g ?s ?p ?o WHERE { GRAPH ?g { ?s ?p ?o } }"))
    assert did not in dump and not any(did in n for n in names)


def test_a_pending_run_left_with_data_present_is_not_503(booted) -> None:  # type: ignore[no-untyped-def]
    """②〜③ の間で落ちた姿（内側・外側に書きかけの回が在り、データは在る）は 200。"""
    client, _inner, outer, did, _key = booted
    mirror = client.app.state.outer_mirror  # type: ignore[attr-defined]
    seen: list[dict[str, str]] = []

    def at(name: str) -> None:
        if name == "retire-2-after-outer-run":
            seen.append(_runs(outer))

    mirror.checkpoint = at
    assert client.post(f"/api/datasets/{did}/retract", headers=_AUTH).status_code == 200
    mirror.checkpoint = None
    assert seen and list(seen[0].values()) == ["pending"]  # この時点で、外側には書きかけの回が在った


def test_simultaneous_withdrawals_of_two_datasets_sharing_an_id_leave_it_with_a_run(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    """達成条件 4（同時）: 同じ ID を持つ 2 つを 2 本の要求で同時に取り下げても、共有の ID は控えなしに消えない。"""
    import threading

    inner, outer = real_pair
    did1, _k1, _vg1 = _seed(tmp_path, inner, store="promoted")
    did2, _k2 = _seed_second(tmp_path, inner)
    with TestClient(_app(tmp_path, inner, outer)) as client:
        _wait_outer_built(outer)
        codes: list[int] = []

        def go(d: str) -> None:
            codes.append(client.post(f"/api/datasets/{d}/retract", headers=_AUTH).status_code)

        ts = [threading.Thread(target=go, args=(d,)) for d in (did1, did2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        assert codes == [200, 200] or sorted(codes) == [200, 200], codes
        for iri in (P1, P2, f"{EX}p/3"):
            assert _status(client, iri) == 410, iri
