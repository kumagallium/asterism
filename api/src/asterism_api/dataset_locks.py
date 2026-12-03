# ruff: noqa: E501, RUF001
"""同じデータセットの公開の状態・版・線を変える操作は、同時に 1 つだけにする（P0 Step 5・ADR §17.13）。

データセットの鍵ごとの ``asyncio.Lock`` を持つ小さな台帳。取り下げ・公開へ戻す・削除・公開・追記・名前だけの
公開し直し（上げ直し ``resync_rows`` は中の公開が取る）が、**最初に**取る。取れなかったら、短く待ってから
409 ``dataset.busy`` で断る（何も変えない）。

* 錠は、プロセスの中だけ（アプリのプロセスが 1 つである事が前提。worker を増やすと効かない）
* 複数のデータセットに関わる操作（ハブを外す）は、鍵の文字列の順に全部取る（デッドロックを作らない）
* 裏で走る物（足す向きのあとの外側の合わせ・掃除・起動の片付け）は取らない（写す役の錠と進行中の印が守る）
* 再入できない: 錠を持ったまま、同じデータセットの別の錠つきの操作を呼ばない
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import AsyncIterator
from typing import Any, Final

#: 利用者に見える文（画面の文は UI の辞書の ``dataset.busy``。ここは返事の ``message``）。
BUSY_MESSAGE: Final[str] = (
    "このデータセットは、別の操作の途中です。少し待ってから、もう一度押してください（操作は行っていません）"
)
BUSY_CODE: Final[str] = "dataset.busy"

DEFAULT_WAIT_S: Final[float] = 2.0


class DatasetBusy(Exception):
    """同じデータセットを変える別の操作が進んでいて、錠を取れなかった。何も変えていない。"""

    def __init__(self) -> None:
        super().__init__(BUSY_MESSAGE)


class DatasetLocks:
    """データセットの鍵 → 錠 の台帳。使われなくなった鍵は台帳から消す。"""

    def __init__(self, wait_s: float | None = None) -> None:
        if wait_s is None:
            try:
                wait_s = float(os.environ.get("ASTERISM_DATASET_BUSY_WAIT_S") or DEFAULT_WAIT_S)
            except ValueError:
                wait_s = DEFAULT_WAIT_S
        self.wait_s: float = max(0.0, wait_s)
        self._locks: dict[str, asyncio.Lock] = {}
        self._users: dict[str, int] = {}  # 持っている＋待っている数（0 になったら台帳から消す）

    def held(self, dataset_id: str) -> bool:
        lock = self._locks.get(dataset_id)
        return lock is not None and lock.locked()

    async def _acquire(self, key: str, wait_s: float) -> None:
        lock = self._locks.get(key)
        if lock is None:
            lock = self._locks[key] = asyncio.Lock()
        self._users[key] = self._users.get(key, 0) + 1
        try:
            if wait_s <= 0:
                if lock.locked():
                    raise DatasetBusy
                await lock.acquire()
            else:
                try:
                    await asyncio.wait_for(lock.acquire(), wait_s)
                except TimeoutError as exc:
                    raise DatasetBusy from exc
        except BaseException:
            self._forget(key)
            raise

    def _forget(self, key: str) -> None:
        n = self._users.get(key, 1) - 1
        if n <= 0:
            self._users.pop(key, None)
            self._locks.pop(key, None)
        else:
            self._users[key] = n

    def _release(self, key: str) -> None:
        lock = self._locks.get(key)
        if lock is not None and lock.locked():
            lock.release()
        self._forget(key)

    @contextlib.asynccontextmanager
    async def hold(self, *dataset_ids: str, wait_s: float | None = None) -> AsyncIterator[None]:
        """鍵の文字列の順に全部取る。1 つでも取れなければ、取った分を放して :class:`DatasetBusy`。
        中で例外・取り消しがあっても、必ず放す。"""
        keys = sorted({k for k in dataset_ids if k})
        wait = self.wait_s if wait_s is None else max(0.0, wait_s)
        taken: list[str] = []
        try:
            for k in keys:
                await self._acquire(k, wait)
                taken.append(k)
            yield
        finally:
            for k in reversed(taken):
                self._release(k)


_ATTR = "_asterism_dataset_locks"


def locks_of(client: Any) -> DatasetLocks:
    """アプリの 1 つのストアの口（``app.state.client``）に付く台帳。無ければ作る。
    付けられない口（検査の代役）には、その場かぎりの台帳（実質、守らない）を返す。"""
    got = getattr(client, _ATTR, None)
    if isinstance(got, DatasetLocks):
        return got
    fresh = DatasetLocks()
    with contextlib.suppress(AttributeError, TypeError):
        setattr(client, _ATTR, fresh)
    return fresh
