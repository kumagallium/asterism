"""rdflib（pyparsing）の SPARQL の読みを、スレッドをまたいで同時に走らせても壊れない（ADR §14.1）。

まっさらなプロセスで走らせる（壊れは最初の読みの前後で起きるため、同じプロセスの中では再現しない）。
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
import threading

import pytest

_HEAD = textwrap.dedent(
    """
    import sys, threading, collections
    from asterism_api import outer_door as od
    from asterism_api.outer_door import DoorError, apply_scope, inspect_query
    G = ["https://example.org/g"]
    Q = [
        "SELECT * WHERE { ?s ?p ?o } LIMIT 5",
        "ASK { ?s a <http://e/x> }",
        "SELECT ?s (COUNT(?o) AS ?n) WHERE { ?s ?p ?o . FILTER(?o > 3) "
        "OPTIONAL {?s <http://e/a> ?z} } GROUP BY ?s ORDER BY ?n",
        "CONSTRUCT { ?s ?p ?o } WHERE { GRAPH ?g { ?s ?p ?o } }",
        "DESCRIBE <http://e/x>",
    ]
    NT, IT = int(sys.argv[1]), int(sys.argv[2])
    errs = collections.Counter()
    def one(i, k):
        q = Q[(i + k) % len(Q)]
        shape = inspect_query(q)
        apply_scope(q, shape, G, G, internal=bool(i % 2))
    def w(i):
        for k in range(IT):
            try:
                one(i, k)
            except BaseException as e:
                errs[type(e).__name__ + ":" + getattr(e, "code", "")] += 1
    """
)


def _run(body: str, *args: str) -> str:
    p = subprocess.run(
        [sys.executable, "-c", _HEAD + textwrap.dedent(body), *args],
        capture_output=True,
        text=True,
        timeout=280,
    )
    assert p.returncode == 0, p.stderr[-800:]
    return p.stdout.strip()


def test_concurrent_reads_from_cold_start_never_fail() -> None:
    """起動直後から、スレッド 8 本で内外の枠を混ぜて読んでも、読める問いが 1 回も断られない。"""
    for _ in range(3):
        out = _run(
            """
            ts = [threading.Thread(target=w, args=(i,)) for i in range(NT)]
            [t.start() for t in ts]; [t.join() for t in ts]
            print(dict(errs), od.reader_state())
            """,
            "8",
            "150",
        )
        assert out == "{} ok"


def test_unlocked_concurrent_parse_is_unsafe_and_guard_recovers() -> None:
    """錠なしの同時の読みは壊れる（錠の理由）。壊れても、読み手を作り直して戻る（起こし直さない）。"""
    out = _run(
        """
        def raw(i):
            for k in range(300):
                try:
                    od._parse_raw(Q[(i + k) % len(Q)])
                except BaseException:
                    pass
        for _round in range(30):  # repeat until broken
            ts = [threading.Thread(target=raw, args=(i,)) for i in range(4)]
            [t.start() for t in ts]; [t.join() for t in ts]
            if not od._GUARD.healthy():  # the canary no longer parses
                break
        broken_before = not od._GUARD.healthy()
        one(0, 0)  # 壊れたあとの最初の読みが、作り直して通る
        print(broken_before, od._GUARD.state, od._GUARD.healthy())
        """,
        "1",
        "1",
    )
    assert out == "True rebuilt True"


def test_broken_reader_is_reported_not_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    from asterism_api import outer_door as od

    g = od._GUARD
    monkeypatch.setattr(od, "_parse_raw", lambda t: (_ for _ in ()).throw(TypeError("boom")))
    monkeypatch.setattr(g, "rebuild", lambda: False)
    monkeypatch.setattr(g, "healthy", lambda: False)
    monkeypatch.setattr(g, "state", "ok")
    with pytest.raises(od.DoorError) as ei:
        od._parse("SELECT * WHERE { ?s ?p ?o }")
    assert ei.value.code == "outer_door.unreadable_query"
    assert od.reader_state() == "broken"
    assert "boom" not in od.reader_state()


def test_internal_waiter_goes_before_external() -> None:
    from asterism_api.outer_door import _ReadGuard

    g = _ReadGuard()
    g.acquire(False)
    order: list[str] = []

    def go(name: str, internal: bool) -> None:
        g.acquire(internal)
        order.append(name)
        g.release()

    ext = threading.Thread(target=go, args=("ext", False))
    ext.start()
    while not _waiting(g, ext):
        pass
    inn = threading.Thread(target=go, args=("int", True))
    inn.start()
    while g._waiting_internal == 0:
        pass
    g.release()
    ext.join()
    inn.join()
    assert order == ["int", "ext"]


def _waiting(g: object, t: threading.Thread) -> bool:
    import time

    time.sleep(0.05)
    return t.is_alive()
