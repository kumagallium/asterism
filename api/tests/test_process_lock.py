# ruff: noqa: E501
"""アプリのプロセスは、同じデータの根で 1 つだけ（ADR §17.13）。"""

from __future__ import annotations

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
    process_lock.acquire(tmp_path).release()
    assert (tmp_path / process_lock.LOCK_FILE_NAME).read_text().strip() == str(os.getpid())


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
