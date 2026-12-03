# ruff: noqa: E501
"""消えた ID の控え: 返事の順（引っ越しが控えに勝つ）・公開し直しの最後の絞り・``resync_rows`` の実際の道
（契約 §6.4・§7.2・§6.9-1）。本物の Oxigraph 2 つ（内側・外側）＋アプリ。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from asterism import record_ticket as rt
from asterism import retired_ids, substrate
from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
from fastapi.testclient import TestClient

from tests.outer_real import Proc
from tests.test_describe_retired import AT, _plant, _visible_text
from tests.test_outer_startup import EX, _seed, _settings, _wait_outer_built
from tests.test_retired_lifecycle import _app
from tests.test_retired_points_matrix import Ctx, _prep_two_lines
from tests.test_retired_replace_detach import (
    A_TERM,
    B_TERM,
    P1,
    P2,
    _publish,
    _runs,
    _status,
    _sync,
)

_AUTH = {"X-Asterism-Token": "test-token"}
MOVED_OLD = f"{EX}old/1"
MOVED_NEW = f"{EX}new/1"
MOVED_SPLIT = f"{EX}old/split"
MOVED_NOWHERE = f"{EX}old/nowhere"
REPLACED_BY = "http://purl.org/dc/terms/isReplacedBy"


def _secret(client: TestClient) -> bytes:
    sec = client.app.state.retired_secret.secret  # type: ignore[attr-defined]
    assert sec
    return sec  # type: ignore[no-any-return]


def _run_keys(proc: Proc) -> set[str]:
    rows = proc.select(
        f'SELECT ?k WHERE {{ GRAPH ?g {{ ?n <{retired_ids.P_KEY}> ?k }} FILTER(STRSTARTS(STR(?g), "{retired_ids.RETIRED_RUN_BASE}")) }}'
    )
    return {r["k"]["value"] for r in rows}


# ---------------------------------------------------------------------------
# A-1 返事の順: 引っ越し先が外側に在る ID に、成り立った控えも在るとき、引っ越しの返事が勝つ


@pytest.fixture
def moved_and_retired(tmp_path: Path, real_pair: tuple[Proc, Proc]):  # type: ignore[no-untyped-def]
    inner, outer = real_pair
    did, _key, _vg = _seed(tmp_path, inner, store="promoted")
    ledger = substrate.moved_graph_iri(did)
    inner.update(
        f"INSERT DATA {{ GRAPH <{ledger}> {{ "
        f"<{MOVED_OLD}> <{REPLACED_BY}> <{P2}> . "
        f"<{MOVED_SPLIT}> <{REPLACED_BY}> <{P1}> . <{MOVED_SPLIT}> <{REPLACED_BY}> <{P2}> . "
        f"<{MOVED_NOWHERE}> <{REPLACED_BY}> <{EX}nowhere/never-published> }} }}"
    )
    with TestClient(_app(tmp_path, inner, outer)) as client:
        _wait_outer_built(outer)
        secret = _secret(client)
        for iri in (MOVED_OLD, MOVED_SPLIT, MOVED_NOWHERE):
            _plant(
                inner, secret, kind="withdrawn", at=AT, held=[iri], pointed=[],
                state=retired_ids.STATE_SETTLED,
            )
        _sync(client)
        yield client


def test_a_moved_id_with_a_settled_run_answers_the_move_not_410(moved_and_retired) -> None:  # type: ignore[no-untyped-def]
    client = moved_and_retired
    # HTML: 行き先が 1 つなら、行き先の中身と「引っ越しました」・2 つなら行き先の一覧。どちらも 200
    one = client.get("/describe", params={"iri": MOVED_OLD})
    assert one.status_code == 200 and "引っ越しました" in one.text
    assert "取り下げられました" not in _visible_text(one.text)
    many = client.get("/describe", params={"iri": MOVED_SPLIT})
    assert many.status_code == 200 and "取り下げられました" not in _visible_text(many.text)
    # Turtle: 200 で、行き先を isReplacedBy で指す（410 の 3 文ではない）
    for iri in (MOVED_OLD, MOVED_SPLIT):
        t = client.get("/describe", params={"iri": iri}, headers={"Accept": "text/turtle"})
        assert t.status_code == 200 and REPLACED_BY in t.text and "retiredKind" not in t.text, iri
    # 台帳に在るが行き先が外側に無い ID は、成り立った控えが在れば 410（返事の順 3 が 5 より先）
    for headers in ({}, {"Accept": "text/turtle"}):
        r = client.get("/describe", params={"iri": MOVED_NOWHERE}, headers=headers)
        assert r.status_code == 410, headers


# ---------------------------------------------------------------------------
# A-2 公開し直しの最後の絞り


@pytest.fixture
def lined(tmp_path: Path, real_pair: tuple[Proc, Proc]):  # type: ignore[no-untyped-def]
    inner, outer = real_pair
    did, key, vg1 = _seed(tmp_path, inner, store="promoted")
    with TestClient(_app(tmp_path, inner, outer)) as client:
        _wait_outer_built(outer)
        c = Ctx(client, tmp_path, inner, outer, did, key, vg1, {})
        _prep_two_lines(c)
        yield c


def _drop_line_a_to_b(c: Ctx) -> None:
    node = c.extra["node"]
    c.inner.update(
        f"DELETE {{ GRAPH <{substrate.ALIGNMENT_GRAPH}> {{ ?s ?p ?o }} }} WHERE {{ GRAPH <{substrate.ALIGNMENT_GRAPH}> {{ ?s ?p ?o "
        f"FILTER(?s IN (<{node}>, <{A_TERM}>) || ?o IN (<{B_TERM}>, <{A_TERM}>)) }} }}"
    )


def test_nothing_really_lost_leaves_no_run(lined) -> None:  # type: ignore[no-untyped-def]
    """線の差し替えで、いったん引けなくなる候補が出ても、同じ合わせで新しい版に入る（行は消えない）なら、
    最後の絞りで回ごと消える。"""
    c = lined
    node = c.extra["node"]
    _drop_line_a_to_b(c)
    _publish(c.inner, c.did, c.key, 2, [P1, P2, A_TERM, B_TERM, node])
    _sync(c.client)
    for iri in (P1, P2, A_TERM, B_TERM, node):
        assert _status(c.client, iri) == 200, iri
    assert _runs(c.inner) == {} and _runs(c.outer) == {}


def test_only_the_ids_really_gone_are_in_the_run(lined) -> None:  # type: ignore[no-untyped-def]
    """同じ合わせで消えた ID だけが回に入る（回の中身＝鍵の件数）。新しい版に残る ID（A）は入らない。"""
    c = lined
    node = c.extra["node"]
    secret = _secret(c.client)
    _drop_line_a_to_b(c)
    _publish(c.inner, c.did, c.key, 2, [P1, P2, A_TERM])
    _sync(c.client)
    assert _status(c.client, A_TERM) == 200
    assert _status(c.client, B_TERM) == 410 and _status(c.client, node) == 410
    want = {retired_ids.key_of(secret, node), retired_ids.key_of(secret, B_TERM)}
    assert _run_keys(c.inner) == want and _run_keys(c.outer) == want
    assert retired_ids.key_of(secret, A_TERM) not in _run_keys(c.inner)
    assert list(_runs(c.inner).values()) == ["settled"]


def test_a_tenth_of_the_rows_gone_puts_only_those_in_the_run(lined) -> None:  # type: ignore[no-untyped-def]
    c = lined
    secret = _secret(c.client)
    ids = [f"{EX}r/{i}" for i in range(20)]
    _publish(c.inner, c.did, c.key, 2, [P1, P2, *ids])
    _sync(c.client)
    assert _runs(c.inner) == {} and _runs(c.outer) == {}  # 行が消えない公開は回を残さない
    _publish(c.inner, c.did, c.key, 3, [P1, P2, *ids[2:]])  # 20 行のうち 2 行（1 割）が消える
    _sync(c.client)
    assert _run_keys(c.inner) == {retired_ids.key_of(secret, i) for i in ids[:2]}
    assert len(_run_keys(c.inner)) == 2
    for i in ids[:2]:
        assert _status(c.client, i) == 410
    for i in (P1, P2, *ids[2:]):
        assert _status(c.client, i) == 200


# ---------------------------------------------------------------------------
# A-3 resync_rows（上げ直し）の実際の道: POST /api/inbox/rows


def test_resync_rows_through_the_inbox_makes_a_replaced_run(
    tmp_path: Path, real_pair: tuple[Proc, Proc], monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_mcp_append_rows import _promoted_json_dataset
    from tests.test_mcp_resync_rows import _json_materializer

    inner, outer = real_pair
    did, live1 = _promoted_json_dataset(tmp_path)
    key = substrate.canonical_graph_iri(did)
    a, b, r1 = (f"https://example.test/{n}" for n in ("judgments/a", "judgments/b", "rules/r1"))

    async def v1() -> None:
        cl = OxigraphClient(OxigraphConfig(base_url=inner.url))
        try:
            await cl.sparql_update(
                f'INSERT DATA {{ GRAPH <{live1}> {{ <{a}> <https://schema.org/name> "A" . <{b}> <https://schema.org/name> "B" . <{r1}> <https://schema.org/name> "R" }} }}'
            )
            await substrate.promote_to_canonical(
                cl, key, live1, ticket=rt.RecordTicket(kind=rt.TICKET_MACHINE, entry=rt.ENTRY_TEST)
            )
        finally:
            await cl.aclose()

    asyncio.run(v1())
    monkeypatch.setattr(substrate, "materialize_to_nt_file", _json_materializer)
    s = _settings(tmp_path, inner, outer)
    s.api_token = "test-token"
    from asterism_api.main import build_app

    with TestClient(build_app(s, start_watcher=False)) as client:
        _wait_outer_built(outer)
        assert _status(client, b) == 200 and _status(client, a) == 200
        body = {
            "op": "resync",
            "dataset_id": did,
            "files": {"judgments.json": [{"id": "a", "v": "A2"}], "rules.json": [{"id": "r1", "v": "R"}]},
        }
        r = client.post("/api/inbox/rows", json=body, headers=_AUTH)
        assert r.status_code == 200 and r.json().get("error") is None, r.text
        assert r.json()["promoted"] is True
        _sync(client)
        # 元から行が 1 つ（judgments/b）消えた物を上げ直した: 消えた行は 410「更新で無くなりました」・残った行は 200
        gone = client.get("/describe", params={"iri": b, "lang": "ja"})
        assert gone.status_code == 410 and "更新で無くなりました" in gone.text
        assert _status(client, a) == 200 and _status(client, r1) == 200
        assert list(_runs(inner).values()) == ["settled"] and list(_runs(outer).values()) == ["settled"]
        assert json.loads(r.text)["version"] == substrate.versioned_graph_iri(did, 2)


# ---------------------------------------------------------------------------
# A-5 錠の待ちの上限（待ち続けない）


def test_the_lock_wait_limit_comes_from_the_setting_and_is_never_unbounded() -> None:
    from asterism_api.main import Settings

    assert Settings({"ASTERISM_OUTER_LOCK_WAIT_S": "7"}).outer_lock_wait_s == 7.0
    assert Settings({}).outer_lock_wait_s == 120.0
    assert Settings({"ASTERISM_OUTER_LOCK_WAIT_S": "0.01"}).outer_lock_wait_s == 1.0  # 下限
    assert Settings({"ASTERISM_OUTER_LOCK_WAIT_S": "abc"}).outer_lock_wait_s == 120.0  # 読めなければ既定


@pytest.mark.timing  # 時間で判定する（CI では単独の段）
def test_operations_that_take_the_lock_give_up_within_the_limit(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    """設定の上限（1 秒）が写す役へ届き、錠が塞がっている間の取り下げ・削除・線を外す操作が、
    上限のすぐあとに 503（何も変わらない）で終わる。錠が空けば、同じ操作が通る。"""
    import time

    from tests.test_retired_replace_detach import _remove_line, _with_line

    inner, outer = real_pair
    did, _key, _vg = _seed(tmp_path, inner, store="promoted")
    s = _settings(tmp_path, inner, outer)
    s.api_token = "test-token"
    s.outer_lock_wait_s = 1.0
    from asterism_api.main import build_app

    with TestClient(build_app(s, start_watcher=False)) as client:
        _wait_outer_built(outer)
        mirror = client.app.state.outer_mirror  # type: ignore[attr-defined]
        assert mirror.lock_wait_s == 1.0
        node = _with_line(client, inner, outer)
        client.portal.call(mirror._lock.acquire)  # type: ignore[union-attr]
        try:
            for op in ("retract", "delete"):
                t0 = time.monotonic()
                r = (
                    client.post(f"/api/datasets/{did}/retract", headers=_AUTH)
                    if op == "retract"
                    else client.delete(f"/api/datasets/{did}?force=true", headers=_AUTH)
                )
                took = time.monotonic() - t0
                assert r.status_code == 503 and "時間が掛かっています" in r.text, (op, r.status_code)
                assert 0.9 <= took < 6.0, (op, took)  # 待ち続けない
            t0 = time.monotonic()
            with pytest.raises(Exception):  # noqa: B017
                _remove_line(client)
            assert time.monotonic() - t0 < 6.0
        finally:
            client.portal.call(mirror._lock.release)  # type: ignore[union-attr]
        # 何も変わっていない（データも線も在る）。錠が空けば通る
        assert _status(client, P1) == 200 and _status(client, node) == 200 and _runs(inner) == {}
        assert client.post(f"/api/datasets/{did}/retract", headers=_AUTH).status_code == 200
        assert _status(client, P1) == 410
