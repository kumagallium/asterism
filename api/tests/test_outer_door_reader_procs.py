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

Q = [
    "SELECT * WHERE { ?s ?p ?o } LIMIT 5",
    "ASK { ?s a <http://e/x> }",
    "SELECT ?s (COUNT(?o) AS ?n) WHERE { ?s ?p ?o . FILTER(?o > 3) OPTIONAL {?s <http://e/a> ?z} } GROUP BY ?s ORDER BY ?n",
    "CONSTRUCT { ?s ?p ?o } WHERE { GRAPH ?g { ?s ?p ?o } }",
    "DESCRIBE <http://e/x>",
]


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

    def spy(args, **kw):  # noqa: ANN001, ANN202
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
    """本物の最悪の入力（約 2.5 秒）を、上限 0.4 秒で読む。子は止められ、新しい子が次の問いに答える。"""
    s = own_set(timeout_s=0.4)
    s.parse(Q[0])
    old = s.pids()[0]
    t0 = time.monotonic()
    with pytest.raises(ReadRefused) as ei:
        s.parse(_heavy(10))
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
    time.sleep(0.3)  # 読みの最中（約 1 秒かかる）
    os.kill(pid, signal.SIGKILL)
    th.join(30)
    assert out and out[0].kind == "select"  # type: ignore[attr-defined]
    assert s.restarts == 1 and s.pids() != [pid]


def test_a_broken_child_does_not_touch_the_next_queries_in_other_slots(own_set) -> None:
    """同じ集まりの別の子（次の問い）・別の集まりの子は、固まった子の影響を受けない。"""
    ext, inn = own_set(size=2, timeout_s=20.0), own_set(size=2, timeout_s=20.0)
    ext.parse(Q[0])
    inn.parse(Q[0])
    th = threading.Thread(target=lambda: ext.parse(_heavy(10)))  # 外の子 1 つを 2.5 秒ふさぐ
    th.start()
    time.sleep(0.2)
    for name, s in (("同じ集まりの別の子", ext), ("別の集まり", inn)):
        t0 = time.monotonic()
        assert s.parse(Q[2]).kind == "select"
        assert time.monotonic() - t0 < 0.5, name
    th.join(30)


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
    assert httpx  # noqa: S101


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
        time.sleep(0.3)
        print("busy", flush=True)
    if mode == "exit":
        sys.exit(0)
    time.sleep(120)
    """
)


def _start_parent(mode: str) -> tuple[subprocess.Popen[str], list[int]]:
    p = subprocess.Popen([sys.executable, "-c", _PARENT, mode], stdout=subprocess.PIPE, text=True)
    assert p.stdout is not None
    pids = json.loads(p.stdout.readline())
    assert len(pids) == 4 and all(_alive(x) for x in pids)
    if mode == "busy":
        assert p.stdout.readline().strip() == "busy"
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
