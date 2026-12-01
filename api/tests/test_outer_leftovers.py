# ruff: noqa: E501
"""外側のストアに、読み範囲の外の物を置かない（守りの 1 枚目を「そもそも置いていない」にする）。

* 取り下げ・削除の操作の中で、旗を外した直後に版の本体の削除まで試みる（外側に残さない）
* 消し残り（旗が無いのに外側に残る版の本体）は、``check``（``leftover_bodies``）と ``/health``（``outer_leftover``）に数える
* 起動時の合わせが、在るべきでない物（消し残り・仮のグラフ）を消す
* 控え・出来た印・つないだ先の印に、読まれて困る中身（内側の在りか・パス・未公開／取り下げたデータセットの ID・目印）が入らない
"""

from __future__ import annotations

from pathlib import Path

from asterism import substrate
from fastapi.testclient import TestClient

from asterism_api.main import build_app
from tests.outer_real import Proc
from tests.test_outer_no_leak import MARK, RETRACTED_ID, UNPUB_ID, _seed_secrets
from tests.test_outer_startup import _seed, _settings, _wait_outer_built

_AUTH = {"X-Asterism-Token": "test-token"}
TMP = "https://kumagallium.github.io/asterism/graph/outer-tmp/stale"


def _app(tmp: Path, inner: Proc, outer: Proc):  # type: ignore[no-untyped-def]
    s = _settings(tmp, inner, outer)
    s.api_token = "test-token"
    return build_app(s, start_watcher=False)


def _graphs(proc: Proc) -> set[str]:
    rows = proc.select("SELECT DISTINCT ?g WHERE { GRAPH ?g { ?s ?p ?o } }")
    return {r["g"]["value"] for r in rows}


def test_withdraw_drops_the_version_body_in_the_same_operation(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    inner, outer = real_pair
    did, _key, vg = _seed(tmp_path, inner, store="promoted")
    with TestClient(_app(tmp_path, inner, outer)) as c:
        _wait_outer_built(outer)
        assert vg in _graphs(outer)
        assert c.post(f"/api/datasets/{did}/retract", headers=_AUTH).status_code == 200
        assert vg not in _graphs(outer)  # 本体まで消えている（合わせを待たない）
        assert c.get("/health").json()["outer_leftover"] == 0
        assert c.get("/api/outer/check", headers=_AUTH).json()["leftover_bodies"] == []


def test_a_failed_body_drop_is_counted_and_the_next_sync_removes_it(
    tmp_path: Path, real_pair: tuple[Proc, Proc], monkeypatch
) -> None:
    inner, outer = real_pair
    did, _key, vg = _seed(tmp_path, inner, store="promoted")
    with TestClient(_app(tmp_path, inner, outer)) as c:
        _wait_outer_built(outer)
        real = substrate.chunked_drop_graph

        async def failing(client, graph_iri, **kw):  # type: ignore[no-untyped-def]
            if graph_iri == vg:
                raise TimeoutError("simulated")
            return await real(client, graph_iri, **kw)

        monkeypatch.setattr(substrate, "chunked_drop_graph", failing)
        # 本体の削除が失敗しても、取り下げ自体は成功する（旗は外れている）。消し残りとして数える
        r = c.post(f"/api/datasets/{did}/retract", headers=_AUTH)
        assert r.status_code == 200, r.text
        assert vg in _graphs(outer)
        # 読み範囲には入らない（旗が無い）
        rr = c.post("/outer/query", content=f"SELECT * WHERE {{ GRAPH <{vg}> {{ ?s ?p ?o }} }}", headers={"Content-Type": "application/sparql-query"})
        assert rr.status_code == 200 and rr.json()["results"]["bindings"] == []
        assert c.get("/health").json()["outer_leftover"] == 1
        assert c.get("/api/outer/check", headers=_AUTH).json()["leftover_bodies"] == [vg]
        monkeypatch.undo()
        assert c.post("/api/outer/sync", headers=_AUTH).status_code == 200
        assert vg not in _graphs(outer)
        assert c.get("/health").json()["outer_leftover"] == 0


def test_startup_sync_removes_leftovers_and_stale_temp_graphs(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    inner, outer = real_pair
    _seed(tmp_path, inner, store="promoted")
    with TestClient(_app(tmp_path, inner, outer)) as c:
        _wait_outer_built(outer)
    stray_body = substrate.versioned_graph_iri("dataset-ffffffff", 1)
    for g in (stray_body, TMP):
        outer.update(f'INSERT DATA {{ GRAPH <{g}> {{ <https://x/s> <https://x/p> "stale" }} }}')
    assert {stray_body, TMP} <= _graphs(outer)
    # アプリを起動し直す（出来た印が在る外側の、起動時の合わせ）
    with TestClient(_app(tmp_path, inner, outer)) as c:
        import time

        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and ({stray_body, TMP} & _graphs(outer)):
            time.sleep(0.3)
        assert not ({stray_body, TMP} & _graphs(outer))
        assert c.get("/health").json()["outer_leftover"] == 0


def test_the_bookkeeping_graphs_hold_nothing_worth_reading(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    """控え・出来た印・つないだ先の印に、内側の在りか・パス・未公開／取り下げたデータセットの ID・目印が入らない。"""
    inner, outer = real_pair
    _seed(tmp_path, inner, store="promoted")
    _seed_secrets(inner)
    with TestClient(_app(tmp_path, inner, outer)) as c:
        _wait_outer_built(outer)
        c.post("/api/outer/sync", headers=_AUTH)
    lc = substrate.LIFECYCLE_GRAPH_BASE
    book = [lc + "outer-synced", lc + "outer-built", "https://kumagallium.github.io/asterism/graph/store-role"]
    text = ""
    for g in book:
        rows = outer.select(f"SELECT ?s ?p ?o WHERE {{ GRAPH <{g}> {{ ?s ?p ?o }} }}")
        assert rows, g
        text += " ".join(f'{r["s"]["value"]} {r["p"]["value"]} {r["o"]["value"]}' for r in rows)
    for forbidden in (inner.url, f"127.0.0.1:{inner.port}", str(tmp_path), "/Users/", "/private/", "/var/folders", UNPUB_ID, RETRACTED_ID, MARK, "oxigraph_store"):
        assert forbidden not in text, forbidden
