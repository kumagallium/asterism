# ruff: noqa: E501, RUF001
"""外側のストアを「読むだけ」で開ける戸口（P0 Step 4b・契約 §2.2・§8.2）。

外側のストア（Oxigraph）は、認証なしで更新の口が開く。外の部品（単体の MCP・togomcp・MCP フロント）
と、外側の口（``POST /api/sparql``・``/describe``・アプリ内 ``/mcp``）は、**この戸口越しにだけ**
外側を読む。

通す形を並べる（断る物の一覧にしない）:

* ``rdflib`` の SPARQL の読み手で、SELECT／ASK／CONSTRUCT／DESCRIBE のどれかと読めた問い
* ``SERVICE`` を（入れ子・``OPTIONAL``・``EXISTS``・部分問いの中も）含まない
* 利用者の ``FROM``／``FROM NAMED`` を含まない
* 長さが上限以下・同時に走る数が上限以下

読み範囲は、戸口が ``FROM``／``FROM NAMED`` を、種類ごとの正しい位置へ足して決める（E1: 設計の時点では
「プロトコルの引数は複数付けても最後の 1 つしか効かない」と記録した。2026-12-27 に Oxigraph 0.5.13
（内側用・外側用のビルド・GET と POST）で測り直すと、複数の引数は全部効いた。戸口の方式は変えていない・
E6: 今までの足し方は ``CONSTRUCT`` で構文エラー・``DESCRIBE <iri>`` に付かない）。範囲が空でも、存在しない名前を捨て値として必ず付ける（E3: 引数も
``FROM`` も無い問いは全部のグラフが見える）。足したあとは、``rdflib`` で読み直して、足した
``FROM``／``FROM NAMED`` がちょうど範囲どおりかを確かめる（足し間違いは通さない）。

* 既定グラフ（``FROM``）＝公開中の版・ハブ（今までの口の既定の読み方と同じ）
* 名前つき（``FROM NAMED``）＝既定グラフの全部＋その ID の ``ontology/``・``meta/``・``moved/``＋線＋
  共通の語彙＋3 つの目録（名前を挙げた ``GRAPH`` で読める）

控え・出来た印・つないだ先の印・仮のグラフ・旗（``control``）・それ以外は入れない。

外側が出来ていなければ（出来た印が無い・届かない・つないだ先の印が違う）、どの口も 503 で
「準備中」を返す（内側へ読みに行かない・鍵の有無でも切り替えない）。

外側の Oxigraph が時間切れにすると、200 のまま本文が途中で切れる。JSON として読めない・graph の
本文が行の途中で切れている・時間の上限まで走ったものは、成功として返さず 504 にする。
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
import weakref
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Final, Protocol
from urllib.parse import parse_qs

import httpx
from asterism import loopback_auth, substrate
from asterism.outer_errors import refusal_for, retry_after, set_retry_after
from asterism.sparql_canon import (
    DEFAULT_MAX_DEPTH,
    DEFAULT_MAX_TOKENS,
    Canon,
    CanonError,
    Token,
    canonicalize,
)
from asterism.store_outer import OuterReadError
from asterism.store_role import (
    ROLE_OUTER,
    STORE_ROLE_GRAPH,
    STORE_ROLE_PREDICATE,
    STORE_SUBJECT,
)
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from rdflib.plugins.sparql.parser import parseQuery

from asterism_api.sparql_reader_child import KIND_OF as _KIND_OF
from asterism_api.sparql_reader_child import TooComplex, walk_parts
from asterism_api.sparql_readers import (
    Parsed,
    ReaderSet,
    ReaderSets,
    ReaderUnavailable,
    ReadRefused,
)

logger = logging.getLogger(__name__)

# 外側の「出来た印」（outer_mirror が書く）。import すると写す役の部品を引き込むので、値を写す。
# 値の食い違いは api/tests/test_outer_door.py が固定する。
_OUTER_BUILT_GRAPH: Final[str] = substrate.LIFECYCLE_GRAPH_BASE + "outer-built"
_BUILT_SUBJECT: Final[str] = "https://kumagallium.github.io/asterism/store/outer"
_BUILT_AT: Final[str] = substrate.ASTERISM_NS + "builtAt"

#: 範囲が空のときに付ける、存在しない名前（E3）
VOID_GRAPH: Final[str] = "https://kumagallium.github.io/asterism/graph/void/outer-door-empty"

QUERY_KINDS: Final[tuple[str, ...]] = ("select", "ask", "construct", "describe")

#: 問いの長さの上限（既定）。**呼び手で分ける**（読みの枠も別）。
#:
#: * 外から（鍵なしの ``/outer/query``）: 20,000 文字（4b の最初の値）。rdflib の読みは最悪の入力（同じ式を
#:   何重にも入れ子にした物）で 1 KB あたり約 0.27 秒（実測）なので、最悪の 1 回は数秒。外の呼び手どうしは
#:   外向きの枠（同時 2・待ち 8）を取り合う（回数の制限は入れていない）。
#: * 中の呼び手（アプリ内 ``/mcp``・``/describe``・``/api/sparql``・束＝プロセスの中の運び手）: 200,000 文字・
#:   字句 30,000。テスト全体で戸口を通った問いの最長は 2,639 文字・539 字句だが、コードが上限を持つ問い
#:   （``describe`` の label 引きは IRI 400 個で 38,818 文字・889 字句、``VALUES`` に IRI を 1,000 並べると
#:   96,048 文字・2,027 字句）は、その数倍の余裕を取った。
DEFAULT_MAX_QUERY_CHARS: Final[int] = 20_000
DEFAULT_MAX_QUERY_CHARS_INTERNAL: Final[int] = 200_000
DEFAULT_MAX_TOKENS_INTERNAL: Final[int] = 30_000
#: 読みを走らせる専用のスレッドの数（同時に走る読みの数）と、待ってよい数。超えたら 429 の決まった形
#: 外の呼び手用の読みの数は、CPU が少ない機械では減らす（CPU が 2 本なら 1 つ。外の重い読みが全部の CPU を占めて、
#: 中の呼び手の読みと親のイベントループを遅らせないため）。中の呼び手用は 2 のまま（読みは短い）
DEFAULT_PARSE_WORKERS: Final[int] = max(1, min(2, (os.cpu_count() or 2) - 1))
DEFAULT_PARSE_WORKERS_INTERNAL: Final[int] = 2
#: 外の呼び手用の読みの子の優先度を下げる量（``nice``）。中の呼び手用は下げない
EXTERNAL_CHILD_NICE: Final[int] = 10
DEFAULT_PARSE_QUEUE: Final[int] = 8
#: 読みの上限の時間（秒）。超えたら読みの子ごと止める。外から通る最悪の問い（6 KB の入れ子の式）は、空いた機械で
#: 1.1〜1.3 秒。CPU を 10 本・busy を 30 本載せて 2 本同時に読ませると 7.2〜7.7 秒になったので、外は 20 秒。
#: 中の呼び手の大きい問い（実測で最大でも 0.1 秒未満）は、遅い機械の余裕を見て 30 秒
DEFAULT_PARSE_TIMEOUT_S: Final[float] = 20.0
DEFAULT_PARSE_TIMEOUT_INTERNAL_S: Final[float] = 30.0
#: 専用のスレッドのスタック（再帰の深い読みが落ちないように）と、そのための再帰の上限
PARSE_STACK_BYTES: Final[int] = 256 * 1024 * 1024
PARSE_RECURSION_LIMIT: Final[int] = 20_000
DEFAULT_MAX_CONCURRENT: Final[int] = 8
DEFAULT_UPSTREAM_TIMEOUT_S: Final[float] = 60.0


# ---------------------------------------------------------------------------
# 断る（決まった形）


#: 戸口の返事には必ず付ける印。単体の MCP が、つないだ先が戸口か（生の Oxigraph でないか）を確かめる
DOOR_HEADER: Final[str] = "X-Asterism-Door"
DOOR_HEADERS: Final[dict[str, str]] = {DOOR_HEADER: "1", "X-Content-Type-Options": "nosniff"}


#: 範囲の外の名前を ``FROM``／``FROM NAMED`` に書いたときの文。名前の種類（取り下げた・未公開・無い）で変えない
OUTSIDE_SCOPE_MESSAGE: Final[str] = (
    "指定した範囲は、いま読める範囲にありません。データセットの一覧を取り直してください"
)


class DoorError(Exception):
    """戸口が断る・返せない。``code`` と ``message`` は決まった形で返す（上流の文字列は返さない）。"""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message

    def response(self) -> JSONResponse:
        return JSONResponse(
            {"detail": {"code": self.code, "message": self.message}},
            status_code=self.status,
            headers=DOOR_HEADERS,
        )


class OuterNotReady(DoorError):
    """外側の口が開かない（出来ていない・届かない・確かめられていない）。待てば開く状態は
    ``outer_store.not_ready``（``Retry-After`` つき）、閉じたまま（``net_open``・``net_unknown``・
    ``unset``）は ``outer_store.closed``（``Retry-After`` なし）。状態はどちらも 503。"""

    def __init__(self, state: str) -> None:
        code, message, waits = refusal_for(state)
        super().__init__(503, code, message)
        self.state = state
        self.waits = waits

    def response(self) -> JSONResponse:
        r = super().response()
        if self.waits:
            r.headers["Retry-After"] = retry_after()
        return r


def _bad(code: str, message: str, status: int = 400) -> DoorError:
    return DoorError(status, f"outer_door.{code}", message)


# ---------------------------------------------------------------------------
# 問いを読む


@dataclass(frozen=True)
class QueryShape:
    kind: str  # select | ask | construct | describe
    #: 自前の字句分けで書き直した正準形から、最上位の ``FROM``／``FROM NAMED`` を外した物
    #: （送るのは、これに戸口が最終の範囲を足した文だけ）
    canon: Canon | None = None
    #: 呼び手が書いた最上位の ``FROM``／``FROM NAMED``（無ければ ``None``）。戸口の範囲との積にする
    user_default: tuple[str, ...] | None = None
    user_named: tuple[str, ...] | None = None


def _walk(node: object, found: set[str]) -> None:
    """読み手が作った木を全部歩いて、部品の名前を集める（入れ子・EXISTS・部分問いの中も）。"""
    try:
        walk_parts(node, found)
    except TooComplex as exc:  # 病的な入力の保険
        raise _bad("too_complex", "問いが複雑すぎます") from exc


def _canon_of(
    text: str, *, max_tokens: int = DEFAULT_MAX_TOKENS, max_depth: int = DEFAULT_MAX_DEPTH
) -> Canon:
    try:
        return canonicalize(text, max_tokens=max_tokens, max_depth=max_depth)
    except CanonError as exc:
        raise _bad(exc.code, exc.message) from exc


class _ReadGuard:
    """rdflib（pyparsing）の SPARQL の読みを、プロセスの中で**同時に 1 本だけ**にする錠と、壊れの手当て。

    pyparsing の読みは、スレッドをまたいで安全ではない（動作の引数の数を確かめる内部の状態が、同時の読みで
    壊れ、以後ずっと同じ型エラーで読めなくなる。初期化のあとも同じ）。読みの専用スレッドは枠ごとに複数在る
    ので、錠は全枠で 1 つ。アプリの中の呼び手を先に通す（外の重い問いの間、中の呼び手を永く待たせない）。
    壊れが起きたら（決まった読める問いが読めない）、読み手のモジュールを作り直して 1 回だけ読み直す。
    """

    #: いつでも読める問い（壊れの見張り用）。4 つの形（SELECT・ASK・CONSTRUCT・DESCRIBE）をすべて読む
    CANARIES: Final[tuple[str, ...]] = (
        "SELECT ?s (COUNT(?o) AS ?n) WHERE { ?s <http://e/p> ?o . FILTER(?o > 3) "
        "OPTIONAL { ?s ?q ?z } } GROUP BY ?s ORDER BY ?n LIMIT 1",
        "ASK { ?s a <http://e/x> . FILTER(?s != <http://e/y>) }",
        "CONSTRUCT { ?s <http://e/p> ?o } WHERE { GRAPH ?g { ?s ?p ?o } }",
        "DESCRIBE <http://e/x>",
    )
    #: 作り直しの最短の間隔（秒）。作り直しは約 20 ミリ秒で、錠の中で走る。呼び手の入力で何度でも引き起こせる
    #: 形があっても、錠を占めるのは 1 割ほどに収める
    MIN_REBUILD_INTERVAL_S: float = 0.25

    def __init__(self) -> None:
        import threading

        self._cond = threading.Condition()
        self._held = False
        self._waiting_internal = 0
        self._last_rebuild = -1e9
        #: ok | rebuilt（作り直して戻った）| broken（作り直しても読めない）
        self.state = "ok"
        self.rebuilds = 0

    def acquire(self, internal: bool) -> None:
        with self._cond:
            if internal:
                self._waiting_internal += 1
                try:
                    while self._held:
                        self._cond.wait()
                finally:
                    self._waiting_internal -= 1
            else:
                while self._held or self._waiting_internal:
                    self._cond.wait()
            self._held = True

    def release(self) -> None:
        with self._cond:
            self._held = False
            self._cond.notify_all()

    def healthy(self) -> bool:
        import rdflib.plugins.sparql.parser as _p

        try:
            # 呼び手の問いの読みとは別の入口で読む（読みの回数を増やさない）
            for q in self.CANARIES:
                _p.parseQuery(q)
        except Exception:
            return False
        return True

    def rebuild(self) -> str:
        """読み手（rdflib の SPARQL の文法）を作り直す。錠を持っている間に呼ぶ。

        ``"ok"``＝作り直して見張りの問いが読めた／``"bad"``＝作り直しても読めない（state は ``broken``）／
        ``"skipped"``＝直前に作り直したばかりなので、やらなかった（間隔の上限）。"""
        import importlib
        import time

        import rdflib.plugins.sparql.parser as _p

        now = time.monotonic()
        if now - self._last_rebuild < self.MIN_REBUILD_INTERVAL_S:
            return "skipped"
        self._last_rebuild = now
        try:
            importlib.reload(_p)
        except Exception:
            self.state = "broken"
            return "bad"
        self.rebuilds += 1
        if self.healthy():
            return "ok"
        self.state = "broken"
        return "bad"


_GUARD = _ReadGuard()


#: 開いている戸口（``reader_state`` が、読みの子の状態も合わせて見る）
_DOORS: weakref.WeakSet[OuterDoor] = weakref.WeakSet()


def reader_state() -> str:
    """``/health`` に出す語。例外の文字列は出さない。

    ``ok``／``rebuilt``（作り直して戻った）／``broken``（作り直しても読めない）／``inline``（読みの子を
    起こせない・設定で使わないので、プロセスの中で読んでいる）。複数あれば ``broken``＞``inline``＞``rebuilt``＞``ok``。"""
    states = {_GUARD.state, *(d.reader_state() for d in list(_DOORS))}
    for word in ("broken", "inline", "rebuilt"):
        if word in states:
            return word
    return "ok"


def _parse_raw(text: str) -> Any:
    return parseQuery(text)


def _parse(text: str, *, internal: bool = False) -> tuple[Any, str | None, set[str]]:
    """``rdflib`` で読む。``(木, 種類, 部品の名前)``。読めなければ :class:`DoorError`。

    読みは、プロセスの中で同時に 1 本だけ（``_ReadGuard``）。"""
    import pyparsing

    parsed: Any = None
    err: BaseException | None = None
    _GUARD.acquire(internal)
    try:
        if _GUARD.state == "broken" and _GUARD.rebuild() == "ok":
            _GUARD.state = "rebuilt"  # 前の壊れから、作り直して戻った
        for attempt in (0, 1):
            try:
                parsed = _parse_raw(text)
                err = None
                if attempt == 1:
                    _GUARD.state = "rebuilt"  # 1 回目は壊れ、作り直したら読めた
                break
            except RecursionError as exc:
                err = exc
                break
            except pyparsing.ParseBaseException as exc:
                # 読めない・更新・複数の文は、ここで落ちる（読み手の壊れではない）
                err = exc
                break
            except Exception as exc:
                err = exc
                # 構文の誤りでない失敗は、読み手の壊れの疑い。見張りの結果に関わらず 1 回作り直して読み直す
                # （見張りの問いが読めても、別の形だけ壊れている事が在る）
                if attempt == 0 and _GUARD.rebuild() == "ok":
                    continue
                if not _GUARD.healthy():
                    _GUARD.state = "broken"
                break
    finally:
        _GUARD.release()
    if isinstance(err, RecursionError):
        raise _bad("unreadable_query", "問いを読めませんでした") from err
    if err is not None:
        raise _bad(
            "unreadable_query",
            "読めない問いです。読むだけの問い（SELECT／ASK／CONSTRUCT／DESCRIBE）を 1 つだけ送ってください",
        ) from err
    found: set[str] = set()
    _walk(parsed, found)
    return parsed, _KIND_OF.get(getattr(parsed[1], "name", "")), found


_UNREADABLE = (
    "読めない問いです。読むだけの問い（SELECT／ASK／CONSTRUCT／DESCRIBE）を 1 つだけ送ってください"
)


def _lexical_kind(canon: Canon) -> str:
    """字句の上で、問いの種類（最上位で最初の ``SELECT``／``ASK``／``CONSTRUCT``／``DESCRIBE``）を決める。
    前置き（``PREFIX``・``BASE``）は飛ばす。それ以外から始まる物（更新・語でない物）・括弧の
    つり合わない物・最上位の ``;``（複数の文）は断る。"""
    depth = 0
    for t in canon.tokens:
        if t.kind == "punct":
            if t.text in "({[":
                depth += 1
            elif t.text in ")}]":
                depth -= 1
                if depth < 0:
                    raise _bad("unreadable_query", _UNREADABLE)
            elif t.text == ";" and depth == 0:
                raise _bad("unreadable_query", _UNREADABLE)
    if depth != 0:
        raise _bad("unreadable_query", _UNREADABLE)
    toks = [t for t in canon.tokens if t.kind != "ws"]
    i = 0
    while i < len(toks):
        t = toks[i]
        w = _kw(t.text) if t.kind == "word" else None
        if w == "prefix":  # PREFIX name: <iri>
            i += 3
            continue
        if w == "base":  # BASE <iri>
            i += 2
            continue
        if w in _KIND_WORDS:
            return _KIND_WORDS[w]
        break
    raise _bad("unreadable_query", _UNREADABLE)


_KIND_WORDS = {"select": "select", "ask": "ask", "construct": "construct", "describe": "describe"}


def _extract_from(
    canon: Canon, kind: str
) -> tuple[Canon, list[str] | None, list[str] | None]:
    """正準形の字句の上で、最上位の ``FROM``／``FROM NAMED <IRI>`` を取り出して外す。
    文法どおり、書いてよい位置は**射影のあと・``WHERE``（か最初の群れ）の前**だけ。"""
    toks = canon.tokens
    top = {i for i, _ in _depth0(toks)}
    try:
        body_at = dataset_clause_position(canon, kind)
    except DoorError:
        body_at = len(toks)
    drop: set[int] = set()
    default: list[str] = []
    named: list[str] = []
    refuse = _bad(
        "dataset_clause_not_allowed",
        "FROM／FROM NAMED は、最上位に <IRI> の形で書いてください（部分問いの中・接頭辞つき名前は使えません）",
    )
    i = 0
    while i < len(toks):
        t = toks[i]
        if t.kind == "word" and ":" not in t.text and _kw(t.text) == "from":
            if i not in top or i >= body_at:
                raise refuse
            j = i + 1
            while j < len(toks) and toks[j].kind == "ws":
                j += 1
            is_named = False
            if j < len(toks) and toks[j].kind == "word" and _kw(toks[j].text) == "named":
                is_named = True
                j += 1
                while j < len(toks) and toks[j].kind == "ws":
                    j += 1
            if j >= len(toks) or toks[j].kind != "iri":
                raise refuse
            (named if is_named else default).append(toks[j].text[1:-1])
            drop.update(range(i, j + 1))
            i = j + 1
            continue
        i += 1
    if not drop:
        return canon, None, None
    kept = tuple(t for k, t in enumerate(toks) if k not in drop)
    return Canon(kept), default, named


def inspect_query(
    text: str,
    *,
    max_chars: int = DEFAULT_MAX_QUERY_CHARS,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    max_depth: int = DEFAULT_MAX_DEPTH,
) -> QueryShape:
    """問いを自前の字句で正準形にし、通す形かを決める。通さなければ :class:`DoorError`（400／413）。"""
    q = (text or "").strip()
    if not q:
        raise _bad("empty_query", "問いが空です")
    if len(q) > max_chars:
        raise _bad(
            "query_too_long", f"問いが長すぎます（上限 {max_chars} 文字）", status=413
        )
    canon = _canon_of(q, max_tokens=max_tokens, max_depth=max_depth)
    # ここまでは字句の上だけで決める（rdflib では読まない。読むのは、範囲を足した最終の文の 1 回だけ）
    if "service" in canon.words():
        raise _bad("service_not_allowed", "SERVICE（他のストアへの問い合わせ）は使えません")
    kind = _lexical_kind(canon)
    # 最上位の FROM／FROM NAMED は、戸口の範囲との積として扱う（取り出して文から外す）。
    # 射影のあと・WHERE（か最初の群れ）の前以外の FROM の語・``<IRI>`` でない FROM は断る。
    canon, user_default, user_named = _extract_from(canon, kind)
    return QueryShape(
        kind=kind,
        canon=canon,
        user_default=None if user_default is None else tuple(user_default),
        user_named=None if user_named is None else tuple(user_named),
    )


# ---------------------------------------------------------------------------
# 範囲を足す（種類ごとの正しい位置・字句の列の上で決める）

_MODIFIER_WORDS = frozenset({"group", "having", "order", "limit", "offset", "values"})


def _depth0(tokens: tuple[Token, ...], start: int = 0) -> list[tuple[int, Token]]:
    """括弧（``()``・``{}``）の外にある字句（空白を除く）の ``(位置, 字句)``。"""
    depth = 0
    out: list[tuple[int, Token]] = []
    for i in range(start, len(tokens)):
        t = tokens[i]
        if t.kind == "ws":
            continue
        if t.kind == "punct" and t.text in "({[":
            if depth == 0:
                out.append((i, t))
            depth += 1
            continue
        if t.kind == "punct" and t.text in ")}]":
            depth -= 1
            if depth == 0:
                out.append((i, t))
            continue
        if depth == 0:
            out.append((i, t))
    return out


def _is_word(t: Token, word: str) -> bool:
    return t.kind == "word" and _kw(t.text) == word


def _kw(text: str) -> str | None:
    if ":" in text:
        return None
    w = text.rstrip(".-")
    return w.lower() if w.isalpha() else None


def dataset_clause_position(canon: Canon, kind: str) -> int:
    """``FROM``／``FROM NAMED`` を足す位置（字句の列の添字）。文法の ``DatasetClause*`` の場所:

    * SELECT／ASK: 射影の次・``WHERE``（無ければ ``{``）の前
    * CONSTRUCT: 雛形 ``{ … }`` の次・``WHERE``（無ければ ``{``）の前。``CONSTRUCT WHERE`` は ``WHERE`` の前
    * DESCRIBE: 変数／IRI の並びの次。``WHERE``（無ければ ``{``）があればその前・無ければ解の修飾
      （``ORDER``・``VALUES`` など）か問いの終わり
    """
    tokens = canon.tokens
    top = _depth0(tokens)
    start_idx = 0
    if kind == "construct":
        for j, (i, t) in enumerate(top):
            if _is_word(t, "construct"):
                nxt = top[j + 1] if j + 1 < len(top) else None
                if nxt is not None and nxt[1].kind == "punct" and nxt[1].text == "{":
                    # 雛形の閉じ ``}`` の次から探す
                    close = next((k for k, tk in top[j + 2 :] if tk.text == "}" and tk.kind == "punct"), None)
                    if close is None:
                        raise _bad("scope_failed", "読む範囲を問いに足せませんでした")
                    start_idx = close + 1
                else:
                    start_idx = i + 1
                break
    for i, t in top:
        if i < start_idx:
            continue
        if _is_word(t, "where") or (t.kind == "punct" and t.text == "{"):
            return i
        # DESCRIBE は WHERE を省ける: 先に解の修飾（``VALUES ?x { … }`` の ``{`` を本体と取り違えない）
        if kind == "describe" and t.kind == "word" and _kw(t.text) in _MODIFIER_WORDS:
            return i
    if kind == "describe":
        return len(tokens)
    raise _bad("unreadable_query", "問いの形を読めませんでした")


def _iri_list(graphs: Iterable[str]) -> list[str]:
    out: list[str] = []
    for g in graphs:
        if any(c in g for c in "<>\"{}|^`\\ \n\r\t"):
            continue  # 名前に使えない文字（旗の行から来る物。安全側に落とす）
        out.append(g)
    return out


def dataset_clause_text(default: list[str], named: list[str]) -> str:
    d = _iri_list(default) or [VOID_GRAPH]
    n = _iri_list(named) or [VOID_GRAPH]
    return "".join(f"FROM <{g}>\n" for g in d) + "".join(f"FROM NAMED <{g}>\n" for g in n)


def _inline_parse(text: str, internal: bool = False) -> Parsed:
    """プロセスの中で読む（``_ReadGuard`` の錠つき）。読みの子へ頼らない道（検査・子を起こせないときの落ち先）。"""
    parsed, kind, found = _parse(text, internal=internal)
    try:
        form = parsed[1]
        got = form["datasetClause"] if "datasetClause" in form else []  # noqa: SIM401  CompValue.get は別物
        got_d = [str(c["default"]) for c in got if "default" in c]
        got_n = [str(c["named"]) for c in got if "named" in c]
    except Exception as exc:
        raise _bad("scope_failed", "読む範囲を問いに足せませんでした", status=400) from exc
    return Parsed(kind=kind, service="ServiceGraphPattern" in found, default=got_d, named=got_n)


def _refusal_of(reason: str) -> DoorError:
    """読みの子が断った理由（決まった語）を、戸口の断る形にする。"""
    if reason == "recursion":
        return _bad("unreadable_query", "問いを読めませんでした")
    if reason == "too_complex":
        return _bad("too_complex", "問いが複雑すぎます")
    if reason == "shape":
        return _bad("scope_failed", "読む範囲を問いに足せませんでした", status=400)
    if reason == "timeout":
        return _bad("unreadable_query", "問いが重く、読み終えられませんでした。問いを短く、単純にしてください")
    return _bad("unreadable_query", _UNREADABLE)


def apply_scope(
    query: str,
    shape: QueryShape,
    default: list[str],
    named: list[str],
    internal: bool = False,
    parser: Any = None,
) -> str:
    """正準形に範囲を足した文を作る。足したあとを ``rdflib`` で読み直し、(a) 種類が同じ (b) ``SERVICE`` が
    無い (c) データセットの節が、足した ``FROM``／``FROM NAMED`` とちょうど同じ、を確かめる。
    どれかが外れたら :class:`DoorError`（送らない・素通しの fallback は無い）。**送る文はこの戻り値だけ。**"""
    canon = shape.canon if shape.canon is not None else _canon_of(query.strip())
    clause = dataset_clause_text(default, named)
    pos = dataset_clause_position(canon, shape.kind)
    before = "".join(t.text for t in canon.tokens[:pos])
    after = "".join(t.text for t in canon.tokens[pos:])
    if before and not before[-1].isspace():
        before += "\n"
    out = f"{before}{clause}{after}"
    want_d = _iri_list(default) or [VOID_GRAPH]
    want_n = _iri_list(named) or [VOID_GRAPH]
    # rdflib で読むのは、この最終の文の 1 回だけ（読めなければ、呼び手の問いが読めない物）
    # ``parser`` は文 → :class:`Parsed`（読みの子・または既定のプロセスの中の読み）。木は受け取らない
    got = parser(out) if parser is not None else _inline_parse(out, internal)
    if got.kind != shape.kind or got.service or got.default != want_d or got.named != want_n:
        raise _bad("scope_failed", "読む範囲を問いに足せませんでした", status=400)
    return out


# ---------------------------------------------------------------------------
# 外側の旗から範囲を作る


class OuterGate(Protocol):
    """外側の口を開けてよいかを答える物（外側のストアが外へつなげないかの確かめ・写す役の側）。"""

    def peek(self) -> str | None:
        """開けてよければ None、閉じるなら印の語。**待たない**（覚えた結果で答える）。"""
        ...

    def reset(self) -> None:
        """覚えた結果を捨てる（外側が届かなかったとき）。"""
        ...


#: この起動の最初の外側の合わせが済むまでの状態の語（待てば開く側＝``/health`` の ``outer_store``）
STATE_STARTUP_SYNC: Final[str] = "startup_sync"


@dataclass(frozen=True)
class OuterView:
    """外側の今の姿。``state`` が ``ok`` のときだけ範囲が意味を持つ。"""

    state: str  # ok | building | down | startup_sync（ほか、閉じた物の語）
    default: tuple[str, ...] = ()
    named: tuple[str, ...] = ()
    detail: str = ""
    live_ids: tuple[str, ...] = field(default_factory=tuple)
    #: 呼び手の ``FROM``／``FROM NAMED`` に書いてよい名前（読み範囲＋まだ空で在らない固定のグラフ・
    #: 公開中の ID の ontology／meta／moved。付け替えの前の許可リストと同じ広さ）
    allowed: tuple[str, ...] = field(default_factory=tuple)
    #: 消し残り: 旗が無いのに外側に在る版の本体の数（取り下げ・削除・置き換えの後始末が残った物）
    leftover: int = 0


_VIEW_QUERY: Final[str] = (
    "SELECT ?k ?a ?b WHERE {\n"
    f"  {{ GRAPH <{substrate.CONTROL_GRAPH_IRI}> {{ ?c <{substrate.STATUS_PREDICATE}> "
    f'"{substrate.STATUS_PROMOTED}" . OPTIONAL {{ ?c <{substrate.LIVE_GRAPH_PREDICATE}> ?lg }} }} '
    'BIND("c" AS ?k) BIND(?c AS ?a) BIND(?lg AS ?b) }\n'
    '  UNION { GRAPH ?g {} BIND("g" AS ?k) BIND(?g AS ?a) }\n'
    f'  UNION {{ GRAPH <{STORE_ROLE_GRAPH}> {{ <{STORE_SUBJECT}> <{STORE_ROLE_PREDICATE}> ?r }} '
    'BIND("r" AS ?k) BIND(?r AS ?a) }\n'
    f"  UNION {{ GRAPH <{_OUTER_BUILT_GRAPH}> {{ <{_BUILT_SUBJECT}> <{_BUILT_AT}> ?t }} "
    'BIND("b" AS ?k) BIND(?t AS ?a) }\n'
    "}"
)

_FIXED_NAMED: Final[tuple[str, ...]] = (
    substrate.ALIGNMENT_GRAPH,
    substrate.SHARED_VOCAB_GRAPH,
    substrate.RELATION_CATALOG_GRAPH,
    substrate.OPERATION_CATALOG_GRAPH,
    substrate.SOURCE_CATALOG_GRAPH,
)


def build_view(rows: list[dict[str, Any]]) -> OuterView:
    """1 回の問いで読んだ行から、外側の状態と読み範囲を決める（内側へは行かない）。"""
    roles: set[str] = set()
    built = False
    names: set[str] = set()
    flags: list[tuple[str, str | None]] = []
    for b in rows:
        k = b.get("k", {}).get("value")
        a = b.get("a", {}).get("value", "")
        if k == "r":
            roles.add(a)
        elif k == "b":
            built = True
        elif k == "g":
            names.add(a)
        elif k == "c":
            lg = b.get("b", {}).get("value")
            flags.append((a, lg))
    if roles and roles != {ROLE_OUTER}:
        return OuterView("down", detail="つないだ先の印が外側ではない")
    if not roles or not built:
        return OuterView("building", detail="出来た印がまだ無い")
    live: set[str] = set()
    ids: set[str] = set()
    for key, lg in flags:
        graph = lg or key
        if graph in names:
            live.add(graph)
        did = substrate.dataset_id_of_key(key)
        if did is not None:
            ids.add(did)
    default = set(live)
    hubs = {g for g in names if substrate.is_hub_graph(g)}
    default |= hubs
    named = set(default)
    for did in ids:
        for g in (
            substrate.ontology_graph_iri(did),
            substrate.meta_graph_iri(did),
            substrate.moved_graph_iri(did),
        ):
            if g in names:
                named.add(g)
    for g in _FIXED_NAMED:
        if g in names:
            named.add(g)
    # 旗が公開と言う鍵のうち、版でなく固定のグラフ（線）は、既定グラフにも入れる（今までの読み方）
    for key, lg in flags:
        if key in _FIXED_NAMED and (lg or key) in names:
            default.add(lg or key)
    leftover = sum(
        1
        for g in names
        if g.startswith(substrate.CANONICAL_GRAPH_BASE)
        and g not in live
        and not substrate.is_hub_graph(g)
        and g != substrate.ALIGNMENT_GRAPH
        and g not in {k for k, _ in flags}
    )
    allowed = set(named) | set(default) | set(_FIXED_NAMED)
    for did in ids:
        allowed |= {
            substrate.ontology_graph_iri(did),
            substrate.meta_graph_iri(did),
            substrate.moved_graph_iri(did),
        }
    return OuterView(
        "ok",
        default=tuple(sorted(default)),
        named=tuple(sorted(named | default)),
        live_ids=tuple(sorted(ids)),
        allowed=tuple(sorted(allowed)),
        leftover=leftover,
    )


# ---------------------------------------------------------------------------
# 戸口の本体


@dataclass(frozen=True)
class DoorSettings:
    outer_url: str | None
    #: 外から（鍵なしの ``/outer/query``）の上限と読みの枠。アプリの中の呼び手とは別（取り合わない）
    max_query_chars: int = DEFAULT_MAX_QUERY_CHARS
    max_concurrent: int = DEFAULT_MAX_CONCURRENT
    parse_workers: int = DEFAULT_PARSE_WORKERS
    parse_queue: int = DEFAULT_PARSE_QUEUE
    max_tokens: int = DEFAULT_MAX_TOKENS
    #: アプリの中の呼び手（プロセスの中の運び手＝アプリ内 ``/mcp``・``/describe``・``/api/sparql``・束）の
    #: 上限と読みの枠。実際に作られる問いの長さを測って決めた
    max_query_chars_internal: int = DEFAULT_MAX_QUERY_CHARS_INTERNAL
    max_tokens_internal: int = DEFAULT_MAX_TOKENS_INTERNAL
    parse_workers_internal: int = DEFAULT_PARSE_WORKERS_INTERNAL
    parse_queue_internal: int = DEFAULT_PARSE_QUEUE
    max_depth: int = DEFAULT_MAX_DEPTH
    #: 読みの上限の時間（秒）。超えたら読みの子ごと止める（外・中の呼び手で別）
    parse_timeout_s: float = DEFAULT_PARSE_TIMEOUT_S
    parse_timeout_internal_s: float = DEFAULT_PARSE_TIMEOUT_INTERNAL_S
    #: ``True`` なら、読みの子を使わずプロセスの中で読む（錠つき。子を起こせない環境の逃げ道。``/health`` は ``inline``）
    parse_in_process: bool = False
    #: 外側の Oxigraph の ``--timeout-s`` と同じ値（これ以上走ったら切れた物と見る）
    upstream_timeout_s: float = DEFAULT_UPSTREAM_TIMEOUT_S

    @classmethod
    def from_env(cls, outer_url: str | None, env: dict[str, str] | None = None) -> DoorSettings:
        e = env if env is not None else os.environ

        def _num(name: str, default: float) -> float:
            try:
                v = float(e.get(name, "") or default)
            except ValueError:
                return default
            return v if v > 0 else default

        return cls(
            outer_url=outer_url,
            max_query_chars=int(_num("ASTERISM_OUTER_DOOR_MAX_QUERY_CHARS", DEFAULT_MAX_QUERY_CHARS)),
            max_concurrent=int(_num("ASTERISM_OUTER_DOOR_MAX_CONCURRENT", DEFAULT_MAX_CONCURRENT)),
            parse_workers=int(_num("ASTERISM_OUTER_DOOR_PARSE_WORKERS", DEFAULT_PARSE_WORKERS)),
            parse_queue=int(_num("ASTERISM_OUTER_DOOR_PARSE_QUEUE", DEFAULT_PARSE_QUEUE)),
            max_tokens=int(_num("ASTERISM_OUTER_DOOR_MAX_TOKENS", DEFAULT_MAX_TOKENS)),
            max_query_chars_internal=int(
                _num("ASTERISM_OUTER_DOOR_MAX_QUERY_CHARS_INTERNAL", DEFAULT_MAX_QUERY_CHARS_INTERNAL)
            ),
            max_tokens_internal=int(
                _num("ASTERISM_OUTER_DOOR_MAX_TOKENS_INTERNAL", DEFAULT_MAX_TOKENS_INTERNAL)
            ),
            parse_workers_internal=int(
                _num("ASTERISM_OUTER_DOOR_PARSE_WORKERS_INTERNAL", DEFAULT_PARSE_WORKERS_INTERNAL)
            ),
            parse_queue_internal=int(
                _num("ASTERISM_OUTER_DOOR_PARSE_QUEUE_INTERNAL", DEFAULT_PARSE_QUEUE)
            ),
            max_depth=int(_num("ASTERISM_OUTER_DOOR_MAX_DEPTH", DEFAULT_MAX_DEPTH)),
            parse_timeout_s=_num("ASTERISM_OUTER_DOOR_PARSE_TIMEOUT_S", DEFAULT_PARSE_TIMEOUT_S),
            parse_timeout_internal_s=_num(
                "ASTERISM_OUTER_DOOR_PARSE_TIMEOUT_INTERNAL_S", DEFAULT_PARSE_TIMEOUT_INTERNAL_S
            ),
            parse_in_process=(e.get("ASTERISM_OUTER_DOOR_PARSE_IN_PROCESS", "") or "").strip().lower()
            in ("1", "true", "yes"),
            upstream_timeout_s=_num("ASTERISM_OUTER_DOOR_UPSTREAM_TIMEOUT_S", DEFAULT_UPSTREAM_TIMEOUT_S),
        )


_JSON = "application/sparql-results+json"


class _ParsePool:
    """rdflib の読みを、イベントループの外（専用のスレッド）で走らせる。

    * 同時に走る数を ``workers`` に絞り、待ちが ``queue`` を超えたら 429（``busy``）
    * スレッドは大きいスタックで起こし（``PARSE_STACK_BYTES``）、再帰の上限を ``PARSE_RECURSION_LIMIT`` に
      上げる（1 つの ``{}`` に文が数百本在る正当な問いが ``RecursionError`` にならない）。
      **``sys.setrecursionlimit`` はプロセス全体の値**で、起動時にこの値より低ければ 1 度だけ上げる（ADR §14.1）。
    """

    def __init__(self, workers: int, queue: int) -> None:
        import queue as _q
        import threading

        self._jobs: _q.Queue[Any] = _q.Queue()
        self._workers = max(1, workers)
        self._max_waiting = max(0, queue)
        self._busy = 0
        self._waiting = 0
        self._lock = threading.Lock()
        self._threads: list[Any] = []
        self._closed = False

    def _start(self) -> None:
        """最初の読みの前に、スレッドを起こす（使わない戸口は、スレッドも大きいスタックも持たない）。"""
        import threading

        if self._threads:
            return
        if sys.getrecursionlimit() < PARSE_RECURSION_LIMIT:
            sys.setrecursionlimit(PARSE_RECURSION_LIMIT)
        prev = threading.stack_size()
        try:
            threading.stack_size(PARSE_STACK_BYTES)
            self._threads = [
                threading.Thread(target=self._loop, name=f"outer-door-parse-{i}", daemon=True)
                for i in range(self._workers)
            ]
            for t in self._threads:
                t.start()
        finally:
            threading.stack_size(prev)

    def _loop(self) -> None:
        while True:
            job = self._jobs.get()
            if job is None:
                return
            fut, loop, fn, args = job
            try:
                res = fn(*args)
            except BaseException as exc:
                loop.call_soon_threadsafe(_set_exc, fut, exc)
            else:
                loop.call_soon_threadsafe(_set_res, fut, res)

    async def run(self, fn: Any, *args: Any) -> Any:
        import asyncio

        with self._lock:
            if self._waiting >= self._workers + self._max_waiting:
                raise DoorError(
                    429, "outer_door.busy", "読みの待ちが上限です。少し待ってからもう一度どうぞ"
                )
            self._waiting += 1
            self._start()
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        self._jobs.put((fut, loop, fn, args))
        try:
            return await fut
        finally:
            with self._lock:
                self._waiting -= 1

    def close(self) -> None:
        self._closed = True
        for _ in self._threads:
            self._jobs.put(None)


def _set_res(fut: Any, res: Any) -> None:
    if not fut.done():
        fut.set_result(res)


def _set_exc(fut: Any, exc: BaseException) -> None:
    if not fut.done():
        fut.set_exception(exc)


def _make_readers(settings: DoorSettings) -> tuple[ReaderSets, bool]:
    """読みの子の集まりを作る。``(集まり, この戸口が持ち主か)``。子の数は読みの専用スレッドの数と同じ
    （スレッド 1 本に子 1 つ）。検査は、これを差し替えて、プロセスで 1 組を使い回す（持ち主にしない）。"""
    return (
        ReaderSets(
            ReaderSet(
                settings.parse_workers,
                timeout_s=settings.parse_timeout_s,
                name="external",
                nice=EXTERNAL_CHILD_NICE,
            ),
            ReaderSet(
                settings.parse_workers_internal, timeout_s=settings.parse_timeout_internal_s, name="internal"
            ),
        ),
        True,
    )


class OuterDoor:
    """外側を、範囲つきで読む。戸口の route・``/api/sparql``・``/describe``・アプリ内 MCP が共有する。"""

    def __init__(
        self,
        settings: DoorSettings,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings
        self._client: httpx.AsyncClient | None = None
        self._owns = False
        if settings.outer_url:
            if client is not None:
                self._client = client
            else:
                # ``auth``: デスクトップでは、外側のストアの口に起動ごとの合言葉が掛かっている
                # （asterism.loopback_auth。宛先の出どころが登録と同じときだけ付く）
                self._client = httpx.AsyncClient(
                    base_url=settings.outer_url,
                    timeout=httpx.Timeout(settings.upstream_timeout_s + 15.0, connect=5.0),
                    auth=loopback_auth.BearerAuth(),
                    mounts=loopback_auth.DIRECT_MOUNTS,
                )
                self._owns = True
        self._active = 0
        # 外側が「外へつなげない」物と確かめられているか（P0 Step 4d）。確かめる役（写す役の側）が
        # 起動で ``set_gate`` する。戸口は答え（印の語）を受け取るだけで、確かめには関わらない。
        self._gate: OuterGate | None = None
        # この起動の最初の外側の合わせが済んだか（プロセスの中の印＝起動ごとに必ず消える）。
        # 既定は「待たない」（合わせが走らない形・試験の組み立てでは口を閉じたままにしない）。
        # 起動が裏で外側を合わせるときだけ ``expect_startup_sync`` で待ちにする
        self._startup_pending = False
        # 起動の合わせの再試行の様子（``/health``・鍵つきの check に出す。例外の文字列は持たない）
        self._startup_attempts = 0
        self._startup_next_at: float | None = None
        self._startup_stopped = False
        # 読みの枠は呼び手で分ける（外の呼び手が枠を埋めても、アプリの中の呼び手は待たされない）
        self._pool = _ParsePool(settings.parse_workers, settings.parse_queue)
        self._pool_internal = _ParsePool(settings.parse_workers_internal, settings.parse_queue_internal)
        self._active_internal = 0
        # 読みは別のプロセス（子）で。外の呼び手用と中の呼び手用は別の集まり（外が全部ふさがっても、中の子は空く）。
        # 子は最初の読みのときに起こす（使わない戸口は、子も持たない）
        self._readers: ReaderSets | None = None
        self._owns_readers = False
        if not settings.parse_in_process:
            self._readers, self._owns_readers = _make_readers(settings)
        _DOORS.add(self)

    def reader_state(self) -> str:
        if self._readers is None:
            return "inline"
        return self._readers.state()

    def _read(self, text: str, internal: bool) -> Parsed:
        """最終の文を読む（読みの専用スレッドから呼ぶ）。子で読む。子を使えなければ、プロセスの中で読む。"""
        if self._readers is not None:
            try:
                return self._readers.of(internal).parse(text)
            except ReaderUnavailable:
                pass  # 止まるより待ちが延びる方を選ぶ（錠つきの読み）
            except ReadRefused as exc:
                raise _refusal_of(exc.reason) from exc
        return _inline_parse(text, internal)

    async def aclose(self) -> None:
        _DOORS.discard(self)
        set_retry_after(None)
        self._pool.close()
        self._pool_internal.close()
        if self._owns_readers and self._readers is not None:
            self._readers.close()
        if self._owns and self._client is not None:
            await self._client.aclose()

    # -- 状態 -------------------------------------------------------------------------------

    def set_gate(self, gate: OuterGate | None) -> None:
        self._gate = gate

    def expect_startup_sync(self) -> None:
        """この起動の最初の外側の合わせが終わるまで、口を「準備中」にする（落ちる前の途中の姿で答えない）。
        口を開く前（起動の中）に呼ぶ。裏の合わせが走らない形では呼ばない。"""
        self._startup_pending = True
        self._startup_stopped = False
        self._startup_attempts = 0
        self._startup_next_at = None

    def startup_synced(self) -> None:
        """最初の外側の合わせが成功した（起動の合わせ・再試行・手の合わせのどれでも）。口を開けてよい。"""
        self._startup_pending = False
        self._startup_next_at = None
        set_retry_after(None)

    def stop_startup_sync(self) -> None:
        """終了の合図。再試行は、取り消しが届かなくても（Python 3.11 の ``wait_for`` が取り消しを飲む場合が
        在る）、次の区切りで自分から止まる。"""
        self._startup_stopped = True

    @property
    def startup_stopped(self) -> bool:
        return self._startup_stopped

    @property
    def startup_pending(self) -> bool:
        return self._startup_pending

    def startup_attempt_failed(self, next_in_s: float, max_s: float = 300.0) -> None:
        """合わせの試行が 1 回失敗した。次の試行まで ``next_in_s`` 秒（``Retry-After`` もこれに合わせる）。"""
        self._startup_attempts += 1
        self._startup_next_at = time.monotonic() + next_in_s
        set_retry_after(next_in_s, max_s=max_s)

    async def wait_startup_done(self, timeout: float, slice_s: float = 0.25) -> bool:
        """開くまで最大 ``timeout`` 秒待つ。開いた（待ちが外れた）なら True。

        ``asyncio.wait_for`` と ``Event`` の組は使わない（取り消しが終わらない場合が在った。Python 3.11・
        CPU が混む CI で、終了の取り消しを待ち続けた）。短い ``asyncio.sleep`` を重ねるだけにする
        （取り消しにすぐ応じる）。手の合わせが成功すれば、次の区切りで気づく。"""
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while self._startup_pending and not self._startup_stopped:
            left = end - loop.time()
            if left <= 0:
                return False
            await asyncio.sleep(min(slice_s, left))
        return not self._startup_stopped

    def startup_status(self) -> dict[str, Any]:
        """起動の合わせの待ちの様子（語と数だけ）。"""
        nxt = self._startup_next_at
        return {
            "pending": self._startup_pending,
            "attempts": self._startup_attempts,
            "next_retry_s": (
                max(0, round(nxt - time.monotonic())) if self._startup_pending and nxt else None
            ),
        }

    async def view(self) -> OuterView:
        if self._client is None:
            return OuterView("unset", detail="外側のストアが設定されていない")
        view = await self._view_of_store()
        if self._gate is None:
            return view
        if view.state == "down":
            # 届かない間に差し替わったかもしれない物の「つなげない」を、覚えたままにしない
            self._gate.reset()
            return view
        if view.state != "ok":
            return view
        # 外側が出来ていても、「外へつなげない」と確かめられるまでは開けない（製品の形）。
        # 区分の語（net_pending／net_open／net_unknown）は ``/health`` の ``outer_store`` に出る。
        try:
            blocked = self._gate.peek()
        except Exception:
            blocked = "net_unknown"
        if blocked is not None:
            return OuterView(blocked, detail="外側のストアが外へつなげないと確かめられていない")
        if self._startup_pending:
            # 出来た印は落ちる前から立っている。だが外側は落ちる前の途中の姿のままかもしれない
            # （外した途中のハブ・旗を向ける前の版）。この起動の最初の合わせが済むまで答えない
            return OuterView(STATE_STARTUP_SYNC, detail="この起動の最初の合わせがまだ済んでいない")
        return view

    async def _view_of_store(self) -> OuterView:
        assert self._client is not None
        try:
            r = await self._client.post(
                "/query",
                content=_VIEW_QUERY,
                headers={"Content-Type": "application/sparql-query", "Accept": _JSON},
            )
            r.raise_for_status()
            rows = r.json()["results"]["bindings"]
        except (httpx.HTTPError, ValueError, KeyError):
            return OuterView("down", detail="外側のストアに届かない")
        return build_view(rows)

    async def require_ready(self) -> OuterView:
        v = await self.view()
        if v.state != "ok":
            raise OuterNotReady(v.state)
        return v

    # -- 読む -------------------------------------------------------------------------------

    async def execute(
        self,
        text: str,
        *,
        accept_ntriples: bool = False,
        internal: bool = False,
    ) -> tuple[QueryShape, str, str]:
        """問いを通して外側へ流す。``internal=True`` はアプリの中の呼び手（別の上限・別の読みの枠）。``(形, 本文, 内容の種類)`` を返す。

        呼び手が最上位に書いた ``FROM``／``FROM NAMED`` は、戸口の範囲（名前つきの範囲）との積にする
        （広げられない。範囲の外の名前を 1 つでも含めば 400）。書いていない側は、SPARQL の決まりどおり空。
        """
        st = self.settings
        shape = inspect_query(
            text,
            max_chars=st.max_query_chars_internal if internal else st.max_query_chars,
            max_tokens=st.max_tokens_internal if internal else st.max_tokens,
            max_depth=st.max_depth,
        )
        active = self._active_internal if internal else self._active
        if active >= st.max_concurrent:
            raise DoorError(
                429, "outer_door.busy", "同時に走っている問いが上限です。少し待ってからもう一度どうぞ"
            )
        if internal:
            self._active_internal += 1
        else:
            self._active += 1
        pool = self._pool_internal if internal else self._pool
        try:
            view = await self.require_ready()
            default = list(view.default)
            named = list(view.named)
            if shape.user_default is not None or shape.user_named is not None:
                allowed = set(view.allowed)
                asked = [*(shape.user_default or ()), *(shape.user_named or ())]
                if any(g not in allowed for g in asked):
                    raise _bad(
                        "outside_scope",
                        # 取り下げた・未公開・下書き・もともと無い名前のどれでも同じ文（在った事を漏らさない）
                        OUTSIDE_SCOPE_MESSAGE,
                    )
                default = list(dict.fromkeys(shape.user_default or ()))
                named = list(dict.fromkeys(shape.user_named or ()))
            # 範囲を足して読み直す（rdflib の読みはここだけ・専用のスレッドで走らせる）
            scoped = await pool.run(
                apply_scope, text, shape, default, named, internal, lambda t: self._read(t, internal)
            )
            return await self._send(scoped, shape, accept_ntriples=accept_ntriples)
        finally:
            if internal:
                self._active_internal -= 1
            else:
                self._active -= 1

    async def _send(
        self, scoped: str, shape: QueryShape, *, accept_ntriples: bool
    ) -> tuple[QueryShape, str, str]:
        assert self._client is not None
        graph_kind = shape.kind in ("construct", "describe")
        if graph_kind:
            ctype = "application/n-triples" if accept_ntriples else "text/turtle"
        else:
            ctype = _JSON
        started = time.monotonic()
        try:
            r = await self._client.post(
                "/query",
                content=scoped.encode("utf-8"),
                headers={"Content-Type": "application/sparql-query", "Accept": ctype},
            )
        except httpx.TimeoutException as exc:
            raise _bad("timeout", "公開データが時間内に答えませんでした", status=504) from exc
        except httpx.HTTPError as exc:
            raise OuterNotReady("down") from exc
        # 答えが返ってきた後にも、もう 1 度確かめの答えを見る（問うてから答えが返るまでの間に外側が
        # 差し替わっていたら、その答えは使わない。印は ``/health`` と同じ 1 つの判定 ``peek``）。
        if self._gate is not None:
            try:
                blocked = self._gate.peek()
            except Exception:
                blocked = "net_unknown"
            if blocked is not None:
                raise OuterNotReady(blocked)
        elapsed = time.monotonic() - started
        if r.status_code in (400, 413):
            raise _bad("bad_query", "問いを実行できませんでした")
        if r.status_code >= 500:
            raise _bad("upstream_error", "公開データが問いに失敗しました", status=502)
        if r.status_code != 200:
            raise _bad("upstream_error", "公開データが問いに失敗しました", status=502)
        body = r.text
        if graph_kind:
            truncated = elapsed >= self.settings.upstream_timeout_s - 1.0 or (
                bool(body) and not body.endswith("\n")
            )
        else:
            truncated = elapsed >= self.settings.upstream_timeout_s - 1.0
            if not truncated:
                try:
                    r.json()
                except ValueError:
                    truncated = True
        if truncated:
            raise _bad(
                "timeout",
                "公開データの時間切れで、答えが途中で切れました。問いを絞ってください",
                status=504,
            )
        return shape, body, ctype


class DoorTransport:
    """アプリの中の戸口への転送（``asterism.store_outer.QueryTransport``）。HTTP を挟まない。
    ``OuterStore.over(DoorTransport(door))`` が、``/api/sparql``・``/describe``・アプリ内 ``/mcp`` の読み手。"""

    def __init__(self, door: OuterDoor) -> None:
        self._door = door

    async def query(
        self,
        text: str,
        *,
        ntriples: bool = False,
    ) -> tuple[str, str]:
        try:
            _shape, body, ctype = await self._door.execute(
                text, accept_ntriples=ntriples, internal=True
            )
        except DoorError as exc:
            raise OuterReadError(exc.status, exc.code, exc.message) from exc
        return body, ctype

    async def aclose(self) -> None:
        return None


# ---------------------------------------------------------------------------
# route


def _door_of(app: FastAPI) -> OuterDoor:
    door = getattr(app.state, "outer_door", None)
    assert isinstance(door, OuterDoor)
    return door


_PROTO_DATASET_PARAMS: Final[tuple[str, ...]] = (
    "default-graph-uri",
    "named-graph-uri",
    "using-graph-uri",
    "using-named-graph-uri",
)
@dataclass(frozen=True)
class DoorRequest:
    text: str


def _check_params(names: Iterable[str]) -> None:
    present = set(names)
    for name in _PROTO_DATASET_PARAMS:
        if name in present:
            raise _bad(
                "dataset_param_not_allowed", f"{name} は使えません（読める範囲は公開データの側で決まります）"
            )
    if "update" in present:
        raise _bad("update_not_allowed", "更新は通りません")


async def _read_request(request: Request) -> DoorRequest:
    """GET の ``query``・POST の本文（``application/sparql-query``）・POST の form から問いを取る。
    ``update``・プロトコルの読み範囲の引数（``default-graph-uri`` など）は断る。"""
    qp = request.query_params
    _check_params(qp.keys())
    if request.method == "GET":
        q = qp.get("query")
        if q is None:
            raise _bad("empty_query", "問いが空です")
        return DoorRequest(q)
    raw = await request.body()
    ctype = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _bad("unreadable_query", "問いを読めませんでした") from exc
    if ctype == "application/sparql-query":
        return DoorRequest(text)
    if ctype == "application/x-www-form-urlencoded":
        form = parse_qs(text, keep_blank_values=True)
        _check_params(form.keys())
        vals = form.get("query")
        if not vals:
            raise _bad("empty_query", "問いが空です")
        return DoorRequest(vals[0])
    if ctype == "application/sparql-update":
        raise _bad("update_not_allowed", "更新は通りません")
    raise _bad(
        "unsupported_media_type",
        "問いは application/sparql-query か form で送ってください",
        status=415,
    )


def to_response(shape: QueryShape, body: str, ctype: str) -> Response:
    """戸口の返事の出口。種類（と文字コード）を宣言し、``nosniff`` と戸口の印を付ける。"""
    base = ctype.split(";", 1)[0].strip().lower()
    if base in ("text/turtle", "application/n-triples"):
        ctype = f"{base}; charset=utf-8"
    return Response(body, media_type=ctype, headers=DOOR_HEADERS)


def register_outer_door(app: FastAPI) -> None:
    """``GET``／``POST /outer/query``（鍵なし・読むだけ）。更新の口（``/outer/update``・``/store``）は作らない。"""

    async def _handle(request: Request) -> Response:
        door = _door_of(app)
        try:
            req = await _read_request(request)
            accept = (request.headers.get("accept") or "").lower()
            shape, body, ctype = await door.execute(
                req.text, accept_ntriples="application/n-triples" in accept
            )
        except DoorError as exc:
            return exc.response()
        except Exception:
            logger.exception("outer door error")
            return _bad("internal", "公開データの読み出しで失敗しました", status=500).response()
        return to_response(shape, body, ctype)

    app.add_api_route("/outer/query", _handle, methods=["GET", "POST"], include_in_schema=True)
