# ruff: noqa: E501, RUF001
# RUF001: 利用者に見せる日本語の文言（全角括弧）。IRI・SPARQL の文字列には全角を入れない。
"""つないだ先のストアの「印」（内側／外側）を確かめる共通の部品。

ADR ``docs/architecture/proposal-confirmation-model.md`` §3。ストアは 2 つある。

* 内側のストア — 今までのストアそのもの（データを動かさない）。印は ``"inner"``。
* 外側のストア — 公開済みの写しだけを置く新しいストア。印は ``"outer"``。

取り違え（外側の URL に内側を渡す・その逆・同じストアを 2 つに渡す）を、**書き込む前に**
作りで止める。印は、それぞれのストアのグラフ :data:`STORE_ROLE_GRAPH` に 1 件だけ置く::

    <https://kumagallium.github.io/asterism/store> ast:storeRole "inner" .

手順（:func:`verify_clients`）:

1. **書く前に、両方を読む。** 内側は「内側の印か、印なし」、外側は「外側の印か、印なしで空」
   でなければ、何も書かずに失敗する（取り違え 1 回で誤った印が焼き付かない）。
2. 「空」は、名前つきグラフ（印のグラフを除く）と既定グラフの**両方**で調べる
   （``ping`` の ``ASK { ?s ?p ?o }`` は名前つきグラフだけのストアで偽になるので使わない）。
3. 書くのは**条件つきの 1 回の更新**（印が 1 つも無いときだけ入る）。書いたあとに読み直し、
   印が 1 つで自分の役であることを確かめる（2 つの書き手が同時に来ても両方の印は付かない）。

誤った印が付いたときの回復は、止めてから人が印のグラフを消す SPARQL を流す
（:data:`RECOVERY_UPDATE`）。アプリは自分では印を消さない。

このモジュールは ``OxigraphClient`` を直接は import しない（``sparql_select`` と
``sparql_update`` を持つ物なら何でも受ける）。URL から作る口だけ、遅れて import する。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Final, Protocol
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

#: 印を置くグラフ。``canonical_merge_query`` を通る口（``…/graph/canonical/…``）からは見えない。
STORE_ROLE_GRAPH: Final[str] = "https://kumagallium.github.io/asterism/graph/store-role"
#: 印の主語（ストアそのもの）。
STORE_SUBJECT: Final[str] = "https://kumagallium.github.io/asterism/store"
#: 印の述語（``ast:storeRole``。``ast:`` は ``asterism.substrate.ASTERISM_NS``）。
STORE_ROLE_PREDICATE: Final[str] = "https://kumagallium.github.io/asterism/vocab#storeRole"

ROLE_INNER: Final[str] = "inner"
ROLE_OUTER: Final[str] = "outer"
ROLES: Final[tuple[str, ...]] = (ROLE_INNER, ROLE_OUTER)

#: 回復の手順（誤った印が付いたとき）。アプリは流さない。人が、止めたあとで流す。
RECOVERY_UPDATE: Final[str] = f"DROP SILENT GRAPH <{STORE_ROLE_GRAPH}>"

INNER_ENV_HINT: Final[str] = "ASTERISM_INNER_STORE_URL"
OUTER_ENV_HINT: Final[str] = "ASTERISM_OUTER_STORE_URL"


class StoreRoleError(RuntimeError):
    """つないだ先の印が合わない。起動や取り込みを止める（握りつぶさない）。"""


class ReadableStore(Protocol):
    """「読むストア」。内側も外側も満たす（読むだけの共有の関数が受けてよい型）。"""

    async def sparql_select(self, query: str) -> dict[str, object]: ...

    async def sparql_construct(self, query: str) -> str: ...

    async def sparql_ask(self, query: str) -> bool: ...


class _Queryable(Protocol):
    async def sparql_select(self, query: str) -> dict[str, object]: ...

    async def sparql_update(self, update: str) -> None: ...


@dataclass(frozen=True)
class StoreState:
    """印の検査のために読んだ、ストアの今の姿。"""

    roles: tuple[str, ...]  # 印の値（重複なし・並べ替え済み）
    empty: bool | None  # 印のグラフ以外が空か。調べなかったときは None


# ---------------------------------------------------------------------------
# 読む


def _ask_value(data: dict[str, Any]) -> bool:
    return bool(data.get("boolean", False))


async def ask_via_select(client: _Queryable, query: str) -> bool:
    """ASK の問いを流して真偽を返す（3 つのクライアントの ``sparql_ask`` が共有する）。"""
    return _ask_value(await client.sparql_select(query))


async def read_roles(client: _Queryable) -> tuple[str, ...]:
    data = await client.sparql_select(
        f"SELECT ?r WHERE {{ GRAPH <{STORE_ROLE_GRAPH}> {{ ?s <{STORE_ROLE_PREDICATE}> ?r }} }}"
    )
    results: Any = data.get("results", {})
    bindings = results.get("bindings", []) if isinstance(results, dict) else []
    return tuple(sorted({str(b["r"]["value"]) for b in bindings}))


async def is_empty(client: _Queryable) -> bool:
    """印のグラフ以外が空か。名前つきグラフと既定グラフの両方を見る。"""
    named = await client.sparql_select(
        f"ASK {{ GRAPH ?g {{ ?s ?p ?o }} FILTER(?g != <{STORE_ROLE_GRAPH}>) }}"
    )
    if _ask_value(named):
        return False
    default = await client.sparql_select("ASK { ?s ?p ?o }")
    return not _ask_value(default)


async def read_state(client: _Queryable, *, need_empty: bool) -> StoreState:
    roles = await read_roles(client)
    empty = await is_empty(client) if need_empty else None
    return StoreState(roles=roles, empty=empty)


# ---------------------------------------------------------------------------
# 検査（読んだ結果だけで決める・何も書かない）


def check_role(role: str, state: StoreState, *, label: str) -> None:
    """``state`` が ``role`` として開いてよい姿か。だめなら :class:`StoreRoleError`。"""
    if role not in ROLES:
        raise ValueError(f"unknown role: {role}")
    if len(state.roles) > 1:
        raise StoreRoleError(
            f"{label}: 印が複数ある（{', '.join(state.roles)}）。ストアを止めて、"
            f"人が印を消してから起こし直す（{RECOVERY_UPDATE}）。"
        )
    if state.roles:
        found = state.roles[0]
        if found == role:
            return
        if found not in ROLES:
            raise StoreRoleError(f"{label}: 知らない印がある（{found!r}）。")
        if role == ROLE_INNER:
            raise StoreRoleError(
                f"{label}: このストアは外側の印を持っている。内側のストアを指していない。"
                f"{INNER_ENV_HINT} を内側のストアの URL に設定する。"
            )
        raise StoreRoleError(
            f"{label}: このストアは内側の印を持っている。外側のストアを指していない。"
            f"{OUTER_ENV_HINT} を外側のストアの URL に設定する。"
        )
    # 印なし
    if role == ROLE_OUTER and state.empty is not True:
        raise StoreRoleError(
            f"{label}: データがあって印が無いストアは、外側にできない（内側のストアかもしれない）。"
            f"{OUTER_ENV_HINT} を確かめる。"
        )


# ---------------------------------------------------------------------------
# 書く（条件つきの 1 回の更新）


def seal_update(role: str) -> str:
    """印が 1 つも無いときだけ入る更新。外側は、空のときだけ入る条件も足す。"""
    guards = [
        f"FILTER NOT EXISTS {{ GRAPH <{STORE_ROLE_GRAPH}> {{ ?s0 <{STORE_ROLE_PREDICATE}> ?r0 }} }}"
    ]
    if role == ROLE_OUTER:
        guards.append(
            f"FILTER NOT EXISTS {{ GRAPH ?g1 {{ ?s1 ?p1 ?o1 }} FILTER(?g1 != <{STORE_ROLE_GRAPH}>) }}"
        )
        guards.append("FILTER NOT EXISTS { ?s2 ?p2 ?o2 }")
    where = " ".join(guards)
    return (
        f"INSERT {{ GRAPH <{STORE_ROLE_GRAPH}> "
        f'{{ <{STORE_SUBJECT}> <{STORE_ROLE_PREDICATE}> "{role}" }} }} WHERE {{ {where} }}'
    )


def _unseal_own_update(role: str) -> str:
    return (
        f"DELETE DATA {{ GRAPH <{STORE_ROLE_GRAPH}> "
        f'{{ <{STORE_SUBJECT}> <{STORE_ROLE_PREDICATE}> "{role}" }} }}'
    )


async def _seal_and_confirm(client: _Queryable, role: str, *, label: str) -> None:
    """条件つきで書き、読み直して、印が 1 つで自分の役であることを確かめる。

    Oxigraph は、同時に来た 2 つの更新が同じ前の姿を読んだまま両方入れる
    （条件つきの更新だけでは、2 つの書き手の両方の印が付きうる。本物で確かめた）。
    読み直して別の印が並んでいたら、**自分が今書いた印だけ**を取り下げて失敗する
    （先に読み直しを終えた方が残り、あとから気づいた方が引く。同時なら両方引いて、
    印の無いまま失敗する＝やり直せる。印が 2 つのまま残ることは無い）。
    """
    await client.sparql_update(seal_update(role))
    after = await read_roles(client)
    if after == (role,):
        return
    if role in after:
        await client.sparql_update(_unseal_own_update(role))
        raise StoreRoleError(
            f"{label}: 印を付けたあとの読み直しで、別の印が並んでいた（{list(after)}）。"
            f"同じストアが内側と外側の両方に渡されている。自分の印は取り下げた。"
        )
    raise StoreRoleError(
        f"{label}: 印を付けたあとの読み直しで、印が {list(after)} だった"
        f"（別の書き手が先に別の印を付けた）。"
    )


async def ensure_seal(client: _Queryable, role: str, *, write: bool, label: str) -> None:
    """1 つのストアの印を確かめ、無くて付けてよい姿なら付ける。

    ``write=False`` は読むだけ（印が無いまま空のストアは、そのまま通す）。
    """
    state = await read_state(client, need_empty=role == ROLE_OUTER)
    check_role(role, state, label=label)
    if state.roles or not write:
        return
    await _seal_and_confirm(client, role, label=label)


async def verify_clients(
    inner: _Queryable,
    outer: _Queryable | None = None,
    *,
    outer_writes: bool = True,
) -> None:
    """内側と外側を**まとめて**確かめる。どちらにも書く前に、両方を読む。

    同じストアを指していたら止まる（同じ客体を 2 つに渡した場合は、何も読む前に止まる）。
    外側が ``None`` なら内側だけ。
    """
    if outer is not None and outer is inner:
        raise StoreRoleError("内側と外側に同じストアが渡された。")
    # 1. 書く前に、両方を読んで検査する
    inner_state = await read_state(inner, need_empty=False)
    check_role(ROLE_INNER, inner_state, label="内側のストア")
    outer_state: StoreState | None = None
    if outer is not None:
        outer_state = await read_state(outer, need_empty=True)
        check_role(ROLE_OUTER, outer_state, label="外側のストア")
    # 2. 書く（内側 → 外側）。内側を書いたあと、外側を書く前に外側を読み直すので、
    #    別の URL が同じ空のストアを指していても、外側の印は付かない。
    if not inner_state.roles:
        await _seal_and_confirm(inner, ROLE_INNER, label="内側のストア")
    if outer is not None and outer_state is not None:
        again = await read_state(outer, need_empty=True)
        check_role(ROLE_OUTER, again, label="外側のストア（内側の印のあと）")
        if not again.roles and outer_writes:
            await _seal_and_confirm(outer, ROLE_OUTER, label="外側のストア")


def _same_url(a: str, b: str) -> bool:
    def norm(u: str) -> tuple[str, str, int | None, str]:
        p = urlsplit(u.strip())
        return (p.scheme.lower(), (p.hostname or "").lower(), p.port, p.path.rstrip("/"))

    return norm(a) == norm(b)


async def verify_stores(
    inner_url: str, outer_url: str | None = None, *, wait_s: float = 0.0
) -> bool:
    """URL から確かめる口。同じ URL を 2 つに渡されたら、何も読まずに止まる。

    ``wait_s`` は、ストアがまだ起きていない（つながらない）ときに待つ秒数。印が合わないことは
    待たずに失敗する。同梱の compose では、アプリ本体がストアより先に立ち上がりうる。

    内側につながらなければ（待っても）接続の失敗をそのまま出す。**外側につながらないときは、
    警告を出して外側なしで続ける**（この段では外側を何にも使わない）。そのとき ``False`` を返す。
    外側の印が合わない（内側の印がある・データがあって印が無い・内側と同じストア）ときは、
    これまでどおり失敗する。
    """
    import asyncio
    import time

    import httpx

    from asterism.oxigraph_client import OxigraphClient, OxigraphConfig

    if outer_url is not None and _same_url(inner_url, outer_url):
        raise StoreRoleError(
            f"内側と外側に同じストア（{inner_url}）が渡された。"
            f"{INNER_ENV_HINT} と {OUTER_ENV_HINT} は別のストアにする。"
        )
    inner = OxigraphClient(OxigraphConfig(base_url=inner_url))
    outer = OxigraphClient(OxigraphConfig(base_url=outer_url)) if outer_url else None
    deadline = time.monotonic() + wait_s
    try:
        while True:
            try:
                await verify_clients(inner, outer)
                return True
            except httpx.HTTPError:
                if time.monotonic() < deadline:
                    await asyncio.sleep(0.5)
                    continue
                if outer is None or await _reachable(outer):
                    raise
                logger.warning(
                    "外側のストア（%s）につながらない。外側なしで続ける。", outer_url
                )
                await verify_clients(inner)  # 内側につながらなければ、ここで失敗する
                return False
    finally:
        await inner.aclose()
        if outer is not None:
            await outer.aclose()


async def _reachable(client: _Queryable) -> bool:
    import httpx

    try:
        await client.sparql_select("ASK { ?s ?p ?o }")
    except httpx.HTTPError:
        return False
    return True
