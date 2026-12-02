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
