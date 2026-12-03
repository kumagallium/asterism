# ruff: noqa: E501, RUF001
"""公開データの問いの読みを、別のプロセス（子）へ出した作りの検査（ADR §14.1）。

* 子は素の値だけを返す・環境を受け取らない・壊す／固める／殺すと、その問いは読み直され、ほかの問いは影響を受けない
* 読みの上限の時間を超えたら子ごと止め、次の問いは新しい子で普通に返る
* 子を起こせないときは、プロセスの中の読みへ落ち、口は答え続け、``/health`` に ``inline`` が出る
* 親が終わると（通常・SIGKILL）子が残らない
* 並行の読み・起こし直しの最中の連打で、読めるはずの問いが断られない・502 が出ない
"""

from __future__ import annotations

import asyncio
import collections
import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from asterism_api import outer_door, sparql_readers
from asterism_api.outer_door import OuterDoor
from asterism_api.sparql_readers import (
    ReaderSet,
    ReaderSets,
    ReaderUnavailable,
    ReadRefused,
)
from tests.test_outer_door import VG
from tests.test_outer_door_limits import Q_HDR, _door_app, _heavy

# 時間・負荷で判定する検査（CI では並べずに単独で走らせる段に置く）
pytestmark = pytest.mark.timing

Q = [
    "SELECT * WHERE { ?s ?p ?o } LIMIT 5",
    "ASK { ?s a <http://e/x> }",
    "SELECT ?s (COUNT(?o) AS ?n) WHERE { ?s ?p ?o . FILTER(?o > 3) OPTIONAL {?s <http://e/a> ?z} } GROUP BY ?s ORDER BY ?n",
    "CONSTRUCT { ?s ?p ?o } WHERE { GRAPH ?g { ?s ?p ?o } }",
    "DESCRIBE <http://e/x>",
]


def _wait_until(cond, within_s: float = 10.0) -> None:
    """条件が成り立つまで待つ（上限つき）。``sleep`` の長さに頼らない。"""
    t0 = time.monotonic()
    while not cond():
        assert time.monotonic() - t0 < within_s, "条件が成り立たなかった"
        time.sleep(0.01)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # ゾンビ（親が wait していない終わった子）は居ないものとして数える
    st = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return not st.startswith("Z")  # ps が取れなかったとき（空）は、kill が通ったので居るとみなす


def _wait_gone(pids: list[int], within_s: float) -> float:
    t0 = time.monotonic()
    while time.monotonic() - t0 < within_s:
        if not any(_alive(p) for p in pids):
            return time.monotonic() - t0
        time.sleep(0.05)
    raise AssertionError(f"子が残っている: {[p for p in pids if _alive(p)]}")


@pytest.fixture
def own_set():
    made: list[ReaderSet] = []

    def make(size: int = 1, timeout_s: float = 10.0, **kw: object) -> ReaderSet:
        s = ReaderSet(size, timeout_s=timeout_s, **kw)  # type: ignore[arg-type]
        made.append(s)
        return s

    yield make
    for s in made:
        s.close()
    pids = [p for s in made for p in s.pids()]
    assert not pids


# ---------------------------------------------------------------------------
# 子が返す物・子に渡す物


def test_the_child_returns_plain_values_only(own_set) -> None:
    s = own_set()
    p = s.parse(f"SELECT * FROM <{VG}> FROM NAMED <{VG}> WHERE {{ ?s ?p ?o }}")
    assert (p.kind, p.service, p.default, p.named) == ("select", False, [VG], [VG])
    assert s.parse("CONSTRUCT { ?s ?p ?o } WHERE { ?s ?p ?o }").kind == "construct"
    assert s.parse("SELECT * WHERE { SERVICE <http://x/y> { ?s ?p ?o } }").service is True


def test_a_syntax_error_is_refused_without_restarting_the_child(own_set) -> None:
    s = own_set()
    s.parse(Q[0])
    pid = s.pids()[0]
    for bad in ("SELEC x", "INSERT DATA { <a:b> <a:b> <a:b> }", "SELECT * WHERE { ?s ?p ?o } ; SELECT 1"):
        with pytest.raises(ReadRefused) as ei:
            s.parse(bad)
        assert ei.value.reason == "syntax"
    assert s.pids() == [pid] and s.restarts == 0  # 構文の誤りは読み手の壊れではない
    assert s.state == "ok"


def test_the_child_gets_an_empty_environment(own_set, monkeypatch: pytest.MonkeyPatch) -> None:
    """アプリの秘密・ストアの在りか・鍵は、子の環境に無い（ps で子の環境を見る）。"""
    monkeypatch.setenv("ASTERISM_API_TOKEN", "SECRET-TOKEN-VALUE")
    monkeypatch.setenv("ASTERISM_OUTER_STORE_URL", "http://secret-store.invalid:7878")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret-value")
    s = own_set()
    s.parse(Q[0])
    pid = s.pids()[0]
    seen = subprocess.run(["ps", "eww", "-p", str(pid)], capture_output=True, text=True).stdout
    assert str(pid) in seen
    for word in ("SECRET-TOKEN-VALUE", "secret-store.invalid", "sk-secret-value", "ASTERISM_"):
        assert word not in seen, word
    # 起こし方の約束: 空の環境・-I・親と同じ Python
    calls: list[tuple[list[str], dict]] = []
    real = subprocess.Popen

    def spy(args, **kw):
        calls.append((args, kw))
        return real(args, **kw)

    monkeypatch.setattr(sparql_readers.subprocess, "Popen", spy)
    p = sparql_readers.spawn_child()
    try:
        assert calls[0][0][:2] == [sys.executable, "-I"]
        assert calls[0][1]["env"] == {} and calls[0][1]["stderr"] == subprocess.DEVNULL
    finally:
        p.kill()
        p.wait()


def test_the_child_does_not_import_the_app() -> None:
    """子は fastapi・httpx・アプリ本体を引き込まない（起動とメモリを小さく保つ）。"""
    code = (
        "import runpy,sys\n"
        "sys.argv=['x']\n"
        "import importlib.util as u\n"
        f"spec=u.spec_from_file_location('child', {sparql_readers.child_path()!r})\n"
        "m=u.module_from_spec(spec); spec.loader.exec_module(m)\n"
        "from rdflib.plugins.sparql.parser import parseQuery; parseQuery('ASK {}')\n"
        "bad=[n for n in ('fastapi','httpx','asterism_api','asterism') if n in sys.modules]\n"
        "print(bad)\n"
    )
    out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=60).stdout.strip()
    assert out == "[]", out


# ---------------------------------------------------------------------------
# 壊す・固める・殺す


FAKE_CHILD = textwrap.dedent(
    """
    import json, os, sys, time
    mode = sys.argv[1]
    flag = sys.argv[2] if len(sys.argv) > 2 else ""
    print(json.dumps({"ready": True}), flush=True)
    OK = {"ok": True, "kind": "select", "service": False, "d": [], "n": []}
    for line in sys.stdin:
        req = json.loads(line)
        if mode == "hang":
            time.sleep(60)
        elif mode == "die":
            os._exit(3)
        elif mode == "garbage":
            print("not json", flush=True)
        elif mode == "fault":
            print(json.dumps({"id": req["id"], "ok": False, "err": "fault"}), flush=True)
        elif mode == "fault_once":
            if not os.path.exists(flag):
                open(flag, "w").close()
                print(json.dumps({"id": req["id"], "ok": False, "err": "fault"}), flush=True)
            else:
                print(json.dumps({"id": req["id"], **OK}), flush=True)
        else:
            print(json.dumps({"id": req["id"], **OK}), flush=True)
    """
)


def _fake_spawn(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str, flag: str = "") -> None:
    script = tmp_path / "fake_child.py"
    script.write_text(FAKE_CHILD)

    def spawn() -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            [sys.executable, "-I", str(script), mode, flag],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={},
        )

    monkeypatch.setattr(sparql_readers, "spawn_child", spawn)


@pytest.mark.parametrize("mode", ["fault_once", "die", "garbage"])
def test_a_failing_child_is_replaced_and_the_query_is_read_again(
    mode: str, own_set, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flag = str(tmp_path / "flag")
    if mode == "fault_once":
        _fake_spawn(monkeypatch, tmp_path, mode, flag)
    else:
        # 1 つ目の子だけ壊れている。作り直した子（2 つ目）は普通に読む
        real_spawn = sparql_readers.spawn_child
        _fake_spawn(monkeypatch, tmp_path, mode)
        fake_spawn = sparql_readers.spawn_child
        made: list[int] = []

        def spawn() -> subprocess.Popen[bytes]:
            made.append(1)
            return fake_spawn() if len(made) == 1 else real_spawn()

        monkeypatch.setattr(sparql_readers, "spawn_child", spawn)
    s = own_set()
    first = s.parse(Q[0])
    assert first.kind == "select"
    assert s.restarts == 1  # 捨てて作り直した
    assert s.parse(Q[3]).kind in ("select", "construct")  # 次の問いも読める
    assert s.state in ("ok", "rebuilt")


def test_a_child_that_always_fails_is_refused_and_reported_as_broken(
    own_set, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_spawn = sparql_readers.spawn_child
    _fake_spawn(monkeypatch, tmp_path, "fault")
    s = own_set()
    with pytest.raises(ReadRefused) as ei:
        s.parse(Q[0])
    assert ei.value.reason == "fault"
    assert s.state == "broken"
    # 直ったら（新しい子が普通に読めたら）、次の読みで戻る
    monkeypatch.setattr(sparql_readers, "spawn_child", real_spawn)
    s.discard_children()
    assert s.parse(Q[0]).kind == "select"
    assert s.state == "rebuilt"  # 作り直して戻った


def test_a_frozen_child_is_stopped_at_the_limit_and_the_next_query_is_fine(
    own_set, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_spawn = sparql_readers.spawn_child
    _fake_spawn(monkeypatch, tmp_path, "hang")
    s = own_set(timeout_s=0.5)
    t0 = time.monotonic()
    with pytest.raises(ReadRefused) as ei:
        s.parse(Q[0])
    took = time.monotonic() - t0
    assert ei.value.reason == "timeout" and 0.4 < took < 3.0, took
    assert s.pids() == []  # 固まった子は止めた
    assert s.timeouts == 1
    monkeypatch.setattr(sparql_readers, "spawn_child", real_spawn)
    assert s.parse(Q[0]).kind == "select"  # 次の問いは新しい子で普通に返る
    assert s.state == "ok"  # 読みの打ち切りは「壊れ」ではない


def test_a_query_over_the_time_limit_kills_the_child_and_a_new_one_answers(own_set) -> None:
    """本物の最悪の入力（約 1 秒・字句の段を通る）を、上限 0.4 秒で読む。子は止められ、新しい子が次の問いに答える。"""
    s = own_set(timeout_s=0.4)
    s.parse(Q[0])
    old = s.pids()[0]
    t0 = time.monotonic()
    with pytest.raises(ReadRefused) as ei:
        s.parse(_heavy(9))
    assert ei.value.reason == "timeout" and time.monotonic() - t0 < 2.0
    _wait_gone([old], 3.0)
    t1 = time.monotonic()
    assert s.parse(Q[1]).kind == "ask"
    new = s.pids()[0]
    assert new != old
    assert time.monotonic() - t1 < 3.0


def test_a_child_killed_from_outside_is_replaced(own_set) -> None:
    s = own_set()
    s.parse(Q[0])
    os.kill(s.pids()[0], signal.SIGKILL)  # 待機中に殺される
    assert s.parse(Q[1]).kind == "ask"


def test_a_child_killed_in_the_middle_of_a_read_is_read_again(own_set) -> None:
    s = own_set(timeout_s=20.0)
    s.parse(Q[0])
    pid = s.pids()[0]
    out: list[object] = []
    th = threading.Thread(target=lambda: out.append(s.parse(_heavy(9))))
    th.start()
    _wait_until(lambda: s._idle.qsize() == 0)  # 子が読みに使われている（約 1 秒かかる）
    os.kill(pid, signal.SIGKILL)
    th.join(30)
    assert out and out[0].kind == "select"  # type: ignore[attr-defined]
    assert s.restarts == 1 and s.pids() != [pid]


def test_a_broken_child_does_not_touch_the_next_queries_in_other_slots(own_set) -> None:
    """同じ集まりの別の子（次の問い）・別の集まりの子は、固まった子の影響を受けない。"""
    ext, inn = own_set(size=2, timeout_s=20.0), own_set(size=2, timeout_s=20.0)
    for warm in (ext, inn):
        for _ in range(warm.size):  # 空き待ちは先入れ先出しなので、続けて読めば全部の子が起きる（起動を測りに入れない）
            warm.parse(Q[0])
    assert len(ext.pids()) == 2 and len(inn.pids()) == 2
    heavy_s: list[float] = []

    def _heavy_read() -> None:
        t = time.monotonic()
        ext.parse(_heavy(10))
        heavy_s.append(time.monotonic() - t)

    th = threading.Thread(target=_heavy_read)  # 外の子 1 つを（約 2.5 秒）ふさぐ
    th.start()
    _wait_until(lambda: ext._idle.qsize() == 1)  # 外の子の 1 つが読みに使われている
    waits: dict[str, float] = {}
    for name, s in (("同じ集まりの別の子", ext), ("別の集まり", inn)):
        t0 = time.monotonic()
        assert s.parse(Q[2]).kind == "select"
        waits[name] = time.monotonic() - t0
    th.join(30)
    # 固定の秒数でなく、ふさいだ重い読み自身の長さとの比で見る（ふさがれた子を待てば、その長さ近く待たされる）
    assert all(w < 0.2 * heavy_s[0] for w in waits.values()), (waits, heavy_s)


# ---------------------------------------------------------------------------
# 起こせない → プロセスの中の読みへ落ちる


def test_when_the_child_cannot_start_the_set_says_unavailable(
    own_set, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_spawn = sparql_readers.spawn_child

    def boom() -> subprocess.Popen[bytes]:
        raise OSError("cannot spawn")

    monkeypatch.setattr(sparql_readers, "spawn_child", boom)
    s = own_set()
    for _ in range(sparql_readers.START_FAILURES_BEFORE_INLINE):
        assert s.state in ("ok", "rebuilt")
        with pytest.raises(ReaderUnavailable):
            s.parse(Q[0])
    assert s.state == "inline"
    # 落ちている間は、起こしに行かない（間隔が過ぎるまで）
    called: list[int] = []
    monkeypatch.setattr(sparql_readers, "spawn_child", lambda: called.append(1) or boom())
    with pytest.raises(ReaderUnavailable):
        s.parse(Q[0])
    assert called == []
    # 間隔が過ぎて、起こせるようになったら戻る
    monkeypatch.setattr(sparql_readers, "spawn_child", real_spawn)
    s._retry_at = 0.0
    assert s.parse(Q[0]).kind == "select"
    assert s.state == "ok"


def test_a_child_that_never_says_ready_counts_as_a_failed_start(
    own_set, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = tmp_path / "mute.py"
    script.write_text("import time\ntime.sleep(60)\n")
    monkeypatch.setattr(
        sparql_readers,
        "spawn_child",
        lambda: subprocess.Popen(
            [sys.executable, "-I", str(script)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env={}
        ),
    )
    s = own_set(startup_timeout_s=0.5)
    t0 = time.monotonic()
    with pytest.raises(ReaderUnavailable):
        s.parse(Q[0])
    assert time.monotonic() - t0 < 5 and s.pids() == []


@pytest.mark.parametrize("door", ["/outer/query", "/api/sparql"])
def test_the_door_keeps_answering_inline_and_health_says_so(
    door: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom() -> subprocess.Popen[bytes]:
        raise OSError("cannot spawn")

    monkeypatch.setattr(sparql_readers, "spawn_child", boom)
    mine = ReaderSets(ReaderSet(2, timeout_s=5.0, name="e"), ReaderSet(2, timeout_s=5.0, name="i"))
    monkeypatch.setattr(outer_door, "_make_readers", lambda settings: (mine, True))

    async def go() -> None:
        app, sent, ac = _door_app()
        try:
            for _ in range(5):
                if door == "/outer/query":
                    r = await ac.post(door, content="SELECT * WHERE { ?s ?p ?o } LIMIT 1", headers=Q_HDR)
                else:
                    r = await ac.post(door, json={"query": "SELECT * WHERE { ?s ?p ?o } LIMIT 1"})
                assert r.status_code == 200, r.text[:200]
            assert len(sent) == 5
            assert outer_door.reader_state() == "inline"
            # 読めない問いは、落ちた先でも断る
            r = await ac.post("/outer/query", content="SELEC x", headers=Q_HDR)
            assert r.status_code == 400 and r.json()["detail"]["code"] == "outer_door.unreadable_query"
            assert len(sent) == 5
        finally:
            await ac.aclose()
            await app.state.outer_door.aclose()

    with caplog.at_level("WARNING", logger="asterism_api.sparql_readers"):
        asyncio.run(go())
    assert any("プロセスの中の読みに切り替え" in r.message for r in caplog.records)
    assert outer_door.reader_state() == "ok"  # 戸口を閉じたら、語も戻る


def test_the_setting_that_turns_the_child_off_reads_in_the_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ASTERISM_OUTER_DOOR_PARSE_IN_PROCESS", "1")
    st = outer_door.DoorSettings.from_env(None)
    assert st.parse_in_process is True
    door = OuterDoor(st)
    try:
        assert door.reader_state() == "inline" and outer_door.reader_state() == "inline"
        assert door._read("ASK {}", False).kind == "ask"
    finally:
        asyncio.run(door.aclose())
    assert outer_door.reader_state() == "ok"
    st = outer_door.DoorSettings.from_env(None, {"ASTERISM_OUTER_DOOR_PARSE_TIMEOUT_S": "7"})
    assert st.parse_timeout_s == 7.0 and st.parse_in_process is False


# ---------------------------------------------------------------------------
# 並行の読み・起こし直しの連打


def test_concurrent_reads_from_cold_start_are_never_refused() -> None:
    """起動直後（子も文法も冷えている）から、スレッド 8 本で外と中を混ぜて 4,000 回読んで、1 回も断られない。"""
    sets = ReaderSets(ReaderSet(2, timeout_s=20.0, name="e"), ReaderSet(2, timeout_s=20.0, name="i"))
    errs: collections.Counter[str] = collections.Counter()

    def w(i: int) -> None:
        for k in range(500):
            try:
                p = sets.of(bool((i + k) % 2)).parse(Q[(i + k) % len(Q)])
                assert p.kind
            except BaseException as e:
                errs[type(e).__name__ + ":" + str(getattr(e, "reason", ""))] += 1

    try:
        ts = [threading.Thread(target=w, args=(i,)) for i in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        assert dict(errs) == {}
        assert sets.state() == "ok"
    finally:
        sets.close()


def test_hammering_the_app_while_children_are_killed_gives_no_502(monkeypatch: pytest.MonkeyPatch) -> None:
    """アプリで、子を 25 回以上殺しながら並行で連打する。502 は 0 件・答えが返らないのも 0 件。
    殺された問いは読み直される（同じ問いの 2 回の読みが両方殺された場合だけ、400 で断る）。"""
    import httpx

    mine = ReaderSets(ReaderSet(2, timeout_s=20.0, name="e"), ReaderSet(2, timeout_s=20.0, name="i"))
    monkeypatch.setattr(outer_door, "_make_readers", lambda settings: (mine, True))
    codes: collections.Counter[int] = collections.Counter()
    kills = [0]
    stop = threading.Event()

    async def go() -> None:
        app, _sent, ac = _door_app()
        door: OuterDoor = app.state.outer_door

        def killer() -> None:
            while not stop.is_set():
                pids = mine.external.pids() + mine.internal.pids()
                if pids:
                    try:
                        os.kill(pids[kills[0] % len(pids)], signal.SIGKILL)
                        kills[0] += 1
                    except ProcessLookupError:
                        pass
                time.sleep(0.2)  # 起動（約 0.15 秒）の最中に殺し続けると、起こせない失敗が続いて落ち先へ行く（別の検査）

        th = threading.Thread(target=killer)
        th.start()
        try:

            async def hammer(i: int) -> None:
                k = 0
                while kills[0] < 30 and k < 3000:  # 30 回殺すまで連打する
                    k += 1
                    q = Q[(i + k) % 3]  # 上流の見せかけは JSON だけ返す。SELECT/ASK だけを送る
                    if (i + k) % 2:
                        r = await ac.post("/outer/query", content=q, headers=Q_HDR)
                    else:
                        r = await ac.post("/api/sparql", json={"query": q})
                    codes[r.status_code] += 1

            await asyncio.gather(*[hammer(i) for i in range(6)])
        finally:
            stop.set()
            th.join()
            await ac.aclose()
            await door.aclose()

    try:
        asyncio.run(go())
    finally:
        mine.close()
    assert kills[0] >= 25, kills
    assert not [c for c in codes if c >= 500], codes
    assert codes[200] >= 0.95 * sum(codes.values()), codes
    assert httpx


# ---------------------------------------------------------------------------
# 親が終わったら子も終わる


_PARENT = textwrap.dedent(
    """
    import json, sys, time
    from asterism_api.sparql_readers import ReaderSet, ReaderSets
    sets = ReaderSets(ReaderSet(2, timeout_s=30.0), ReaderSet(2, timeout_s=30.0))
    for s in (sets.external, sets.internal):
        for _ in range(2):  # 子を 2 つとも起こす（小さい読みは、空いている子を使う）
            import threading
            ts = [threading.Thread(target=lambda: s.parse("SELECT * WHERE { ?s ?p ?o }")) for _ in range(4)]
            [t.start() for t in ts]; [t.join() for t in ts]
    print(json.dumps(sets.external.pids() + sets.internal.pids()), flush=True)
    mode = sys.argv[1]
    if mode == "busy":  # 子が重い読みの最中に、親が殺される
        e = "?o"
        for i in range(11):
            e = f"IF(?o={i},{e},{e})"
        q = f"SELECT * WHERE {{ ?s ?p ?o BIND({e} AS ?x) }}"
        threading.Thread(target=lambda: sets.internal.parse(q), daemon=True).start()
        t0 = time.monotonic()
        while sets.internal._idle.qsize() > 1:  # 重い読みが子を使い始めるまで待つ
            assert time.monotonic() - t0 < 10
            time.sleep(0.01)
        print("busy", flush=True)
    sys.stdin.readline()  # 検査からの合図（子が生きている事を確かめてから届く）
    if mode == "exit":
        sys.exit(0)
    time.sleep(120)
    """
)


def _start_parent(mode: str) -> tuple[subprocess.Popen[str], list[int]]:
    p = subprocess.Popen([sys.executable, "-c", _PARENT, mode], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert p.stdout is not None
    pids = json.loads(p.stdout.readline())
    assert len(pids) == 4 and all(_alive(x) for x in pids)
    if mode == "busy":
        assert p.stdout.readline().strip() == "busy"
    assert p.stdin is not None
    p.stdin.write("go\n")  # 生きている事を確かめたあとで、親に次へ進ませる
    p.stdin.flush()
    return p, pids


def test_children_end_when_the_parent_exits_normally() -> None:
    p, pids = _start_parent("exit")
    p.wait(30)
    _wait_gone(pids, 5.0)


@pytest.mark.parametrize("mode", ["idle", "busy"])
def test_children_end_when_the_parent_is_killed_with_sigkill(mode: str) -> None:
    """SIGKILL（終わりの処理が走らない）でも子が残らない。標準入力が閉じて終わる。重い読みの最中でも、
    親の PID の見張り（0.5 秒おき）で終わる。"""
    p, pids = _start_parent(mode)
    t0 = time.monotonic()
    p.kill()
    p.wait(10)
    gone = _wait_gone(pids, 5.0)
    print(f"SIGKILL {mode}: 子が全部消えるまで {gone:.2f} 秒")
    assert time.monotonic() - t0 < 4.0


# ---------------------------------------------------------------------------
# 偽の子: 返事の形・番号・嘘（親は子の返事を、そのまま信じない）

#: 本物の子の ``handle`` を借りて、返事だけを加工する偽の子
FAKE_LIAR = textwrap.dedent(
    """
    import importlib.util, json, sys
    mode, child = sys.argv[1], sys.argv[2]
    spec = importlib.util.spec_from_file_location("real_child", child)
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    out = sys.stdout
    def send(o):
        out.write((o if isinstance(o, str) else json.dumps(o)) + "\\n"); out.flush()
    send({"ready": True})
    for line in sys.stdin:
        req = json.loads(line)
        rep = m.handle(req)
        if mode == "late":  # 1 つ遅れ（前の番号）で返す
            rep["id"] = req["id"] - 1
        elif mode == "noid":
            rep.pop("id")
        elif mode == "extra":  # 余計な行を先に出す
            send({"id": req["id"] + 1000, "ok": True})
        elif mode == "nokey_service":
            rep.pop("service", None)
        elif mode == "str_service":
            rep["service"] = "no"
        elif mode == "int_service":
            rep["service"] = 0
        elif mode == "str_d":
            rep["d"] = "x"
        elif mode == "num_in_d":
            rep["d"] = [1]
        elif mode == "bad_kind":
            rep["kind"] = "update"
        elif mode == "list_kind":  # 集合に引けない型（例外にせず、形の崩れとして捨てる）
            rep["kind"] = ["select"]
        elif mode == "dict_kind":
            rep["kind"] = {"select": 1}
        elif mode == "float_id":  # 1.0 == 1 だが、番号ではない
            rep["id"] = float(req["id"])
        elif mode == "bool_id":
            rep["id"] = True
        elif mode == "list_err":
            rep = {"id": req["id"], "ok": False, "err": ["syntax"]}
        elif mode == "huge_line":  # 上限を超える 1 行（親のメモリを食わせない）
            rep["d"] = ["x" * 2_000_000]
        elif mode == "extra_key":
            rep["secret"] = "x"
        elif mode == "lie_service":
            rep["service"] = True
        elif mode == "lie_kind":
            rep["kind"] = "ask"
        elif mode == "lie_d":
            rep["d"] = []
        elif mode == "lie_n":
            rep["n"] = ["https://evil.example/g"]
        send(rep)
    """
)

_BAD_FORM = [
    "late", "noid", "extra", "nokey_service", "str_service", "int_service", "str_d", "num_in_d", "bad_kind", "extra_key",
    "list_kind", "dict_kind", "float_id", "bool_id", "list_err", "huge_line",
]
_LIES = ["lie_service", "lie_kind", "lie_d", "lie_n"]


def _liar_spawn(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str, *, only_first: bool) -> None:
    script = tmp_path / "liar.py"
    script.write_text(FAKE_LIAR)
    real = sparql_readers.spawn_child
    made: list[int] = []

    def fake() -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            [sys.executable, "-I", str(script), mode, sparql_readers.child_path()],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={},
        )

    def spawn() -> subprocess.Popen[bytes]:
        made.append(1)
        return fake() if (len(made) == 1 or not only_first) else real()

    monkeypatch.setattr(sparql_readers, "spawn_child", spawn)


@pytest.mark.parametrize("mode", _BAD_FORM)
def test_a_malformed_reply_is_dropped_the_child_is_replaced_and_the_query_read_again(
    mode: str, own_set, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _liar_spawn(monkeypatch, tmp_path, mode, only_first=True)
    s = own_set()
    q = f"SELECT * FROM <{VG}> FROM NAMED <{VG}> WHERE {{ ?s ?p ?o }}"
    p = s.parse(q)
    assert (p.kind, p.service, p.default, p.named) == ("select", False, [VG], [VG])
    assert s.restarts == 1, mode  # 壊れた返事を捨て、子を作り直して 1 回だけ読み直した


@pytest.mark.parametrize("mode", ["late", "nokey_service", "str_service"])
def test_a_child_that_keeps_answering_malformed_is_refused(
    mode: str, own_set, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _liar_spawn(monkeypatch, tmp_path, mode, only_first=False)
    s = own_set()
    with pytest.raises(ReadRefused) as ei:
        s.parse("SELECT * WHERE { ?s ?p ?o }")
    assert ei.value.reason == "fault" and s.restarts == 2


@pytest.mark.parametrize("mode", _LIES)
def test_the_door_does_not_trust_a_wellformed_lie_from_the_child(
    mode: str, own_set, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """字句の段は通る問いに、子が嘘（SERVICE あり・種類違い・範囲が違う）を返しても、親が自分の字句分けの結果
    （種類・足した FROM／FROM NAMED・SERVICE 無し）と突き合わせて断る。送る文は作らない。"""
    _liar_spawn(monkeypatch, tmp_path, mode, only_first=False)
    s = own_set()
    q = "SELECT * WHERE { ?s ?p ?o }"
    shape = outer_door.inspect_query(q)  # 字句の段は通る
    with pytest.raises(outer_door.DoorError) as ei:
        outer_door.apply_scope(q, shape, [VG], [VG], False, s.parse)
    assert ei.value.code == "outer_door.scope_failed", mode
    assert s.restarts == 0  # 形は正しい嘘なので、読み直さない（断るだけ）


# ---------------------------------------------------------------------------
# 製品の _make_readers（検査の速さのための差し替えをしない）


def _product(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.conftest import PRODUCT_MAKE_READERS

    monkeypatch.setattr(outer_door, "_make_readers", PRODUCT_MAKE_READERS)


def test_the_product_readers_are_two_separate_sets_with_the_configured_sizes_and_limits() -> None:
    from tests.conftest import PRODUCT_MAKE_READERS

    st = outer_door.DoorSettings(
        outer_url=None, parse_workers=3, parse_workers_internal=1, parse_timeout_s=7.0, parse_timeout_internal_s=9.0
    )
    sets, owns = PRODUCT_MAKE_READERS(st)
    try:
        assert owns is True and sets.external is not sets.internal
        assert (sets.external.size, sets.internal.size) == (3, 1)
        assert (sets.external.nice, sets.internal.nice) == (outer_door.EXTERNAL_CHILD_NICE, 0)
        assert (sets.external.timeout_s, sets.internal.timeout_s) == (7.0, 9.0)
        # 既定は外 2・中 2・20 秒／30 秒
        d, _ = PRODUCT_MAKE_READERS(outer_door.DoorSettings(outer_url=None))
        assert (d.external.size, d.internal.size, d.external.timeout_s, d.internal.timeout_s) == (
            outer_door.DEFAULT_PARSE_WORKERS, 2, 20.0, 30.0)
        for _ in range(3):
            sets.external.parse(Q[0])
        sets.internal.parse(Q[0])
        ext, inn = set(sets.external.pids()), set(sets.internal.pids())
        assert ext and inn and not (ext & inn)  # 子の PID の集合が交わらない
        if sys.platform != "win32":  # 外の子だけ優先度が下がっている
            def nice_of(pid: int) -> int:
                return int(subprocess.run(["ps", "-o", "nice=", "-p", str(pid)], capture_output=True, text=True).stdout)

            mine = os.nice(0)  # 親の優先度（子はこれを引き継ぐ）
            assert {nice_of(x) for x in ext} == {mine + outer_door.EXTERNAL_CHILD_NICE}
            assert {nice_of(x) for x in inn} == {mine}
    finally:
        sets.close()
    assert not sets.external.pids() and not sets.internal.pids()


def test_with_the_product_readers_an_external_flood_does_not_make_internal_callers_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """差し替えなしの製品の組みで、外の重い問いを枠いっぱいに投げている間、中の呼び手が 0.5 秒未満で返る。
    外と中で集まりを共有する変異は、この検査で落ちる。"""
    from asterism.store_outer import OuterStore

    from asterism_api.outer_door import DoorTransport

    _product(monkeypatch)

    async def go() -> tuple[float, float]:
        app, _sent, ac = _door_app()
        door: OuterDoor = app.state.outer_door
        assert door._owns_readers and door._readers is not None
        inner = OuterStore.over(DoorTransport(door))
        try:
            await inner.sparql_select("SELECT ?s WHERE { ?s ?p ?o } LIMIT 1")  # 中の子を起こす
            heavy = _heavy(9)
            t0 = time.perf_counter()
            await ac.post("/outer/query", content=heavy, headers=Q_HDR)
            one = time.perf_counter() - t0
            flood = [asyncio.create_task(ac.post("/outer/query", content=heavy, headers=Q_HDR)) for _ in range(10)]
            t0 = time.monotonic()
            while door._readers.external._idle.qsize() > 0:  # type: ignore[union-attr]  外の子が全部読みに使われるまで
                assert time.monotonic() - t0 < 10
                await asyncio.sleep(0.01)
            worst = 0.0
            for _ in range(5):
                t0 = time.perf_counter()
                await inner.sparql_select("SELECT ?s WHERE { ?s ?p ?o } LIMIT 1")
                worst = max(worst, time.perf_counter() - t0)
            assert not all(t.done() for t in flood)
            await asyncio.gather(*flood)
            return worst, one
        finally:
            await inner.aclose()
            await ac.aclose()
            await door.aclose()

    worst, one = asyncio.run(go())
    assert worst < 0.5 * max(1.0, one / 1.3), (worst, one)  # 機械が遅いときは、外の読み 1 本の長さの比で伸ばす


def test_with_the_product_readers_a_read_over_the_limit_is_refused_and_the_next_query_is_fine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """字句の段を通る最悪の問い（6 KB・約 1 秒）を、短くした上限（0.3 秒）で読ませる。子まで届き、止められ、次の問いは
    新しい子で返る。"""
    _product(monkeypatch)

    async def go() -> None:
        app, sent, ac = _door_app(parse_timeout_s=0.3, parse_workers=1)
        door: OuterDoor = app.state.outer_door
        try:
            r = await ac.post("/outer/query", content="ASK {}", headers=Q_HDR)
            assert r.status_code == 200
            before = set(door._readers.external.pids())  # type: ignore[union-attr]
            n = len(sent)
            r = await ac.post("/outer/query", content=_heavy(9), headers=Q_HDR)
            assert r.status_code == 400 and r.json()["detail"]["code"] == "outer_door.unreadable_query"
            assert len(sent) == n  # 上流へは送らない
            _wait_gone(list(before), 3.0)
            r = await ac.post("/outer/query", content="ASK {}", headers=Q_HDR)
            assert r.status_code == 200
            assert set(door._readers.external.pids()).isdisjoint(before)  # type: ignore[union-attr]
        finally:
            await ac.aclose()
            await door.aclose()

    asyncio.run(go())


def test_an_over_long_reply_line_is_not_buffered_whole() -> None:
    """子の返事 1 行が上限を超えたら、全部を溜めずに「応答の崩れ」として渡す（親のメモリを食わせない）。"""
    import io
    import queue as _queue

    class _P:
        stdout = io.BytesIO(b"x" * (sparql_readers.MAX_REPLY_BYTES + 10) + b"\n" + b'{"id": 1}\n')

    lines: _queue.Queue[bytes | None] = _queue.Queue()
    sparql_readers._pump(_P(), lines)  # type: ignore[arg-type]
    got = []
    while True:
        item = lines.get_nowait()
        got.append(item)
        if item is None:
            break
    # 長い行は空の行（JSON として読めない）に置き換わり、そこで読むのをやめる（後ろの行も渡さない）
    assert got == [b"\n", None]
    assert all(len(x) <= sparql_readers.MAX_REPLY_BYTES for x in got if x)
