# ruff: noqa: RUF001
"""本物の Oxigraph を 2 つ（内側・外側）起こす部品（api のテスト用）。

``ASTERISM_OXIGRAPH_BIN``（なければ PATH の ``oxigraph``）が無ければ飛ばす。保存先は pytest の
一時フォルダ。**利用者のアプリの Oxigraph には触らない**（別のポートを自分で起こす）。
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
from asterism import loopback_auth


def oxigraph_binary() -> str | None:
    override = (os.environ.get("ASTERISM_OXIGRAPH_BIN") or "").strip()
    if override:
        path = Path(override).expanduser()
        return str(path) if path.is_file() else shutil.which(override)
    return shutil.which("oxigraph")


def nohttp_binary() -> str | None:
    """HTTP クライアントなしで組んだ Oxigraph（``ASTERISM_OXIGRAPH_OUTER_BIN``）。無ければ None。
    CI の標準のジョブには無い（組むのに数分かかる）。要る検査は無ければ理由つきで飛ばす。"""
    override = (os.environ.get("ASTERISM_OXIGRAPH_OUTER_BIN") or "").strip()
    if not override:
        return None
    path = Path(override).expanduser()
    return str(path) if path.is_file() else None


def token_binary() -> str | None:
    """合言葉を確かめる組みの Oxigraph（:func:`nohttp_binary` のうち、版に ``+asterism.`` が
    付く物）。無ければ None。"""
    binary = nohttp_binary()
    if binary is None:
        return None
    out = subprocess.run(
        [binary, "--version"], capture_output=True, text=True, timeout=10, check=False
    )
    return binary if "+asterism." in out.stdout + out.stderr else None


class Proc:
    def __init__(
        self,
        location: Path,
        extra_args: list[str] | None = None,
        *,
        binary: str | None = None,
        lan_ip: str | None = None,
        port: int | None = None,
        access_token: str | None = None,
    ) -> None:
        binary = binary or oxigraph_binary()
        assert binary is not None
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = port or int(s.getsockname()[1])
        # lan_ip: 外側が別の網にいる形（compose）の模し。全部の住所で待ち受け、
        # URL は LAN の住所で指す
        self.url = f"http://{lan_ip or '127.0.0.1'}:{self.port}"
        bind_host = "0.0.0.0" if lan_ip else "127.0.0.1"
        # 合言葉は引数でなく環境変数で渡す。親の環境に在る分は写さない
        env = {k: v for k, v in os.environ.items() if k != loopback_auth.OXIGRAPH_TOKEN_ENV}
        self.headers: dict[str, str] = {}
        if access_token is not None:
            env[loopback_auth.OXIGRAPH_TOKEN_ENV] = access_token
            self.headers = {"Authorization": f"Bearer {access_token}"}
        self.proc = subprocess.Popen(
            [
                binary,
                "serve",
                "--location",
                str(location),
                "--bind",
                f"{bind_host}:{self.port}",
                *(extra_args or []),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            try:
                httpx.get(self.url + "/", timeout=0.5)
                return
            except httpx.HTTPError:
                time.sleep(0.1)
        self.stop()
        pytest.fail("oxigraph did not become ready")

    def update(self, q: str) -> None:
        httpx.post(
            self.url + "/update",
            content=q,
            headers={"Content-Type": "application/sparql-update", **self.headers},
            timeout=60,
        ).raise_for_status()

    def select(self, q: str) -> list[dict]:
        r = httpx.post(
            self.url + "/query",
            content=q,
            headers={
                "Content-Type": "application/sparql-query",
                "Accept": "application/sparql-results+json",
                **self.headers,
            },
            timeout=60,
        )
        r.raise_for_status()
        return r.json()["results"]["bindings"]  # type: ignore[no-any-return]

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)


@pytest.fixture
def real_pair(tmp_path: Path) -> Iterator[tuple[Proc, Proc]]:
    """（内側, 外側）。テストごとに新しく起こす（空）。"""
    if oxigraph_binary() is None:
        pytest.skip("no oxigraph binary (ASTERISM_OXIGRAPH_BIN / PATH)")
    a, b = Proc(tmp_path / "inner-store"), Proc(tmp_path / "outer-store")
    try:
        yield a, b
    finally:
        a.stop()
        b.stop()


@pytest.fixture
def real_pair_nohttp(tmp_path: Path) -> Iterator[tuple[Proc, Proc]]:
    """(内側＝公式の物, 外側＝HTTP クライアントなしの物)。後者が無ければ飛ばす。"""
    if oxigraph_binary() is None:
        pytest.skip("no oxigraph binary (ASTERISM_OXIGRAPH_BIN / PATH)")
    nb = nohttp_binary()
    if nb is None:
        pytest.skip(
            "HTTP クライアントなしの Oxigraph が無い（ASTERISM_OXIGRAPH_OUTER_BIN）。"
            "組み方: desktop/scripts/build-outer-oxigraph.sh"
        )
    a, b = Proc(tmp_path / "inner-store"), Proc(tmp_path / "outer-store", binary=nb)
    try:
        yield a, b
    finally:
        a.stop()
        b.stop()
