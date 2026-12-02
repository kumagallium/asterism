# ruff: noqa: E501, RUF001
"""公開データを読む問いを、別のプロセス（子）で読む親の側（ADR ``proposal-confirmation-model.md`` §14.1）。

rdflib（pyparsing）の SPARQL の読みは、スレッドをまたいで安全でない。同じプロセスで読むと、読みが
1 本ずつになり（外の重い問い 1 本の間、中の呼び手が待つ）、読み手が壊れると全部の口に広がる。
そこで読みを**子のプロセス**へ出す。

* 子は ``sparql_reader_child.py``（``python -I <そのファイル>`` で起こし、標準入出力で 1 行ずつやり取り）。
  ``-m`` でなく**ファイルで**起こすのは、``asterism_api`` の ``__init__`` がアプリ全体（fastapi など）を
  引き込み、子の起動が 0.14 秒 → 0.45 秒・メモリが 51 → 92 MB になるため
* ``ReaderSet`` は子を小さい数で持つ（外の呼び手用と中の呼び手用は別の集まり）。子 1 つは同時に 1 本だけ読む
* **壊れたら捨てて作り直す**: 構文の誤りでない失敗・死んだ・形の崩れは、子を止めて新しい子で 1 回だけ読み直す。
  読みに上限の時間を付け、超えたら子ごと止める（読み直さない。決まった打ち切りなので、読み直しても同じ）
* 子を起こせない・起こし直しが続けて失敗するときは :class:`ReaderUnavailable`。呼び手（戸口）は、
  プロセスの中の読み（``_ReadGuard`` の錠つき）へ落とす
* 子へは環境を渡さない（アプリの秘密・ストアの在りか・鍵は子に届かない）。問いの文字列だけを渡し、素の値だけを受ける
"""

from __future__ import annotations

import atexit
import contextlib
import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
import weakref
from dataclasses import dataclass
from typing import Any, Final

logger = logging.getLogger(__name__)

#: 子を起こしてから ``ready`` を返すまでの上限（秒）
DEFAULT_STARTUP_TIMEOUT_S: Final[float] = 10.0
#: 起こせない失敗が続いたら、プロセスの中の読みへ落とす回数と、落ちている間に次に試すまでの間隔（秒）
START_FAILURES_BEFORE_INLINE: Final[int] = 3
INLINE_RETRY_INTERVAL_S: Final[float] = 30.0


@dataclass(frozen=True)
class Parsed:
    """子が返す素の値（木は運ばない）。"""

    kind: str | None
    service: bool
    default: list[str]
    named: list[str]


class ReadRefused(Exception):
    """子が「読めない」と答えた・読みの上限の時間を超えた。``reason`` は決まった語
    （``syntax``・``recursion``・``too_complex``・``shape``・``fault``・``timeout``）。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ReaderUnavailable(Exception):
    """子を使えない（起こせない・起こし直しが続けて失敗した・閉じた）。プロセスの中の読みへ落とす合図。"""


class _Timeout(Exception):
    pass


class _Died(Exception):
    pass


class _StartFailed(Exception):
    pass


def child_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "sparql_reader_child.py")


def spawn_child(nice: int = 0) -> subprocess.Popen[bytes]:
    """子を起こす。環境は空（Windows だけ、起動に要る ``SYSTEMROOT``）・作業の場所は ``/``・標準エラーは捨てる。

    ``-I``: ``PYTHON*`` の環境変数・利用者の site・作業の場所／スクリプトの場所を ``sys.path`` に入れない
    （``asterism_api`` の同名のモジュールに食われない）。呼び出す Python は親と同じ ``sys.executable``
    （束ねたデスクトップでは、束ねた Python）。"""
    exe = sys.executable
    if not exe:
        raise OSError("sys.executable is empty")
    env: dict[str, str] = {}
    if sys.platform == "win32":
        env["SYSTEMROOT"] = os.environ.get("SYSTEMROOT", "")
    return subprocess.Popen(
        [exe, "-I", child_path(), *([str(nice)] if nice else [])],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
        cwd=None if sys.platform == "win32" else "/",
        close_fds=True,
    )


_KINDS: Final[frozenset[str]] = frozenset({"select", "ask", "construct", "describe"})
_ERRS: Final[frozenset[str]] = frozenset({"syntax", "recursion", "too_complex", "shape", "fault"})


def _is_str_list(x: object) -> bool:
    return isinstance(x, list) and all(isinstance(i, str) for i in x)


def _well_formed(rep: dict[str, Any], canary: bool) -> bool:
    """子の返事の形を厳しく確かめる。要る鍵が全部在り、型が合う物だけを受け取る（無い鍵を「無し」と読まない）。
    合わなければ「応答の崩れ」（子を捨てて読み直す）。

    型は ``isinstance`` で先に見る（``kind`` に list などが来ても、集合に引いて例外にしない）。"""
    ok = rep.get("ok")
    if ok is False:
        err = rep.get("err")
        return set(rep) == {"id", "ok", "err"} and isinstance(err, str) and err in _ERRS
    if ok is not True:
        return False
    if canary:
        return set(rep) == {"id", "ok"}
    kind = rep.get("kind")
    return (
        set(rep) == {"id", "ok", "kind", "service", "d", "n"}
        and isinstance(kind, str)
        and kind in _KINDS
        and isinstance(rep["service"], bool)
        and _is_str_list(rep["d"])
        and _is_str_list(rep["n"])
    )


#: 子の返事 1 行の長さの上限（バイト）。返事は、種類と、足した読み範囲の名前の並びだけなので小さい。
#: これを超える行は「応答の崩れ」（壊れた子が、親のメモリを食い続けないように）
MAX_REPLY_BYTES: Final[int] = 1_000_000


class _Slot:
    """子 1 つ（と、その標準出力を読む小さなスレッド）。同時に使うのは 1 本だけ（集まりが保証する）。"""

    def __init__(self, owner: ReaderSet) -> None:
        self.owner = owner
        self.proc: subprocess.Popen[bytes] | None = None
        self._lines: queue.Queue[bytes | None] = queue.Queue()
        self._ids = 0
        self._timed_out = False

    # -- 起こす・止める ----------------------------------------------------------------------

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self) -> None:
        self.kill()
        lines: queue.Queue[bytes | None] = queue.Queue()
        try:
            proc = spawn_child(self.owner.nice) if self.owner.nice else spawn_child()
        except Exception as exc:
            raise _StartFailed from exc
        self.proc = proc
        self._lines = lines
        self._timed_out = False
        threading.Thread(target=_pump, args=(proc, lines), name="reader-child-pump", daemon=True).start()
        try:
            msg = lines.get(timeout=self.owner.startup_timeout_s)
            ok = msg is not None and json.loads(msg).get("ready") is True
        except (queue.Empty, ValueError, AttributeError):
            ok = False
        if not ok:
            self.kill()
            raise _StartFailed

    def kill(self) -> None:
        proc, self.proc = self.proc, None
        if proc is None:
            return
        for stream in (proc.stdin,):
            try:
                if stream:
                    stream.close()
            except OSError:
                pass
        with contextlib.suppress(OSError):
            proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=5)
        try:
            if proc.stdout:
                proc.stdout.close()
        except OSError:
            pass

    def stop_gently(self) -> None:
        """閉じるとき: 標準入力を閉じて終わらせる（終わらなければ止める）。"""
        proc, self.proc = self.proc, None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                pass
        try:
            if proc.stdout:
                proc.stdout.close()
        except OSError:
            pass

    # -- 1 回のやり取り ------------------------------------------------------------------------

    def call(self, body: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        proc = self.proc
        if proc is None or proc.stdin is None:
            raise _Died
        self._ids += 1
        rid = self._ids
        data = (json.dumps({"id": rid, **body}, ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii")

        def _expire() -> None:
            self._timed_out = True
            with contextlib.suppress(OSError):
                proc.kill()  # 書き込みの途中で固まっても、ここで解ける

        timer = threading.Timer(timeout_s, _expire)
        timer.daemon = True
        timer.start()
        try:
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
            except (OSError, ValueError) as exc:
                raise (_Timeout() if self._timed_out else _Died()) from exc
            try:
                raw = self._lines.get(timeout=timeout_s + 2.0)
            except queue.Empty as exc:
                raise _Timeout from exc
        finally:
            timer.cancel()
        if self._timed_out:
            raise _Timeout
        if raw is None:
            raise _Died
        try:
            rep = json.loads(raw)
        except ValueError as exc:
            raise _Died from exc
        # 番号は、型まで見る（``1.0``・``True`` は ``1`` と等しいが、番号ではない）
        got_id = rep.get("id") if isinstance(rep, dict) else None
        if not isinstance(rep, dict) or type(got_id) is not int or got_id != rid:
            raise _Died  # 番号が合わない返事（1 つ遅れ・番号なし・余計な行）は捨てる
        if not _well_formed(rep, body.get("op") == "canary"):
            raise _Died
        return rep


def _pump(proc: subprocess.Popen[bytes], lines: queue.Queue[bytes | None]) -> None:
    """子の標準出力を 1 行ずつ待ち行列へ。終わり（EOF）は ``None``。"""
    try:
        out = proc.stdout
        assert out is not None
        # 1 行を、上限より 1 バイト多く読む。超えた行は、空の行（＝応答の崩れ）として渡して終える
        while True:
            line = out.readline(MAX_REPLY_BYTES + 1)
            if not line:
                break
            if len(line) > MAX_REPLY_BYTES:
                lines.put(b"\n")
                break
            lines.put(line)
    except (OSError, ValueError):
        pass
    finally:
        lines.put(None)


_ALL: weakref.WeakSet[ReaderSet] = weakref.WeakSet()


@atexit.register
def _close_all() -> None:
    for s in list(_ALL):
        s.close()


class ReaderSet:
    """子を ``size`` 個持つ集まり。呼び手は ``parse`` を呼ぶ（スレッドから。同時に ``size`` 本まで）。"""

    def __init__(
        self,
        size: int,
        *,
        timeout_s: float,
        startup_timeout_s: float = DEFAULT_STARTUP_TIMEOUT_S,
        name: str = "",
        nice: int = 0,
    ) -> None:
        #: 子の優先度を下げる量（外の呼び手用の集まりだけ）
        self.nice = nice
        self.size = max(1, size)
        self.timeout_s = timeout_s
        self.startup_timeout_s = startup_timeout_s
        self.name = name
        self._slots = [_Slot(self) for _ in range(self.size)]
        self._idle: queue.Queue[_Slot] = queue.Queue()
        for s in self._slots:
            self._idle.put(s)
        self._lock = threading.Lock()
        self._closed = False
        self._fails = 0
        self._retry_at = 0.0
        self._broken = False
        self._rebuilt = False
        #: 数える物（検査・運用の目安。``/health`` には出さない）
        self.starts = 0
        self.restarts = 0
        self.timeouts = 0
        _ALL.add(self)

    # -- 状態 ----------------------------------------------------------------------------------

    @property
    def state(self) -> str:
        """``broken``＞``inline``（子を起こせずプロセスの中で読んでいる）＞``rebuilt``＞``ok``。"""
        if self._broken:
            return "broken"
        if self._fails >= START_FAILURES_BEFORE_INLINE:
            return "inline"
        return "rebuilt" if self._rebuilt else "ok"

    def reset_state(self) -> None:
        """状態の語と数を、きれいな状態に戻す（検査用。子は止めない）。"""
        with self._lock:
            self._fails = 0
            self._retry_at = 0.0
            self._broken = False
            self._rebuilt = False
            self.starts = self.restarts = self.timeouts = 0

    def pids(self) -> list[int]:
        return [s.proc.pid for s in self._slots if s.proc is not None and s.proc.poll() is None]

    # -- 読む ----------------------------------------------------------------------------------

    def parse(self, text: str) -> Parsed:
        if self._closed:
            raise ReaderUnavailable
        self._gate()
        slot = self._idle.get()
        try:
            return self._parse_on(slot, text)
        finally:
            self._idle.put(slot)

    def _gate(self) -> None:
        """起こせない失敗が続いている間は、試さずに落とす。間隔が過ぎたら 1 本だけが試す。"""
        with self._lock:
            if self._fails >= START_FAILURES_BEFORE_INLINE:
                now = time.monotonic()
                if now < self._retry_at:
                    raise ReaderUnavailable
                self._retry_at = now + INLINE_RETRY_INTERVAL_S

    def _ensure(self, slot: _Slot) -> None:
        if slot.alive():
            return
        try:
            slot.start()
        except _StartFailed as exc:
            with self._lock:
                self._fails += 1
                if self._fails == START_FAILURES_BEFORE_INLINE:
                    self._retry_at = time.monotonic() + INLINE_RETRY_INTERVAL_S
                    logger.warning(
                        "公開データを読む子のプロセスを起こせません。プロセスの中の読みに切り替えます（%s）",
                        self.name or "reader",
                    )
            raise ReaderUnavailable from exc
        with self._lock:
            if self._fails >= START_FAILURES_BEFORE_INLINE:
                logger.warning("公開データを読む子のプロセスを起こせました。子の読みへ戻します（%s）", self.name or "reader")
            self._fails = 0
            self.starts += 1

    def _parse_on(self, slot: _Slot, text: str) -> Parsed:
        for attempt in (0, 1):
            if self._closed:
                raise ReaderUnavailable
            self._ensure(slot)
            try:
                rep = slot.call({"q": text}, self.timeout_s)
            except _Timeout:
                slot.kill()
                with self._lock:
                    self.timeouts += 1
                raise ReadRefused("timeout") from None
            except _Died:
                slot.kill()
                if self._closed:
                    raise ReaderUnavailable from None
                self._note_restart()
                if attempt == 0:
                    continue
                raise ReadRefused("fault") from None
            if rep.get("ok") is True:
                if attempt == 1 or self._broken:
                    self._rebuilt = True  # 作り直して戻った（壊れの語から戻るときも）
                    self._broken = False
                return Parsed(
                    kind=rep["kind"], service=rep["service"], default=list(rep["d"]), named=list(rep["n"])
                )
            err = str(rep["err"])
            if err != "fault":
                raise ReadRefused(err)
            # 構文の誤りでない失敗: 子を捨てて、新しい子で 1 回だけ読み直す
            slot.kill()
            self._note_restart()
            if attempt == 0:
                continue
            self._verify_not_broken(slot)
            raise ReadRefused("fault")
        raise ReadRefused("fault")  # 到達しない

    def _note_restart(self) -> None:
        with self._lock:
            self.restarts += 1

    def _verify_not_broken(self, slot: _Slot) -> None:
        """読み直しても失敗した。新しい子で、いつでも読める問いが読めるかを見る。読めなければ ``broken``。"""
        try:
            self._ensure(slot)
            rep = slot.call({"op": "canary"}, self.timeout_s)
            ok = rep.get("ok") is True
        except (_Timeout, _Died, ReaderUnavailable):
            slot.kill()
            ok = False
        if not ok:
            self._broken = True

    def discard_children(self) -> None:
        """子を全部止める（集まりは使い続けられる。次の読みで起こし直す）。検査の後始末用。"""
        for s in self._slots:
            s.kill()

    def close(self) -> None:
        self._closed = True
        for s in self._slots:
            s.stop_gently()


class ReaderSets:
    """外の呼び手用と中の呼び手用の、2 つの集まり（外が全部ふさがっても、中の子は別なので待たない）。"""

    def __init__(self, external: ReaderSet, internal: ReaderSet) -> None:
        self.external = external
        self.internal = internal

    def of(self, internal: bool) -> ReaderSet:
        return self.internal if internal else self.external

    def state(self) -> str:
        states = {self.external.state, self.internal.state}
        for word in ("broken", "inline", "rebuilt"):
            if word in states:
                return word
        return "ok"

    def reset_state(self) -> None:
        self.external.reset_state()
        self.internal.reset_state()

    def discard_children(self) -> None:
        self.external.discard_children()
        self.internal.discard_children()

    def close(self) -> None:
        self.external.close()
        self.internal.close()
