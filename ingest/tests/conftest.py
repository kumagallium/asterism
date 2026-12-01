"""本物の Oxigraph を 2 つ（内側・外側）起こす共通の部品（外側の写しの検査用）。

``ASTERISM_OXIGRAPH_BIN``（なければ PATH の ``oxigraph``）が無ければ、使う検査は飛ばす。
保存先は pytest の一時フォルダ。**利用者のアプリの Oxigraph には触らない**（自分で起こした
別のポートだけを使う）。2 つのプロセスはセッションで 1 回だけ起こし、検査のたびに中身を空にする。
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

# 実行時の見張り: 外側へ写す小さいグラフへ、印の関数を通らずに書く製品の書き手を見つける
os.environ.setdefault("ASTERISM_ASSERT_OUTER_MARKS", "1")


def oxigraph_binary() -> str | None:
    override = (os.environ.get("ASTERISM_OXIGRAPH_BIN") or "").strip()
    if override:
        path = Path(override).expanduser()
        return str(path) if path.is_file() else shutil.which(override)
    return shutil.which("oxigraph")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _Proc:
    def __init__(self, location: Path) -> None:
        binary = oxigraph_binary()
        assert binary is not None
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.location = location
        self.proc = subprocess.Popen(
            [binary, "serve", "--location", str(location), "--bind", f"127.0.0.1:{self.port}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                pytest.fail(f"oxigraph exited early (code {self.proc.returncode})")
            try:
                httpx.get(self.url + "/", timeout=0.5)
                return
            except httpx.HTTPError:
                time.sleep(0.1)
        self.stop()
        pytest.fail("oxigraph did not become ready")

    def clear(self) -> None:
        httpx.post(
            self.url + "/update",
            content="DROP ALL",
            headers={"Content-Type": "application/sparql-update"},
            timeout=60,
        ).raise_for_status()

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)


@pytest.fixture(scope="session")
def _oxi_processes(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[_Proc, _Proc]]:
    if oxigraph_binary() is None:
        pytest.skip("no oxigraph binary (ASTERISM_OXIGRAPH_BIN / PATH)")
    root = tmp_path_factory.mktemp("oxi-pair")
    a, b = _Proc(root / "inner"), _Proc(root / "outer")
    try:
        yield a, b
    finally:
        a.stop()
        b.stop()


@pytest.fixture
def oxi_pair(_oxi_processes: tuple[_Proc, _Proc]) -> tuple[_Proc, _Proc]:
    """（内側, 外側）。どちらも空で渡す。``.url`` を持つ。"""
    a, b = _oxi_processes
    a.clear()
    b.clear()
    return a, b
