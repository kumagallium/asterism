# ruff: noqa: E501, RUF001
"""アプリのプロセスは、同じデータの根で 1 つだけ（ADR §17.13・P0 Step 5）。

データセットごとの錠（``dataset_locks``）はプロセスの中だけなので、プロセスが 2 つ以上動くと守りが効かない。
起こし方（``uvicorn --workers N``・``WEB_CONCURRENCY``・gunicorn・別のコンテナが同じボリュームを使う形）に
依らず確かめるため、データの根に ``asterism-api.lock`` を作り、起動のとき OS の排他（``flock``／
Windows は ``msvcrt.locking``）で握る。握れなければ、決まった文で起動を失敗にする。
プロセスが落ちれば OS が放すので、印のファイルが残っていても次は起こせる。

握る場所は、サーバの形の lifespan と、デスクトップの製品の入口（``asterism-local`` の ``main``）の 2 つ。
どちらも「データの置き場 1 つに、アプリのプロセス 1 つ」を守る（置き場には、ストア以外の控え・台帳も在る）。
握ったあと、印のファイルに握っているプロセスの PID（と待ち受けのポート）を書く。デスクトップの殻は、持ち主の殻が死んだ古い
バックエンド（と自分の子）を止めるとき、これを手掛かりにする（読む側は、その PID が今もアプリのバックエンドである事を
コマンドラインで確かめてから使う。PID の使い回しで無関係なプロセスを止めない）。

``asterism-outer``（別のコマンドで合わせを走らせる物）は、この印を握らない。
``build_local_app`` / ``build_app`` を直に組む検査も握らない（同じ置き場で何度も組むため）。
"""

from __future__ import annotations

import contextlib
import errno
import os
from pathlib import Path
from typing import Final

LOCK_FILE_NAME: Final[str] = "asterism-api.lock"

#: ``asterism-local`` が「握れなかった」ことを殻へ伝える終了コード（EX_TEMPFAIL）。
#: 殻（desktop/src-tauri）の ``EXIT_ALREADY_RUNNING`` と同じ値。
EXIT_ALREADY_RUNNING: Final[int] = 75

#: ``asterism-api`` の入口（``_main``）が、起動の前に握ったことを、同じプロセスの ``lifespan`` へ伝える環境変数
#: （値は握っているプロセスの PID。別の PID＝``--workers`` の子では効かず、子は握ろうとして断られる）。
HELD_BY_ENTRY_ENV: Final[str] = "ASTERISM_PROCESS_LOCK_HELD_BY"

#: 起動を断る文（パス・内部の名前を出さない）
ALREADY_RUNNING_MESSAGE: Final[str] = (
    "同じデータの置き場で、アプリがすでに動いています。アプリは 1 つだけ起こしてください"
    "（複数の worker・複数のコンテナで同じデータを使えません）"
)


#: 握れなかった理由が「ほかのプロセスが握っている」と分からないとき（権限・読み取り専用・ファイルの数の上限など）の文
LOCK_UNAVAILABLE_MESSAGE: Final[str] = (
    "データの置き場を使えません。置き場の場所と、書き込みの権限を確かめてください"
)

#: 「ほかのプロセスが握っている」を表す errno（``flock`` は EWOULDBLOCK／EAGAIN、
#: Windows の ``msvcrt.locking`` は EACCES／EDEADLOCK）
_HELD_ERRNOS: Final[frozenset[int]] = frozenset(
    e
    for e in (
        getattr(errno, "EWOULDBLOCK", None),
        getattr(errno, "EAGAIN", None),
    )
    if e is not None
)
_HELD_ERRNOS_NT: Final[frozenset[int]] = frozenset(
    e
    for e in (getattr(errno, "EACCES", None), getattr(errno, "EDEADLOCK", None), getattr(errno, "EDEADLK", None))
    if e is not None
)


class AlreadyRunning(RuntimeError):
    """同じデータの根で、ほかのプロセスがすでに動いている。"""

    def __init__(self) -> None:
        super().__init__(ALREADY_RUNNING_MESSAGE)


class LockUnavailable(RuntimeError):
    """印を握れなかったが、ほかのプロセスが握っているとは言えない（置き場が使えない）。
    「すでに動いています」と言わない（殻の 75 の扱い＝持ち主を探す道に入らない）。"""

    def __init__(self) -> None:
        super().__init__(LOCK_UNAVAILABLE_MESSAGE)


def _held_by_another(exc: OSError, *, windows: bool) -> bool:
    return exc.errno in (_HELD_ERRNOS_NT if windows else _HELD_ERRNOS)


class ProcessLock:
    def __init__(self, fd: int) -> None:
        self._fd: int | None = fd

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        # 通常の終了では、PID（と場所）を消してから放す（殻が古い値を手掛かりにしないように）。
        # 握っている間にだけ消す。落ちたときは消えず、殻は「今握っているか」を先に確かめる。
        with contextlib.suppress(OSError):
            os.ftruncate(fd, 0)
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


def acquire(
    data_root: Path,
    *,
    port: int | None = None,
    shell_pid: int | None = None,
    shell_start: str | None = None,
) -> ProcessLock:
    """握る。ほかのプロセスが握っていれば :class:`AlreadyRunning`、置き場が使えない（権限など）なら
    :class:`LockUnavailable`。ファイルが残っていても、握っている物が無ければ握れる。

    ``port``: 待ち受けの場所。PID と一緒に書く（記録のため。殻は止めるかどうかを ``/health`` で決めない）。
    ``shell_pid``: このプロセスを起こした殻の PID（殻が環境変数 ``ASTERISM_SHELL_PID`` で渡す）。殻が死んでいる孤児を、殻が穏やかに止めるための手掛かり。
    ``shell_start``: その殻の起動時刻（殻が ``ASTERISM_SHELL_START`` で渡す・``ps`` の ``lstart``）。殻が落ちて PID が別のプロセスに
    使い回されても、起動時刻が違うので、殻は孤児と見分けられる。
    印の中身は 4 行（PID・ポート・殻の PID・殻の起動時刻。無い欄は空行）。"""
    try:
        data_root.mkdir(parents=True, exist_ok=True)
        fd = os.open(data_root / LOCK_FILE_NAME, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as exc:
        raise LockUnavailable from exc
    windows = False
    try:
        try:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except ImportError:  # Windows
            import msvcrt

            windows = True
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
    except OSError as exc:
        os.close(fd)
        if _held_by_another(exc, windows=windows):
            raise AlreadyRunning from exc
        raise LockUnavailable from exc
    except BaseException:
        os.close(fd)
        raise
    _write_pid(fd, port, shell_pid, shell_start)
    return ProcessLock(fd)


def _write_pid(
    fd: int, port: int | None, shell_pid: int | None, shell_start: str | None = None
) -> None:
    """握ったあとに、自分の PID を印のファイルへ書く（殻が古いバックエンドを止める手掛かり）。

    Windows は ``msvcrt.locking`` が先頭 1 バイトを読み書き不可にするので書かない（殻の掃除は Unix のみ）。"""
    if os.name == "nt":
        return
    with contextlib.suppress(OSError):
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        record = (
            f"{os.getpid()}\n{port if port is not None else ''}\n{shell_pid if shell_pid else ''}\n"
            f"{shell_start or ''}\n"
        )
        os.write(fd, record.encode("ascii"))


#: 殻が、バックエンドを起こすとき、自分の PID を渡す環境変数（``uv run`` などが間に挟まっても殻を指す）。
SHELL_PID_ENV: Final[str] = "ASTERISM_SHELL_PID"


def shell_pid_from_env(env: dict[str, str] | os._Environ[str]) -> int | None:
    """殻の PID（正の整数だけ）。渡されなければ、手で起こした物として ``None``。"""
    raw = (env.get(SHELL_PID_ENV) or "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 1 else None


#: 殻が、自分の起動時刻を渡す環境変数（``ps -o lstart=`` の値・C ロケール・UTC）。
SHELL_START_ENV: Final[str] = "ASTERISM_SHELL_START"


def shell_start_from_env(env: dict[str, str] | os._Environ[str]) -> str | None:
    """殻の起動時刻（1 行・印字できる ASCII・64 文字まで。空白は 1 つにまとめる）。それ以外は ``None``。"""
    raw = " ".join((env.get(SHELL_START_ENV) or "").split())
    if not raw or len(raw) > 64 or not all(" " <= c <= "~" for c in raw):
        return None
    return raw
