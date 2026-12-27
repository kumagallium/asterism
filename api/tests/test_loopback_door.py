# ruff: noqa: E501
"""loopback の子の口の合言葉（``asterism.loopback_auth``）を、起こす側と口の側の両方で固定する。

本物の Oxigraph・本物の子プロセスは使わない（子は偽物・口は ASGI のまま叩く）。どの環境でも
1 件も飛ばされない。本物の組みで口が閉じる事は ``test_loopback_door_real.py``。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from asterism import loopback_auth

from asterism_api import local, pdf_runtime
from asterism_api.pdf_runtime import PACKAGE_DIR, PdfRuntime

ROOT = Path(__file__).resolve().parents[2]
REQUIREMENTS = PACKAGE_DIR / "requirements-macos-arm64.txt"


@pytest.fixture(autouse=True)
def _empty_token_table(monkeypatch: pytest.MonkeyPatch) -> None:
    """合言葉の表は、検査ごとに空から始める（ほかの検査の登録を持ち込まない・残さない）。"""
    monkeypatch.setattr(loopback_auth, "_TOKENS", {})


def _door(monkeypatch: pytest.MonkeyPatch, state: str) -> list[str]:
    """口の確かめ（``door_state``）を差し替える。確かめに来た URL を返り値の一覧に残す。"""
    asked: list[str] = []

    def fake(url: str, **_: object) -> str:
        asked.append(url)
        return state

    monkeypatch.setattr(loopback_auth, "door_state", fake)
    return asked


class _Child:
    """偽の子プロセス（起動の引数と環境を控える）。"""

    pid = 4242

    def __init__(self, argv: list[str] | None = None, env: dict[str, str] | None = None) -> None:
        self.argv = argv or []
        self.env = env or {}
        self.terminated = False

    def poll(self) -> int | None:
        return -15 if self.terminated else None

    def terminate(self) -> None:
        self.terminated = True

    kill = terminate

    def wait(self, timeout: float | None = None) -> int:
        return 0


def _fake_popen(monkeypatch: pytest.MonkeyPatch) -> list[_Child]:
    made: list[_Child] = []

    def popen(argv: list[str], **kw: Any) -> _Child:
        made.append(_Child(list(argv), dict(kw["env"])))
        return made[-1]

    monkeypatch.setattr(local.subprocess, "Popen", popen)
    return made


# -- 方針 -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({}, "warn"),
        ({"ASTERISM_OUTER_NET_POLICY": "require"}, "require"),
        ({"ASTERISM_OUTER_NET_POLICY": "warn"}, "warn"),
        ({"ASTERISM_OUTER_NET_POLICY": "  REQUIRE  "}, "require"),
        ({"ASTERISM_OUTER_NET_POLICY": " Warn "}, "warn"),
        ({"ASTERISM_OUTER_NET_POLICY": "strict"}, "require"),  # 読めない値は閉じる側
        ({"ASTERISM_OUTER_NET_POLICY": ""}, "warn"),  # 空は明示なしと同じ
        ({"ASTERISM_OUTER_NET_POLICY": "   "}, "warn"),
    ],
)
def test_door_policy_follows_only_an_explicit_value(environ: dict[str, str], expected: str) -> None:
    assert local.resolve_door_policy(environ) == expected


def test_outer_binary_alone_requires_the_net_check_but_not_the_door() -> None:
    """外側用バイナリだけを渡した開発の形: 外への道の確かめは require、口の確かめは warn。"""
    environ = {"ASTERISM_OXIGRAPH_OUTER_BIN": "/x/oxigraph-outer"}
    assert local.resolve_outer_net_policy(environ) == "require"
    assert local.resolve_door_policy(environ) == "warn"


# -- 口の確かめ -------------------------------------------------------------------------------

_URL = "http://127.0.0.1:1"  # door_state は差し替えるので、つながない


@pytest.mark.parametrize("policy", ["require", "warn"])
@pytest.mark.parametrize("check", [local.child_door_ok, local.store_door_ok])
def test_a_closed_door_passes_quietly(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, policy: str, check: Any
) -> None:
    asked = _door(monkeypatch, loopback_auth.DOOR_CLOSED)
    with caplog.at_level(logging.DEBUG, logger=local.logger.name):
        assert check(_URL, policy, "inner-store") is True
    assert asked == [_URL]
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize("state", [loopback_auth.DOOR_OPEN, loopback_auth.DOOR_UNKNOWN])
@pytest.mark.parametrize(
    ("policy", "ok", "level"),
    [("require", False, logging.ERROR), ("warn", True, logging.WARNING)],
)
@pytest.mark.parametrize("check", [local.child_door_ok, local.store_door_ok])
def test_a_door_that_is_not_closed_depends_on_the_policy(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    state: str,
    policy: str,
    ok: bool,
    level: int,
    check: Any,
) -> None:
    _door(monkeypatch, state)
    with caplog.at_level(logging.DEBUG, logger=local.logger.name):
        assert check(_URL, policy, "inner-store") is ok
    loud = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert [r.levelno for r in loud] == [level]
    assert "inner-store" in loud[0].getMessage()
    if check is local.store_door_ok:  # Oxigraph 向けの案内が付く
        assert "ASTERISM_OXIGRAPH_BIN" in loud[0].getMessage()


# -- Oxigraph の子 ----------------------------------------------------------------------------


def test_spawn_oxigraph_hands_the_token_through_env_not_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _fake_popen(monkeypatch)
    token = loopback_auth.new_token()
    local.spawn_oxigraph("/bin/oxigraph", tmp_path / "s", tmp_path / "o.log", 1234, access_token=token)
    assert made[0].env[loopback_auth.OXIGRAPH_TOKEN_ENV] == token
    assert not any(token in a for a in made[0].argv)


def test_spawn_oxigraph_without_a_token_drops_inherited_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in loopback_auth.TOKEN_ENVS:
        monkeypatch.setenv(name, loopback_auth.new_token())
    made = _fake_popen(monkeypatch)
    local.spawn_oxigraph("/bin/oxigraph", tmp_path / "s", tmp_path / "o.log", 1234)
    assert not (set(made[0].env) & loopback_auth.TOKEN_ENVS)


def _outer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, state: str, ready: bool = True
) -> list[_Child]:
    made = _fake_popen(monkeypatch)
    monkeypatch.setattr(local, "wait_oxigraph_ready", lambda *_a, **_k: ready)
    _door(monkeypatch, state)
    return made


@pytest.mark.parametrize(
    ("state", "policy"),
    [(loopback_auth.DOOR_CLOSED, "require"), (loopback_auth.DOOR_OPEN, "warn")],
)
def test_outer_child_is_used_and_its_token_is_registered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, policy: str
) -> None:
    made = _outer(tmp_path, monkeypatch, state=state)
    port = local._free_port()
    url, child = local.spawn_outer_store("/bin/oxigraph", tmp_path, port=port, door_policy=policy)
    assert url == f"http://127.0.0.1:{port}" and child is made[0]
    token = loopback_auth.token_for(url)
    assert token is not None and len(token) >= loopback_auth.MIN_TOKEN_LEN
    assert token == made[0].env[loopback_auth.OXIGRAPH_TOKEN_ENV]


@pytest.mark.parametrize(
    ("state", "ready"),
    [(loopback_auth.DOOR_OPEN, True), (loopback_auth.DOOR_CLOSED, False)],
)
def test_outer_child_that_cannot_be_used_is_stopped_and_forgotten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, ready: bool
) -> None:
    made = _outer(tmp_path, monkeypatch, state=state, ready=ready)
    port = local._free_port()
    result = local.spawn_outer_store("/bin/oxigraph", tmp_path, port=port, door_policy="require")
    assert result == (None, None)
    assert made[0].terminated
    assert loopback_auth.token_for(f"http://127.0.0.1:{port}") is None


def test_restarting_the_outer_child_makes_a_new_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _outer(tmp_path, monkeypatch, state=loopback_auth.DOOR_CLOSED)
    port = local._free_port()
    tokens = []
    for _ in range(2):
        url, _child = local.spawn_outer_store("/bin/oxigraph", tmp_path, port=port)
        assert url is not None
        tokens.append(loopback_auth.token_for(url))
    assert tokens[0] != tokens[1]
    assert tokens[1] == made[1].env[loopback_auth.OXIGRAPH_TOKEN_ENV]


# -- 外側の見張り（起こし直し） ---------------------------------------------------------------


def _gone() -> _Child:
    child = _Child()
    child.terminated = True  # poll() が値を返す＝終わっている
    child.returncode = -15  # type: ignore[attr-defined]
    return child


def _watch(tmp_path: Path, policy: str) -> tuple[local.OuterSupervisor, str]:
    url = f"http://127.0.0.1:{local._free_port()}"
    loopback_auth.register(url, loopback_auth.new_token())  # 終わった子の合言葉が、表に残っている
    sup = local.OuterSupervisor(
        "/bin/oxigraph", tmp_path, url, _gone(), interval_s=0.01, door_policy=policy  # type: ignore[arg-type]
    )
    return sup, url


def _until(what: Any, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if what():
            return True
        time.sleep(0.01)
    return False


def test_supervisor_stops_restarting_a_store_that_answers_without_the_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """製品の形: 合言葉なしの要求に答える物は、1 度止めたら、もう起こさない（外側なしで続ける）。"""
    made = _outer(tmp_path, monkeypatch, state=loopback_auth.DOOR_OPEN)
    sup, url = _watch(tmp_path, "require")
    sup.start()
    try:
        sup._thread.join(5)
        assert not sup._thread.is_alive()  # 見張りは自分で終わる
        time.sleep(0.1)
        assert len(made) == 1 and made[0].terminated  # 起こしたのは 1 回だけ。それも止めた
        assert loopback_auth.token_for(url) is None
    finally:
        sup.stop()


def test_supervisor_keeps_trying_when_the_check_did_not_reach_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """確かめが届かなかっただけ（unknown）なら、次の周期でまた起こす（あきらめない）。"""
    made = _outer(tmp_path, monkeypatch, state=loopback_auth.DOOR_UNKNOWN)
    sup, url = _watch(tmp_path, "require")
    sup.start()
    try:
        assert _until(lambda: len(made) >= 3)
        assert sup._thread.is_alive()
        assert all(child.terminated for child in made[:2])
    finally:
        sup.stop()
    assert loopback_auth.token_for(url) is None


def test_supervisor_forgets_the_token_of_a_store_that_exited_even_if_the_restart_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def cannot_start(*_a: object, **_k: object) -> None:
        raise OSError("cannot start")

    monkeypatch.setattr(local.subprocess, "Popen", cannot_start)
    sup, url = _watch(tmp_path, "require")
    sup.start()
    try:
        assert _until(lambda: loopback_auth.token_for(url) is None)
        assert sup._thread.is_alive()  # 起こせないだけなら、見張りは続く
    finally:
        sup.stop()


def test_stopping_the_supervisor_forgets_the_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _outer(tmp_path, monkeypatch, state=loopback_auth.DOOR_CLOSED)
    port = local._free_port()
    url, child = local.spawn_outer_store("/bin/oxigraph", tmp_path, port=port, door_policy="require")
    assert url is not None and child is not None and loopback_auth.token_for(url) is not None
    sup = local.OuterSupervisor("/bin/oxigraph", tmp_path, url, child, interval_s=0.01, door_policy="require")
    sup.start()
    sup.stop()
    assert child.terminated  # type: ignore[attr-defined]
    assert loopback_auth.token_for(url) is None


# -- Ask の子へ渡す環境 -----------------------------------------------------------------------


def test_demo_agent_env_adds_the_door_token_and_the_registered_store_tokens() -> None:
    store = "http://127.0.0.1:4001"
    door = loopback_auth.new_token()
    store_token = loopback_auth.new_token()
    loopback_auth.register(store, store_token)
    env = local.demo_agent_env({}, door_token=door, store_urls=[store])
    assert env[loopback_auth.DOOR_TOKEN_ENV] == door
    assert json.loads(env[loopback_auth.PEER_TOKENS_ENV]) == {store: store_token}
    # 登録の無い出どころだけなら、名前ごと無い
    other = local.demo_agent_env({}, store_urls=["http://127.0.0.1:4002"])
    assert loopback_auth.PEER_TOKENS_ENV not in other


def test_demo_agent_env_never_copies_tokens_or_the_api_key_from_the_parent() -> None:
    parent = {name: loopback_auth.new_token() for name in loopback_auth.TOKEN_ENVS}
    parent["ASTERISM_API_TOKEN"] = "app-key"
    env = local.demo_agent_env(parent)
    assert not (set(env) & (loopback_auth.TOKEN_ENVS | {"ASTERISM_API_TOKEN"}))


# -- Ask の子を起こす -------------------------------------------------------------------------

_STORE = "http://127.0.0.1:4001"


def _ask(monkeypatch: pytest.MonkeyPatch, *, state: str, ready: bool = True) -> list[_Child]:
    made: list[_Child] = []

    def spawn(_demo_dir: Path, _log: Path, port: int, env: dict[str, str]) -> _Child:
        made.append(_Child(["demo-agent", str(port)], dict(env)))
        return made[-1]

    def wait(url: str, child: _Child, *_a: object, **_k: object) -> bool:
        # 起動待ちの前に、合言葉が子にも表にも入っている（待つ要求に付けられる）
        assert loopback_auth.token_for(url) == child.env[loopback_auth.DOOR_TOKEN_ENV]
        return ready

    monkeypatch.setattr(local, "spawn_demo_agent", spawn)
    monkeypatch.setattr(local, "wait_demo_agent_ready", wait)
    _door(monkeypatch, state)
    return made


@pytest.mark.parametrize(
    ("state", "policy"),
    [(loopback_auth.DOOR_CLOSED, "require"), (loopback_auth.DOOR_OPEN, "warn")],
)
def test_ask_child_is_used_and_its_token_is_registered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, policy: str
) -> None:
    made = _ask(monkeypatch, state=state)
    store_token = loopback_auth.new_token()
    loopback_auth.register(_STORE, store_token)
    other = "http://127.0.0.1:4002"  # 外側のストア（Ask の子はつながない）
    loopback_auth.register(other, loopback_auth.new_token())
    url, child = local.start_demo_agent(tmp_path / "demo-agent", tmp_path, _STORE, policy)
    assert url is not None and child is made[0]
    assert url.endswith(f":{made[0].argv[1]}")
    token = loopback_auth.token_for(url)
    assert token is not None and len(token) >= loopback_auth.MIN_TOKEN_LEN
    assert made[0].env[loopback_auth.DOOR_TOKEN_ENV] == token
    # 子へ渡すのは、内側のストアの合言葉だけ
    assert json.loads(made[0].env[loopback_auth.PEER_TOKENS_ENV]) == {_STORE: store_token}


@pytest.mark.parametrize(
    ("state", "ready"),
    [
        (loopback_auth.DOOR_OPEN, True),
        (loopback_auth.DOOR_UNKNOWN, True),
        (loopback_auth.DOOR_CLOSED, False),
    ],
)
def test_ask_child_that_cannot_be_used_is_stopped_and_forgotten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, ready: bool
) -> None:
    made = _ask(monkeypatch, state=state, ready=ready)
    assert local.start_demo_agent(tmp_path / "demo-agent", tmp_path, _STORE, "require") == (None, None)
    assert len(made) == 1 and made[0].terminated
    assert loopback_auth._TOKENS == {}


def test_start_hands_the_inner_store_and_the_policy_to_the_ask_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``_run_local`` は、Ask の子を :func:`local.start_demo_agent` で起こす（内側の URL と同じ方針で）。"""
    for name in ("CSV2RDF_OXIGRAPH_URL", "ASTERISM_INNER_STORE_URL", "ASTERISM_OUTER_STORE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ASTERISM_OUTER_NET_POLICY", "require")
    made = _fake_popen(monkeypatch)
    _door(monkeypatch, loopback_auth.DOOR_CLOSED)
    monkeypatch.setattr(local, "find_oxigraph_binary", lambda: "/bin/oxigraph")
    monkeypatch.setattr(local, "find_outer_oxigraph_binary", lambda *_a, **_k: None)
    monkeypatch.setattr(local, "wait_oxigraph_ready", lambda *_a, **_k: True)
    monkeypatch.setattr(local, "apply_env_defaults", lambda *_a, **_k: None)
    monkeypatch.setattr(local, "find_ui_dist", lambda *_a, **_k: None)
    demo_dir = tmp_path / "demo-agent"
    monkeypatch.setattr(local, "find_demo_agent_dir", lambda: demo_dir)
    monkeypatch.setattr(local, "ask_dependencies_available", lambda: True)
    handed: list[tuple[object, ...]] = []

    def start(*a: object) -> tuple[None, None]:
        handed.append(a)
        raise _Reached

    monkeypatch.setattr(local, "start_demo_agent", start)
    args = SimpleNamespace(**vars(_args()), demo_agent_url=None, no_ask=False, ui_dist=None)
    with pytest.raises(_Reached):
        local._run_local(args, tmp_path)
    inner = f"http://127.0.0.1:{made[0].argv[made[0].argv.index('--bind') + 1].rsplit(':', 1)[1]}"
    assert handed == [(demo_dir, tmp_path, inner, "require")]


# -- 起動の流れ（_run_local） -----------------------------------------------------------------


class _Reached(Exception):
    """内側と外側の後（環境の既定を入れる所）まで進んだ印。ここで止める。"""


def _run_until_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, policy: str
) -> tuple[list[_Child], list[str], list[str]]:
    """内側の口が開いている形で ``_run_local`` を通す。(起こした子, 外側の呼び出し, Ask の呼び出し)。"""
    for name in ("CSV2RDF_OXIGRAPH_URL", "ASTERISM_INNER_STORE_URL", "ASTERISM_OUTER_STORE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ASTERISM_OUTER_NET_POLICY", policy)
    made = _fake_popen(monkeypatch)
    outer: list[str] = []
    ask: list[str] = []
    monkeypatch.setattr(local, "find_oxigraph_binary", lambda: "/bin/oxigraph")
    monkeypatch.setattr(local, "find_outer_oxigraph_binary", lambda *_a, **_k: "/bin/oxigraph-outer")

    def ready(url: str, child: _Child, *_a: object, **_k: object) -> bool:
        # 起動待ちの前に、合言葉が子にも表にも入っている
        assert loopback_auth.token_for(url) == child.env[loopback_auth.OXIGRAPH_TOKEN_ENV]
        return True

    def spawn_outer(*_a: object, door_policy: str | None = None, **_k: object) -> tuple[None, None]:
        outer.append(str(door_policy))
        return None, None

    def stop_here(*_a: object, **_k: object) -> None:
        raise _Reached

    monkeypatch.setattr(local, "wait_oxigraph_ready", ready)
    monkeypatch.setattr(local, "spawn_outer_store", spawn_outer)
    monkeypatch.setattr(local, "spawn_demo_agent", lambda *_a, **_k: ask.append("ask"))
    monkeypatch.setattr(local, "apply_env_defaults", stop_here)
    _door(monkeypatch, loopback_auth.DOOR_OPEN)
    return made, outer, ask


def _args() -> SimpleNamespace:
    return SimpleNamespace(oxigraph_url=None, outer_store_url=None, port=local._free_port(), no_mcp=True)


def test_start_stops_when_the_inner_door_is_open_and_the_policy_requires_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made, outer, ask = _run_until_env(tmp_path, monkeypatch, "require")
    assert local._run_local(_args(), tmp_path) == 2
    assert len(made) == 1 and made[0].terminated
    assert outer == [] and ask == []


def test_start_goes_on_when_the_inner_door_is_open_and_the_policy_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made, outer, _ask = _run_until_env(tmp_path, monkeypatch, "warn")
    with pytest.raises(_Reached):
        local._run_local(_args(), tmp_path)
    assert len(made) == 1 and not made[0].terminated
    assert outer == ["warn"]  # 外側まで進み、同じ方針が渡る


# -- PDF の子 ---------------------------------------------------------------------------------


class _Proc(_Child):
    """段の子。``rc`` が None の物（サイドカー）は、止められるまで終わらない。"""

    def __init__(self, rc: int | None, argv: list[str], env: dict[str, str]) -> None:
        super().__init__(argv, env)
        self._rc = rc
        self.done = threading.Event()
        if rc is not None:
            self.done.set()

    def poll(self) -> int | None:
        return -15 if self.terminated else self._rc

    def terminate(self) -> None:
        self.terminated = True
        self.done.set()

    kill = terminate

    def wait(self, timeout: float | None = None) -> int:
        if not self.done.wait(timeout):
            raise subprocess.TimeoutExpired("fake", timeout or 0)
        return self.poll() or 0


def _pdf_runtime(
    tmp_path: Path,
    *,
    health: bool = True,
    on_wait: Callable[[PdfRuntime], None] | None = None,
    sidecar_starts: bool = True,
) -> tuple[PdfRuntime, dict[str, Any], list[str]]:
    sidecar_dir = tmp_path / "sidecar"
    sidecar_dir.mkdir()
    (sidecar_dir / "app.py").write_text("# stub\n")
    seen: dict[str, Any] = {}  # サイドカーの子と、起動待ちの時点の合言葉
    urls: list[str] = []
    port = local._free_port()

    def spawn(argv: list[str], env: dict[str, str], log: Path) -> _Proc:
        sidecar = argv[1:3] == ["-m", "uvicorn"]
        if sidecar and not sidecar_starts:
            raise OSError("cannot start")
        if argv[1:3] == ["-m", "venv"]:
            python = Path(argv[-1]) / "bin" / "python"
            python.parent.mkdir(parents=True, exist_ok=True)
            python.write_text("#!/bin/sh\nexit 0\n")
            python.chmod(0o755)
        elif argv[1].endswith("fetch_models.py"):
            ref = rt.partial / "models" / "hub" / "models--a--b" / "refs"
            ref.mkdir(parents=True, exist_ok=True)
            (ref / "main").write_text("c" * 40)
        proc = _Proc(None if sidecar else 0, list(argv), dict(env))
        if sidecar:
            seen["proc"] = proc
        return proc

    def wait_health(url: str, *_: object) -> bool:
        seen["url"] = url
        seen["token_while_starting"] = loopback_auth.token_for(url)
        if on_wait is not None:
            on_wait(rt)
        return health

    rt = PdfRuntime(
        root=tmp_path / "home" / "pdf-runtime",
        sidecar_dir=sidecar_dir,
        base_python="/base/python",
        log_dir=tmp_path / "logs",
        external_url=None,
        on_url=urls.append,
        spawn=spawn,
        env={"PATH": "/usr/bin"},
        requirements=REQUIREMENTS,
        disk_free=lambda _p: 10 * 1024**3,
        wait_health=wait_health,
        port_factory=lambda: port,
        ready_timeout_s=1.0,
        measure_interval_s=0.0,
    )
    return rt, seen, urls


@pytest.mark.parametrize("how", ["shutdown", "remove", "child_died"])
def test_pdf_child_gets_a_token_that_is_forgotten_when_it_goes(tmp_path: Path, how: str) -> None:
    rt, seen, urls = _pdf_runtime(tmp_path)
    try:
        rt.install()
        rt.join(10)
        assert rt.status()["state"] == "ready", rt.status()
        url, proc = seen["url"], seen["proc"]
        token = proc.env[loopback_auth.DOOR_TOKEN_ENV]
        assert len(token) >= loopback_auth.MIN_TOKEN_LEN
        assert not any(token in a for a in proc.argv)
        assert seen["token_while_starting"] == token
        assert loopback_auth.token_for(url) == token
        if how == "shutdown":
            rt.shutdown()
        elif how == "remove":
            rt.remove()
        else:
            proc._rc = 1  # こちらが止めたのではなく、落ちた
            proc.done.set()
            for t in threading.enumerate():
                if t.name == "pdf-runtime-watch":
                    t.join(5)
        assert urls[-1] is None
        assert loopback_auth.token_for(url) is None
    finally:
        rt.shutdown()
        for t in threading.enumerate():
            if t.name == "pdf-runtime-watch":
                t.join(5)


def test_pdf_child_that_never_answers_leaves_no_token(tmp_path: Path) -> None:
    rt, seen, _urls = _pdf_runtime(tmp_path, health=False)
    try:
        rt.install()
        rt.join(10)
        assert rt.status()["state"] == "failed"
        assert seen["proc"].terminated
        assert loopback_auth.token_for(seen["url"]) is None
    finally:
        rt.shutdown()


def _cancel(rt: PdfRuntime) -> None:
    assert rt._job is not None
    rt._job.cancel.set()


def _overtake(rt: PdfRuntime) -> None:
    with rt._lock:
        rt._job = pdf_runtime._Job("cleanup")  # 別の操作が、この作業を追い越した


def _boom(_rt: PdfRuntime) -> None:
    raise RuntimeError("boom")


@pytest.mark.parametrize(
    ("how", "on_wait", "health"),
    [
        ("cancelled", _cancel, False),
        ("overtaken", _overtake, True),
        ("wait_raised", _boom, True),
        ("did_not_start", None, True),
    ],
)
def test_pdf_child_that_is_not_kept_leaves_no_token(
    tmp_path: Path, how: str, on_wait: Callable[[PdfRuntime], None] | None, health: bool
) -> None:
    rt, seen, urls = _pdf_runtime(
        tmp_path, health=health, on_wait=on_wait, sidecar_starts=how != "did_not_start"
    )
    try:
        rt.install()
        for t in threading.enumerate():
            if t.name.startswith("pdf-runtime-"):
                t.join(10)
        if how == "did_not_start":
            assert "proc" not in seen
        else:
            assert seen["token_while_starting"] is not None  # 待つ間は、表に在った
            assert seen["proc"].terminated
        assert loopback_auth._TOKENS == {}
        assert [u for u in urls if u is not None] == []  # 使える口として知らせていない
    finally:
        rt.shutdown()


@pytest.mark.parametrize(
    ("state", "ok"),
    [
        (loopback_auth.DOOR_CLOSED, True),
        (loopback_auth.DOOR_OPEN, False),
        (loopback_auth.DOOR_UNKNOWN, False),
    ],
)
def test_pdf_health_also_requires_the_registered_door_to_be_closed(
    monkeypatch: pytest.MonkeyPatch, state: str, ok: bool
) -> None:
    monkeypatch.setattr(pdf_runtime.httpx, "get", lambda *_a, **_k: SimpleNamespace(status_code=200))
    asked = _door(monkeypatch, state)
    loopback_auth.register(_URL, loopback_auth.new_token())
    assert pdf_runtime._wait_health(_URL, _Child(), 1.0) is ok
    assert asked == [_URL]


# -- 2 つの口の門（Ask の子・PDF の子） -------------------------------------------------------

_APPS = {
    "ask": ROOT / "demo-agent" / "app.py",
    "pdf": ROOT / "infra" / "docling-sidecar" / "app.py",
}


def _load_app(monkeypatch: pytest.MonkeyPatch, which: str) -> Any:
    """子のアプリを別の名前で読み込む。``sys.modules`` には、検査の間だけ置く。"""
    name = f"loopback_door_{which}_app"
    spec = importlib.util.spec_from_file_location(name, _APPS[which])
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.delenv("CSV2RDF_OXIGRAPH_URL", raising=False)
    with monkeypatch.context() as m:
        m.setitem(sys.modules, name, module)
        spec.loader.exec_module(module)
    return module


def _statuses(app: Any, requests: list[tuple[str, str, dict[str, str]]]) -> list[int]:
    async def go() -> list[int]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            return [(await client.request(m, p, headers=h)).status_code for m, p, h in requests]

    return asyncio.run(go())


@pytest.mark.parametrize("which", list(_APPS))
def test_child_app_refuses_everything_without_the_token(
    monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    token = loopback_auth.new_token()
    monkeypatch.setenv(loopback_auth.DOOR_TOKEN_ENV, token)
    module = _load_app(monkeypatch, which)
    assert loopback_auth.DOOR_TOKEN_ENV not in os.environ
    wrong = {"Authorization": f"Bearer {loopback_auth.new_token()}"}
    refused = [
        ("GET", "/health", {}),
        ("OPTIONS", "/health", {}),
        ("POST", "/anything", {}),
        ("GET", "/health", wrong),
    ]
    assert _statuses(module.app, refused) == [401] * len(refused)
    right = {"Authorization": f"Bearer {token}"}
    assert _statuses(module.app, [("GET", "/health", right)])[0] != 401


@pytest.mark.parametrize("which", list(_APPS))
def test_child_app_has_no_gate_without_the_variable(
    monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    """compose・単体で起こす形（環境変数なし）は、今までどおり。"""
    monkeypatch.delenv(loopback_auth.DOOR_TOKEN_ENV, raising=False)
    module = _load_app(monkeypatch, which)
    assert _statuses(module.app, [("GET", "/health", {})])[0] != 401


def test_ask_child_takes_the_store_tokens_out_of_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = "http://127.0.0.1:4001"
    token = loopback_auth.new_token()
    loopback_auth.register(store, token)
    handed = loopback_auth.peer_tokens_env([store])
    loopback_auth.forget(store)
    monkeypatch.delenv(loopback_auth.DOOR_TOKEN_ENV, raising=False)
    monkeypatch.setenv(loopback_auth.PEER_TOKENS_ENV, handed[loopback_auth.PEER_TOKENS_ENV])
    _load_app(monkeypatch, "ask")
    assert loopback_auth.token_for(store) == token
    assert loopback_auth.PEER_TOKENS_ENV not in os.environ


def test_pdf_child_does_not_start_with_a_weak_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(loopback_auth.DOOR_TOKEN_ENV, "x" * (loopback_auth.MIN_TOKEN_LEN - 1))
    with pytest.raises(RuntimeError):
        _load_app(monkeypatch, "pdf")


def test_ask_child_refuses_a_cors_preflight_without_the_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """門は CORS の中間層より外側: 許した Origin からの下調べ（OPTIONS）にも、合言葉が無ければ答えない。"""
    token = loopback_auth.new_token()
    origin = "http://localhost:5173"
    monkeypatch.setenv(loopback_auth.DOOR_TOKEN_ENV, token)
    monkeypatch.setenv("ASTERISM_DEMO_CORS_ORIGINS", origin)
    module = _load_app(monkeypatch, "ask")
    preflight = {
        "Origin": origin,
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type",
    }

    async def go() -> tuple[httpx.Response, httpx.Response]:
        transport = httpx.ASGITransport(app=module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            bare = await client.options("/demo/ask", headers=preflight)
            carried = await client.options(
                "/demo/ask", headers={**preflight, "Authorization": f"Bearer {token}"}
            )
            return bare, carried

    bare, carried = asyncio.run(go())
    assert bare.status_code == 401
    assert not [name for name in bare.headers if name.lower().startswith("access-control-")]
    # 合言葉が付いていれば CORS の中間層まで届く（＝上の 401 は、その手前の門が返した）
    assert carried.status_code == 200
    assert carried.headers.get("access-control-allow-origin") == origin


# -- 2 つの門（asterism の物と、PDF の子が中に持つ写し）は、同じ要求に同じ答えを返す ----------

_GATE_TOKEN = "gate-token-" + "x" * 32  # 検査用の決まった値（本物の合言葉ではない）
_RIGHT = f"Bearer {_GATE_TOKEN}".encode("ascii")
_Headers = list[tuple[bytes, bytes]] | None


def _auth(*values: bytes, name: bytes = b"authorization") -> _Headers:
    return [(name, value) for value in values]


_GATE_CASES: list[tuple[str, _Headers, bool]] = [
    ("right", _auth(_RIGHT), True),
    ("right-mixed-case-name", _auth(_RIGHT, name=b"Authorization"), True),
    ("right-among-other-headers", [(b"host", b"x"), *(_auth(_RIGHT) or []), (b"accept", b"*/*")], True),
    ("none", [], False),
    ("no-headers-field", None, False),
    ("another-header-name", [(b"x-authorization", _RIGHT)], False),
    ("wrong-token", _auth(b"Bearer " + b"y" * 43), False),
    ("right-twice", _auth(_RIGHT, _RIGHT), False),
    ("right-then-wrong", _auth(_RIGHT, b"Bearer nope"), False),
    ("wrong-then-right", _auth(b"Bearer nope", _RIGHT), False),
    ("trailing-space", _auth(_RIGHT + b" "), False),
    ("leading-space", _auth(b" " + _RIGHT), False),
    ("lower-case-scheme", _auth(_RIGHT.replace(b"Bearer", b"bearer")), False),
    ("two-spaces", _auth(_RIGHT.replace(b"Bearer ", b"Bearer  ")), False),
    ("basic", _auth(b"Basic " + _GATE_TOKEN.encode("ascii")), False),
    ("token-only", _auth(_GATE_TOKEN.encode("ascii")), False),
    ("empty", _auth(b""), False),
    ("longer", _auth(_RIGHT + b"x"), False),
    ("shorter", _auth(_RIGHT[:-1]), False),
    ("comma-list", _auth(_RIGHT + b", " + _RIGHT), False),
]


def _through(gate: Any, scope_type: str, headers: _Headers) -> tuple[bool, list[dict[str, Any]]]:
    """門を 1 回通す。(中のアプリへ渡ったか, 門が自分で返した物)。"""
    reached: list[str] = []
    sent: list[dict[str, Any]] = []

    async def inner(scope: Any, _receive: Any, _send: Any) -> None:
        reached.append(scope["type"])

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Any) -> None:
        sent.append(dict(message))

    scope = {"type": scope_type, "method": "GET", "path": "/x", "headers": headers}
    asyncio.run(gate(inner, _GATE_TOKEN)(scope, receive, send))
    return bool(reached), sent


@pytest.fixture
def gates(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.delenv(loopback_auth.DOOR_TOKEN_ENV, raising=False)
    return {
        "asterism": loopback_auth.RequireBearer,
        "pdf-child": _load_app(monkeypatch, "pdf")._RequireBearer,
    }


@pytest.mark.parametrize("scope_type", ["http", "websocket"])
@pytest.mark.parametrize(("headers", "allowed"), [c[1:] for c in _GATE_CASES], ids=[c[0] for c in _GATE_CASES])
def test_both_gates_give_the_same_answer(
    gates: dict[str, Any], scope_type: str, headers: _Headers, allowed: bool
) -> None:
    answers = {name: _through(gate, scope_type, headers) for name, gate in gates.items()}
    assert answers["asterism"] == answers["pdf-child"]
    reached, sent = answers["asterism"]
    assert reached is allowed
    if allowed:
        assert sent == []
    elif scope_type == "websocket":
        assert sent == [{"type": "websocket.close", "code": 1008}]
    else:
        assert [m["type"] for m in sent] == ["http.response.start", "http.response.body"]
        assert sent[0]["status"] == 401
        # 断る返事に載るのは、この 3 つだけ（CORS の許しも、受けた値の写しも無い）
        assert {name for name, _ in sent[0]["headers"]} == {
            b"www-authenticate",
            b"content-type",
            b"content-length",
        }
        assert _GATE_TOKEN.encode("ascii") not in sent[1]["body"]


@pytest.mark.parametrize("scope_type", ["lifespan", "something-else"])
def test_both_gates_pass_other_scope_types_through(gates: dict[str, Any], scope_type: str) -> None:
    for gate in gates.values():
        assert _through(gate, scope_type, []) == (True, [])
