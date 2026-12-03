# ruff: noqa: E501
"""消えた ID の控えの重さを測る（検査ではない。``BENCH_N`` 文の版で、公開し直し・取り下げ・戻す・削除の秒を出す）。

    BENCH_N=100000 pytest tests/bench_retired.py -s -k bench

個体 1 件 10 文（引ける ID は文の数の約 1/10）。公開し直しは、前の版から 1 割の個体が消える場合。"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.outer_real import Proc
from tests.test_outer_startup import EX, _seed, _wait_outer_built
from tests.test_retired_replace_detach import _AUTH, _app, _runs, _status, _sync


def _fill(inner: Proc, graph: str, ids: range) -> None:
    chunk = 4000  # 個体 4000 件（4 万文）ずつ
    lo = ids.start
    while lo < ids.stop:
        hi = min(lo + chunk, ids.stop)
        rows = " ".join(
            f'<{EX}i/{k}> <{EX}p/{j}> "v{j}" .' for k in range(lo, hi) for j in range(10)
        )
        inner.update(f"INSERT DATA {{ GRAPH <{graph}> {{ {rows} }} }}")
        lo = hi


@pytest.mark.skipif(not os.environ.get("BENCH_N"), reason="BENCH_N が無い")
def test_bench(tmp_path: Path, real_pair: tuple[Proc, Proc]) -> None:
    n = int(os.environ["BENCH_N"])
    ids = n // 10
    inner, outer = real_pair
    did, key, vg1 = _seed(tmp_path, inner, store="promoted")
    _fill(inner, vg1, range(ids))
    t0 = time.perf_counter()
    out: dict[str, float] = {}
    with TestClient(_app(tmp_path, inner, outer)) as client:
        _wait_outer_built(outer)
        out["build"] = time.perf_counter() - t0
        # 公開し直し（1 割の個体が消える）
        vg2 = substrate_v2(did, 2)
        _fill(inner, vg2, range(ids - ids // 10))
        mirror = client.app.state.outer_mirror  # type: ignore[attr-defined]
        factory = mirror.retire_job_factory
        if os.environ.get("BENCH_BASE"):
            mirror.retire_job_factory = None  # 基準: 控えなし
        prof: dict[str, float] = {}
        if os.environ.get("BENCH_PROF"):
            for name in ("_lost_ids", "_gate", "_replace_finish", "_copy_run", "_retrievable", "_gate_flip", "_scope_graphs", "_op_time"):
                _wrap(mirror, name, prof)
        t = time.perf_counter()
        inner.update(substrate_flag(key, vg2))
        _sync(client)
        mirror.retire_job_factory = factory
        if prof:
            print("PROF " + json.dumps({k: round(v, 2) for k, v in prof.items()}))
        out["republish_10pct_gone"] = time.perf_counter() - t
        out["runs_after_republish"] = float(len(_runs(inner)))
        if not os.environ.get("BENCH_BASE"):
            assert _status(client, f"{EX}i/{ids - 1}") == 410
        # 取り下げ → 戻す → 削除
        t = time.perf_counter()
        assert client.post(f"/api/datasets/{did}/retract", headers=_AUTH).status_code == 200
        out["retract"] = time.perf_counter() - t
        t = time.perf_counter()
        assert client.post(f"/api/datasets/{did}/reinstate", headers=_AUTH).status_code == 200
        out["reinstate"] = time.perf_counter() - t
        t = time.perf_counter()
        r = client.delete(f"/api/datasets/{did}?force=true", headers=_AUTH)
        assert r.status_code == 200, r.text
        out["delete"] = time.perf_counter() - t
    print("BENCH " + json.dumps({"statements": n, **{k: round(v, 2) for k, v in out.items()}}))


def substrate_v2(did: str, v: int) -> str:
    from asterism import substrate

    return substrate.versioned_graph_iri(did, v)


def substrate_flag(key: str, vg: str) -> str:
    from asterism import substrate

    return substrate._promoted_flag_update(key, live_graph=vg, clear_staged=True)




def _wrap(obj, name: str, acc: dict[str, float]) -> None:  # type: ignore[no-untyped-def]
    orig = getattr(obj, name)

    async def timed(*a, **k):  # type: ignore[no-untyped-def]
        t = time.perf_counter()
        try:
            return await orig(*a, **k)
        finally:
            acc[name] = acc.get(name, 0.0) + time.perf_counter() - t

    setattr(obj, name, timed)
