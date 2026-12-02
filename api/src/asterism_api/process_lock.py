# ruff: noqa: E501, RUF001
"""アプリのプロセスは、同じデータの根で 1 つだけ（ADR §17.13・P0 Step 5）。

データセットごとの錠（``dataset_locks``）はプロセスの中だけなので、プロセスが 2 つ以上動くと守りが効かない。
起こし方（``uvicorn --workers N``・``WEB_CONCURRENCY``・gunicorn・別のコンテナが同じボリュームを使う形）に
依らず確かめるため、データの根に ``asterism-api.lock`` を作り、起動のとき OS の排他（``flock``／
Windows は ``msvcrt.locking``）で握る。握れなければ、決まった文で起動を失敗にする。
プロセスが落ちれば OS が放すので、印のファイルが残っていても次は起こせる。

``asterism-outer``（別のコマンドで合わせを走らせる物）は、この印を握らない。
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
from typing import Final

LOCK_FILE_NAME: Final[str] = "asterism-api.lock"

#: 起動を断る文（パス・内部の名前を出さない）
ALREADY_RUNNING_MESSAGE: Final[str] = (
    "同じデータの置き場で、アプリがすでに動いています。アプリは 1 つだけ起こしてください"
    "（複数の worker・複数のコンテナで同じデータを使えません）"
)


class AlreadyRunning(RuntimeError):
    """同じデータの根で、ほかのプロセスがすでに動いている。"""

    def __init__(self) -> None:
        super().__init__(ALREADY_RUNNING_MESSAGE)


class ProcessLock:
    def __init__(self, fd: int) -> None:
        self._fd: int | None = fd

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            try:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
            except ImportError:  # Windows
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)


def acquire(data_root: Path) -> ProcessLock:
    """握る。握れなければ :class:`AlreadyRunning`。ファイルが残っていても、握っている物が無ければ握れる。"""
    data_root.mkdir(parents=True, exist_ok=True)
    fd = os.open(data_root / LOCK_FILE_NAME, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except ImportError:  # Windows
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
    except OSError as exc:
        os.close(fd)
        raise AlreadyRunning from exc
    except BaseException:
        os.close(fd)
        raise
    return ProcessLock(fd)
