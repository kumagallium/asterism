# ruff: noqa: RUF001
"""loopback の子の口の合言葉（本物の Oxigraph で確かめる）。

固定するのは守りの側の動き: 合言葉の無い要求は 401、合言葉つきは今までどおり使える。
要るバイナリは 2 つで、無い物を使う検査だけを理由つきで飛ばす。

* 公式の物（``ASTERISM_OXIGRAPH_BIN`` か PATH の ``oxigraph``）: 合言葉を確かめない
* 合言葉を確かめる組み（``ASTERISM_OXIGRAPH_OUTER_BIN``。版に ``+asterism.`` が付く）

合言葉の値は、失敗時の文に出さない（比べるときは、真偽値にしてから assert する）。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx
import pytest
from asterism import loopback_auth
from asterism import outer_netcheck as nc
from asterism.oxigraph_client import OxigraphClient, OxigraphConfig

from asterism_api import local
from tests.outer_real import Proc, oxigraph_binary, token_binary

_ASK = "ASK { ?s ?p ?o }"
_QUERY = {
    "Content-Type": "application/sparql-query",
    "Accept": "application/sparql-results+json",
}
_UPDATE = {"Content-Type": "application/sparql-update"}
_INSERT = 'INSERT DATA { <https://example.org/s> <https://example.org/p> "o" }'
_TURTLE = '<https://example.org/s> <https://example.org/p> "o" .'
_HAS_PS = shutil.which("ps") is not None


@pytest.fixture(autouse=True)
def _empty_token_table(monkeypatch: pytest.MonkeyPatch) -> None:
    """合言葉の表を、検査ごとに空の物へ差し替える。"""
    monkeypatch.setattr(loopback_auth, "_TOKENS", {})


@pytest.fixture
def official() -> str:
    binary = oxigraph_binary()
    if binary is None:
        pytest.skip("公式の Oxigraph が無い（ASTERISM_OXIGRAPH_BIN か PATH の oxigraph）")
    return binary


@pytest.fixture
def locked() -> str:
    binary = token_binary()
    if binary is None:
        pytest.skip(
            "合言葉を確かめる組みの Oxigraph が無い（ASTERISM_OXIGRAPH_OUTER_BIN）。"
            "組み方: desktop/scripts/build-outer-oxigraph.sh"
        )
    return binary


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _ask(url: str, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.post(url + "/query", content=_ASK, headers={**_QUERY, **(headers or {})})


def _wait_until(done: Callable[[], bool], timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if done():
            return True
        time.sleep(0.1)
    return done()


# -- 口そのもの ---------------------------------------------------------------------------------


def test_requests_without_the_token_are_refused(tmp_path: Path, locked: str) -> None:
    token = loopback_auth.new_token()
    p = Proc(tmp_path / "store", binary=locked, access_token=token)
    try:
        refused = [
            ("GET", "/", None, {}),
            ("GET", "/query?query=ASK%7B%7D", None, {}),
            ("POST", "/query", _ASK, _QUERY),
            ("POST", "/update", _INSERT, _UPDATE),
            ("GET", "/store?default", None, {}),
            ("POST", "/store?default", _TURTLE, {"Content-Type": "text/turtle"}),
            ("OPTIONS", "/query", None, {}),
        ]
        for method, path, content, headers in refused:
            r = httpx.request(method, p.url + path, content=content, headers=headers)
            assert r.status_code == 401, f"{method} {path}"

        wrong = {
            "違う合言葉": f"Bearer {loopback_auth.new_token()}",
            "Basic": f"Basic {token}",
            "小文字の bearer": f"bearer {token}",
        }
        for name, value in wrong.items():
            assert _ask(p.url, {"Authorization": value}).status_code == 401, name
            r = httpx.post(
                p.url + "/update", content=_INSERT, headers={**_UPDATE, "Authorization": value}
            )
            assert r.status_code == 401, name

        # 正しい合言葉は通る。断られた書き込みは、何も残していない
        r = _ask(p.url, p.headers)
        assert r.status_code == 200
        assert r.json()["boolean"] is False

        # 今までどおり、書いて読める
        p.update(_INSERT)
        rows = p.select("SELECT ?o WHERE { <https://example.org/s> <https://example.org/p> ?o }")
        assert [row["o"]["value"] for row in rows] == ["o"]
    finally:
        p.stop()


def test_without_the_env_var_it_behaves_like_the_official_build(
    tmp_path: Path, locked: str
) -> None:
    p = Proc(tmp_path / "store", binary=locked)
    try:
        assert _ask(p.url).status_code == 200
    finally:
        p.stop()


def test_door_state_tells_closed_open_and_unknown(
    tmp_path: Path, official: str, locked: str
) -> None:
    closed = Proc(tmp_path / "locked", binary=locked, access_token=loopback_auth.new_token())
    try:
        opened = Proc(tmp_path / "official", binary=official)
        try:
            assert loopback_auth.door_state(closed.url) == loopback_auth.DOOR_CLOSED
            assert loopback_auth.door_state(opened.url) == loopback_auth.DOOR_OPEN
            nobody = f"http://127.0.0.1:{_free_port()}"
            assert loopback_auth.door_state(nobody) == loopback_auth.DOOR_UNKNOWN
        finally:
            opened.stop()
    finally:
        closed.stop()


def test_oxigraph_client_follows_the_token_table(tmp_path: Path, locked: str) -> None:
    token = loopback_auth.new_token()
    p = Proc(tmp_path / "store", binary=locked, access_token=token)

    async def go() -> None:
        loopback_auth.register(p.url, token)
        async with OxigraphClient(OxigraphConfig(base_url=p.url)) as client:
            assert await client.ping() is True
            await client.sparql_update(_INSERT)
            data = await client.sparql_select("SELECT ?o WHERE { ?s ?p ?o }")
            assert [row["o"]["value"] for row in data["results"]["bindings"]] == ["o"]

            # 忘れたあとは、同じクライアントでも通らない（ping は False・読み書きは 401 の例外）
            loopback_auth.forget(p.url)
            assert await client.ping() is False
            with pytest.raises(httpx.HTTPStatusError) as read:
                await client.sparql_select("SELECT ?o WHERE { ?s ?p ?o }")
            assert read.value.response.status_code == 401
            with pytest.raises(httpx.HTTPStatusError) as write:
                await client.sparql_update(_INSERT)
            assert write.value.response.status_code == 401

    try:
        asyncio.run(go())
    finally:
        p.stop()


# -- 外側の子を起こす側 -------------------------------------------------------------------------


def test_spawn_outer_store_locks_the_door(tmp_path: Path, locked: str) -> None:
    url, child = local.spawn_outer_store(locked, tmp_path, door_policy="require")
    try:
        assert url is not None and child is not None
        token = loopback_auth.token_for(url)
        valid = token is not None and len(token) >= loopback_auth.MIN_TOKEN_LEN
        assert valid
        in_argv = any(str(token) in str(a) for a in child.args)  # type: ignore[union-attr]
        assert not in_argv
        assert loopback_auth.door_state(url) == loopback_auth.DOOR_CLOSED
        assert _ask(url).status_code == 401
        auth = loopback_auth.BearerAuth()
        r = httpx.post(url + "/query", content=_ASK, headers=_QUERY, auth=auth)
        assert r.status_code == 200
    finally:
        if child is not None:
            local._terminate(child)


def test_spawn_outer_store_require_refuses_a_build_without_the_check(
    tmp_path: Path, official: str
) -> None:
    port = _free_port()
    url, child = local.spawn_outer_store(official, tmp_path, port=port, door_policy="require")
    try:
        assert (url, child) == (None, None)
        target = f"http://127.0.0.1:{port}"
        assert loopback_auth.door_state(target) == loopback_auth.DOOR_UNKNOWN
        forgotten = loopback_auth.token_for(target) is None
        assert forgotten
    finally:
        if child is not None:
            local._terminate(child)


def test_spawn_outer_store_warn_keeps_an_open_door_and_warns(
    tmp_path: Path, official: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger=local.__name__):
        url, child = local.spawn_outer_store(official, tmp_path, door_policy="warn")
    try:
        assert url is not None and child is not None
        assert loopback_auth.door_state(url) == loopback_auth.DOOR_OPEN
        warned = [
            r
            for r in caplog.records
            if r.levelno == logging.WARNING and "outer-store" in r.getMessage()
        ]
        assert warned
    finally:
        if child is not None:
            local._terminate(child)


def test_clients_follow_the_new_token_after_the_supervisor_restarts(
    tmp_path: Path, locked: str
) -> None:
    url, child = local.spawn_outer_store(locked, tmp_path, door_policy="require")
    assert url is not None and child is not None
    supervisor = local.OuterSupervisor(
        locked, tmp_path, url, child, interval_s=0.2, door_policy="require"
    )
    try:
        first = loopback_auth.token_for(url)
        with httpx.Client(auth=loopback_auth.BearerAuth()) as client:
            assert client.post(url + "/query", content=_ASK, headers=_QUERY).status_code == 200
            supervisor.start()
            child.terminate()
            assert _wait_until(lambda: supervisor.restarts == 1, 30.0), "起こし直されない"

            replaced = loopback_auth.token_for(url) not in (None, first)
            assert replaced
            # 作り直していない同じクライアントが、新しい合言葉で通る
            assert client.post(url + "/query", content=_ASK, headers=_QUERY).status_code == 200
        assert _ask(url).status_code == 401
        assert _ask(url, {"Authorization": f"Bearer {first}"}).status_code == 401
    finally:
        if supervisor._thread.is_alive():
            supervisor.stop()
            # 起こし直しの途中で止めた場合も、その子まで終わらせる
            supervisor._thread.join(timeout=30.0)
        local._terminate(supervisor.child)


# -- 外へつなげないかの確かめ -------------------------------------------------------------------


def test_net_check_is_the_same_with_the_token_registered(tmp_path: Path, locked: str) -> None:
    token = loopback_auth.new_token()
    plain = Proc(tmp_path / "plain", binary=locked)
    try:
        before = asyncio.run(nc.run_probe(plain.url))
    finally:
        plain.stop()
    p = Proc(tmp_path / "locked", binary=locked, access_token=token)
    try:
        loopback_auth.register(p.url, token)
        v = asyncio.run(nc.run_probe(p.url))
        assert before.kind == v.kind == nc.SEALED, v.detail
    finally:
        p.stop()


def test_net_check_never_says_sealed_when_it_is_refused(tmp_path: Path, locked: str) -> None:
    """合言葉の登録が無いと確かめの要求は全部断られる。その返事を「つなげない」と数えない。"""
    p = Proc(tmp_path / "locked", binary=locked, access_token=loopback_auth.new_token())
    try:
        v = asyncio.run(nc.run_probe(p.url))
        assert v.kind == nc.UNKNOWN, v.detail
        assert v.note == "store_not_answering" and v.store_alive is False
        assert v.load_reply.status == v.service_reply.status == 401
    finally:
        p.stop()


# -- asterism-local を通す -----------------------------------------------------------------------


def _processes() -> list[tuple[int, int, str]]:
    out = subprocess.run(
        ["ps", "-eo", "pid=,ppid=,command="], capture_output=True, text=True, check=True
    ).stdout
    rows = []
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3:
            rows.append((int(parts[0]), int(parts[1]), parts[2]))
    return rows


def _ps_children_commands(parent_pid: int) -> dict[int, str]:
    return {pid: cmd for pid, ppid, cmd in _processes() if ppid == parent_pid}


def _left_under(root: Path) -> dict[int, str]:
    """この検査の一時フォルダを指したまま残っているプロセス。"""
    return {pid: cmd for pid, _ppid, cmd in _processes() if str(root) in cmd}


_TOKEN_IN_ENV = re.compile(
    rf"(?:^|[\s\x00]){re.escape(loopback_auth.OXIGRAPH_TOKEN_ENV)}=([A-Za-z0-9_-]+)"
)


def _token_given_to(pid: int) -> str | None:
    """起こした子が、起動のときに受け取った合言葉（読めなければ None）。

    この検査が起こした、同じ利用者の子なので読める（Linux は ``/proc``、ほかは ``ps -E``）。
    値は「ログに出ていない」を確かめるためだけに使い、失敗時の文には出さない。
    """
    environ = Path(f"/proc/{pid}/environ")
    if environ.exists():
        text = environ.read_bytes().decode("utf-8", "replace")
    else:
        text = subprocess.run(
            ["ps", "-E", "-ww", "-o", "command=", "-p", str(pid)], capture_output=True, text=True
        ).stdout
    found = _TOKEN_IN_ENV.search(text)
    return found.group(1) if found else None


class _Local:
    """``asterism-local`` を 1 つ起こす。出力はファイルへ受ける（パイプを詰まらせない）。"""

    def __init__(self, root: Path, env_extra: dict[str, str], log_level: str = "warning") -> None:
        self.root = root
        self.home = root / "home"
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.output_path = root / "asterism-local.out"
        #: 起きているのを見た子（番号 → コマンドの行）
        self.kids: dict[int, str] = {}
        drop = (
            "CSV2RDF_OXIGRAPH_URL",
            "ASTERISM_INNER_STORE_URL",
            "ASTERISM_OUTER_STORE_URL",
            "ASTERISM_OUTER_NET_POLICY",
        )
        env = {k: v for k, v in os.environ.items() if k not in drop}
        # PDF を読み取る部品の置き場も、この検査の中へ（利用者の置き場の物を起こさない・触らない）
        env["ASTERISM_PDF_RUNTIME_DIR"] = str(root / "pdf-runtime")
        env.update(env_extra)
        with open(self.output_path, "wb") as out:
            self.proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "asterism_api.local",
                    "--port",
                    str(self.port),
                    "--data-dir",
                    str(self.home),
                    "--no-browser",
                    "--no-ask",
                    "--no-mcp",
                    "--log-level",
                    log_level,
                ],
                env=env,
                stdout=out,
                stderr=subprocess.STDOUT,
            )

    def output(self) -> str:
        return self.output_path.read_text("utf-8", "replace")

    def shown(self) -> str:
        """失敗時の文に載せる出力（合言葉らしい物は伏せる）。"""
        return re.sub(r"Bearer \S+", "Bearer ***", self.output())

    def wait_healthy(self, timeout_s: float = 60.0) -> dict:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline and self.proc.poll() is None:
            self.watch_children()
            with contextlib.suppress(httpx.HTTPError):
                r = httpx.get(self.url + "/health", timeout=2.0)
                if r.status_code == 200:
                    return r.json()
            time.sleep(0.2)
        pytest.fail(f"asterism-local did not become ready:\n{self.shown()}")

    def watch_children(self) -> None:
        if self.proc.poll() is None:
            self.kids.update(_ps_children_commands(self.proc.pid))

    def left(self) -> set[int]:
        """残っている子。控えた番号（コマンドの行も同じ物）と、一時フォルダを指す物。"""
        alive = {pid: cmd for pid, _ppid, cmd in _processes()}
        same = {pid for pid, cmd in self.kids.items() if alive.get(pid) == cmd}
        return same | set(_left_under(self.root))

    def stop(self) -> None:
        self.watch_children()
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=20.0)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5.0)
        # 親が止め損ねた子は、番号で止める
        for pid in self.left():
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


@pytest.fixture
def start_local(tmp_path: Path) -> Iterator[Callable[..., _Local]]:
    if not _HAS_PS:
        pytest.skip("no `ps` on this platform")
    started: list[_Local] = []

    def start(env_extra: dict[str, str], log_level: str = "warning") -> _Local:
        app = _Local(tmp_path, env_extra, log_level)
        started.append(app)
        return app

    try:
        yield start
    finally:
        for app in started:
            app.stop()


def test_local_product_form_locks_both_stores(
    start_local: Callable[..., _Local], locked: str
) -> None:
    app = start_local(
        {
            "ASTERISM_OXIGRAPH_BIN": locked,
            "ASTERISM_OXIGRAPH_OUTER_BIN": locked,
            "ASTERISM_OUTER_NET_POLICY": "require",
        },
        log_level="debug",  # いちばん細かい出力でも、合言葉が出ない事を下で見る
    )
    body = app.wait_healthy()
    assert body["oxigraph"] is True
    deadline = time.monotonic() + 90.0
    while body["outer_store"] != "ok" and time.monotonic() < deadline:
        time.sleep(0.3)
        body = httpx.get(app.url + "/health", timeout=3.0).json()
    assert body["outer_store"] == "ok", body

    kids = _ps_children_commands(app.proc.pid)
    ports = {}
    tokens: dict[str, str | None] = {}
    for folder, tail in (
        ("oxigraph_store", ""),
        ("oxigraph_outer", rf" --timeout-s {local.OUTER_QUERY_TIMEOUT_S}"),
    ):
        # 決まった引数だけ（合言葉は引数に載らない）
        argv = re.compile(
            rf"{re.escape(locked)} serve --location \S+/{folder} --bind 127\.0\.0\.1:(\d+){tail}"
        )
        found = [(pid, m) for pid, cmd in kids.items() if (m := argv.fullmatch(cmd))]
        assert len(found) == 1, (folder, len(kids))
        ports[folder] = int(found[0][1].group(1))
        tokens[folder] = _token_given_to(found[0][0])
    # Oxigraph の子は 2 つだけ
    assert sum(cmd.startswith(locked + " ") for cmd in kids.values()) == 2
    # 合言葉は、環境変数で渡っている。長さは足りていて、2 つのストアで別の値
    given = [t for t in tokens.values() if t]
    assert len(given) == 2, sorted(k for k, t in tokens.items() if not t)
    assert all(len(t) >= loopback_auth.MIN_TOKEN_LEN for t in given)
    assert len(set(given)) == 2

    for folder, port in ports.items():
        url = f"http://127.0.0.1:{port}"
        assert _ask(url).status_code == 401, folder
        r = httpx.post(url + "/update", content=_INSERT, headers=_UPDATE)
        assert r.status_code == 401, folder

    app.watch_children()
    app.proc.send_signal(signal.SIGTERM)
    app.proc.wait(timeout=20.0)
    assert _wait_until(lambda: not app.left(), 5.0), "子が残っている"
    logs = [p for p in (app.home / "logs").rglob("*") if p.is_file()]
    assert logs
    # 細かい出力になっている（ストアへの要求が 1 行ずつ出る）
    assert "HTTP Request: " in app.output()
    for path in [app.output_path, *logs]:
        text = path.read_text("utf-8", "replace")
        leaked = "Bearer " in text or any(t in text for t in given)
        assert not leaked, path.name


def test_local_product_form_does_not_start_with_an_open_inner_store(
    start_local: Callable[..., _Local], official: str, locked: str
) -> None:
    app = start_local(
        {
            "ASTERISM_OXIGRAPH_BIN": official,
            "ASTERISM_OXIGRAPH_OUTER_BIN": locked,
            "ASTERISM_OUTER_NET_POLICY": "require",
        }
    )
    ended = _wait_until(lambda: app.watch_children() or app.proc.poll() is not None, 60.0)
    if not ended:
        pytest.fail(f"asterism-local did not exit:\n{app.shown()}")
    code = app.proc.returncode
    assert code == 2, app.shown()
    assert "inner-store" in app.output() and "access token" in app.output(), app.shown()
    assert _wait_until(lambda: not app.left(), 5.0), "子が残っている"


def test_local_dev_form_starts_and_warns_about_the_open_inner_store(
    start_local: Callable[..., _Local], official: str, locked: str
) -> None:
    app = start_local(
        {"ASTERISM_OXIGRAPH_BIN": official, "ASTERISM_OXIGRAPH_OUTER_BIN": locked}
    )
    app.wait_healthy()
    warned = any(
        "inner-store" in line and "does not check the access token" in line
        for line in app.output().splitlines()
    )
    assert warned, app.shown()
    app.watch_children()
    app.proc.send_signal(signal.SIGTERM)
    app.proc.wait(timeout=20.0)
    assert _wait_until(lambda: not app.left(), 5.0), "子が残っている"
