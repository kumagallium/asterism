# ruff: noqa: E501
"""アプリを終えたあとに、公開データの読みのスレッドと、読み専用の子プロセスが残らない（ADR §14）。

* (a) 同じプロセスの中で組んで終える（``TestClient`` の ``with`` ＝ lifespan の終了）。前後の差で数える
  （ほかの検査の残り物に左右されない）。
* (b) 本物の ``asterism-api`` を起こして問いを投げ、SIGTERM で終える。子が残らず、終わり切るまでの時間が、
  同じ検査の中で測った基準（問いを投げずに終えた時間）の何倍か以内。
"""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from asterism_api import outer_door
from asterism_api.main import build_app
from tests.outer_real import Proc
from tests.test_outer_door_reader_procs import _alive
from tests.test_outer_startup import _seed, _settings, _wait_outer_built

# 時間・負荷で判定する検査（CI では並べずに単独で走らせる段に置く）
pytestmark = pytest.mark.timing

_AUTH = {"X-Asterism-Token": "test-token"}
_Q = "SELECT ?s WHERE { ?s ?p ?o } LIMIT 3"
_PREFIX = "outer-door-parse-"


def _parse_threads() -> dict[int, str]:
    return {
        t.ident: t.name
        for t in threading.enumerate()
        if t.name.startswith(_PREFIX) and t.ident is not None
    }


def _wait_threads_gone(before: set[int]) -> None:
    """止める合図を受けたスレッドが抜けるまで、上限つきで待つ。上限を超えて残れば落ちる。"""
    deadline = time.monotonic() + 5.0
    while set(_parse_threads()) - before and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not (set(_parse_threads()) - before), "読みのスレッドが残った"


def _product_readers(monkeypatch: pytest.MonkeyPatch) -> None:
    """検査の速さのための差し替え（プロセスで 1 組を使い回す）をやめ、製品の作り方（戸口が持ち主）にする。"""
    from tests.conftest import PRODUCT_MAKE_READERS

    monkeypatch.setattr(outer_door, "_make_readers", PRODUCT_MAKE_READERS)


def _app(tmp: Path, inner: Proc, outer: Proc):  # type: ignore[no-untyped-def]
    s = _settings(tmp, inner, outer)
    s.api_token = "test-token"
    s.expose_raw_sparql = True
    return build_app(s, start_watcher=False)


def _asks(c: TestClient) -> None:
    """外の呼び手の口（戸口）と、中の呼び手の口（``/api/sparql``）の両方で読む（両方の枠のスレッドと子が起きる）。"""
    r = c.post("/outer/query", content=_Q, headers={"Content-Type": "application/sparql-query"})
    assert r.status_code == 200, r.text
    r = c.post("/api/sparql", json={"query": _Q}, headers=_AUTH)
    assert r.status_code == 200, r.text


def test_closing_the_app_leaves_no_parse_threads_and_no_reader_children(
    tmp_path: Path, real_pair: tuple[Proc, Proc], monkeypatch: pytest.MonkeyPatch
) -> None:
    _product_readers(monkeypatch)
    inner, outer = real_pair
    _seed(tmp_path, inner, store="promoted")
    before = set(_parse_threads())
    app = _app(tmp_path, inner, outer)
    with TestClient(app) as c:
        _wait_outer_built(outer)
        _asks(c)
        readers = app.state.outer_door._readers
        pids = [*readers.external.pids(), *readers.internal.pids()]
        mine = set(_parse_threads()) - before
        assert pids and mine, "読みで、子とスレッドが起きている(この検査の前提)"
    # 終えたあと、この app が作った物は 0(子は待たずに、スレッドは上限つきで待つ)
    _wait_threads_gone(before)
    assert not [p for p in pids if _alive(p)], "読み専用の子が残った"


# ---------------------------------------------------------------------------
# (b) 本物のアプリのプロセス


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _children_of(pid: int) -> list[int]:
    out = subprocess.run(
        ["ps", "-axo", "pid=,ppid=,command="], capture_output=True, text=True
    ).stdout
    found: list[int] = []
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[1] == str(pid) and "sparql_reader_child" in parts[2]:
            found.append(int(parts[0]))
    return found


def _serve(tmp: Path, inner: Proc, outer: Proc) -> tuple[subprocess.Popen[bytes], int]:
    port = _free_port()
    env = {
        **os.environ,
        "CSV2RDF_DROP_ROOT": str(tmp / "csv"),
        "CSV2RDF_RDF_ROOT": str(tmp / "rdf"),
        "CSV2RDF_ERROR_ROOT": str(tmp / "errors"),
        "CSV2RDF_JOBS_LOG": str(tmp / "jobs.jsonl"),
        "CSV2RDF_REGISTRY_ROOT": str(tmp / "registry"),
        "CSV2RDF_OXIGRAPH_URL": inner.url,
        "ASTERISM_OUTER_STORE_URL": outer.url,
        "ASTERISM_API_TOKEN": "test-token",
        "ASTERISM_SINGLE_USER": "1",
        "ASTERISM_OUTER_NET_POLICY": "warn",
        "ASTERISM_DOCLING_URL": "http://127.0.0.1:9",
        "ASTERISM_EXPOSE_RAW_SPARQL": "1",
    }
    # 本物の入口（``asterism-api`` の ``_main``）
    code = "import sys; from asterism_api.main import _main; sys.exit(_main(['--port', sys.argv[1], '--log-level', 'warning']))"
    p = subprocess.Popen(
        [sys.executable, "-c", code, str(port)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    t0 = time.monotonic()
    while True:
        assert p.poll() is None, "アプリが起動で終わった"
        try:
            h = httpx.get(f"http://127.0.0.1:{port}/health", timeout=2).json()
            if h.get("outer_store") == "ok":
                return p, port
        except (httpx.HTTPError, ValueError):
            pass
        assert time.monotonic() - t0 < 90, "アプリが起きなかった"
        time.sleep(0.2)


def _term(p: subprocess.Popen[bytes]) -> float:
    t0 = time.monotonic()
    p.send_signal(signal.SIGTERM)
    p.wait(60)
    return time.monotonic() - t0


def _run_once(tmp: Path, inner: Proc, outer: Proc, *, ask: bool) -> tuple[float, list[int]]:
    p, port = _serve(tmp, inner, outer)
    kids: list[int] = []
    try:
        if ask:
            for _ in range(3):
                r = httpx.post(
                    f"http://127.0.0.1:{port}/outer/query",
                    content=_Q,
                    headers={"Content-Type": "application/sparql-query"},
                    timeout=30,
                )
                assert r.status_code == 200, r.text
                r = httpx.post(
                    f"http://127.0.0.1:{port}/api/sparql",
                    json={"query": _Q},
                    headers=_AUTH,
                    timeout=30,
                )
                assert r.status_code == 200, r.text
            kids = _children_of(p.pid)
            assert len(kids) >= 2, "外と中の枠の子が起きている(この検査の前提)"
        took = _term(p)
        assert p.returncode in (0, -signal.SIGTERM), p.returncode
    finally:
        if p.poll() is None:
            p.kill()
            p.wait(10)
    return took, kids


def test_the_real_app_ends_on_sigterm_without_leaving_children_and_without_waiting_on_reads(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    inner, outer = real_pair
    _seed(tmp_path, inner, store="promoted")
    # 基準: 問いを投げずに終えた時間（同じ検査の中で測る）。2 回の小さい方（起動直後の揺れを避ける）
    base = min(_run_once(tmp_path, inner, outer, ask=False)[0] for _ in range(2))
    took, kids = _run_once(tmp_path, inner, outer, ask=True)
    assert not [k for k in kids if _alive(k)], f"読み専用の子が残った: {kids}"
    print(f"SIGTERM: 基準 {base:.2f} 秒・問いのあと {took:.2f} 秒({took / base:.1f} 倍)")
    assert took < base * 5 + 1.0, (base, took)
