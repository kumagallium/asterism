# ruff: noqa: E501
"""消えた ID の控え: 再反証の直し（N2〜N4）と、変異で落ちなかった守りの検査（契約 §6.1・§7.1・§7.2）。
本物の Oxigraph 2 つ（内側・外側）＋アプリ。"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import httpx
from asterism import record_ticket as rt
from asterism import retired_ids, substrate
from asterism.outer_mirror import OuterMirrorError
from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
from fastapi.testclient import TestClient

from tests.outer_real import Proc
from tests.test_describe_retired import AT, _plant
from tests.test_outer_startup import EX, _seed, _wait_outer_built
from tests.test_retired_lifecycle import _app
from tests.test_retired_replace_detach import (
    _AUTH,
    P1,
    P2,
    _craft_pending,
    _prepare_secret,
    _publish,
    _runs,
    _status,
    _sync,
)

ONTO_TERM = f"{EX}onto/OnlyInTheDefinition"


def _booted(tmp_path: Path, inner: Proc, outer: Proc) -> TestClient:
    return TestClient(_app(tmp_path, inner, outer))


# ---------------------------------------------------------------------------
# N2 定義（ontology）のグラフが丸ごと消えた合わせも、消える ID の控えを書いてから消す


def test_a_vanished_definition_graph_leaves_a_run_for_the_ids_only_it_had(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    inner, outer = real_pair
    did, _key, _vg = _seed(tmp_path, inner, store="promoted")
    onto = substrate.ontology_graph_iri(did)
    inner.update(
        f"INSERT DATA {{ GRAPH <{onto}> {{ <{ONTO_TERM}> a <http://www.w3.org/2002/07/owl#Class> }} }}"
    )
    with _booted(tmp_path, inner, outer) as client:
        _wait_outer_built(outer)
        _sync(client)
        assert _status(client, ONTO_TERM) == 200
        inner.update(f"DROP GRAPH <{onto}>")  # 内側から定義のグラフが丸ごと消える
        _sync(client)
        r = client.get("/describe", params={"iri": ONTO_TERM, "lang": "en"})
        assert r.status_code == 410 and "removed by an update" in r.text
        assert _status(client, P1) == 200
        assert list(_runs(inner).values()) == ["settled"] and list(_runs(outer).values()) == ["settled"]


# ---------------------------------------------------------------------------
# N3 書きかけの回の片付けは、合わせが成功するたびに（起動のときだけでない）


def test_a_pending_run_left_before_is_settled_by_the_next_successful_sync(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    inner, outer = real_pair
    _seed(tmp_path, inner, store="promoted")
    with _booted(tmp_path, inner, outer) as client:
        _wait_outer_built(outer)
        secret = client.app.state.retired_secret.secret  # type: ignore[attr-defined]
        gone = f"{EX}p/gone"
        # 落ちた合わせが残した、書きかけの「置き換えで消えた」回（消えた ID と、今も在る ID を含む）
        _plant(inner, secret, kind=retired_ids.KIND_REPLACED, at=AT, held=[gone, P1], pointed=[])
        assert list(_runs(inner).values()) == ["pending"]
        assert client.get("/health").json()["retired_ids"]["pending_runs"] == 1
        _sync(client)
        assert list(_runs(inner).values()) == ["settled"] and list(_runs(outer).values()) == ["settled"]
        assert _status(client, gone) == 410 and _status(client, P1) == 200
        assert client.get("/health").json()["retired_ids"]["pending_runs"] == 0


# ---------------------------------------------------------------------------
# N4 半端な合わせ（失敗・遅れ）では、書きかけの回を絞らない


def test_a_half_done_sync_does_not_refine_pending_runs(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    inner, outer = real_pair
    did, key, _vg = _seed(tmp_path, inner, store="promoted")
    with _booted(tmp_path, inner, outer) as client:
        _wait_outer_built(outer)
        secret = client.app.state.retired_secret.secret  # type: ignore[attr-defined]
        gone = f"{EX}p/gone"
        _plant(inner, secret, kind=retired_ids.KIND_REPLACED, at=AT, held=[gone], pointed=[])
        mirror = client.app.state.outer_mirror  # type: ignore[attr-defined]
        _publish(inner, did, key, 2, [P1, P2])  # 外側が写す物を 1 つ作る
        real = mirror._copy_version

        async def broken(graph: str, exists: bool) -> None:
            raise OuterMirrorError("injected: copy failed")

        mirror._copy_version = broken
        res = client.post("/api/outer/sync", headers=_AUTH)
        mirror._copy_version = real
        assert res.status_code == 200 and res.json()["failed"], res.text  # 失敗が在る合わせ
        assert _status(client, P1) == 200 and _status(client, P2) == 200  # 写せなかった版へ旗を向けない（偽の 410 にしない）
        assert list(_runs(inner).values()) == ["pending"]  # 絞らない（書きかけのまま＝503）
        assert _status(client, gone) == 503
        _sync(client)  # 失敗の無い合わせで切り替わり、絞られる
        assert list(_runs(inner).values()) == ["settled"] and _status(client, gone) == 410
        assert _status(client, P1) == 200


# ---------------------------------------------------------------------------
# 変異で落ちなかった守り


def test_delete_drops_a_stale_run_instead_of_rewriting_it(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    """(i) 削除の書き換えの守り: 取り下げ済みで、回が今の版の物のときだけ書き換える。公開中のデータセットに古い
    回と索引が在れば、捨てて今の版から作り直す（古い回の ID が 410 のまま残らない）。"""
    inner, outer = real_pair
    did, key, _vg = _seed(tmp_path, inner, store="promoted")
    secret = _prepare_secret(tmp_path)
    stale = f"{EX}p/stale"
    with _booted(tmp_path, inner, outer) as client:
        _wait_outer_built(outer)

        async def _noop() -> None:
            return None

        client.app.state.outer_mirror._settle_restored = _noop  # type: ignore[attr-defined]
        _craft_pending(inner, secret, retired_ids.KIND_WITHDRAWN, [stale], key)
        assert client.delete(f"/api/datasets/{did}?force=true", headers=_AUTH).status_code == 200
        assert _status(client, P1) == 410 and _status(client, P2) == 410
        assert _status(client, stale) == 404
        assert len(_runs(inner)) == 1


def test_startup_drops_a_settled_run_and_index_of_a_published_dataset(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    """(ii) 起動の片付けは、公開中のデータセットの成り立った回と索引も消す（秘密が止まっている間に戻した場合）。"""
    inner, outer = real_pair
    _did, key, _vg = _seed(tmp_path, inner, store="promoted")
    secret = _prepare_secret(tmp_path)

    async def go() -> None:
        c = OxigraphClient(OxigraphConfig(base_url=inner.url))
        try:
            run = await retired_ids.write_run(
                c, kind=retired_ids.KIND_WITHDRAWN, at="2026-06-04T00:00:00Z",
                held=[retired_ids.key_of(secret, P1)], pointed=[],
                fingerprint=retired_ids.fingerprint_of(secret), state=retired_ids.STATE_SETTLED,
            )
            await c.sparql_update(
                f"INSERT DATA {{ GRAPH <{retired_ids.INDEX_GRAPH}> {{ <{key}> <{retired_ids.P_RUN}> <{run}> }} }}"
            )
        finally:
            await c.aclose()

    asyncio.run(go())
    assert list(_runs(inner).values()) == ["settled"]
    with _booted(tmp_path, inner, outer) as client:
        _wait_outer_built(outer)
        assert _runs(inner) == {} and _runs(outer) == {}
        assert inner.select(f"SELECT ?s WHERE {{ GRAPH <{retired_ids.INDEX_GRAPH}> {{ ?s ?p ?o }} }}") == []
        assert _status(client, P1) == 200


def test_the_pending_answer_carries_retry_after_in_html_and_turtle(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    """(iii) 書きかけの回の 503 に ``Retry-After``（HTML・Turtle とも）。"""
    inner, outer = real_pair
    _seed(tmp_path, inner, store="promoted")
    with _booted(tmp_path, inner, outer) as client:
        _wait_outer_built(outer)
        secret = client.app.state.retired_secret.secret  # type: ignore[attr-defined]
        gone = f"{EX}p/gone2"
        run = _plant(inner, secret, kind=retired_ids.KIND_WITHDRAWN, at=AT, held=[gone], pointed=[])
        other = substrate.canonical_graph_iri("dataset-inflight0")  # 進行中の操作の索引（片付けは触らない）
        inner.update(f"INSERT DATA {{ GRAPH <{retired_ids.INDEX_GRAPH}> {{ <{other}> <{retired_ids.P_RUN}> <{run}> }} }}")
        _sync(client)
        h = client.get("/describe", params={"iri": gone})
        t = client.get("/describe", params={"iri": gone}, headers={"Accept": "text/turtle"})
        assert h.status_code == 503 and h.headers.get("retry-after"), h.headers
        assert t.status_code == 503 and t.headers.get("retry-after"), t.headers


# (v) ハブを外す操作の各地点は test_retired_points_matrix.py（remove-hub）
_ = (httpx, rt, time)
