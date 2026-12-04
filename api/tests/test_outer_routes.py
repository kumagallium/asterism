# ruff: noqa: E501
"""外側のストアの検査・同期・作り直しの口と道具（``/api/outer/*``・``asterism-outer``）。本物の Oxigraph 2 つ。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from asterism_api import outer_cli
from asterism_api.main import build_app
from tests.outer_real import Proc
from tests.test_outer_startup import _promoted_in, _seed, _settings, _wait_outer_built

_AUTH = {"X-Asterism-Token": "test-token"}


def _app(tmp: Path, inner: Proc, outer: Proc | None):  # type: ignore[no-untyped-def]
    s = _settings(tmp, inner, outer)
    s.api_token = "test-token"
    return build_app(s, start_watcher=False)


def test_check_sync_rebuild_routes_need_the_key_and_report_leaks(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    inner, outer = real_pair
    _did, _key, vg = _seed(tmp_path, inner, store="promoted")
    with TestClient(_app(tmp_path, inner, outer)) as client:
        _wait_outer_built(outer)
        for method, path in (
            ("get", "/api/outer/check"),
            ("post", "/api/outer/sync"),
            ("post", "/api/outer/rebuild"),
        ):
            assert getattr(client, method)(path).status_code in (401, 403)  # 鍵が要る
        rep = client.get("/api/outer/check", headers=_AUTH).json()
        assert rep["mismatch"] == 0 and rep["lag"] == 0, rep
        assert rep["leaks"] == [] and rep["w2_unconfirmed_subjects"] == 0
        # 内側の物（記録のグラフ）を外側へわざと置く → 漏れとして数える
        outer.update(
            'INSERT DATA { GRAPH <https://kumagallium.github.io/asterism/graph/records> { <https://x/a> <https://x/b> "c" } }'
        )
        rep = client.get("/api/outer/check", headers=_AUTH).json()
        assert rep["mismatch"] >= 1
        assert "https://kumagallium.github.io/asterism/graph/records" in rep["leaks"]
        assert "https://kumagallium.github.io/asterism/graph/records" in rep["probe_hits"]
        r = client.post("/api/outer/sync", headers=_AUTH)
        assert r.status_code == 200
        _wait_verification_settled(client)  # 確かめのグラフは裏で作る。作り終えてから見る
        _r = client.get("/api/outer/check", headers=_AUTH).json()
        assert _r["mismatch"] == 0, [g for g in _r["graphs"] if g["state"] != "ok"]
        r = client.post("/api/outer/rebuild", headers=_AUTH)
        assert r.status_code == 200 and r.json()["copied"]
        assert vg in _promoted_in(outer)


def test_routes_are_404_without_an_outer_store(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    inner, _outer = real_pair
    with TestClient(_app(tmp_path, inner, None)) as client:
        assert client.get("/api/outer/check", headers=_AUTH).status_code == 404


def _wait_verification_settled(client: TestClient, timeout: float = 60.0) -> None:
    """``/health`` の確かめのグラフの状態が、作り終わり（ok・none）になるのを、上限つきで待つ。"""
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = client.get("/health").json().get("outer_verification", {}).get("state")
        if st in ("ok", "none"):
            return
        time.sleep(0.1)
    raise AssertionError("the verification graph did not settle")


def test_cli_check_sync_rebuild(
    tmp_path: Path, real_pair: tuple[Proc, Proc], capsys: pytest.CaptureFixture[str]
) -> None:
    inner, outer = real_pair
    _did, _key, vg = _seed(tmp_path, inner, store="promoted")
    argv = [
        "--inner-url",
        inner.url,
        "--outer-url",
        outer.url,
        "--registry",
        str(tmp_path / "registry"),
    ]
    # 外側はまだ空: 作っていない版は「遅れ」であって食い違いではない
    assert outer_cli._main(["check", *argv]) in (0, 1)
    capsys.readouterr()
    assert outer_cli._main(["rebuild", *argv]) == 0
    out = json.loads(capsys.readouterr().out)
    assert vg in out["copied"]
    assert outer_cli._main(["check", *argv]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["mismatch"] == 0 and rep["lag"] == 0 and rep["built"] is not None
    assert outer_cli._main(["sync", *argv]) == 0
    # 取り違え（内側の URL を外側に渡す）は、何も書かずに止まる
    from asterism.store_role import StoreRoleError

    with pytest.raises(StoreRoleError):
        outer_cli._main(["rebuild", "--inner-url", inner.url, "--outer-url", inner.url])


def test_routes_return_a_fixed_503_when_the_outer_store_is_down(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    inner, outer = real_pair
    _seed(tmp_path, inner, store="promoted")
    with TestClient(_app(tmp_path, inner, outer)) as client:
        _wait_outer_built(outer)
        outer.stop()
        for method, path in (
            ("get", "/api/outer/check"),
            ("post", "/api/outer/sync"),
            ("post", "/api/outer/rebuild"),
        ):
            r = getattr(client, method)(path, headers=_AUTH)
            assert r.status_code == 503, (path, r.text)
            d = r.json()["detail"]
            assert d["code"] == "outer_store.unreachable"
            # 例外の文字列・絶対パスを出さない
            assert "Traceback" not in r.text and "/" not in d["message"].replace("。", "")
            assert "127.0.0.1" not in r.text and str(tmp_path) not in r.text
