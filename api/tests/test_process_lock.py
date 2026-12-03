# ruff: noqa: E501
"""アプリのプロセスは、同じデータの根で 1 つだけ（ADR §17.13）。"""

from __future__ import annotations

import errno
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from asterism_api import process_lock
from tests.outer_real import real_pair  # noqa: F401  (fixture)
from tests.test_outer_startup import _wait_outer_built
from tests.test_retired_points_matrix import _app, _status


def test_a_second_process_lock_on_the_same_root_is_refused_until_the_first_is_released(
    tmp_path: Path,
) -> None:
    first = process_lock.acquire(tmp_path)
    with pytest.raises(process_lock.AlreadyRunning) as e:
        process_lock.acquire(tmp_path)
    assert str(e.value) == process_lock.ALREADY_RUNNING_MESSAGE
    assert str(tmp_path) not in str(e.value)  # パスを出さない
    process_lock.acquire(tmp_path / "other").release()  # 別の根は握れる
    first.release()
    first.release()  # 2 回放しても害は無い
    process_lock.acquire(tmp_path).release()


def test_the_lock_is_free_after_a_crashed_process_even_if_the_file_remains(tmp_path: Path) -> None:
    code = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from asterism_api import process_lock\n"
        "process_lock.acquire(Path(sys.argv[1]))\n"
        "print('held', flush=True)\n"
        "time.sleep(60)\n"
    )
    p = subprocess.Popen([sys.executable, "-c", code, str(tmp_path)], stdout=subprocess.PIPE, text=True)
    try:
        assert p.stdout is not None and p.stdout.readline().strip() == "held"
        with pytest.raises(process_lock.AlreadyRunning):
            process_lock.acquire(tmp_path)  # 別のプロセスが握っている間は断る
        p.kill()  # 落ちた（後始末なし）
        p.wait(timeout=10)
        assert (tmp_path / process_lock.LOCK_FILE_NAME).exists()  # 印のファイルは残っている
        process_lock.acquire(tmp_path).release()  # それでも起こせる
    finally:
        if p.poll() is None:
            p.kill()
            p.wait(timeout=10)


def test_a_second_app_on_the_same_data_root_fails_to_start_and_the_first_one_ending_frees_it(
    tmp_path: Path, real_pair  # noqa: F811
) -> None:
    inner, outer = real_pair
    with TestClient(_app(tmp_path, inner, outer)) as c:
        _wait_outer_built(outer)
        assert c.get("/health").status_code == 200
        with (
            pytest.raises(process_lock.AlreadyRunning),
            TestClient(_app(tmp_path, inner, outer)),
        ):
            raise AssertionError("2 つ目が起動してはいけない")
        assert c.get("/health").status_code == 200  # 1 つ目は無事
    with TestClient(_app(tmp_path, inner, outer)) as c2:  # 1 つ目が終われば起こせる
        _wait_outer_built(outer)
        for _ in range(30):
            if _status(c2, "https://example.org/none") != 503:
                break
            time.sleep(0.3)
        assert c2.get("/health").status_code == 200


# ---------------------------------------------------------------------------
# デスクトップ（asterism-local）も握る・PID を書く・握れなければ決まった終了コード


_HOLD = (
    "import sys, time\n"
    "from pathlib import Path\n"
    "from asterism_api import process_lock\n"
    "process_lock.acquire(Path(sys.argv[1]))\n"
    "print('held', flush=True)\n"
    "time.sleep(60)\n"
)


def _hold_in_another_process(root: Path) -> subprocess.Popen[str]:
    p = subprocess.Popen([sys.executable, "-c", _HOLD, str(root)], stdout=subprocess.PIPE, text=True)
    assert p.stdout is not None and p.stdout.readline().strip() == "held"
    return p


def test_the_lock_file_holds_the_pid_of_the_process_that_holds_it(tmp_path: Path) -> None:
    import os

    lock = process_lock.acquire(tmp_path)
    try:
        assert (tmp_path / process_lock.LOCK_FILE_NAME).read_text().strip() == str(os.getpid())
        with pytest.raises(process_lock.AlreadyRunning):
            process_lock.acquire(tmp_path)
        # 握れなかった側は、握っている側の PID を消さない
        assert (tmp_path / process_lock.LOCK_FILE_NAME).read_text().strip() == str(os.getpid())
    finally:
        lock.release()
    # 握り直したら、前より長い PID が残っていても、新しい PID だけになる
    (tmp_path / process_lock.LOCK_FILE_NAME).write_text("9999999999999999\n")
    again = process_lock.acquire(tmp_path)
    assert (tmp_path / process_lock.LOCK_FILE_NAME).read_text().strip() == str(os.getpid())
    again.release()


def test_the_pid_in_the_file_is_the_holders_not_the_parents(tmp_path: Path) -> None:
    p = _hold_in_another_process(tmp_path)
    try:
        assert (tmp_path / process_lock.LOCK_FILE_NAME).read_text().strip() == str(p.pid)
    finally:
        p.kill()
        p.wait(timeout=10)


def test_asterism_local_ends_with_the_fixed_exit_code_when_the_root_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """製品の入口（asterism-local の main）は、ストアを起こす前・置き場のほかの物を触る前に握る。"""
    from asterism_api import local

    def _must_not_run(*_a: object, **_k: object) -> None:
        raise AssertionError("握れなかったのに、ストアを起こそうとした")

    monkeypatch.setattr(local, "find_oxigraph_binary", _must_not_run)
    monkeypatch.setattr(local, "spawn_oxigraph", _must_not_run)
    home = tmp_path / "home"
    p = _hold_in_another_process(home)
    try:
        assert local.main(["--data-dir", str(home), "--no-browser"]) == process_lock.EXIT_ALREADY_RUNNING == 75
        assert not (home / "write_token").exists()  # 置き場のほかの物を触っていない
    finally:
        p.kill()
        p.wait(timeout=10)


def test_the_real_command_ends_with_75_and_the_sentence(tmp_path: Path) -> None:
    p = _hold_in_another_process(tmp_path / "home")
    try:
        done = subprocess.run(
            [sys.executable, "-m", "asterism_api.local", "--data-dir", str(tmp_path / "home"), "--no-browser", "--no-ask"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert done.returncode == 75
        assert process_lock.ALREADY_RUNNING_MESSAGE in done.stderr + done.stdout
    finally:
        p.kill()
        p.wait(timeout=10)


def test_asterism_local_lets_go_of_the_mark_even_when_it_ends_early(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ストアの実行ファイルが無くて早く終わる形でも、印を放す（同じプロセスで続けて起こせる）。"""
    from asterism_api import local

    monkeypatch.delenv("CSV2RDF_OXIGRAPH_URL", raising=False)
    monkeypatch.delenv("ASTERISM_OXIGRAPH_BIN", raising=False)
    monkeypatch.delenv("ASTERISM_INNER_STORE_URL", raising=False)
    monkeypatch.setattr(local, "find_oxigraph_binary", lambda: None)
    home = tmp_path / "home"
    assert local.main(["--data-dir", str(home), "--no-browser"]) == 2
    assert local.main(["--data-dir", str(home), "--no-browser"]) == 2  # 握れずに 75 にならない
    process_lock.acquire(home).release()


def test_building_the_local_app_directly_does_not_take_the_mark(tmp_path: Path) -> None:
    """握るのは製品の入口だけ。検査が同じ置き場で ``build_local_app`` を何度も組んでも、
    別のプロセスが握っていても、落ちない。"""
    from asterism_api.local import build_local_app
    from tests.test_local import _LOCAL_URL, _TEST_TOKEN, _fake_oxigraph, _settings

    p = _hold_in_another_process(tmp_path)
    try:
        for _ in range(2):
            app = build_local_app(
                token=_TEST_TOKEN,
                ui_dist=None,
                settings=_settings(tmp_path),
                oxigraph_client=_fake_oxigraph(),
                start_watcher=False,
            )
            with TestClient(app, base_url=_LOCAL_URL) as c:
                assert c.get("/health").status_code in (200, 503)
    finally:
        p.kill()
        p.wait(timeout=10)


# ---------------------------------------------------------------------------
# 殻が読む印の中身（PID・ポート・殻の PID）・正常終了で消す・asterism-api の入口が握る（75）


def test_the_mark_records_pid_port_and_the_shell_pid_and_is_emptied_on_a_normal_end(tmp_path: Path) -> None:
    import os

    lock = process_lock.acquire(
        tmp_path, port=8765, shell_pid=4321, shell_start="Mon Dec 1 00:00:00 2026"
    )
    mark = tmp_path / process_lock.LOCK_FILE_NAME
    assert mark.read_text().split("\n") == [
        str(os.getpid()),
        "8765",
        "4321",
        "Mon Dec 1 00:00:00 2026",
        "",
    ]
    lock.release()
    assert mark.read_text() == ""  # 古い PID を、殻が手掛かりにしない
    # 無い欄は空行（手で起こした・サーバの形）
    process_lock.acquire(tmp_path).release()
    lock = process_lock.acquire(tmp_path)
    assert mark.read_text().split("\n") == [str(os.getpid()), "", "", "", ""]
    lock.release()


def test_the_shell_start_comes_only_from_one_printable_line() -> None:
    f = process_lock.shell_start_from_env
    assert f({process_lock.SHELL_START_ENV: "Mon Dec  1 00:00:00 2026"}) == "Mon Dec 1 00:00:00 2026"
    assert f({process_lock.SHELL_START_ENV: "a\nb"}) == "a b"  # 改行は 1 行に畳む（行を足させない）
    for bad in ("", "   ", "x" * 65, "Mon\x00Dec", "月曜"):
        assert f({process_lock.SHELL_START_ENV: bad}) is None, bad
    assert f({}) is None


def test_the_shell_pid_comes_only_from_a_plain_number_in_the_environment() -> None:
    f = process_lock.shell_pid_from_env
    assert f({process_lock.SHELL_PID_ENV: "4321"}) == 4321
    for bad in ("", "0", "1", "-5", "abc", "12 3"):
        assert f({process_lock.SHELL_PID_ENV: bad}) is None, bad
    assert f({}) is None


def test_asterism_local_writes_its_port_and_the_shell_pid_it_was_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from asterism_api import local

    seen: dict[str, str] = {}

    def _stop_here(*_a: object, **_k: object) -> None:
        seen["mark"] = (tmp_path / "home" / process_lock.LOCK_FILE_NAME).read_text()
        raise RuntimeError("stop")

    monkeypatch.setenv(process_lock.SHELL_PID_ENV, "4321")
    monkeypatch.setenv(process_lock.SHELL_START_ENV, "Mon Dec 1 00:00:00 2026")
    monkeypatch.setattr(local, "find_oxigraph_binary", _stop_here)
    monkeypatch.delenv("CSV2RDF_OXIGRAPH_URL", raising=False)
    monkeypatch.delenv("ASTERISM_INNER_STORE_URL", raising=False)
    with pytest.raises(RuntimeError):
        local.main(["--data-dir", str(tmp_path / "home"), "--port", "8123", "--no-browser"])
    assert seen["mark"].split("\n")[1:4] == ["8123", "4321", "Mon Dec 1 00:00:00 2026"]
    process_lock.acquire(tmp_path / "home").release()  # 例外で終わっても放している


def test_the_api_entry_takes_the_mark_before_uvicorn_and_ends_with_75_when_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``--workers`` の子が起動に失敗すると親は 0 で終わるので、入口で握る（F4）。"""
    from asterism_api import main as main_mod

    monkeypatch.setenv("ASTERISM_API_TOKEN", "k")
    monkeypatch.delenv("ASTERISM_SINGLE_USER", raising=False)
    monkeypatch.setenv("ASTERISM_DATA_ROOT", str(tmp_path))
    started: list[str] = []

    def _run(*_a: object, **_k: object) -> None:
        started.append((tmp_path / process_lock.LOCK_FILE_NAME).read_text())
        with pytest.raises(process_lock.AlreadyRunning):
            process_lock.acquire(tmp_path)  # 起動の間は握っている

    monkeypatch.setattr("uvicorn.run", _run)
    assert main_mod._main(["--port", "8123"]) == 0
    assert started and started[0].split("\n")[1] == "8123"
    process_lock.acquire(tmp_path).release()  # 終わったら放している

    p = _hold_in_another_process(tmp_path)
    try:
        started.clear()
        assert main_mod._main(["--port", "8123"]) == process_lock.EXIT_ALREADY_RUNNING == 75
        assert not started  # 起動に進まない
        assert process_lock.ALREADY_RUNNING_MESSAGE in capsys.readouterr().err
    finally:
        p.kill()
        p.wait(timeout=10)


def test_the_lifespan_does_not_take_the_mark_the_entry_already_holds(tmp_path: Path, real_pair, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """入口が握った同じプロセスの ``lifespan`` は、握り直さない（自分で自分を断らない）。"""
    import os

    from tests.test_retired_points_matrix import _settings

    inner, outer = real_pair
    root = _settings(tmp_path, inner, outer).data_root
    assert root is not None
    held = process_lock.acquire(root)
    try:
        with pytest.raises(process_lock.AlreadyRunning), TestClient(_app(tmp_path, inner, outer)):
            raise AssertionError("入口が握っていなければ、lifespan が握ろうとして断られる")
        monkeypatch.setenv(process_lock.HELD_BY_ENTRY_ENV, str(os.getpid()))
        with TestClient(_app(tmp_path, inner, outer)) as c:
            assert c.get("/health").status_code in (200, 503)
    finally:
        held.release()


@pytest.mark.parametrize("err", [errno.EACCES, errno.EROFS, errno.EMFILE, errno.ENOLCK])
def test_other_lock_errors_are_not_already_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, err: int
) -> None:
    """``flock`` の誤りのうち「ほかが握っている」（EWOULDBLOCK／EAGAIN）だけを「すでに動いています」に。
    ほかは「置き場が使えない」（殻が持ち主を探して止める道に入らない）。"""
    import fcntl

    def fail(*_a: object) -> None:
        raise OSError(err, "x")

    monkeypatch.setattr(fcntl, "flock", fail)
    with pytest.raises(process_lock.LockUnavailable) as e:
        process_lock.acquire(tmp_path)
    assert str(e.value) == process_lock.LOCK_UNAVAILABLE_MESSAGE
    assert not isinstance(e.value, process_lock.AlreadyRunning)


@pytest.mark.parametrize("err", [errno.EWOULDBLOCK, errno.EAGAIN])
def test_held_errors_are_already_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, err: int
) -> None:
    import fcntl

    def fail(*_a: object) -> None:
        raise OSError(err, "x")

    monkeypatch.setattr(fcntl, "flock", fail)
    with pytest.raises(process_lock.AlreadyRunning):
        process_lock.acquire(tmp_path)


def test_a_data_root_that_cannot_be_made_is_not_already_running(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")
    with pytest.raises(process_lock.LockUnavailable):
        process_lock.acquire(blocker / "root")  # 親がファイルで作れない
