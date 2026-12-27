"""Tests for ``asterism_mcp.agent_cli`` (``asterism-agent serve``, PR D §4).

Oxigraph-process and MCP-transport seams (``find_oxigraph_binary`` /
``spawn_oxigraph`` / ``wait_oxigraph_ready`` / ``load_facts`` /
``_server_main``) are monkeypatched for the unit tests below, so most of this
file runs with no Oxigraph binary and no real MCP transport. One real-process
test at the bottom exercises the genuine spawn → ready → Graph Store Protocol
load path and is skipped when no ``oxigraph`` binary is on ``PATH``.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from asterism import loopback_auth

from asterism_mcp import agent_cli

_VALID_TRIG = """\
@prefix ex: <http://example.org/> .
GRAPH <http://example.org/g1> {
  ex:s ex:p ex:o .
}
"""

_VALID_TOOLS_YAML = "tools: []\n"

_BROKEN_TOOLS_YAML = """\
tools:
  - name: bad
    query: SELECT ?s WHERE { ?s ?p ?o }
   description: bad indentation makes this invalid YAML
"""


@pytest.fixture(autouse=True)
def _fresh_token_table(monkeypatch: pytest.MonkeyPatch) -> None:
    """合言葉の表はモジュールの辞書なので、試験ごとに空の物へ差し替える。"""
    monkeypatch.setattr(loopback_auth, "_TOKENS", {})


def _write_bundle(root: Path, *, tools_yaml: str = _VALID_TOOLS_YAML) -> Path:
    """A minimal-but-complete exported bundle (agent_bundle.py §3 layout)."""
    (root / "materials.json").write_text("{}", encoding="utf-8")
    (root / "facts").mkdir(parents=True, exist_ok=True)
    (root / "facts" / "facts.trig").write_text(_VALID_TRIG, encoding="utf-8")
    (root / "tools" / "_builtin").mkdir(parents=True, exist_ok=True)
    (root / "tools" / "_builtin" / "query_tools.yaml").write_text(
        tools_yaml, encoding="utf-8"
    )
    return root


class _FakeProcess:
    """Stands in for ``subprocess.Popen`` in the monkeypatched unit tests."""

    def __init__(self) -> None:
        self.pid = 4242
        self.terminated = False

    def poll(self) -> int | None:
        return None if not self.terminated else 0

    def terminate(self) -> None:
        self.terminated = True

    def wait(self, timeout: float | None = None) -> int:
        return 0


# ----------------------------------------------------------------------------
# bundle validity (§4 step 1)
# ----------------------------------------------------------------------------


def test_check_bundle_reports_each_missing_path(tmp_path: Path) -> None:
    missing = agent_cli.check_bundle(tmp_path)
    assert set(missing) == {"materials.json", "facts/facts.trig", "tools"}


def test_check_bundle_empty_when_complete(tmp_path: Path) -> None:
    _write_bundle(tmp_path)
    assert agent_cli.check_bundle(tmp_path) == []


def test_serve_on_incomplete_dir_exits_bundle_invalid(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    empty = tmp_path / "not-a-bundle"
    empty.mkdir()
    code = agent_cli.main(["serve", str(empty)])
    assert code == agent_cli.EXIT_BUNDLE_INVALID
    err = capsys.readouterr().err
    assert "materials.json" in err
    assert "facts/facts.trig" in err
    assert "tools" in err


# ----------------------------------------------------------------------------
# --check (§4 step 2) — success and failure, no oxigraph involved
# ----------------------------------------------------------------------------


def test_check_succeeds_on_valid_bundle(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_bundle(tmp_path)
    code = agent_cli.main(["serve", str(tmp_path), "--check"])
    assert code == agent_cli.EXIT_OK
    assert "ok" in capsys.readouterr().out


def test_check_fails_on_broken_query_tools_yaml(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_bundle(tmp_path, tools_yaml=_BROKEN_TOOLS_YAML)
    code = agent_cli.main(["serve", str(tmp_path), "--check"])
    assert code == agent_cli.EXIT_CHECK_FAILED
    assert "query_tools.yaml" in capsys.readouterr().err


def test_check_fails_when_trig_does_not_parse(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_bundle(tmp_path)
    (tmp_path / "facts" / "facts.trig").write_text("not { valid trig at all", encoding="utf-8")
    code = agent_cli.main(["serve", str(tmp_path), "--check"])
    assert code == agent_cli.EXIT_CHECK_FAILED
    assert "facts.trig" in capsys.readouterr().err


# ----------------------------------------------------------------------------
# oxigraph discovery (§4 step 3)
# ----------------------------------------------------------------------------


def test_serve_without_oxigraph_binary_exits_and_prints_guidance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_bundle(tmp_path)
    monkeypatch.setattr(agent_cli.shutil, "which", lambda name: None)
    monkeypatch.delenv("ASTERISM_OXIGRAPH_BIN", raising=False)
    monkeypatch.setattr(agent_cli, "_bundled_oxigraph_candidates", lambda: [])

    code = agent_cli.main(["serve", str(tmp_path)])

    assert code == agent_cli.EXIT_NO_OXIGRAPH
    err = capsys.readouterr().err
    assert "oxigraph binary not found" in err
    assert "brew install oxigraph" in err


def _fake_binary(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    return path


def test_find_oxigraph_binary_env_var_wins_over_bundled_and_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from_env = _fake_binary(tmp_path / "oxigraph-from-env")
    bundled = _fake_binary(tmp_path / "backend" / "oxigraph")
    monkeypatch.setattr(agent_cli.shutil, "which", lambda name: "/usr/bin/oxigraph")
    monkeypatch.setattr(agent_cli, "_bundled_oxigraph_candidates", lambda: [bundled])
    monkeypatch.setenv("ASTERISM_OXIGRAPH_BIN", str(from_env))
    assert agent_cli.find_oxigraph_binary() == str(from_env)


def test_find_oxigraph_binary_prefers_bundled_candidate_over_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bundled = _fake_binary(tmp_path / "backend" / "oxigraph")
    monkeypatch.setattr(agent_cli.shutil, "which", lambda name: "/usr/bin/oxigraph")
    monkeypatch.setattr(agent_cli, "_bundled_oxigraph_candidates", lambda: [bundled])
    monkeypatch.delenv("ASTERISM_OXIGRAPH_BIN", raising=False)
    assert agent_cli.find_oxigraph_binary() == str(bundled)


def test_find_oxigraph_binary_falls_back_to_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(agent_cli.shutil, "which", lambda name: "/usr/bin/oxigraph")
    monkeypatch.setattr(
        agent_cli, "_bundled_oxigraph_candidates", lambda: [tmp_path / "absent"]
    )
    monkeypatch.delenv("ASTERISM_OXIGRAPH_BIN", raising=False)
    assert agent_cli.find_oxigraph_binary() == "/usr/bin/oxigraph"


def test_find_oxigraph_binary_skips_env_var_that_is_not_a_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bundled = _fake_binary(tmp_path / "backend" / "oxigraph")
    candidates = [bundled]
    monkeypatch.setattr(agent_cli.shutil, "which", lambda name: "/usr/bin/oxigraph")
    monkeypatch.setattr(agent_cli, "_bundled_oxigraph_candidates", lambda: candidates)
    # 在るがファイルでない（ディレクトリ）
    monkeypatch.setenv("ASTERISM_OXIGRAPH_BIN", str(tmp_path))
    assert agent_cli.find_oxigraph_binary() == str(bundled)
    candidates.clear()
    assert agent_cli.find_oxigraph_binary() == "/usr/bin/oxigraph"


def test_find_oxigraph_binary_returns_none_when_nothing_is_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(agent_cli.shutil, "which", lambda name: None)
    monkeypatch.setattr(agent_cli, "_bundled_oxigraph_candidates", lambda: [])
    monkeypatch.delenv("ASTERISM_OXIGRAPH_BIN", raising=False)
    assert agent_cli.find_oxigraph_binary() is None


# ----------------------------------------------------------------------------
# spawn_oxigraph — 合言葉は環境変数で子へ渡し、引数には載せない
# ----------------------------------------------------------------------------


def _capture_popen(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    captured: dict[str, object] = {}

    def _fake_popen(argv: list[str], **kwargs: object) -> _FakeProcess:
        captured["argv"] = argv
        captured["env"] = kwargs["env"]
        return _FakeProcess()

    monkeypatch.setattr(agent_cli.subprocess, "Popen", _fake_popen)
    return captured


def test_spawn_oxigraph_hands_token_in_env_not_in_argv(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured = _capture_popen(monkeypatch)
    token = loopback_auth.new_token()

    agent_cli.spawn_oxigraph(
        "oxigraph", tmp_path / "store", tmp_path / "log", 1, access_token=token
    )

    assert captured["env"]["ASTERISM_OXIGRAPH_ACCESS_TOKEN"] == token
    assert not any(token in arg for arg in captured["argv"])


def test_spawn_oxigraph_without_token_drops_inherited_value(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured = _capture_popen(monkeypatch)
    monkeypatch.setenv("ASTERISM_OXIGRAPH_ACCESS_TOKEN", loopback_auth.new_token())

    agent_cli.spawn_oxigraph(
        "oxigraph", tmp_path / "store", tmp_path / "log", 1, access_token=None
    )

    assert "ASTERISM_OXIGRAPH_ACCESS_TOKEN" not in captured["env"]


# ----------------------------------------------------------------------------
# env assembly + _server_main invocation (§4 steps 5-6), oxigraph fully stubbed
# ----------------------------------------------------------------------------


def test_serve_assembles_env_and_invokes_server_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_bundle(tmp_path)
    fake_process = _FakeProcess()
    calls: dict[str, object] = {}

    monkeypatch.setattr(agent_cli, "find_oxigraph_binary", lambda: "/usr/bin/oxigraph")
    def _fake_spawn(
        binary: str,
        store_dir: Path,
        log_path: Path,
        port: int,
        *,
        access_token: str | None = None,
    ) -> _FakeProcess:
        calls["access_token"] = access_token
        return fake_process

    monkeypatch.setattr(agent_cli, "spawn_oxigraph", _fake_spawn)
    monkeypatch.setattr(agent_cli, "wait_oxigraph_ready", lambda url, process: True)
    monkeypatch.setattr(loopback_auth, "door_state", lambda url: loopback_auth.DOOR_CLOSED)
    monkeypatch.delenv("ASTERISM_OXIGRAPH_ACCESS_TOKEN", raising=False)

    def _fake_load_facts(url: str, directory: Path) -> int:
        calls["load_facts_url"] = url
        return 0

    monkeypatch.setattr(agent_cli, "load_facts", _fake_load_facts)

    def _fake_server_main(argv: list[str]) -> int:
        calls["server_main_argv"] = argv
        calls["token_while_serving"] = loopback_auth.token_for("http://127.0.0.1:9999")
        calls["env_snapshot"] = {
            key: os.environ.get(key)
            for key in (
                "ASTERISM_OUTER_LOCAL_URL",
                "CSV2RDF_REGISTRY_ROOT",
                "ASTERISM_EXPOSE_RAW_SPARQL",
                "ASTERISM_BUNDLED_TOOLS",
            )
        }
        return 0

    monkeypatch.setattr(agent_cli, "_server_main", _fake_server_main)

    env_keys = (
        "ASTERISM_OUTER_LOCAL_URL",
        "CSV2RDF_REGISTRY_ROOT",
        "ASTERISM_EXPOSE_RAW_SPARQL",
        "ASTERISM_BUNDLED_TOOLS",
    )
    saved = {key: os.environ.get(key) for key in env_keys}
    try:
        code = agent_cli.main(["serve", str(tmp_path), "--port", "9999"])
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    assert code == agent_cli.EXIT_OK
    assert calls["server_main_argv"] == ["--transport", "stdio"]
    assert calls["load_facts_url"] == "http://127.0.0.1:9999"
    env_snapshot = calls["env_snapshot"]
    assert env_snapshot == {
        "ASTERISM_OUTER_LOCAL_URL": "http://127.0.0.1:9999",
        "CSV2RDF_REGISTRY_ROOT": str(tmp_path / "tools"),
        "ASTERISM_EXPOSE_RAW_SPARQL": "false",
        "ASTERISM_BUNDLED_TOOLS": "0",
    }
    assert fake_process.terminated is True
    # 子に渡した合言葉は、動いている間、つなぐ側の表に同じ物が載り、このプロセスの環境には
    # 置かれない。子を止めたあとは、表にも残らない
    token = calls["access_token"]
    assert isinstance(token, str)
    assert len(token) >= loopback_auth.MIN_TOKEN_LEN
    assert calls["token_while_serving"] == token
    assert loopback_auth.token_for("http://127.0.0.1:9999") is None
    assert "ASTERISM_OXIGRAPH_ACCESS_TOKEN" not in os.environ
    # the marker is written so a second run skips re-loading facts.
    assert (tmp_path / ".store" / ".loaded").is_file()


def test_serve_second_run_skips_load_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_bundle(tmp_path)
    (tmp_path / ".store").mkdir()
    (tmp_path / ".store" / ".loaded").write_text("", encoding="utf-8")

    monkeypatch.setattr(agent_cli, "find_oxigraph_binary", lambda: "/usr/bin/oxigraph")
    monkeypatch.setattr(
        agent_cli,
        "spawn_oxigraph",
        lambda binary, store_dir, log_path, port, *, access_token=None: _FakeProcess(),
    )
    monkeypatch.setattr(agent_cli, "wait_oxigraph_ready", lambda url, process: True)
    monkeypatch.setattr(loopback_auth, "door_state", lambda url: loopback_auth.DOOR_CLOSED)

    def _fail_if_called(url: str, directory: Path) -> int:
        raise AssertionError("load_facts must not run when .loaded already exists")

    monkeypatch.setattr(agent_cli, "load_facts", _fail_if_called)
    monkeypatch.setattr(agent_cli, "_server_main", lambda argv: agent_cli.EXIT_OK)

    code = agent_cli.main(["serve", str(tmp_path)])
    assert code == agent_cli.EXIT_OK


def test_serve_reports_failure_when_oxigraph_never_becomes_ready(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_bundle(tmp_path)
    fake_process = _FakeProcess()
    monkeypatch.setattr(agent_cli, "find_oxigraph_binary", lambda: "/usr/bin/oxigraph")
    monkeypatch.setattr(
        agent_cli,
        "spawn_oxigraph",
        lambda binary, store_dir, log_path, port, *, access_token=None: fake_process,
    )
    monkeypatch.setattr(agent_cli, "wait_oxigraph_ready", lambda url, process: False)

    code = agent_cli.main(["serve", str(tmp_path)])

    assert code == agent_cli.EXIT_OXIGRAPH_FAILED
    assert fake_process.terminated is True
    assert "did not become ready" in capsys.readouterr().err


# ----------------------------------------------------------------------------
# 合言葉を確かめない口への警告・起動ごとの合言葉（子は偽物）
# ----------------------------------------------------------------------------


@pytest.fixture
def _restore_environ() -> Iterator[None]:
    """``cmd_serve`` が ``os.environ`` に書く分を、試験のあとで元に戻す。"""
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


def _stub_child(monkeypatch: pytest.MonkeyPatch, door: str) -> list[str | None]:
    """Oxigraph と MCP を偽物にする。子に渡った合言葉の一覧を返す。"""
    tokens: list[str | None] = []

    def _fake_spawn(
        binary: str,
        store_dir: Path,
        log_path: Path,
        port: int,
        *,
        access_token: str | None = None,
    ) -> _FakeProcess:
        tokens.append(access_token)
        return _FakeProcess()

    monkeypatch.setattr(agent_cli, "find_oxigraph_binary", lambda: "/usr/bin/oxigraph")
    monkeypatch.setattr(agent_cli, "spawn_oxigraph", _fake_spawn)
    monkeypatch.setattr(agent_cli, "wait_oxigraph_ready", lambda url, process: True)
    monkeypatch.setattr(loopback_auth, "door_state", lambda url: door)
    monkeypatch.setattr(agent_cli, "load_facts", lambda url, directory: 0)
    monkeypatch.setattr(agent_cli, "_server_main", lambda argv: agent_cli.EXIT_OK)
    return tokens


@pytest.mark.usefixtures("_restore_environ")
@pytest.mark.parametrize(
    ("door", "warned"),
    [(loopback_auth.DOOR_OPEN, True), (loopback_auth.DOOR_CLOSED, False)],
)
def test_serve_warns_on_stderr_only_when_the_door_is_not_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    door: str,
    warned: bool,
) -> None:
    _write_bundle(tmp_path)
    _stub_child(monkeypatch, door)

    code = agent_cli.main(["serve", str(tmp_path)])

    assert code == agent_cli.EXIT_OK
    out, err = capsys.readouterr()
    assert ("does not check the access token" in err) is warned
    # stdout は MCP の通り道
    assert out == ""


@pytest.mark.usefixtures("_restore_environ")
def test_serve_makes_a_new_token_on_every_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_bundle(tmp_path)
    tokens = _stub_child(monkeypatch, loopback_auth.DOOR_CLOSED)

    for _ in range(2):
        assert agent_cli.main(["serve", str(tmp_path)]) == agent_cli.EXIT_OK

    assert len(tokens) == 2
    assert all(tokens)
    assert tokens[0] != tokens[1]


# ----------------------------------------------------------------------------
# real oxigraph process (skipped when the binary is not installed)
# ----------------------------------------------------------------------------


@pytest.mark.skipif(
    agent_cli.find_oxigraph_binary() is None,
    reason="oxigraph binary not found (PATH・ASTERISM_OXIGRAPH_BIN・束ねた場所のどれにも無い)",
)
@pytest.mark.usefixtures("_restore_environ")
def test_serve_with_real_oxigraph_loads_facts_and_terminates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_bundle(tmp_path)
    # 合言葉を確かめる組みかどうかは、版の行で分ける（どちらの物でも通る）
    version = subprocess.run(
        [agent_cli.find_oxigraph_binary(), "--version"],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    ).stdout
    checks_token = "+asterism." in version
    processes: list[object] = []
    real_spawn = agent_cli.spawn_oxigraph

    def _spy_spawn(
        binary: str,
        store_dir: Path,
        log_path: Path,
        port: int,
        *,
        access_token: str | None = None,
    ):
        proc = real_spawn(binary, store_dir, log_path, port, access_token=access_token)
        processes.append(proc)
        return proc

    monkeypatch.setattr(agent_cli, "spawn_oxigraph", _spy_spawn)
    seen: dict[str, object] = {}

    def _fake_server_main(argv: list[str]) -> int:
        # MCP のサーバが動いている間（＝Oxigraph が起きている間）に問う。``serve`` は、サーバが
        # 終わると Oxigraph も止めるので、終わったあとに問うと必ず「つながらない」になる
        # （前の版の検査は、終わったあとに問うていて、PATH に oxigraph が在ると必ず落ちていた）。
        url = os.environ["ASTERISM_OUTER_LOCAL_URL"]
        seen["url"] = url
        seen["alive"] = bool(processes) and processes[0].poll() is None
        request: dict[str, object] = {
            "content": "ASK { GRAPH <http://example.org/g1> { ?s ?p ?o } }",
            "headers": {
                "Content-Type": "application/sparql-query",
                "Accept": "application/sparql-results+json",
            },
            "timeout": 5.0,
        }
        seen["bare_status"] = httpx.post(url + "/query", **request).status_code
        response = httpx.post(url + "/query", auth=loopback_auth.BearerAuth(), **request)
        seen["status"] = response.status_code
        seen["loaded"] = response.json()["boolean"]
        return 0

    monkeypatch.setattr(agent_cli, "_server_main", _fake_server_main)

    try:
        code = agent_cli.main(["serve", str(tmp_path)])
    finally:
        # ``serve`` が止め損ねたときの後始末（この試験が起こした子だけ）
        for proc in processes:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    assert code == agent_cli.EXIT_OK
    assert (tmp_path / ".store" / ".loaded").is_file()
    # サーバが動いている間: Oxigraph は起きていて、束の事実が読める
    assert seen["alive"] is True
    assert (seen["status"], seen["loaded"]) == (200, True)
    # 合言葉を確かめる組みは、ヘッダなしを断る。公式の物は答えるので、警告が出る
    assert seen["bare_status"] == (401 if checks_token else 200)
    warned = "does not check the access token" in capsys.readouterr().err
    assert warned is not checks_token
    # サーバが終わったあと: Oxigraph は止まっている（もう、つながらない）
    assert processes and processes[0].poll() is not None
    with pytest.raises(httpx.TransportError):
        httpx.get(
            str(seen["url"]) + "/query?query=ASK%7B%7D",
            timeout=2.0,
            auth=loopback_auth.BearerAuth(),
        )
