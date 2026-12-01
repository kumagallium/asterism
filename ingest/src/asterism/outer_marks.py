"""外側へ写すグラフの「変わった印」（ADR ``proposal-confirmation-model.md`` 外側のストア）。

外側へ写すグラフに内側で書く操作は、**書く前と書いた後に**、内側の決まったグラフ
:data:`MARKS_GRAPH` の、そのグラフの印を新しい乱数の値で置き換える。

* 書く前: ``w-<乱数>``（書いている途中）
* 書いた後: ``s-<乱数>``（落ち着いた）

写す役（:mod:`asterism.outer_mirror`）は、読む前と読んだ後の印が同じなら、読んだ物を正とし、
その印を外側に控える。通し番号は使わない（同時の書き手が上げ損ねるため。乱数なら、どの順で
書いても「最後に書いた物の値」が残り、控えと違えば遅れとして見つかる）。

このモジュールは :mod:`asterism.substrate` を import しない（substrate が使う側）。グラフの名前は
同じ値を持ち、テストで一致を固定する。
"""

from __future__ import annotations

import contextlib
import logging
import secrets
from collections.abc import AsyncIterator, Iterable
from typing import Any, Final

logger = logging.getLogger(__name__)

_BASE: Final[str] = "https://kumagallium.github.io/asterism/"
#: 内側に置く。写すグラフの印（``<グラフ> ast:outerMark "s-…"``）。外側へは写さない。
MARKS_GRAPH: Final[str] = _BASE + "graph/outer-marks"
MARK_PREDICATE: Final[str] = _BASE + "vocab#outerMark"

#: 札が覚える「外側へ写す物」の種類（記録の置かれているかの写しの 4 種類とは別。
#: :data:`asterism.record_ticket.STORE_KINDS` には入れない）。
MIRROR_ONTOLOGY: Final[str] = "ontology"
MIRROR_META: Final[str] = "meta"
MIRROR_MOVED: Final[str] = "moved"
MIRROR_HUB: Final[str] = "hub"
MIRROR_OPERATIONS: Final[str] = "operations"
MIRROR_SOURCES: Final[str] = "sources"
MIRROR_KINDS: Final[tuple[str, ...]] = (
    MIRROR_ONTOLOGY,
    MIRROR_META,
    MIRROR_MOVED,
    MIRROR_HUB,
    MIRROR_OPERATIONS,
    MIRROR_SOURCES,
)


def new_mark(phase: str) -> str:
    """``phase`` は ``"w"``（書く前）か ``"s"``（書いた後）。"""
    if phase not in ("w", "s"):
        raise ValueError(phase)
    return f"{phase}-{secrets.token_hex(8)}"


def is_settled(mark: str | None) -> bool:
    return bool(mark) and str(mark).startswith("s-")


def mark_statement(graphs: Iterable[str], phase: str) -> str:
    """印を置き換える SPARQL（1 回の更新）。グラフが無ければ空の文字列。"""
    parts: list[str] = []
    for g in sorted(set(graphs)):
        if ">" in g or " " in g:
            raise ValueError(f"unsafe graph iri: {g!r}")
        m = new_mark(phase)
        parts.append(
            f"DELETE WHERE {{ GRAPH <{MARKS_GRAPH}> {{ <{g}> <{MARK_PREDICATE}> ?o }} }} ; "
            f'INSERT DATA {{ GRAPH <{MARKS_GRAPH}> {{ <{g}> <{MARK_PREDICATE}> "{m}" }} }}'
        )
    return " ; ".join(parts)


def _is_outer(client: Any) -> bool:
    """印を置けない口か。外側へ書く口には置かない（印は内側のグラフ。外側へ漏らさない）。
    更新を持たない口（読むだけ・ファイルへ書く代役）にも置けない。"""
    return bool(getattr(client, "is_outer", False)) or not hasattr(client, "sparql_update")


async def mark_writing(client: Any, graphs: Iterable[str]) -> None:
    stmt = "" if _is_outer(client) else mark_statement(graphs, "w")
    if stmt:
        await client.sparql_update(stmt)


async def mark_settled(client: Any, graphs: Iterable[str]) -> None:
    stmt = "" if _is_outer(client) else mark_statement(graphs, "s")
    if stmt:
        await client.sparql_update(stmt)


@contextlib.asynccontextmanager
async def marking(client: Any, *graphs: str) -> AsyncIterator[None]:
    """書く前と後に印を置く。書く前の印を置けなければ書かない（失敗にする）。

    書いている途中で失敗したら「書いている途中」の印が残る（写す役が遅れとして拾う）。
    書いた後の印を置けない場合は、書いた物は残り、印は「途中」のまま（同じく拾われる）。
    """
    await mark_writing(client, graphs)
    yield
    await mark_settled(client, graphs)


@contextlib.asynccontextmanager
async def writing(client: Any, *graphs: str) -> AsyncIterator[None]:
    """印を置いて書き、書き終えたら外側を合わせる（札を通らない書き込みが使う）。

    書き込みが失敗したら、印は「途中」のまま残り（外側へは合わせない）、あとの合わせが拾う。
    """
    async with marking(client, *graphs):
        yield
    await after_write(client, graphs)


async def write_update(
    client: Any,
    update: str,
    graphs: Iterable[str],
    *,
    outer_first: bool = False,
    outer_removal: str | None = None,
    sync: bool = False,
) -> None:
    """1 つの更新を、印で挟んで内側へ流す。

    外側へ先に流すのは**消す文だけ**（外側の答えが変わる向き）。``outer_first`` は、``update`` が
    消すだけの文であるとき（そのまま先に流す）。消すと足すが混ざる更新は、呼び手が消す部分だけの文を
    ``outer_removal`` で渡す（足す部分は、内側のあとの合わせで外側へ届く）。純粋な足す更新は、
    外側が先にしない。外側へ届かなければ ``OuterWithdrawError``（内側は変えない）。"""
    gs = list(graphs)
    first = update if outer_first else outer_removal
    if first:
        mirror = mirror_of(client)
        if mirror is not None:
            await mirror.apply_removal(first, gs)
    async with marking(client, *gs):
        await client.sparql_update(update)
    if sync:  # 札を通らない書き込み（札を閉じるときの合わせが無い）
        await after_write(client, gs)


async def settle_stale_writing(client: Any) -> list[str]:
    """起動時（口を開く前・外側の同期の前）に、内側に残った「書いている途中」の印（``w-``）を、
    新しい ``s-`` に置き換える。書いていた物は、もう誰も書いていない。置き換えれば、そのグラフの
    印は控えと必ず違い、遅れとして写し直される。置き換えたグラフを返す。"""
    marks = await read_marks(client)
    stale = sorted(g for g, m in marks.items() if m.startswith("w-"))
    if stale:
        await mark_settled(client, stale)
    return stale


async def read_marks(client: Any) -> dict[str, str]:
    data = await client.sparql_select(
        f"SELECT ?g ?m WHERE {{ GRAPH <{MARKS_GRAPH}> {{ ?g <{MARK_PREDICATE}> ?m }} }}"
    )
    results: Any = data.get("results", {})
    out: dict[str, str] = {}
    for b in results.get("bindings", []) if isinstance(results, dict) else []:
        out[str(b["g"]["value"])] = str(b["m"]["value"])
    return out


# ---------------------------------------------------------------------------
# 写す役へのつなぎ（クライアントに付けた写す役を、書き手が呼ぶ）


def mirror_of(client: Any) -> Any | None:
    """このクライアントに付いた写す役（無ければ ``None``＝外側が未設定の形）。"""
    return getattr(client, "outer_mirror", None)


def attach_mirror(client: Any, mirror: Any | None) -> bool:
    """クライアントへ写す役を付ける（付けられない型なら ``False``）。"""
    try:
        client.outer_mirror = mirror
    except Exception:
        return False
    return True


async def require_outer(client: Any) -> None:
    """外す向きを含む操作（テーマを取り除く・話や相談の取り消し・知識の取り外し）の最初に呼ぶ。
    外側が設定されていて届かなければ ``OuterWithdrawError``（何も変える前に失敗にする）。"""
    mirror = mirror_of(client)
    if mirror is not None:
        await mirror.ensure_reachable()


async def after_write(client: Any, graphs: Iterable[str] = (), *, hub: bool = False) -> None:
    """足す向きの書き込みのあと、外側を合わせる。失敗しても書き込みは成功のまま
    （遅れとして残り、次の合わせ・起動時・手の同期が追いつく）。"""
    mirror = mirror_of(client)
    if mirror is None:
        return
    try:
        await mirror.sync_after(list(graphs), hub=hub)
    except Exception:
        logger.warning("outer mirror: sync after write failed (will be caught up)", exc_info=True)
