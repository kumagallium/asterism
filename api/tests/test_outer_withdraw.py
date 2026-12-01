# ruff: noqa: E501
"""外す向き（取り下げ・削除）は外側が先。外側から外せなければ操作も失敗し、内側は変わらない（C20）。本物の Oxigraph 2 つ。"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from asterism_api.main import build_app
from tests.outer_real import Proc
from tests.test_outer_startup import (
    _meta,
    _promoted_in,
    _seed,
    _settings,
    _wait_outer_built,
)

_TOKEN = "test-token"
_AUTH = {"X-Asterism-Token": _TOKEN}
_ONTO = "https://kumagallium.github.io/asterism/graph/ontology/"


def _app(tmp: Path, inner: Proc, outer: Proc):  # type: ignore[no-untyped-def]
    s = _settings(tmp, inner, outer)
    s.api_token = _TOKEN
    return build_app(s, start_watcher=False)


def test_retract_fails_and_changes_nothing_when_the_outer_store_is_down(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    inner, outer = real_pair
    did, _key, vg = _seed(tmp_path, inner, store="promoted")
    with TestClient(_app(tmp_path, inner, outer)) as client:
        _wait_outer_built(outer)
        assert vg in _promoted_in(outer)
        outer.stop()  # 外側が止まる
        r = client.post(f"/api/datasets/{did}/retract", headers=_AUTH)
        assert r.status_code == 503, r.text
        assert r.json()["detail"]["code"] == "outer_store.withdraw_failed"
        # 内側は変わっていない（公開のまま・meta も取り下げていない）
        assert vg in _promoted_in(inner)
        assert _meta(tmp_path, did).get("status") != "retracted"


def test_retract_removes_from_the_outer_store_first_and_then_everything_agrees(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    inner, outer = real_pair
    did, _key, vg = _seed(tmp_path, inner, store="promoted")
    inner.update(
        f"INSERT DATA {{ GRAPH <{_ONTO}{did}> {{ <https://example.org/t/term> a <http://www.w3.org/2000/01/rdf-schema#Class> }} }}"
    )
    with TestClient(_app(tmp_path, inner, outer)) as client:
        _wait_outer_built(outer)
        assert vg in _promoted_in(outer)
        r = client.post(f"/api/datasets/{did}/retract", headers=_AUTH)
        assert r.status_code == 200, r.text
        assert vg not in _promoted_in(inner) and vg not in _promoted_in(outer)
        # 版の本体と ontology も、合わせが外側から消す
        gone = outer.select(f"SELECT ?s WHERE {{ GRAPH <{vg}> {{ ?s ?p ?o }} }} LIMIT 1")
        assert gone == []
        gone_o = outer.select(f"SELECT ?s WHERE {{ GRAPH <{_ONTO}{did}> {{ ?s ?p ?o }} }} LIMIT 1")
        assert gone_o == []
        # 戻すと外側にも戻る
        r2 = client.post(f"/api/datasets/{did}/reinstate", headers=_AUTH)
        assert r2.status_code == 200, r2.text
        assert vg in _promoted_in(inner) and vg in _promoted_in(outer)


def test_delete_fails_when_the_outer_store_is_down_and_keeps_terms_when_it_works(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    inner, outer = real_pair
    did, _key, vg = _seed(tmp_path, inner, store="promoted")
    term = "https://example.org/t/term-of-deleted"
    inner.update(
        f"INSERT DATA {{ GRAPH <{_ONTO}{did}> {{ <{term}> a <http://www.w3.org/2000/01/rdf-schema#Class> }} }}"
    )
    with TestClient(_app(tmp_path, inner, outer)) as client:
        _wait_outer_built(outer)
        outer.stop()
        r = client.delete(f"/api/datasets/{did}?force=true", headers=_AUTH)
        assert r.status_code == 503, r.text
        assert vg in _promoted_in(inner)  # 内側は変わらない
        assert (tmp_path / "registry" / did).exists()
    # 外側を起こし直して（別の外側）もう一度
    outer2 = Proc(tmp_path / "outer-store-2")
    try:
        with TestClient(_app(tmp_path, inner, outer2)) as client:
            _wait_outer_built(outer2)
            r = client.delete(f"/api/datasets/{did}?force=true", headers=_AUTH)
            assert r.status_code == 200, r.text
            # 語の一覧は、ontology を消す前に墓標へ控えられた
            kept = inner.select(
                f"SELECT ?t WHERE {{ GRAPH <https://kumagallium.github.io/asterism/graph/retired-terms/{did}> {{ ?t ?p ?o }} }}"
            )
            assert [b["t"]["value"] for b in kept] == [term]
            assert (
                inner.select(f"SELECT ?s WHERE {{ GRAPH <{_ONTO}{did}> {{ ?s ?p ?o }} }} LIMIT 1")
                == []
            )
            assert vg not in _promoted_in(outer2)
    finally:
        outer2.stop()
