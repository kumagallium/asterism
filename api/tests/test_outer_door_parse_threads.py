# ruff: noqa: E501
"""rdflib（pyparsing）の SPARQL の読みを、スレッドをまたいで同時に走らせても壊れない（ADR §14.1）。

まっさらなプロセスで走らせる（壊れは最初の読みの前後で起きるため、同じプロセスの中では再現しない）。
"""

from __future__ import annotations

import contextlib
import subprocess
import sys
import textwrap
import threading
import time

import pytest
from fastapi.testclient import TestClient

# 時間・負荷で判定する検査（CI では並べずに単独で走らせる段に置く）
pytestmark = pytest.mark.timing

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
    """錠なしの同時の読みは壊れる（錠の理由）。壊れても、読み手を作り直して戻る（起こし直さない）。
    判定は「壊れた事を直に確かめたあと、戸口の読みが答えを返し、状態が rebuilt になる」。壊れるかどうかは
    運なので、壊れなければ壊れた形を直に置く。"""
    out = _run(
        """
        import importlib
        import rdflib.plugins.sparql.parser as RP
        def raw(i):
            for k in range(300):
                try:
                    od._parse_raw(Q[(i + k) % len(Q)])
                except BaseException:
                    pass
        def failing():
            # 壊れた = 決まった問いを直に parseQuery で読むと失敗する物
            out = []
            for q in Q:
                try:
                    RP.parseQuery(q)
                except Exception:
                    out.append(q)
            return out
        for _round in range(30):  # 壊れた事を確かめられるまで繰り返す
            ts = [threading.Thread(target=raw, args=(i,)) for i in range(4)]
            [t.start() for t in ts]; [t.join() for t in ts]
            if failing():
                break
        by_race = bool(failing())
        if not by_race:  # 運で壊れなかった: 壊れた形を直に置く
            class _B:
                def parse_string(self, *a, **kw):
                    raise TypeError("<lambda>() missing 1 required positional argument: 'x'")
                parseString = parse_string
            RP.Query = _B()
        victims = failing()
        assert victims, "壊れた状態を作れなかった"
        q = victims[0]
        od._GUARD.MIN_REBUILD_INTERVAL_S = 0.0
        r0 = od._GUARD.rebuilds
        shape = inspect_query(q)
        scoped = apply_scope(q, shape, G, G)  # 壊れた状態から、戸口の読みが答えを返す
        print(bool(victims), bool(scoped), od._GUARD.state, od._GUARD.rebuilds > r0, not failing())
        """,
        "1",
        "1",
    )
    assert out == "True True rebuilt True True"


def test_broken_reader_is_reported_not_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    from asterism_api import outer_door as od

    g = od._GUARD
    monkeypatch.setattr(od, "_parse_raw", lambda t: (_ for _ in ()).throw(TypeError("boom")))
    monkeypatch.setattr(g, "rebuild", lambda: "bad")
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


# ---------------------------------------------------------------------------
# 読み手が壊れたとき、公開データを読む 4 つの口がどうなるか


def _put_the_broken_shape(*, only_graph_forms: bool) -> None:
    """壊れた状態を確実に作る別の手。文法の入口（``Query``）を、実際に壊れたときと同じ形（``TypeError``）で
    失敗する物に差し替える。``importlib.reload`` で戻る（製品の作り直しと同じ手）。
    ``only_graph_forms`` は DESCRIBE／CONSTRUCT だけ失敗させる（SELECT は読める部分的な壊れ）。"""
    import rdflib.plugins.sparql.parser as rdflib_parser

    real = rdflib_parser.Query

    class _Broken:
        # rdflib 7.6 の parseQuery は parse_string を呼ぶ（古い名前は parseString）。片方しか持たないと、
        # 読めるはずの SELECT まで AttributeError で落ち、部分的な壊れを作れない。両方の名前で受ける
        def parse_string(self, text, *a, **kw):
            head = text.lstrip()[:9].upper()
            if only_graph_forms and not head.startswith(("DESCRIBE", "CONSTRUCT")):
                return real.parse_string(text, *a, **kw)
            raise TypeError("<lambda>() missing 1 required positional argument: 'x'")

        parseString = parse_string

    rdflib_parser.Query = _Broken()



#: 運で壊す試み（同時の読みで本当に壊れるのを待つ）に使う最長の秒数。過ぎたら、壊れた形を直に置く手へ進む
_LUCK_BUDGET_S = 3.0


def _break_the_reader() -> None:
    """錠なしの同時の読みで、rdflib の読み手を実際に壊す（壊れるまで繰り返す）。製品のコードの名前は使わない
    （直す前のコードにも同じ検査を当てるため）。"""
    import importlib

    import rdflib.plugins.sparql.parser as rdflib_parser

    # まっさらな文法から始める（初めて読む文法ほど、同時の読みで確実に壊れる）
    importlib.reload(rdflib_parser)
    parseQuery = rdflib_parser.parseQuery

    probes = [
        "SELECT ?s (COUNT(?o) AS ?n) WHERE { ?s <http://e/p> ?o . FILTER(?o > 3) "
        "OPTIONAL { ?s ?q ?z } } GROUP BY ?s ORDER BY ?n LIMIT 1",
        "SELECT ?s ?n WHERE { GRAPH ?g { ?s ?p ?n } }",
        "SELECT * WHERE { ?s ?p ?o }",
        "CONSTRUCT { ?s ?p ?o } WHERE { ?s ?p ?o }",
        "DESCRIBE <http://e/x>",
    ]

    def raw(i: int) -> None:
        for k in range(300):
            with contextlib.suppress(BaseException):
                parseQuery(probes[(i + k) % len(probes)])

    def broken() -> bool:
        try:
            for q in probes:
                parseQuery(q)
        except Exception:
            return True
        return False

    # 運で壊す試みは、決まった秒数までだけ（CI の少ない CPU では壊れにくく、40 回まわすと 1 件が約 150 秒
    # かかった。壊れなくても下の手で必ず壊すので、検査の約束は変わらない）
    deadline = time.monotonic() + _LUCK_BUDGET_S
    while time.monotonic() < deadline:
        ts = [threading.Thread(target=raw, args=(i,)) for i in range(4)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        if broken():
            return
    # 運で壊れなかったときは、壊れた形を直に置く（skip にしない）
    _put_the_broken_shape(only_graph_forms=False)
    assert broken()


_DOORS = ("/outer/query", "/describe", "/api/sparql", "/mcp sparql_query")


@pytest.mark.parametrize("inline", [False, True], ids=["child", "inline"])
@pytest.mark.parametrize("door", _DOORS)
def test_each_public_door_still_answers_after_the_reader_is_hammered(
    door: str, inline: bool, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """（``inline``＝読みの子を使わず、プロセスの中で読む逃げ道。``child``＝既定で、親の読み手を壊しても子は無傷）
    読み手を壊しに行っても、公開データを読む 4 つの口（``/outer/query``・``/describe``・
    ``/api/sparql``・アプリ内 ``/mcp`` の読む道具）が、読めるはずの問いを断らない。
    口ごとに、壊した直後の最初の 1 本をその口で読む（直す前は 4 つとも断った）。"""
    import importlib

    pytest.importorskip("fastmcp")
    import rdflib.plugins.sparql.parser as rdflib_parser
    from fastapi.testclient import TestClient

    from asterism_api import outer_door as od
    from tests.test_local import _LOCAL_URL, _TEST_TOKEN
    from tests.test_outer_mcp_wiring import _LOOPBACK_PEER, EX, _app, _call

    monkeypatch.setattr(od._ReadGuard, "MIN_REBUILD_INTERVAL_S", 0.0, raising=False)
    monkeypatch.setenv("ASTERISM_EXPOSE_RAW_SPARQL", "1")
    q = "SELECT ?s ?n WHERE { GRAPH ?g { ?s ?p ?n } }"
    try:
        with TestClient(_app(tmp_path), base_url=_LOCAL_URL, client=_LOOPBACK_PEER) as c:
            if inline:  # 読みの子を使わず、プロセスの中（錠つき）で読む逃げ道
                monkeypatch.setattr(c.app.state.outer_door, "_readers", None)
            _break_the_reader()
            if door == "/outer/query":
                r = c.post("/outer/query", content=q, headers={"Content-Type": "application/sparql-query"})
                got = f"{r.status_code} {'public thing' in r.text}"
            elif door == "/describe":
                r = c.get("/describe", params={"iri": f"{EX}pub"}, headers={"Accept": "text/turtle"})
                got = f"{r.status_code} {'public thing' in r.text}"
            elif door == "/api/sparql":
                r = c.post("/api/sparql", json={"query": q}, headers={"X-Asterism-Token": _TEST_TOKEN})
                got = f"{r.status_code} {'public thing' in r.text}"
            else:
                got = f"200 {'public thing' in _call(c, 'sparql_query', {'query': q})}"
            health = c.get("/health").json().get("sparql_reader")
    finally:
        importlib.reload(rdflib_parser)  # 他の検査に壊れた読み手を残さない
    print("DOOR", door, got, health)
    assert got == "200 True"
    assert health in (("inline",) if inline else ("ok", "rebuilt"))


def test_a_second_break_right_after_a_rebuild_is_recovered_too(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """作り直した直後にもう一度壊しても（見張りの SELECT は読めるのに DESCRIBE だけ読めない壊れ）、
    ``/describe`` が断られない（直す前は 3 回中 3 回、502 で断った）。"""
    import importlib

    pytest.importorskip("fastmcp")
    import rdflib.plugins.sparql.parser as rdflib_parser

    from asterism_api import outer_door as od
    from tests.test_local import _LOCAL_URL
    from tests.test_outer_mcp_wiring import _LOOPBACK_PEER, EX, _app

    monkeypatch.setattr(od._ReadGuard, "MIN_REBUILD_INTERVAL_S", 0.0, raising=False)
    monkeypatch.setenv("ASTERISM_EXPOSE_RAW_SPARQL", "1")
    q = "SELECT ?s ?n WHERE { GRAPH ?g { ?s ?p ?n } }"
    try:
        with TestClient(_app(tmp_path), base_url=_LOCAL_URL, client=_LOOPBACK_PEER) as c:
            monkeypatch.setattr(c.app.state.outer_door, "_readers", None)  # プロセスの中の読み（錠つき）の検査
            _break_the_reader()
            r = c.post("/outer/query", content=q, headers={"Content-Type": "application/sparql-query"})
            assert r.status_code == 200 and "public thing" in r.text
            for _ in range(3):
                _break_the_reader_partially()
                r = c.get("/describe", params={"iri": f"{EX}pub"}, headers={"Accept": "text/turtle"})
                assert r.status_code == 200 and "public thing" in r.text, r.status_code
    finally:
        importlib.reload(rdflib_parser)


def _break_the_reader_partially() -> None:
    """集計つきの SELECT は読めるまま、DESCRIBE／CONSTRUCT だけ読めない壊れ方にする（作り直した直後は、
    文法のうち見張りの問いが通った所だけが温まっている。残りを同時に読むと、その部分だけ壊れる）。"""
    import importlib

    import rdflib.plugins.sparql.parser as rdflib_parser

    select = (
        "SELECT ?s (COUNT(?o) AS ?n) WHERE { ?s <http://e/p> ?o . FILTER(?o > 3) "
        "OPTIONAL { ?s ?q ?z } } GROUP BY ?s ORDER BY ?n LIMIT 1"
    )
    graph_forms = ["DESCRIBE <http://e/x>", "CONSTRUCT { ?s ?p ?o } WHERE { ?s ?p ?o }"]

    def ok(q: str) -> bool:
        try:
            rdflib_parser.parseQuery(q)
        except Exception:
            return False
        return True

    deadline = time.monotonic() + _LUCK_BUDGET_S
    while time.monotonic() < deadline:
        importlib.reload(rdflib_parser)
        rdflib_parser.parseQuery(select)  # 温めるのは SELECT だけ

        def raw(i: int) -> None:
            for k in range(60):
                with contextlib.suppress(BaseException):
                    rdflib_parser.parseQuery(graph_forms[(i + k) % 2])

        ts = [threading.Thread(target=raw, args=(i,)) for i in range(4)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        if ok(select) and not all(ok(q) for q in graph_forms):
            return
    # 運で作れなかったときは、壊れた形を直に置く（skip にしない）
    importlib.reload(rdflib_parser)
    rdflib_parser.parseQuery(select)
    _put_the_broken_shape(only_graph_forms=True)
    assert ok(select) and not all(ok(q) for q in graph_forms)
