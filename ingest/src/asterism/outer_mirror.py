# ruff: noqa: E501, RUF001
# RUF001: 利用者に見せる日本語の文言（全角括弧）。IRI・SPARQL の文字列には全角を入れない。
"""外側のストアへ写す役（ADR ``proposal-confirmation-model.md`` 外側のストア）。

**外側へ書けるのは、この役と、理由つきの許可リストに載せた物だけ**（取り込みの検査
``tests/test_outer_writers.py``）。外側の中身は、内側の今の姿から**決まる**（外側だけに在る物は
無い）。写す役は「在るべき姿」と「今の外側」を比べて、違う所だけを直す。なので、何度走らせても
同じ・途中で止まっても続きから・いつでも作り直せる。

在るべき姿（契約 §1.1・§8.4・§8.6）:

* 版のグラフ — 公開中の版だけ（旗が ``promoted``。``liveGraph`` が指す版。旧い鍵のグラフは旗が在れば）
* ``ontology/{id}``・``meta/{id}`` — 公開中のデータセットの分だけ
* ``moved/{id}`` — 公開中のデータセットの、外側に在る ID へ辿り着く連鎖の行の全部
* 旗 ``control`` — ``promoted`` と ``liveGraph`` の行だけ
* 線・共通の語彙・関係の目録・操作の目録・取り込み元の目録 — 全部（線は端点が読み範囲に在る物だけ）
* ハブ — 外側に在る公開中の物だけから作る
* 控え（``outer-synced``）・出来た印（``outer-built``）・つないだ先の印 — 外側だけの物

写し方:

* 小さいグラフ — 仮のグラフ ``…/graph/outer-tmp/…`` へ入れ、入れ終わってから 1 回の更新（``MOVE``）で差し替える
* 版 — 同じ名前へ直に入れ（外側の旗が指すまで読み手には見えない）、最後に旗を 1 回の更新で切り替える。
  blank node を含む版は 1 回で（小分けにすると node が割れる）。含まない版は上限つきの小分け
* グラフごとの「同じか」— 小さいグラフは中身の指紋・版は印と文の数。印は :mod:`asterism.outer_marks`

外す向き（取り下げ・削除・線を外す・用語を消す）は、**外側が先**（:meth:`OuterMirror.withdraw_dataset`・
:meth:`OuterMirror.apply_removal`）。失敗したら呼び手の操作も失敗にする。足す向きは内側が先で、
失敗しても操作は成功のまま遅れとして残る（:meth:`OuterMirror.sync_after`）。
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
import inspect
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, Final, Protocol

from asterism import (
    crosswalk,
    outer_marks,
    records,
    retired_ids,
    substrate,
    verification_graph,
)
from asterism import record_ticket as _rt
from asterism.store_copy import OuterStoreWriter
from asterism.store_outer import OuterStore
from asterism.store_role import STORE_ROLE_GRAPH

logger = logging.getLogger(__name__)

_LC: Final[str] = substrate.LIFECYCLE_GRAPH_BASE
#: 外側の控え（グラフごとに「写したときの印・文の数・指紋」）。
OUTER_SYNCED_GRAPH: Final[str] = _LC + "outer-synced"
#: 外側の「出来た印」。4b は、この印が無い外側を読まない。
OUTER_BUILT_GRAPH: Final[str] = _LC + "outer-built"
#: 仮のグラフの名前の頭（読み手が走査しない名前）。
OUTER_TMP_BASE: Final[str] = _LC + "outer-tmp/"
#: 削除したデータセットの語の控え（内側）。``…/graph/retired-terms/{id}``。
RETIRED_TERMS_BASE: Final[str] = substrate.RETIRED_TERMS_BASE

_AST: Final[str] = substrate.ASTERISM_NS
SYNCED_MARK: Final[str] = _AST + "syncedMark"
SYNCED_COUNT: Final[str] = _AST + "syncedCount"
SYNCED_PRINT: Final[str] = _AST + "syncedPrint"
SYNCED_SCOPE: Final[str] = _AST + "syncedScope"
BUILT_AT: Final[str] = _AST + "builtAt"
BUILT_BY: Final[str] = _AST + "builtBy"
_BUILT_SUBJECT: Final[str] = "https://kumagallium.github.io/asterism/store/outer"
HUB_SIGNATURE_KEY: Final[str] = _LC + "outer-hub-signature"
#: 検査の表示に使う、既定のグラフの名前（グラフの IRI ではない）
DEFAULT_GRAPH_NAME: Final[str] = "(default graph)"

#: 版を小分けに読む件数（1 回の読みの上限）。
DEFAULT_CHUNK: Final[int] = 50_000
#: 小さいグラフの上限（これを超えるグラフは「小さい」扱いにしない＝仮経由で写さない）。
KN_REVIEW_STATE: Final[str] = "https://kumagallium.github.io/asterism/vocab/knowledge#reviewState"
#: 線の語の名前空間。実際に書かれる語（``crosswalk.XW``）と同じ物を 1 か所から引く（二重に持たない）。
XW: Final[str] = crosswalk.XW
_RDF_TYPE: Final[str] = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"

_BNODE_SAFE = re.compile(r"[^A-Za-z0-9]")
#: 旗のグラフの主語のうち、ハブの鍵（``canonical/crosswalk`` と ``canonical/crosswalk/<視点>``）を除く条件。
#: 線のグラフ（``…/crosswalk/alignment``）はハブではない。
_NOT_HUB_FILTER: Final[str] = (
    f'FILTER(!(STR(?c) = "{substrate.CANONICAL_GRAPH_BASE}crosswalk" '
    f'|| STRSTARTS(STR(?c), "{substrate.CANONICAL_GRAPH_BASE}crosswalk/")) '
    f'|| STR(?c) = "{substrate.ALIGNMENT_GRAPH}")'
)

Row = tuple[str, str, str]


from asterism.outer_errors import OuterMirrorError, OuterWithdrawError  # noqa: E402  再輸出


class _Reader(Protocol):
    async def sparql_select(self, query: str) -> dict[str, object]: ...


# ---------------------------------------------------------------------------
# 外側へ読み書きする口（この module だけが作る）


class OuterIO:
    """外側を読み、書く。**書ける物はこれだけ**（``OuterStoreWriter`` を包む）。

    ``substrate`` の関数（``canonical_graphs``・``chunked_drop_graph`` など）や ``build_hub`` が
    受け取る「読み書きできるクライアント」の形に合わせてある。
    """

    #: 変わった印を置く関数が、外側へ書く口を見分ける（外側へ印を置かない）。
    is_outer = True

    def __init__(self, reader: OuterStore, writer: OuterStoreWriter) -> None:
        self._reader = reader
        self._writer = writer

    async def sparql_select(self, query: str) -> dict[str, object]:
        return await self._reader.sparql_select(query)

    async def sparql_construct(self, query: str) -> str:
        return await self._reader.sparql_construct(query)

    async def sparql_ask(self, query: str) -> bool:
        return await self._reader.sparql_ask(query)

    async def graph_triple_count(self, graph_iri: str) -> int:
        return await self._reader.graph_triple_count(graph_iri)

    async def sparql_update(self, update: str) -> None:
        await self._writer.sparql_update(update)

    async def post_turtle_bytes(self, payload: bytes, graph_iri: str | None = None) -> int:
        return await self._writer.post_turtle_bytes(payload, graph_iri)

    async def ping(self) -> bool:
        return await self._reader.ping()

    async def aclose(self) -> None:
        await self._writer.aclose()
        await self._reader.aclose()


# ---------------------------------------------------------------------------
# 行（N-Triples の項）と指紋


def _nt_iri(v: str) -> str:
    return f"<{v}>"


def _esc(s: str) -> str:
    return (
        s.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )


def nt_term(b: dict[str, Any]) -> str:
    """SPARQL の結果の 1 つの値を、N-Triples の項にする。"""
    t = b.get("type")
    v = str(b.get("value", ""))
    if t == "uri":
        return _nt_iri(v)
    if t == "bnode":
        return "_:b" + _BNODE_SAFE.sub("", v)
    lang = b.get("xml:lang")
    if lang:
        return f'"{_esc(v)}"@{lang}'
    dt = b.get("datatype")
    if dt and dt != "http://www.w3.org/2001/XMLSchema#string":
        return f'"{_esc(v)}"^^<{dt}>'
    return f'"{_esc(v)}"'


def rows_to_ntriples(rows: Iterable[Row]) -> bytes:
    return "".join(f"{s} {p} {o} .\n" for s, p, o in rows).encode("utf-8")


def fingerprint(rows: Iterable[Row]) -> str:
    """文を並べた物のハッシュ。blank node の名前には依らない（写すと名前が変わるため）。"""

    def anon(x: str) -> str:
        return "_:" if x.startswith("_:") else x

    lines = sorted(f"{anon(s)} {anon(p)} {anon(o)}" for s, p, o in rows)
    h = hashlib.sha256()
    for ln in lines:
        h.update(ln.encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def _bindings(data: dict[str, object]) -> list[dict[str, Any]]:
    results: Any = data.get("results", {})
    return list(results.get("bindings", [])) if isinstance(results, dict) else []


async def _select_rows(reader: _Reader, query: str) -> list[Row]:
    out: list[Row] = []
    for b in _bindings(await reader.sparql_select(query)):
        out.append((nt_term(b["s"]), nt_term(b["p"]), nt_term(b["o"])))
    return out


async def _ask(reader: _Reader, query: str) -> bool:
    data = await reader.sparql_select(query)
    return bool(data.get("boolean", False))


async def _count(reader: _Reader, where: str) -> int:
    data = await reader.sparql_select(f"SELECT (COUNT(*) AS ?c) WHERE {{ {where} }}")
    bs = _bindings(data)
    return int(bs[0]["c"]["value"]) if bs else 0


def _sha(parts: Iterable[str]) -> str:
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()


async def _graph_names_with_prefix(reader: _Reader, prefix: str) -> list[str]:
    data = await reader.sparql_select(
        f'SELECT DISTINCT ?g WHERE {{ GRAPH ?g {{}} FILTER(STRSTARTS(STR(?g), "{prefix}")) }} ORDER BY ?g'
    )
    return [b["g"]["value"] for b in _bindings(data)]


async def _has_triples(reader: _Reader, graph: str) -> bool:
    return await _ask(reader, f"ASK {{ GRAPH <{graph}> {{ ?s ?p ?o }} }}")


# ---------------------------------------------------------------------------
# 行の選び手（契約 §8.5）


class RowSelector:
    """版を写すときに通す行を選ぶ。P0 は「全部通す」。

    ``where(graph)`` は ``?s ?p ?o`` を束縛する SPARQL の本体。数える・読むの両方で同じ物を使う
    （数えた件数と写した件数が食い違わない）。
    """

    name = "all"

    def where(self, graph: str) -> str:
        return f"GRAPH <{graph}> {{ ?s ?p ?o }}"


class DropUnconfirmed(RowSelector):
    """未確認の印（``kn:reviewState`` が ``verified`` でない）の付いた主語の行を落とす。

    P0 では使わない（切り替えれば効くことをテストで確かめる）。閉じる段は P3（W2）。"""

    name = "drop-unconfirmed"

    def where(self, graph: str) -> str:
        return (
            f"GRAPH <{graph}> {{ ?s ?p ?o }} "
            f"FILTER NOT EXISTS {{ GRAPH <{graph}> {{ ?s <{KN_REVIEW_STATE}> ?rs_ }} "
            f'FILTER(STR(?rs_) != "verified") }}'
        )


def _as_of_of(rows: list[Row]) -> str | None:
    """作った行から、グラフ自身の ``asOf`` の値を取り出す（外側へ書いた値を控えるため）。"""
    subj, pred = f"<{verification_graph.GRAPH}>", f"<{verification_graph.AS_OF}>"
    for s_, p_, o_ in rows:
        if s_ == subj and p_ == pred:
            return o_.split('"')[1] if o_.startswith('"') else None
    return None


def _parse_generation(text: str) -> dict[str, int]:
    """記録の世代（``種類=行数,…``）を辞書にする。読めない部分は飛ばす。"""
    out: dict[str, int] = {}
    for part in text.split(","):
        k, _, v = part.partition("=")
        if k and v.isdigit():
            out[k] = int(v)
    return out


def _unreviewed_subjects_query(graphs: list[str], *, ask: bool = False) -> str | None:
    """版に在る ``kn:reviewState`` が ``verified`` でない主語（IRI）を読む問い。版が無ければ ``None``。"""
    if not graphs:
        return None
    vals = " ".join(f"<{g}>" for g in graphs)
    body = (
        f"VALUES ?g {{ {vals} }} GRAPH ?g {{ ?s <{KN_REVIEW_STATE}> ?rs }} "
        'FILTER(isIRI(?s) && STR(?rs) != "verified")'
    )
    return f"ASK {{ {body} }}" if ask else f"SELECT DISTINCT ?s WHERE {{ {body} }}"


def w2_query(graphs: Iterable[str]) -> str | None:
    """外側に在る未確認の行（知っている違反 W2）を数える問い。版が無ければ ``None``。"""
    gs = list(graphs)
    if not gs:
        return None
    vals = " ".join(f"<{g}>" for g in gs)
    return (
        "SELECT (COUNT(DISTINCT ?s) AS ?c) WHERE { "
        f"VALUES ?g {{ {vals} }} GRAPH ?g {{ ?s <{KN_REVIEW_STATE}> ?rs }} "
        'FILTER(STR(?rs) != "verified") }'
    )


# ---------------------------------------------------------------------------
# 在るべき姿


@dataclass
class SmallSpec:
    """小さいグラフ 1 つ。``fetch`` が、在るべき行（内側から）を返す。"""

    graph: str
    kind: str
    fetch: Callable[[], Awaitable[list[Row]]]
    #: 在るべき行が、ほかのグラフの姿（公開中の一覧・非公開の語）にも依るときの署名
    #: （線・引っ越しの案内）。控えた署名と違えば遅れ。
    scope: str = ""


@dataclass
class Plan:
    #: 版のグラフ → それを指す鍵
    versions: dict[str, str] = field(default_factory=dict)
    #: 旗の行（ハブ以外の公開中の鍵 → ``liveGraph`` か ``None``）
    control: dict[str, str | None] = field(default_factory=dict)
    #: 公開中のハブの鍵（外側で作る）
    hubs: list[str] = field(default_factory=list)
    smalls: dict[str, SmallSpec] = field(default_factory=dict)
    published_ids: list[str] = field(default_factory=list)
    #: 確かめの種類を添えるグラフ（Step 6a）。ハブと同じ「遅れてよい物」で、合わせの中では作らず、
    #: 裏の仕事（:meth:`OuterMirror.schedule_verification`）で作る。``smalls`` には入れない。
    verification: SmallSpec | None = None
    #: その在るべき姿を作る元の記録の署名（記録の世代）
    verification_generation: str = ""

    def expected_graphs(self) -> set[str]:
        out = set(self.versions) | set(self.smalls) | set(self.hubs)
        if self.verification is not None:
            out.add(self.verification.graph)
        out |= {
            substrate.CONTROL_GRAPH_IRI,
            STORE_ROLE_GRAPH,
            OUTER_SYNCED_GRAPH,
            OUTER_BUILT_GRAPH,
        }
        return out


@dataclass
class _Keep:
    #: 旗の行（写せなかった版を指す行は、外側の前の旗に差し替える・前が無ければ外す）
    control: dict[str, str | None]
    #: 残す外側の前の版 → それを指す鍵
    versions: dict[str, str]


def _keep_previous_flags(
    plan: Plan, out_ctl: dict[str, str | None], names: set[str], uncopied: set[str]
) -> _Keep:
    """新しい版（``uncopied``）が外側に写せていない間の、旗の在るべき姿。

    足す向きは遅れてよい。旗は、外側の今の旗（前の版）のまま残し、その版も残す。前の版が無い
    （一度も写せていない新しいデータセット）なら旗を立てない。``plan.control`` に無い鍵
    （取り下げ・削除）は元から旗が無いので、ここで旗が残る事は無い（外す向きは外側が先）。"""
    control = dict(plan.control)
    versions: dict[str, str] = {}
    for key, lg in plan.control.items():
        if not lg or lg not in uncopied:
            continue
        old = out_ctl.get(key)
        if old and old != lg and old in names:
            control[key] = old
            versions[old] = key
        elif old != lg:
            control.pop(key)
    return _Keep(control, versions)


def _excluded_term(var: str, tag: str, published_ontologies: list[str]) -> str:
    """``var`` が、読み範囲に無いデータセットだけの語か（取り下げ・未公開・削除）。

    非公開の ``ontology/*`` か削除の控えに居て、共通の語彙にも公開中の ``ontology`` にも居ない語。
    どのデータセットの語でもない語（標準の語）は含まない。"""
    ont = substrate.ONTOLOGY_GRAPH_BASE
    pubs = ", ".join(f"<{g}>" for g in published_ontologies)
    not_in = f" && ?og{tag} NOT IN ({pubs})" if pubs else ""
    pub_exists = (
        f"FILTER NOT EXISTS {{ GRAPH ?pg{tag} {{ {var} ?pp{tag} ?po{tag} }} "
        f"FILTER(?pg{tag} IN ({pubs})) }} "
        if pubs
        else ""
    )
    return (
        f"{{ {{ GRAPH ?og{tag} {{ {var} ?px{tag} ?ox{tag} }} "
        f'FILTER(STRSTARTS(STR(?og{tag}), "{ont}"){not_in}) }} '
        f"UNION {{ GRAPH ?rg{tag} {{ {var} ?py{tag} ?oy{tag} }} "
        f'FILTER(STRSTARTS(STR(?rg{tag}), "{RETIRED_TERMS_BASE}")) }} }} '
        f"FILTER NOT EXISTS {{ GRAPH <{substrate.SHARED_VOCAB_GRAPH}> {{ {var} ?ps{tag} ?os{tag} }} }} "
        f"{pub_exists}"
    )


def alignment_where(published_ontologies: list[str]) -> str:
    """線のグラフのうち、外側へ載せる行（端点の全部が読み範囲に在るか標準の語）を選ぶ本体。
    IRI の形ではなく、内側を読んで 1 回の問いで決める（契約 §8.4）。"""
    g = substrate.ALIGNMENT_GRAPH
    ends = f"?ap IN (<{XW}alignSource>, <{XW}alignTarget>)"
    return (
        f"GRAPH <{g}> {{ ?s ?p ?o }} "
        f"FILTER NOT EXISTS {{ GRAPH <{g}> {{ ?s ?ap ?e }} FILTER({ends}) "
        f"{_excluded_term('?e', 'a', published_ontologies)} }} "
        f"FILTER NOT EXISTS {{ {_excluded_term('?s', 'b', published_ontologies)} }} "
        f"FILTER(!isIRI(?o) || NOT EXISTS {{ {_excluded_term('?o', 'c', published_ontologies)} }})"
    )


class _HubStage:
    """外側のハブを作る間だけの IO。ハブのグラフへの書き込み（消す・入れる）を、仮のグラフへ向ける。
    作り終えたら、写す役が 1 回の ``MOVE`` で差し替える（読み手に、空のハブ・半端なハブを見せない）。
    旗（control）などハブ以外への書き込み・読みは、そのまま外側へ通す。"""

    is_outer = True

    def __init__(self, io: OuterIO, hub_graph: str, tmp_graph: str) -> None:
        self._io = io
        self._hub = hub_graph
        self._tmp = tmp_graph

    def __getattr__(self, name: str) -> Any:
        return getattr(self._io, name)

    async def sparql_update(self, update: str) -> None:
        if update.strip() == f"DROP SILENT GRAPH <{self._hub}>":
            update = f"DROP SILENT GRAPH <{self._tmp}>"
        await self._io.sparql_update(update)

    async def post_turtle_bytes(self, payload: bytes, graph_iri: str | None = None) -> int:
        target = self._tmp if graph_iri == self._hub else graph_iri
        return await self._io.post_turtle_bytes(payload, target)


# ---------------------------------------------------------------------------
# 写す役


@dataclass
class SyncResult:
    copied: list[str] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)
    flag_changed: bool = False
    hubs_rebuilt: list[str] = field(default_factory=list)
    deferred_hub: bool = False
    seconds: float = 0.0
    skipped: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    hub_error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "copied": list(self.copied),
            "dropped": list(self.dropped),
            "flag_changed": self.flag_changed,
            "hubs_rebuilt": list(self.hubs_rebuilt),
            "deferred_hub": self.deferred_hub,
            "skipped": list(self.skipped),
            "failed": list(self.failed),
            "hub_error": self.hub_error,
            "seconds": round(self.seconds, 3),
        }


#: 外側の更新の錠を待つ上限（秒）を超えたときの文（比喩・内部の名前を使わない。契約 §7.3）
LOCK_WAIT_MESSAGE: Final[str] = (
    "公開データの更新に時間が掛かっています。しばらく待ってから、もう一度押してください（操作は行っていません）"
)
#: 外側が最新にならなかったときの文
NOT_CURRENT_MESSAGE: Final[str] = (
    "公開データを最新にできませんでした。少し待ってから、もう一度押してください（操作は行っていません）"
)


@dataclass
class _Replace:
    """1 回の合わせの中で作る「置き換えで消えた」回（契約 §7.2）。候補の ID の値は、この間だけ
    メモリに持つ（内側・外側にはハッシュしか置かない）。"""

    job: retired_ids.RetireJob
    run: str | None = None
    held: set[str] = field(default_factory=set)
    pointed: set[str] = field(default_factory=set)


@dataclass
class _OpenRun:
    """取り下げ・削除の回が開いている間（``retiring`` の本体の間）の印。同じ回へ、削除の中の根拠の外しを
    入れるために、``detaching`` が読む（回は 1 つ）。"""

    mirror: Any
    job: retired_ids.RetireJob
    run: str


_OPEN_RUN: contextvars.ContextVar[_OpenRun | None] = contextvars.ContextVar(
    "outer_open_run", default=None
)

#: ハブを外側で作る口。``(外側の口, 視点の ID, 札) -> None``。呼び手（api）が登録簿の設定を読んで作る。
#: 作る物が無い（設定が無い視点）なら ``False`` を返す（その視点は遅れに数えず、``skipped`` に出す）。
HubBuilder = Callable[[OuterIO, str, _rt.RecordTicket], Awaitable[bool | None]]


class OuterMirror:
    def __init__(
        self,
        inner: _Reader,
        outer: OuterIO,
        *,
        hub_builder: HubBuilder | None = None,
        selector: RowSelector | None = None,
        chunk: int = DEFAULT_CHUNK,
    ) -> None:
        self.inner = inner
        self.outer = outer
        self.hub_builder = hub_builder
        self.selector = selector or RowSelector()
        self.chunk = max(1, int(chunk))
        self._lock = asyncio.Lock()
        #: 試験の注入口。名前つきの地点（``"before-flip"``・``"in-graph"`` など）で呼ぶ。
        self.checkpoint: Callable[[str], Any] | None = None
        #: 外側の直近の同期の結果（``/health`` 用）
        self._pending = False
        #: 外側のハブを作るのに掛かった秒（直近）。重ければ、足す向きの合わせでは裏で作り直す。
        self.last_hub_seconds = 0.0
        self.hub_inline_limit_s = 2.0
        self._hub_task: asyncio.Task[None] | None = None
        self._hub_again = False
        #: 作る物が無かったハブの鍵 → 理由（深い合わせのたびに作り直しを試みない）
        self.hub_skipped: dict[str, str] = {}
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self._known_built = False
        #: 全部を作る試みが失敗したら、次の試みまで空ける秒（試験で変えられる）
        self.build_retry_s = 60.0
        self._build_failed_at: float | None = None
        #: 確かめのグラフを作ったとき、関係の目録で向きが分からず確かめを添えられなかった線の数（直近）
        self.verification_skipped_lines = 0
        #: 確かめのグラフの裏の仕事（寄せる: 走っている間の要求は 1 回にまとめる）
        self._verif_task: asyncio.Task[None] | None = None
        self._verif_again = False
        #: まだ反映していない最初の要求の時刻（``time.monotonic``）。反映できたら ``None``
        self._verif_requested_at: float | None = None
        self._verif_failed_at: float | None = None
        #: 直近の失敗の区分（型の名前だけ）。``/health`` に出す
        self.verification_error: str | None = None
        #: 失敗したあと、書き込みをきっかけにした作り直しを間引く秒（深い合わせは間引かない）
        self.verif_retry_s = 5.0
        #: 失敗が続くとき、間を倍々に空ける上限（秒）。成功で戻す
        self.verif_retry_max_s = 600.0
        self._verif_failures = 0
        #: ``/health`` が外側・内側へ打つ読みの上限（秒）
        self.health_read_timeout_s = 1.0
        #: 外側の確かめのグラフの as-of・世代（裏の仕事が書いたときに控える。``/health`` は外側を読まない）
        self._verif_built: tuple[str | None, dict[str, int]] | None = None
        self._verif_probed = False
        #: 外す向きが確かめのグラフを触るたびに進める数（世代）。裏の仕事は、読む前と書く直前の数が
        #: 違えば、古い読みで外した主語の行を戻さないよう、書かずにやり直す
        self._verif_gen = 0
        #: 間引いた要求を、間引きが明けたあとに 1 回拾う呼び出し
        self._verif_timer: asyncio.TimerHandle | None = None
        self.last_error: str | None = None
        self.last_sync: dict[str, Any] | None = None
        #: 消えた ID の控えの書き手（api が、秘密と内側の書き手を持って渡す。写す役そのものは内側へ書かない）。
        #: ``(種類, いつ) -> RetireJob``。秘密が使えない・無いときは ``None`` を返す（今までどおり控えなし）。
        self.retire_job_factory: Callable[[str, str], retired_ids.RetireJob | None] | None = None
        #: 外す操作が写す役の錠を待つ上限（秒）。超えたら操作を失敗にする（契約 §7.3）
        self.lock_wait_s = 120.0
        self._rep: _Replace | None = None
        self._plan_guard: Plan | None = None
        self._targets: dict[str, str] = {}
        #: いま公開へ戻している最中のデータセットの鍵（その回は、``restoring`` が外す）
        self._restoring: set[str] = set()
        #: 進行中の操作の印（片付け・合わせが触らない）: 取り下げ・削除の最中のデータセットの ID（その間、
        #: 在るべき姿から除く＝別の合わせが外した旗を戻さない）・進行中の回のグラフ・戻すに失敗して書きかけの
        #: まま残った回のデータセットの鍵（公開へ戻った事が分かる回。これだけを ``_settle_restored`` が消す）
        self._retiring: set[str] = set()
        self._active_runs: set[str] = set()
        self._detaching: set[str] = set()
        self._restore_left: set[str] = set()
        #: 回が作れず（秘密が使えない）、控えなしで進めた操作を数える口（api が渡す）
        self.on_unrecorded: Callable[[], None] | None = None
        self._unrec_counted = False
        self._sync_at: str | None = None

    @property
    def last_error_kind(self) -> str | None:
        """直近の失敗の決まった区分（``unreachable``／``hub_failed``／``copy_failed``）。URL・例外の文字列を
        含まない（鍵なしの ``/health`` に出してよい）。詳しい文は ``last_error``（鍵つきの口とログだけ）。"""
        err = self.last_error
        if not err:
            return None
        if err.startswith("hub:"):
            return "hub_failed"
        head = err.split(":", 1)[0]
        if any(k in head for k in ("Connect", "Timeout", "HTTPError", "ReadError", "Network", "Protocol")):
            return "unreachable"
        return "copy_failed"

    async def _cp(self, name: str) -> None:
        """名前つきの止める地点（試験の注入口）。呼ばれた物が awaitable なら待つ。"""
        if self.checkpoint is not None:
            r = self.checkpoint(name)
            if inspect.isawaitable(r):
                await r

    # -- 内側を読んで在るべき姿を作る ---------------------------------------------------

    async def plan(self, *, exclude: Iterable[str] = ()) -> Plan:
        """内側から在るべき姿を作る。``exclude`` は、公開中の一覧から除くデータセットの ID
        （取り下げ・削除の「外側が先」で、その ID を除いた姿を作る）。"""
        skip = set(exclude) | self._retiring
        inner = self.inner
        p = Plan()
        data = await inner.sparql_select(
            "SELECT ?c ?lg WHERE { GRAPH <" + substrate.CONTROL_GRAPH_IRI + "> { "
            f'?c <{substrate.STATUS_PREDICATE}> "{substrate.STATUS_PROMOTED}" . '
            f"OPTIONAL {{ ?c <{substrate.LIVE_GRAPH_PREDICATE}> ?lg }} }} }} ORDER BY ?c"
        )
        ids: list[str] = []
        for b in _bindings(data):
            c = b["c"]["value"]
            lg = b["lg"]["value"] if "lg" in b else None
            if substrate.is_hub_graph(c):
                p.hubs.append(c)
                continue
            did = substrate.dataset_id_of_key(c)
            if did is None and not substrate.is_alignment_graph(c):
                continue  # 知らない形の鍵は写さない
            if did is not None and did in skip:
                continue
            vg = lg or c
            if did is not None:
                # 版のグラフは、中身が在る物だけ（鍵が公開でも空の鍵のグラフは置かない）
                if await _has_triples(inner, vg):
                    p.versions[vg] = c
                    p.control[c] = lg
                    ids.append(did)
            else:
                p.control[c] = lg
        p.published_ids = sorted(set(ids))
        pub_ont = [substrate.ontology_graph_iri(i) for i in p.published_ids]
        marks = await outer_marks.read_marks(inner)
        have_ont = set(await substrate.ontology_graphs(inner))
        retired = await _graph_names_with_prefix(inner, RETIRED_TERMS_BASE)
        align_scope = _sha(
            ["pub:" + ",".join(p.published_ids)]
            + [f"ont:{g}:{marks.get(g, '')}" for g in sorted(have_ont)]
            + [f"ret:{g}:{marks.get(g, '')}" for g in retired]
            + [f"sv:{marks.get(substrate.SHARED_VOCAB_GRAPH, '')}"]
        )
        moved_scope = _sha([f"v:{g}:{marks.get(g, '')}" for g in sorted(p.versions)])
        # 線のグラフ（端点が読み範囲に無い線は載せない）
        if substrate.ALIGNMENT_GRAPH in p.control and await _has_triples(
            inner, substrate.ALIGNMENT_GRAPH
        ):
            where = alignment_where(pub_ont)

            async def _align(where: str = where) -> list[Row]:
                return await _select_rows(inner, f"SELECT ?s ?p ?o WHERE {{ {where} }}")

            p.smalls[substrate.ALIGNMENT_GRAPH] = SmallSpec(
                substrate.ALIGNMENT_GRAPH, "alignment", _align, align_scope
            )
        elif substrate.ALIGNMENT_GRAPH in p.control:
            # 鍵は公開だが線が 0 本: 旗の行は外側にも置かない（中身の無い鍵を持ち込まない）
            p.control.pop(substrate.ALIGNMENT_GRAPH)
        # 固定の小さいグラフ（全部）
        for g, kind in (
            (substrate.SHARED_VOCAB_GRAPH, "vocab"),
            (substrate.RELATION_CATALOG_GRAPH, "catalog"),
            (substrate.OPERATION_CATALOG_GRAPH, "catalog"),
            (substrate.SOURCE_CATALOG_GRAPH, "catalog"),
        ):
            if await _has_triples(inner, g):
                p.smalls[g] = self._whole(g, kind)
        # データセットごとの ontology / meta
        have_meta = set(await substrate.meta_graphs(inner))
        for did in p.published_ids:
            og = substrate.ontology_graph_iri(did)
            if og in have_ont and await _has_triples(inner, og):
                p.smalls[og] = self._whole(og, "ontology")
            mg = substrate.meta_graph_iri(did)
            if mg in have_meta and await _has_triples(inner, mg):
                p.smalls[mg] = self._whole(mg, "meta")
        # 引っ越しの案内（外側に在る ID へ辿り着く連鎖の行）
        have_moved = set(await substrate.moved_graphs(inner))
        for did in p.published_ids:
            mv = substrate.moved_graph_iri(did)
            if mv in have_moved and await _has_triples(inner, mv):
                p.smalls[mv] = SmallSpec(
                    mv, "moved", self._moved_fetch(mv, set(p.versions)), moved_scope
                )
        # 確かめの種類を添える小さいグラフ（内側の記録から作る。内側には別に置かない）
        await self._plan_verification(p, align_scope, marks)
        # 消えた ID の控え（内側が正・外側はその写し。回ごとのグラフを、そのまま在るべき姿に載せる）
        for rg in await _graph_names_with_prefix(inner, retired_ids.RETIRED_RUN_BASE):
            if await _has_triples(inner, rg):
                p.smalls[rg] = self._whole(rg, "retired")
        # 取り外しの最中のグラフ（線・ハブ）は、在るべき姿から除く（別の合わせが、外した物を戻さない）
        for g in self._detaching:
            p.smalls.pop(g, None)
            p.control.pop(g, None)
            if g in p.hubs:
                p.hubs.remove(g)
        return p

    # -- 確かめの種類を添えるグラフ（Step 6a） -----------------------------------------------

    async def _records_signature(self) -> str | None:
        """記録のグラフの署名（種類ごとの行の数）。記録が無ければ ``None``。

        記録は外側へ写す物ではなく、印（``outer-marks``）も持たない。確かめの写しが記録の変化に遅れを
        見分けられるよう、記録の姿の署名を ``SmallSpec.scope`` に入れる。記録は足すだけ（書きかけ
        ``pending`` を確定するときは確定の数が増える）なので、数で変化が分かる。全行の走査はしない
        （述語・値を決めた範囲の読みだけ。記録が 10 万件でも軽い）。型の行が 1 つも無ければ
        （型の無い行だけの物は）記録でない。"""
        R = records.rec
        rdf_t = f"<{_RDF_TYPE}>"
        groups = (
            ("proposal", f"?x {rdf_t} <{R(records.CLASS_PROPOSAL)}>"),
            ("confirmation", f"?x {rdf_t} <{R(records.CLASS_CONFIRMATION)}>"),
            ("placement", f"?x {rdf_t} <{R(records.CLASS_PLACEMENT)}>"),
            ("resolution", f"?x {rdf_t} <{R(records.CLASS_RESOLUTION)}>"),
            ("reading", f"?x {rdf_t} <{R(records.CLASS_ORIGIN_READING)}>"),
            ("settled", f'?x <{R("state")}> "{records.STATE_SETTLED}"'),
        )
        union = " UNION ".join(f'{{ {pat} BIND("{k}" AS ?k) }}' for k, pat in groups)
        data = await self.inner.sparql_select(
            f"SELECT ?k (COUNT(*) AS ?n) WHERE {{ GRAPH <{records.RECORDS_GRAPH}> {{ {union} }} }} "
            "GROUP BY ?k"
        )
        counts = {b["k"]["value"]: int(b["n"]["value"]) for b in _bindings(data)}
        if not any(counts.get(k, 0) for k, _ in groups[:5]):
            return None
        return ",".join(f"{k}={counts.get(k, 0)}" for k, _ in groups)

    async def _plan_verification(self, p: Plan, align_scope: str, marks: dict[str, str]) -> None:
        """確かめのグラフを在るべき姿に載せる。記録が無く、確認済みでない束の行も無ければ載せない。

        在るべき行は、ほかのグラフの姿（外側に在る線・版・用語）にも依るので、署名に入れて遅れを見分ける。
        """
        inner = self.inner
        sig = await self._records_signature()
        versions = dict(p.versions)
        unrev_q = _unreviewed_subjects_query(sorted(versions), ask=True)
        has_unreviewed = bool(unrev_q) and await _ask(inner, unrev_q or "")
        if sig is None and not has_unreviewed:
            return
        scope = _sha(
            [
                "rec:" + (sig or ""),
                "align:" + align_scope,
                *[
                    f"m:{g}:{marks.get(g, '')}"
                    for g in (
                        substrate.SHARED_VOCAB_GRAPH,
                        substrate.RELATION_CATALOG_GRAPH,
                        substrate.ALIGNMENT_GRAPH,
                    )
                ],
                *[f"v:{g}:{versions[g]}:{marks.get(g, '')}" for g in sorted(versions)],
            ]
        )

        async def _fetch() -> list[Row]:
            return await self._verification_rows(versions, sig or "")

        p.verification = SmallSpec(verification_graph.GRAPH, "verification", _fetch, scope)
        p.verification_generation = sig or ""

    def _verification_full_scope(
        self,
        plan: Plan,
        synced: dict[str, dict[str, str]],
        ctl: dict[str, str | None],
    ) -> str:
        """確かめのグラフの署名。内側の姿（``plan.verification.scope``）に、外側に写した線・版・語彙・
        目録の控えを足す。作りは「いま外側に在る物」から読むので、外側が追いついたら署名が変わり、
        作り直しが頼まれる（順を、写す役が先・確かめが後で保つ）。"""
        from asterism import relation_catalog

        assert plan.verification is not None
        # 外側の旗（公開と言う版の一覧）と、関係の目録の世代（人が足した関係の読み込みで、線に行が付くか
        # が変わる）も入れる
        parts = [
            plan.verification.scope,
            "ctl:" + ",".join(f"{k}>{v or ''}" for k, v in sorted(ctl.items())),
            f"relgen:{relation_catalog.generation()}",
        ]
        for g in (
            substrate.ALIGNMENT_GRAPH,
            substrate.SHARED_VOCAB_GRAPH,
            substrate.RELATION_CATALOG_GRAPH,
            *sorted(plan.versions),
        ):
            parts.append(g + "=" + ",".join(f"{k}:{v}" for k, v in sorted(synced.get(g, {}).items())))
        return _sha(parts)

    async def _verification_lag(self, plan: Plan) -> bool:
        """確かめのグラフが遅れているか（外側に無い・控えが無い・署名が違う）。"""
        if plan.verification is None:
            return False
        g = plan.verification.graph
        synced = await self._synced()
        rec_v = synced.get(g, {})
        return (
            g not in await self._outer_graph_names()
            or not rec_v
            or rec_v.get(SYNCED_SCOPE, "")
            != self._verification_full_scope(plan, synced, await self._outer_control())
        )

    async def _verification_rows(self, versions: dict[str, str], generation: str) -> list[Row]:
        """確かめのグラフの在るべき行。記録から「いま効いている 1 つ」を決め、外側に在る主語（線のノード・
        用語・版・関係の目録の項目）へ付ける。知識の束の写しの確認済みでない行は「確かめなし」。

        **外側へは何も書かない**（確かめのグラフ以外を書くのは合わせの役）。いま外側に在る線・版・用語から作り、
        あとで外側が変われば署名（``_verification_full_scope``）が変わって作り直しが頼まれる。

        線のノードは、**外側の線のグラフ**から読む（外側に在る線だけに添える。線のグラフを先に写すので、
        合わせの中で外側は先に揃う）。内側の線のグラフを範囲の絞り込みつきで読むと、語の数 × 内側全体の
        走査になり遅い（``alignment_where``）ので使わない。"""
        from asterism import record_store, relation_catalog

        inner = self.inner
        verifications, as_of = await record_store.load_verifications(inner)
        subject_of: dict[str, str] = {}
        # 線のノード: 端点・関係から、記録の線の事実の ID を作る（関係の目録の向きで）
        rows = await _select_rows(
            self.outer,
            f"SELECT ?s ?p ?o WHERE {{ GRAPH <{substrate.ALIGNMENT_GRAPH}> {{ ?s ?p ?o "
            f"FILTER(?p IN (<{XW}alignSource>, <{XW}alignTarget>, <{XW}alignRelation>)) }} }}",
        )
        ends: dict[str, dict[str, str]] = {}
        for s_, p_, o_ in rows:
            ends.setdefault(s_.strip("<>"), {})[p_.strip("<>")] = o_.strip("<>").strip('"')
        known = relation_catalog.align_relations()
        symmetric = relation_catalog.symmetric_predicates()
        skipped = 0
        for node, d in ends.items():
            src, tgt, rel = d.get(XW + "alignSource"), d.get(XW + "alignTarget"), d.get(XW + "alignRelation")
            if not (src and tgt and rel):
                skipped += 1
                continue
            if rel not in known:  # 関係の目録で向きが分からない線は、添えずに数える
                skipped += 1
                continue
            fid = records.line_fact_id(src, rel, tgt, directionless=rel in symmetric)
            subject_of[fid] = node
        self.verification_skipped_lines = skipped
        if skipped:
            logger.info("outer mirror: %d lines without a known direction got no verification", skipped)
        # 用語（共通の語彙）・関係の目録の項目
        # （外側に在る物から読む。裏の仕事は外側へ何も書かず、いま外側に在る物から作る）
        for kind in (_rt.KIND_TERMS, _rt.KIND_CATALOG):
            for fid, ref in (await record_store.read_store_facts(self.outer, kind)).items():
                subject_of[fid] = ref.parts[0]
        # 版の名前（記録の版の事実は、データセットと版のグラフ）。外側に在る版だけ
        # （旗が外側で公開と言い、本体も外側に在る版だけ。外す向きが外した版を、ここで戻さない）
        outer_names = await self._outer_graph_names()
        live = {lg or key for key, lg in (await self._outer_control()).items()}
        versions = {g: k for g, k in versions.items() if g in outer_names and g in live}
        for vg, key in versions.items():
            did = substrate.dataset_id_of_key(key)
            if did is not None:
                subject_of[_rt.design_fact(did, vg).id] = vg
        # 知識の束の写し: 確認済みでない（``verified`` でない）行の主語
        q = _unreviewed_subjects_query(sorted(versions))
        unreviewed: list[str] = []
        if q:
            unreviewed = [b["s"]["value"] for b in _bindings(await self.outer.sparql_select(q))]
        return verification_graph.build_rows(
            verifications, subject_of, unreviewed, as_of=as_of, generation=generation
        )

    def _whole(self, graph: str, kind: str) -> SmallSpec:
        inner = self.inner

        async def _fetch() -> list[Row]:
            return await _select_rows(
                inner, f"SELECT ?s ?p ?o WHERE {{ GRAPH <{graph}> {{ ?s ?p ?o }} }}"
            )

        return SmallSpec(graph, kind, _fetch)

    def _moved_fetch(
        self, graph: str, version_graphs: set[str]
    ) -> Callable[[], Awaitable[list[Row]]]:
        inner, outer = self.inner, self.outer

        async def _fetch() -> list[Row]:
            rows = await _select_rows(
                inner, f"SELECT ?s ?p ?o WHERE {{ GRAPH <{graph}> {{ ?s ?p ?o }} }}"
            )
            return await _moved_rows_reaching(outer, rows, sorted(version_graphs))

        return _fetch

    # -- 今の外側 --------------------------------------------------------------------------

    async def _outer_graph_names(self) -> set[str]:
        data = await self.outer.sparql_select("SELECT DISTINCT ?g WHERE { GRAPH ?g {} }")
        return {b["g"]["value"] for b in _bindings(data) if b["g"]["type"] == "uri"}

    async def _synced(self) -> dict[str, dict[str, str]]:
        data = await self.outer.sparql_select(
            f"SELECT ?g ?p ?o WHERE {{ GRAPH <{OUTER_SYNCED_GRAPH}> {{ ?g ?p ?o }} }}"
        )
        out: dict[str, dict[str, str]] = {}
        for b in _bindings(data):
            out.setdefault(b["g"]["value"], {})[b["p"]["value"]] = b["o"]["value"]
        return out

    async def _outer_control(self) -> dict[str, str | None]:
        data = await self.outer.sparql_select(
            "SELECT ?c ?lg WHERE { GRAPH <" + substrate.CONTROL_GRAPH_IRI + "> { "
            f'?c <{substrate.STATUS_PREDICATE}> "{substrate.STATUS_PROMOTED}" . '
            f"OPTIONAL {{ ?c <{substrate.LIVE_GRAPH_PREDICATE}> ?lg }} }} }}"
        )
        return {b["c"]["value"]: (b["lg"]["value"] if "lg" in b else None) for b in _bindings(data)}

    async def _outer_control_rows(self) -> list[Row]:
        return await _select_rows(
            self.outer,
            f"SELECT ?s ?p ?o WHERE {{ GRAPH <{substrate.CONTROL_GRAPH_IRI}> {{ ?s ?p ?o }} }}",
        )

    def _expected_control_rows(
        self, plan: Plan, control: dict[str, str | None] | None = None
    ) -> list[Row]:
        rows: list[Row] = []
        st = _nt_iri(substrate.STATUS_PREDICATE)
        lgp = _nt_iri(substrate.LIVE_GRAPH_PREDICATE)
        for key, lg in sorted((plan.control if control is None else control).items()):
            rows.append((_nt_iri(key), st, f'"{substrate.STATUS_PROMOTED}"'))
            if lg:
                rows.append((_nt_iri(key), lgp, _nt_iri(lg)))
        return rows

    # -- 食い違いと遅れ -------------------------------------------------------------------

    async def check(
        self, *, deep: bool = True, plan: Plan | None = None, verification_deep: bool | None = None
    ) -> dict[str, Any]:
        """グラフごとに、在るべきか・在るか・文の数（内側と外側）・印の差を返す。

        * 食い違い（0 でなければならない）: 在るべきでないグラフが外側に在る／在るべきグラフが
          （控えが在るのに）無い／印が同じなのに文の数が違う
        * 遅れ（数えて見せる）: 印が違う・指紋が違う・まだ写していない

        確かめのグラフは、深い検査では作るはずの行と外側の行の指紋を比べる（``verification_deep``
        で切り替え。合わせの内側の検査は、強い要求で裏が作り直すので比べない）。
        """
        plan = plan or await self.plan()
        names = await self._outer_graph_names()
        synced = await self._synced()
        marks = await outer_marks.read_marks(self.inner)
        rows: list[dict[str, Any]] = []
        mismatch = 0
        lag = 0

        def add(
            graph: str,
            kind: str,
            state: str,
            **kw: Any,
        ) -> None:
            nonlocal mismatch, lag
            if state == "mismatch":
                mismatch += 1
            elif state == "lag":
                lag += 1
            rows.append({"graph": graph, "kind": kind, "state": state, **kw})

        for g in sorted(plan.versions):
            rec_ = synced.get(g, {})
            present = g in names
            im, sm = marks.get(g), rec_.get(SYNCED_MARK)
            if not present:
                add(g, "version", "mismatch" if rec_ else "lag", present=False)
            elif not rec_:
                add(g, "version", "lag", present=True, reason="not synced")
            elif (sm or "") != (im or ""):
                add(g, "version", "lag", present=True, inner_mark=im, synced_mark=sm)
            elif deep:
                inner_n = await _count(self.inner, self.selector.where(g))
                outer_n = await _count(self.outer, f"GRAPH <{g}> {{ ?s ?p ?o }}")
                st = "ok" if inner_n == outer_n else "mismatch"
                add(g, "version", st, present=True, inner_count=inner_n, outer_count=outer_n)
            else:
                add(g, "version", "ok", present=True)
        for g, spec in sorted(plan.smalls.items()):
            rec_ = synced.get(g, {})
            present = g in names
            im, sm = marks.get(g), rec_.get(SYNCED_MARK)
            if not present:
                add(g, spec.kind, "mismatch" if rec_ else "lag", present=False)
                continue
            if not rec_:
                add(g, spec.kind, "lag", present=True, reason="not synced")
            elif (sm or "") != (im or "") or rec_.get(SYNCED_SCOPE, "") != spec.scope:
                add(g, spec.kind, "lag", present=True, inner_mark=im, synced_mark=sm)
            elif deep:
                want = fingerprint(await spec.fetch())
                have = fingerprint(
                    await _select_rows(
                        self.outer, f"SELECT ?s ?p ?o WHERE {{ GRAPH <{g}> {{ ?s ?p ?o }} }}"
                    )
                )
                add(g, spec.kind, "ok" if want == have else "lag", present=True)
            else:
                add(g, spec.kind, "ok", present=True)
        # 確かめのグラフ: 「遅れてよい物」（ハブと同じ）。作るのは裏の仕事で、ここでは遅れを数えるだけ。
        # 全部を作り直す重い読みはしない（署名の違いで見る）
        if plan.verification is not None:
            vg_ = plan.verification.graph
            rec_v = synced.get(vg_, {})
            present_v = vg_ in names
            lag_v = (
                not present_v
                or not rec_v
                or rec_v.get(SYNCED_SCOPE, "")
                != self._verification_full_scope(plan, synced, await self._outer_control())
            )
            state_v = "lag" if lag_v else "ok"
            if (deep if verification_deep is None else verification_deep) and not lag_v:
                # 署名が同じでも、外側の行が壊れていれば見つける（作るはずの行と外側の行の指紋）
                want_v = fingerprint(await plan.verification.fetch())
                have_v = fingerprint(
                    await _select_rows(
                        self.outer, f"SELECT ?s ?p ?o WHERE {{ GRAPH <{vg_}> {{ ?s ?p ?o }} }}"
                    )
                )
                if want_v != have_v:
                    if self._verif_task is not None and not self._verif_task.done():
                        state_v = "lag"  # 裏で作っている最中の違いは、食い違いでなく遅れ
                    else:
                        state_v = "mismatch"
                        mismatch += 1
            # 遅れは ``lag`` の数に入れない（作っている最中は遅れて見える。遅れは ``verification_lag``
            # と ``/health`` の ``outer_verification`` が言う）。食い違いは数える
            rows.append(
                {"graph": vg_, "kind": "verification", "state": state_v, "present": present_v}
            )
        # 旗
        out_ctl = await self._outer_control()
        # 新しい版がまだ外側に写せていない間は、旗は外側の前の版を指して残る（遅れは、その新しい版の行で数える）
        keep = _keep_previous_flags(
            plan, out_ctl, names, {r["graph"] for r in rows if r["kind"] == "version" and r["state"] != "ok"}
        )
        want_c = fingerprint(self._expected_control_rows(plan, keep.control))
        hub_keys = {k for k in out_ctl if substrate.is_hub_graph(k)}
        have_c = fingerprint(
            [
                r
                for r in await self._outer_control_rows()
                if not substrate.is_hub_graph(r[0].strip("<>"))
            ]
        )
        add(
            substrate.CONTROL_GRAPH_IRI,
            "control",
            "ok" if want_c == have_c else "lag",
            present=substrate.CONTROL_GRAPH_IRI in names,
        )
        # ハブ: 署名の控えが無い・旗に無い・外側に無い／空（内側は中身が在る）・署名が違う、の
        # どれでも遅れ（ハブは「遅れてよい物」。合わせで作り直す）
        sig_now = await self._hub_signature(plan, synced)
        sig_rec = synced.get(HUB_SIGNATURE_KEY, {}).get(SYNCED_PRINT)
        for hk in sorted(plan.hubs):
            if hk in self.hub_skipped:
                add(hk, "hub", "skipped", present=hk in names, reason=self.hub_skipped[hk])
                continue
            st = "ok"
            gone = hk not in hub_keys or hk not in names or sig_rec is None or sig_rec != sig_now
            empty = (
                not gone
                and await _has_triples(self.inner, hk)
                and not await _has_triples(self.outer, hk)
            )
            if gone or empty:
                st = "lag"
            add(hk, "hub", st, present=hk in names)
        # 在るべきでない物
        expected = plan.expected_graphs() | set(keep.versions)
        leaks = sorted(n for n in names if n not in expected)
        for g in leaks:
            add(g, "unexpected", "mismatch", present=True)
        for hk in sorted(hub_keys - set(plan.hubs)):
            add(hk, "unexpected-hub", "mismatch", present=True)
        # 外側の既定のグラフの文（在るべき姿には無い）も食い違いに数える
        if await _ask(self.outer, "ASK { ?s ?p ?o }"):
            leaks.append(DEFAULT_GRAPH_NAME)
            add(DEFAULT_GRAPH_NAME, "unexpected-default", "mismatch", present=True)
        probes = await self._probe_forbidden(plan)
        w2 = await self.count_unconfirmed(plan)
        built = await self.built_info()
        return {
            "graphs": rows,
            "skipped": [r for r in rows if r["state"] == "skipped"],
            "mismatch": mismatch,
            "lag": lag,
            #: 確かめのグラフの遅れ（裏で作る「遅れてよい物」。``lag`` には入れない）
            "verification_lag": any(
                r["kind"] == "verification" and r["state"] == "lag" for r in rows
            ),
            "leaks": leaks,
            #: 消し残り: 旗が無いのに外側に残っている版の本体（読み範囲には入らない・次の合わせが消す）
            "leftover_bodies": sorted(
                g for g in leaks if g.startswith(substrate.CANONICAL_GRAPH_BASE) and g not in expected
            ),
            "probe_hits": probes,
            "w2_unconfirmed_subjects": w2,
            "built": built,
            "selector": self.selector.name,
        }

    async def count_unconfirmed(self, plan: Plan | None = None) -> int:
        """知っている違反 W2: 外側に在る版の中の、未確認の印つきの主語の数。"""
        plan = plan or await self.plan()
        q = w2_query(g for g in plan.versions)
        if q is None:
            return 0
        bs = _bindings(await self.outer.sparql_select(q))
        return int(bs[0]["c"]["value"]) if bs else 0

    async def _probe_forbidden(self, plan: Plan) -> list[str]:
        """名前を指定して引いても 0 件のはずの物（記録・内側の版で公開でない物）。"""
        cands = {records.RECORDS_GRAPH}
        try:
            for g in await substrate.all_version_graphs(self.inner):
                if g not in plan.versions:
                    cands.add(g)
        except Exception:  # 探す道具が落ちても検査は続ける
            logger.debug("probe: version listing failed", exc_info=True)
        hits: list[str] = []
        for g in sorted(cands):
            if await _has_triples(self.outer, g):
                hits.append(g)
        return hits

    async def built_info(self) -> dict[str, str] | None:
        data = await self.outer.sparql_select(
            f"SELECT ?p ?o WHERE {{ GRAPH <{OUTER_BUILT_GRAPH}> {{ <{_BUILT_SUBJECT}> ?p ?o }} }}"
        )
        bs = _bindings(data)
        if not bs:
            return None
        return {b["p"]["value"]: b["o"]["value"] for b in bs}

    async def _hub_signature(
        self, plan: Plan, synced: dict[str, dict[str, str]] | None = None
    ) -> str:
        """ハブの元（外側の版と線と語彙）が変わったかを見る署名。"""
        synced = synced if synced is not None else await self._synced()
        parts: list[str] = []
        # 外側の旗（公開中の鍵と指す版）: 外側の旗が変われば、ハブの元が変わった
        for k, lg in sorted((await self._outer_control()).items()):
            if not substrate.is_hub_graph(k):
                parts.append(f"flag:{k}|{lg or ''}")
        for g in sorted(plan.versions):
            r = synced.get(g, {})
            parts.append(f"{g}|{r.get(SYNCED_MARK, '')}|{r.get(SYNCED_COUNT, '')}")
        for g in (substrate.ALIGNMENT_GRAPH, substrate.SHARED_VOCAB_GRAPH):
            parts.append(f"{g}|{synced.get(g, {}).get(SYNCED_PRINT, '')}")
        parts.append("hubs:" + ",".join(sorted(plan.hubs)))
        return hashlib.sha256("\n".join(parts).encode()).hexdigest()

    # -- 同期 ----------------------------------------------------------------------------------

    async def sync(
        self, *, deep: bool = False, full: bool = False, defer_hub: bool = False
    ) -> SyncResult:
        """遅れている分だけ合わせる。``full`` は全部（在るべき姿へ合わせる＝``rebuild``）。"""
        async with self._lock:
            res = await self._sync_locked(deep=deep, full=full, defer_hub=defer_hub)
        await self._release_pending()  # 合わせている間に書き込みが在った分（錠が塞がっていて飛ばした分）
        if deep and not res.failed and not self._known_built:
            await self._set_built_if_clean("sync")
        return res

    async def rebuild(self, *, defer_hub: bool = False) -> SyncResult:
        """全部を作り直す。外側を空にしてから、ではなく、在るべき姿へ合わせる。"""
        res = await self.sync(deep=True, full=True, defer_hub=defer_hub)
        # 出来た印は、ハブ以外の全部が合ったら立てる（ハブの失敗は遅れとして出す）
        if not res.failed:
            await self._set_built("rebuild")
        return res

    async def ensure_built(self) -> SyncResult:
        """起動時: 出来た印が無ければ全部を作る。在れば、食い違いと遅れを直す。"""
        info = await self.built_info()
        if info is None:
            return await self.rebuild()
        res = await self.sync(deep=True)
        return res

    async def sync_after(
        self, graphs: Iterable[str] = (), *, hub: bool = False
    ) -> SyncResult | None:
        """足す向きの書き込みのあと（札を閉じるとき・直に書く関数の最後）。

        ハブのグラフが入っていれば、その視点を作り直す対象に数える。"""
        force_hub = hub or any(substrate.is_hub_graph(g) for g in graphs)
        if self._lock.locked() and not force_hub:
            # 全部を作っている最中など。あとで 1 回追いつく（呼び手を長く待たせない）
            self._pending = True
            return None
        # 出来た印が無い外側（起動のとき届かなかった等）は、書き込みの合わせをきっかけに、
        # 裏で全部を作って印を立てる
        if not self._known_built:
            if await self.built_info() is None:
                self._schedule_build()
                return None
            self._known_built = True
        # ハブは「遅れてよい物」: 作るのが重ければ（直近の実測）裏で作り直す。取り下げ・削除の
        # 寄与を抜く向きは、``withdraw_dataset`` が先に済ませる（ここでは握らない）
        defer = self.last_hub_seconds > self.hub_inline_limit_s
        try:
            res = await self.sync(deep=False, defer_hub=defer)
            if force_hub:
                if defer:
                    res.deferred_hub = True
                else:
                    async with self._lock:
                        plan = await self.plan()
                        r2 = SyncResult()
                        self._plan_guard = plan
                        await self._rebuild_hubs(plan, r2, only=None)
                        await self._replace_finish(plan)
                        res.hubs_rebuilt += r2.hubs_rebuilt
            if res.deferred_hub:
                self.schedule_hub()
            self.last_error = None
            return res
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            raise

    def _schedule_build(self) -> None:
        if any(t.get_name() == "asterism-outer-build" and not t.done() for t in self._bg_tasks):
            return
        if (
            self._build_failed_at is not None
            and time.monotonic() - self._build_failed_at < self.build_retry_s
        ):
            return  # 失敗した直後は間を空ける（書き込みのたびに全部を作り直さない）

        async def _build() -> None:
            try:
                res = await self.rebuild()
                if res.failed:
                    self._build_failed_at = time.monotonic()
                else:
                    self._build_failed_at = None
                    self.last_error = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._build_failed_at = time.monotonic()
                self.last_error = f"{type(exc).__name__}: {exc}"
                logger.warning("outer build (late) failed", exc_info=True)

        task = asyncio.create_task(_build(), name="asterism-outer-build")
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _release_pending(self) -> None:
        """錠を放した道のあと、飛ばした合わせ（``_pending``）が在れば、裏の仕事で消化する。"""
        if self._pending and not self._lock.locked():
            self._pending = False
            task = asyncio.create_task(self._catch_up(), name="asterism-outer-catchup")
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)

    async def _catch_up(self) -> None:
        try:
            await self.sync(deep=False)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            logger.warning("outer catch-up failed (will be caught up)", exc_info=True)

    def schedule_hub(self) -> None:
        """外側のハブを、裏で作り直す（重いとき）。すでに走っていれば、それが終わってから 1 回追いつく。"""
        if self._hub_task is not None and not self._hub_task.done():
            self._hub_again = True
            return
        self._hub_task = asyncio.create_task(self._hub_job(), name="asterism-outer-hub")

    async def _hub_job(self) -> None:
        while True:
            self._hub_again = False
            try:
                async with self._lock:
                    plan = await self.plan()
                    self._plan_guard = plan
                    await self._rebuild_hubs(plan, SyncResult(), only=None)
                    await self._replace_finish(plan)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                logger.warning("outer hub rebuild failed (will be caught up)", exc_info=True)
                return
            if not self._hub_again:
                await self._release_pending()
                return

    # -- 確かめのグラフを裏で作る（Step 6a） ---------------------------------------------------

    def _verification_prune_update(
        self, *, dataset_id: str | None = None, remaining_versions: list[str] | None = None
    ) -> str:
        """外す向き（外側が先）の更新に添える、確かめの行を外す文。外した主語に確かめの行を残さない
        （外側に無い物の確かめを、作り直しまで見せない）。外側の他のグラフを探る問いは、明示した
        グラフだけ（主語を決めた小さい問い）。``dataset_id`` が在れば、その版の名前の行も外す。
        ``remaining_versions`` が在れば、確認済みでない束の行のうち、残る版に無い主語の行も外す。"""
        from asterism import relation_store, shared_vocab

        v = verification_graph.GRAPH
        align_res = "https://kumagallium.github.io/asterism/crosswalk/resource/alignment/"

        def gone(prefix: str, exists: str) -> str:
            return (
                f"DELETE {{ GRAPH <{v}> {{ ?s ?p ?o }} }} WHERE {{ GRAPH <{v}> {{ ?s ?p ?o }} "
                f'FILTER(STRSTARTS(STR(?s), "{prefix}")) FILTER NOT EXISTS {{ {exists} }} }}'
            )

        stmts = [
            gone(align_res, f"GRAPH <{substrate.ALIGNMENT_GRAPH}> {{ ?s a <{XW}Alignment> }}"),
            gone(shared_vocab.SV, f"GRAPH <{substrate.SHARED_VOCAB_GRAPH}> {{ ?s ?p2 ?o2 }}"),
            gone(
                str(relation_store.CATALOG_NS),
                f"GRAPH <{substrate.RELATION_CATALOG_GRAPH}> {{ ?s ?p2 ?o2 }}",
            ),
        ]
        if dataset_id is not None:
            key = substrate.canonical_graph_iri(dataset_id)
            stmts.append(
                f"DELETE {{ GRAPH <{v}> {{ ?s ?p ?o }} }} WHERE {{ GRAPH <{v}> {{ ?s ?p ?o }} "
                f'FILTER(?s = <{key}> || STRSTARTS(STR(?s), "{key}/")) }}'
            )
        if remaining_versions is not None:
            vals = " ".join(f"<{g}>" for g in remaining_versions)
            in_remaining = (
                f"VALUES ?vg_ {{ {vals} }} GRAPH ?vg_ {{ ?s <{KN_REVIEW_STATE}> ?rs_ }}"
                if vals
                else "FILTER(false)"
            )
            stmts.append(
                f"DELETE {{ GRAPH <{v}> {{ ?s ?p ?o }} }} WHERE {{ GRAPH <{v}> {{ ?s ?p ?o }} "
                f"FILTER(?s != <{v}> && !STRSTARTS(STR(?s), \"{verification_graph.NS}\") "
                f'&& !STRSTARTS(STR(?s), "{align_res}") '
                f'&& !STRSTARTS(STR(?s), "{shared_vocab.SV}") '
                f'&& !STRSTARTS(STR(?s), "{relation_store.CATALOG_NS}") '
                f'&& !STRSTARTS(STR(?s), "{substrate.CANONICAL_GRAPH_BASE}")) '
                f"FILTER NOT EXISTS {{ {in_remaining} }} }}"
            )
        # 前提を求めた物（via）が外れていたら、その行も外す（via の先は、自分の確かめの行を持つ線）
        stmts.append(
            f"DELETE {{ GRAPH <{v}> {{ ?s <{verification_graph.VIA}> ?x }} }} "
            f"WHERE {{ GRAPH <{v}> {{ ?s <{verification_graph.VIA}> ?x }} "
            f"FILTER NOT EXISTS {{ GRAPH <{v}> {{ ?x <{verification_graph.KIND}> ?k }} }} }}"
        )
        return " ;\n".join(stmts)

    def schedule_verification(self, *, force: bool = False) -> None:
        """確かめのグラフを、裏で作り直す。呼び手を待たせない。

        走っている間に来た要求は 1 回にまとめ、終わったら最後の 1 回だけ作り直す（溜めない）。失敗した
        直後は、書き込みをきっかけにした要求を間引く（``force`` か深い合わせは間引かない）。"""
        if self._verif_requested_at is None:
            self._verif_requested_at = time.monotonic()
        if self._verif_task is not None and not self._verif_task.done():
            self._verif_again = True
            return
        if (
            not force
            and self._verif_failed_at is not None
            and time.monotonic() - self._verif_failed_at < self._verif_backoff_s()
        ):
            # 間引く。ただし要求は覚え、間引きが明けたあとに 1 回拾う（誰も拾わない道を残さない）
            if self._verif_timer is None:
                wait = self._verif_backoff_s() - (time.monotonic() - self._verif_failed_at)
                self._verif_timer = asyncio.get_running_loop().call_later(
                    max(wait, 0.0), self._verif_wake
                )
            return
        if self._verif_timer is not None:
            self._verif_timer.cancel()
            self._verif_timer = None
        self._verif_task = asyncio.create_task(
            self._verification_job(), name="asterism-outer-verification"
        )

    def _verif_backoff_s(self) -> float:
        """失敗の直後に要求を間引く秒。失敗が続くほど倍々（上限 ``verif_retry_max_s``）。"""
        n = max(self._verif_failures, 1)
        return min(self.verif_retry_s * (2 ** (n - 1)), self.verif_retry_max_s)

    def _verif_wake(self) -> None:
        """間引きが明けたあと、覚えていた要求を 1 回だけ拾う。"""
        self._verif_timer = None
        if self._verif_requested_at is not None:
            self.schedule_verification()

    async def _verification_job(self) -> None:
        """確かめのグラフを作る。**確かめのグラフ（と、その控え）以外は一切書かない**。外側を内側に追い
        つかせるのは合わせ（``sync``）の役で、ここは「いま外側に在る線・版・用語」から作る（外す向きが
        外した物を、ここが外側へ戻さない）。線・版があとで写れば署名が変わり、作り直しが頼まれる。"""
        while True:
            self._verif_again = False
            try:
                gen0 = self._verif_gen
                plan = await self.plan()
                spec = plan.verification
                requested = self._verif_requested_at
                stale = False
                if spec is None:
                    async with self._lock:  # 記録が無くなった（確かめのグラフは在るべきでない）
                        g = verification_graph.GRAPH
                        await self.outer.sparql_update(
                            f"DROP SILENT GRAPH <{g}> ;\n"
                            f"DELETE WHERE {{ GRAPH <{OUTER_SYNCED_GRAPH}> {{ <{g}> ?p ?o }} }}"
                        )
                else:
                    # 署名は読む前の外側の姿で決める（読んでいる間に外側が変われば、あとで遅れに見える）
                    scope = self._verification_full_scope(
                        plan, await self._synced(), await self._outer_control()
                    )
                    rows = await spec.fetch()  # 重い読み。錠の外（ほかの操作を待たせない）

                    async def _ready(rows: list[Row] = rows) -> list[Row]:
                        return rows

                    async with self._lock:
                        if self._verif_gen != gen0:
                            # 読んだあとに、外す向きが確かめのグラフを触った。古い読みで戻さず、やり直す
                            stale = True
                            self._verif_again = True
                        else:
                            await self._copy_small(
                                SmallSpec(spec.graph, spec.kind, _ready, scope), gate=False
                            )
                            # 外側へ書いた as-of・世代を控える（``/health`` が外側を読まなくて済む）
                            self._verif_built = (
                                _as_of_of(rows),
                                _parse_generation(plan.verification_generation),
                            )
                if spec is None and not stale:
                    self._verif_built = (None, {})
                if not stale:
                    self.verification_error = None
                    self._verif_failed_at = None
                    self._verif_failures = 0
                    if not self._verif_again and self._verif_requested_at == requested:
                        self._verif_requested_at = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.verification_error = type(exc).__name__
                self._verif_failed_at = time.monotonic()
                self._verif_failures += 1
                logger.warning("outer verification build failed (will be retried)", exc_info=True)
                # 覚えた要求を、間引きが明けたあとに拾う（間は倍々）
                if self._verif_timer is None and self._verif_requested_at is not None:
                    self._verif_timer = asyncio.get_running_loop().call_later(
                        self._verif_backoff_s(), self._verif_wake
                    )
                with contextlib.suppress(Exception):
                    await self._release_pending()  # 錠を放した道のあとの、飛ばした合わせも拾う
                return
            if not self._verif_again:
                await self._release_pending()
                return

    async def verification_status(self) -> dict[str, Any]:
        """``/health`` に出す、確かめのグラフの遅れ。数と語だけ（URL・例外の文字列は出さない）。

        外側へは素の読みを打たない: 外側の as-of・世代は、裏の仕事が書いたときに控えた値を使う。再起動
        直後で控えが無いときだけ、上限つき（``health_read_timeout_s``）で 1 回読み、読めなければ
        「分からない」（``None``）と言う。内側の数えも上限つき。

        ``generation_gap`` は、今の記録の世代（種類ごとの行の数）と、グラフを作った時点の世代の差の合計
        （分からなければ ``None``）。``lag_seconds`` は、まだ反映していない最初の要求からの秒（要求が
        無く、遅れが在るとき・分からないときは ``None``）。"""
        t = self.health_read_timeout_s
        try:
            sig = await asyncio.wait_for(self._records_signature(), t)
            sig_known = True
        except Exception:
            sig, sig_known = None, False
        if self._verif_built is None and not self._verif_probed:
            self._verif_probed = True  # 控えが無いときの 1 回だけ（読めなくても繰り返さない）
            try:
                self._verif_built = await asyncio.wait_for(self._read_built_verification(), t)
            except Exception:
                self._verif_built = None
        built = self._verif_built
        as_of = built[0] if built else None
        gap: int | None = None
        if sig_known and built is not None:
            now = _parse_generation(sig or "")
            gap = sum(abs(now.get(k, 0) - built[1].get(k, 0)) for k in set(now) | set(built[1]))
        running = self._verif_task is not None and not self._verif_task.done()
        pending = self._verif_requested_at
        if self.verification_error:
            state = "failed"
        elif sig_known and sig is None and (built is None or not built[1]):
            state = "none"
        elif running:
            state = "building"
        elif gap is None:
            state = "unknown"
        elif gap or pending is not None:
            state = "lag"
        else:
            state = "ok"
        if pending is not None:
            lag_s: int | None = int(time.monotonic() - pending)
        else:
            lag_s = 0 if gap == 0 else None  # 要求が無いのに遅れが在る・分からないときは分からない
        return {
            "state": state,
            "generation_gap": gap,
            "lag_seconds": lag_s,
            "as_of": as_of,
            "error": self.verification_error,
        }

    async def _read_built_verification(self) -> tuple[str | None, dict[str, int]] | None:
        """外側の確かめのグラフの as-of・世代を読む（外側に無ければ ``None``）。"""
        g = verification_graph.GRAPH
        data = await self.outer.sparql_select(
            f"SELECT ?p ?o WHERE {{ GRAPH <{g}> {{ <{g}> ?p ?o }} }}"
        )
        built: dict[str, int] = {}
        as_of: str | None = None
        found = False
        for b in _bindings(data):
            found = True
            if b["p"]["value"] == verification_graph.RECORD_GENERATION:
                built = _parse_generation(b["o"]["value"])
            elif b["p"]["value"] == verification_graph.AS_OF:
                as_of = b["o"]["value"]
        return (as_of, built) if found else (None, {})

    async def aclose(self) -> None:
        """裏の仕事（ハブ・追い付き・遅れて作る全部）を止めて待つ。クライアントを閉じる前に呼ぶ。"""
        if self._verif_timer is not None:
            self._verif_timer.cancel()
            self._verif_timer = None
        tasks = [
            t
            for t in [self._hub_task, self._verif_task, *self._bg_tasks]
            if t is not None and not t.done()
        ]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._bg_tasks.clear()

    async def drain(self) -> None:
        """裏の仕事（ハブの作り直し・飛ばした合わせの消化）が終わるのを待つ（試験・停止のため）。"""
        for _ in range(5):
            tasks = [
                t
                for t in [self._hub_task, self._verif_task, *self._bg_tasks]
                if t is not None and not t.done()
            ]
            if not tasks:
                return
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _set_built_if_clean(self, by: str) -> None:
        """深い合わせが失敗 0 で終わり、あとの検査でハブ以外の食い違い 0・遅れ 0 なら、
        出来た印が無ければ立てる（外側を全部作る道が失敗し続けても、合っていれば印が立つ）。"""
        if await self.built_info() is not None:
            self._known_built = True
            return
        rep = await self.check(deep=True, verification_deep=False)
        if rep["mismatch"] == 0 and not any(
            r["state"] == "lag" and r["kind"] not in ("hub", "verification") for r in rep["graphs"]
        ):
            await self._set_built(by)

    async def _set_built(self, by: str) -> None:
        async with self._lock:
            await self.outer.sparql_update(
                f"DELETE WHERE {{ GRAPH <{OUTER_BUILT_GRAPH}> {{ <{_BUILT_SUBJECT}> ?p ?o }} }} ; "
                f"INSERT DATA {{ GRAPH <{OUTER_BUILT_GRAPH}> {{ <{_BUILT_SUBJECT}> "
                f'<{BUILT_AT}> "{time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}" ; '
                f'<{BUILT_BY}> "{by}" }} }}'
            )
        self._known_built = True
        await self._release_pending()

    async def _record_synced(
        self, graph: str, mark: str | None, count: int, prt: str, scope: str = ""
    ) -> None:
        await self.outer.sparql_update(
            f"DELETE WHERE {{ GRAPH <{OUTER_SYNCED_GRAPH}> {{ <{graph}> ?p ?o }} }} ; "
            f"INSERT DATA {{ GRAPH <{OUTER_SYNCED_GRAPH}> {{ <{graph}> "
            f'<{SYNCED_MARK}> "{mark or ""}" ; <{SYNCED_COUNT}> "{count}" ; <{SYNCED_PRINT}> "{prt}" ; '
            f'<{SYNCED_SCOPE}> "{scope}" }} }}'
        )

    async def _sync_locked(self, *, deep: bool, full: bool, defer_hub: bool) -> SyncResult:
        t0 = time.monotonic()
        res = SyncResult()
        plan = await self.plan()
        self._plan_guard = plan
        self._sync_at = None
        self._unrec_counted = False
        report = await self.check(deep=deep, plan=plan, verification_deep=False)
        todo = {r["graph"] for r in report["graphs"] if r["state"] in ("lag", "mismatch")}
        names = await self._outer_graph_names()
        uncopied: set[str] = set()  # 写そうとして写せなかった版（旗を向けない）
        # 1. 版（直に入れる）
        for g, key in sorted(plan.versions.items()):
            if not (full or g in todo):
                continue
            if not await self._still_wanted(key, g):
                res.skipped.append(g)
                continue
            try:
                await self._copy_version(g, g in names)
                res.copied.append(g)
            except OuterMirrorError as exc:  # 1 つの版が写せなくても、ほかの合わせは止めない
                res.failed.append(f"{g}: {exc}")
                uncopied.add(g)
                logger.warning("outer mirror: %s", exc)
        # 2. 小さいグラフ（仮経由で差し替え）
        for g, spec in sorted(plan.smalls.items()):
            if spec.kind == "moved":
                continue  # 外側の版が揃ってから
            if not (full or g in todo):
                continue
            await self._copy_small(spec)
            res.copied.append(g)
        # 3. 旗を 1 回の更新で切り替える
        await self._cp("before-flip")
        plan = await self._refresh_control(plan)
        if uncopied:
            # 写せなかった版へは旗を切り替えない（外側に無い・半端な版へ向けると、前の版の ID が引けなくなる）
            keep = _keep_previous_flags(plan, await self._outer_control(), await self._outer_graph_names(), uncopied)
            plan.control = keep.control
            plan.versions.update(keep.versions)
        self._plan_guard = plan
        await self._gate_flip(plan)
        if await self._flip_control(plan):
            res.flag_changed = True
        # 4. 引っ越しの案内（外側に在る版が決まってから）
        names = await self._outer_graph_names()
        for g, spec in sorted(plan.smalls.items()):
            if spec.kind != "moved":
                continue
            if full or g in todo or any(c in res.copied for c in plan.versions):
                await self._copy_small(spec)
                res.copied.append(g)
        # 4b. 確かめのグラフ: 線・版・用語が外側に揃ったあとに、裏の仕事で作る（ここでは待たない）
        if plan.verification is not None and (
            deep or full or await self._verification_lag(plan)
        ):
            # 深い合わせ・作り直し（起動・``rebuild``）は、署名が同じでも必ず作り直す（外側の行が壊れて
            # いても戻す）。強い要求なので間引かない
            self.schedule_verification(force=deep or full)
        # 5. ハブ（外側に在る物だけから作る）
        synced = await self._synced()
        sig = await self._hub_signature(plan, synced)
        hub_stale = full or sig != synced.get(HUB_SIGNATURE_KEY, {}).get(SYNCED_PRINT)
        if hub_stale:
            if defer_hub:
                res.deferred_hub = True
            else:
                # ハブは「遅れてよい物」: 失敗しても、ほかの合わせ・出来た印を止めない。
                # 遅れとして ``check`` と ``/health`` に出る（次の合わせが作り直す）
                try:
                    await self._rebuild_hubs(plan, res, only=None)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    res.hub_error = f"{type(exc).__name__}"
                    logger.warning("outer hub rebuild failed (a lag)", exc_info=True)
        else:
            out_ctl = await self._outer_control()
            missing = [h for h in plan.hubs if h not in out_ctl and h not in self.hub_skipped]
            for h in plan.hubs:  # 旗は在るが、外側のハブが空（作り直しの途中で落ちた）
                if (
                    h not in missing
                    and h not in self.hub_skipped
                    and await _has_triples(self.inner, h)
                    and not await _has_triples(self.outer, h)
                ):
                    missing.append(h)
            if missing and not defer_hub:
                await self._rebuild_hubs(plan, res, only=missing)
        # 6. 在るべきでない物を消す（旗を切り替えたあと・消すのは最後）
        names = await self._outer_graph_names()
        expected = plan.expected_graphs()
        for g in sorted(names - expected):
            await self._gate_swap(g, None)  # 引ける範囲のグラフ（定義・線・ハブ…）なら、消える ID の回を先に置く
            await substrate.chunked_drop_graph(self.outer, g)
            res.dropped.append(g)
        await self._drop_unwanted_hubs(plan, res)
        if await _ask(self.outer, "ASK { ?s ?p ?o }"):  # 既定のグラフには何も置かない
            await self.outer.sparql_update("CLEAR DEFAULT")
            res.dropped.append(DEFAULT_GRAPH_NAME)
        await self._prune_synced(plan)
        await self._replace_finish(plan)
        try:
            await self._settle_restored()
        except Exception:
            logger.warning("outer: could not clear the runs of restored datasets", exc_info=True)
        if not res.failed and not res.hub_error and not res.deferred_hub:
            # 合わせが成功したときだけ、落ちた操作が書きかけのまま残した回を、外側の今の姿で片付ける
            try:
                await self._sweep_pending()
            except Exception:
                logger.warning("outer: could not refine leftover pending runs", exc_info=True)
        if res.failed:
            self.last_error = "; ".join(res.failed)[:300]
        elif res.hub_error:
            self.last_error = f"hub: {res.hub_error}"
        res.seconds = time.monotonic() - t0
        self.last_sync = res.as_dict()
        return res

    async def _still_wanted(self, key: str, version_graph: str) -> bool:
        """写す直前に、内側の旗を読み直す（途中で取り下げられた版を写さない）。"""
        data = await self.inner.sparql_select(
            "SELECT ?lg WHERE { GRAPH <" + substrate.CONTROL_GRAPH_IRI + "> { "
            f'<{key}> <{substrate.STATUS_PREDICATE}> "{substrate.STATUS_PROMOTED}" . '
            f"OPTIONAL {{ <{key}> <{substrate.LIVE_GRAPH_PREDICATE}> ?lg }} }} }}"
        )
        bs = _bindings(data)
        if not bs:
            return False
        lg = bs[0]["lg"]["value"] if "lg" in bs[0] else key
        return lg == version_graph

    async def _refresh_control(self, plan: Plan) -> Plan:
        """旗を切り替える直前に、在るべき旗の行を内側から読み直す。"""
        fresh = await self.plan_control_only(plan)
        return fresh

    async def plan_control_only(self, plan: Plan) -> Plan:
        """版の中身は plan のまま、旗の行だけを今の内側に合わせる（途中の取り下げに追いつく）。"""
        data = await self.inner.sparql_select(
            "SELECT ?c ?lg WHERE { GRAPH <" + substrate.CONTROL_GRAPH_IRI + "> { "
            f'?c <{substrate.STATUS_PREDICATE}> "{substrate.STATUS_PROMOTED}" . '
            f"OPTIONAL {{ ?c <{substrate.LIVE_GRAPH_PREDICATE}> ?lg }} }} }}"
        )
        now: dict[str, str | None] = {}
        for b in _bindings(data):
            c = b["c"]["value"]
            if substrate.is_hub_graph(c):
                continue
            now[c] = b["lg"]["value"] if "lg" in b else None
        wanted: dict[str, str | None] = {}
        for key, lg in plan.control.items():
            if key in now and now[key] == lg:
                wanted[key] = lg
        plan.control = wanted
        return plan

    async def _flip_control(self, plan: Plan) -> bool:
        """外側の旗を、在るべき姿に合わせる（ハブの行は触らない）。1 回の更新。"""
        want = plan.control
        have = await self._outer_control()
        have_nohub = {k: v for k, v in have.items() if not substrate.is_hub_graph(k)}
        if have_nohub == want and await self._control_clean(want):
            return False
        st, lgp = substrate.STATUS_PREDICATE, substrate.LIVE_GRAPH_PREDICATE
        hub_filter = _NOT_HUB_FILTER
        stmts = [
            f"DELETE {{ GRAPH <{substrate.CONTROL_GRAPH_IRI}> {{ ?c ?p ?o }} }} "
            f"WHERE {{ GRAPH <{substrate.CONTROL_GRAPH_IRI}> {{ ?c ?p ?o }} {hub_filter} }}"
        ]
        triples: list[str] = []
        for key, lg in sorted(want.items()):
            triples.append(f'<{key}> <{st}> "{substrate.STATUS_PROMOTED}"')
            if lg:
                triples.append(f"<{key}> <{lgp}> <{lg}>")
        if triples:
            stmts.append(
                f"INSERT DATA {{ GRAPH <{substrate.CONTROL_GRAPH_IRI}> {{ {' . '.join(triples)} }} }}"
            )
        await self.outer.sparql_update(" ; ".join(stmts))
        return True

    async def _control_clean(self, want: dict[str, str | None]) -> bool:
        """旗の行に、``promoted``・``liveGraph`` 以外の行が無いか。"""
        n = await _count(
            self.outer,
            f"GRAPH <{substrate.CONTROL_GRAPH_IRI}> {{ ?c ?p ?o }} "
            f"FILTER(?p NOT IN (<{substrate.STATUS_PREDICATE}>, <{substrate.LIVE_GRAPH_PREDICATE}>)) "
            f"{_NOT_HUB_FILTER}",
        )
        return n == 0

    # -- 1 つのグラフを写す ----------------------------------------------------------------

    async def _stable_mark(
        self, graph: str, op: Callable[[], Awaitable[Any]]
    ) -> tuple[Any, str | None, bool]:
        """読む前と後の印が同じ落ち着いた値のときだけ「正」とする。違えば読み直す（最大 3 回）。"""
        for _ in range(3):
            before = (await outer_marks.read_marks(self.inner)).get(graph)
            value = await op()
            after = (await outer_marks.read_marks(self.inner)).get(graph)
            # 控えるのは、落ち着いた印（``s-``）か、印が無い（型の前から在る）ときだけ。
            # ``w-``（書いている途中）のままなら控えない（遅れのまま）
            if before == after and (after is None or outer_marks.is_settled(after)):
                return value, after, True
            if before == after:
                return value, after, False
        return value, after, False

    async def _copy_small(self, spec: SmallSpec, *, gate: bool = True) -> None:
        g = spec.graph

        async def _read() -> list[Row]:
            return await spec.fetch()

        rows, mark, stable = await self._stable_mark(g, _read)
        tmp = OUTER_TMP_BASE + hashlib.sha1(g.encode()).hexdigest()[:20]
        await self.outer.sparql_update(f"DROP SILENT GRAPH <{tmp}>")
        if rows:
            await self.outer.post_turtle_bytes(rows_to_ntriples(rows), graph_iri=tmp)
            await self._cp("in-graph")
            if gate:
                await self._gate_swap(g, tmp)  # 差し替えで引けなくなる ID の回（置き換えで消えた）
            await self.outer.sparql_update(f"MOVE SILENT GRAPH <{tmp}> TO GRAPH <{g}>")
        else:
            if gate:
                await self._gate_swap(g, None)
            await self.outer.sparql_update(f"DROP SILENT GRAPH <{g}>")
        if stable:
            await self._record_synced(g, mark, len(rows), fingerprint(rows), spec.scope)

    async def _page(self, graph: str, offset: int, limit: int) -> list[Row]:
        sel = self.selector.where(graph)
        return await _select_rows(
            self.inner,
            f"SELECT ?s ?p ?o WHERE {{ SELECT ?s ?p ?o WHERE {{ {sel} }} LIMIT {limit} OFFSET {offset} }}",
        )

    async def _copy_version(self, graph: str, exists: bool) -> None:
        """版のグラフを写す。

        * 外側に無い・空の版（読み手に見えない）は、同じ名前へ直に入れる
        * 外側に中身が在る版（旗が指していて、読み手に見えうる）は、仮のグラフへ小分けに入れ、
          件数を確かめてから **1 回の ``MOVE``** で差し替える（半端・二重を見せない。遅いが確か）
        blank node を含む版は 1 回で（小分けにすると node が割れる）。
        """

        async def _go() -> int:
            sel = self.selector.where(graph)
            total = await _count(self.inner, sel)
            has_b = await _ask(
                self.inner,
                f"ASK {{ {sel} FILTER(isBlank(?s) || isBlank(?o)) }}",
            )
            out_count = await _count(self.outer, f"GRAPH <{graph}> {{ ?s ?p ?o }}") if exists else 0
            visible = out_count > 0
            target = graph
            if visible:
                target = OUTER_TMP_BASE + hashlib.sha1(graph.encode()).hexdigest()[:20]
                await self.outer.sparql_update(f"DROP SILENT GRAPH <{target}>")
            if has_b:
                rows = await self._page(graph, 0, total + 1)
                await self.outer.post_turtle_bytes(rows_to_ntriples(rows), graph_iri=target)
            else:
                off = 0
                while off < total:
                    rows = await self._page(graph, off, self.chunk)
                    if not rows:
                        break
                    await self.outer.post_turtle_bytes(rows_to_ntriples(rows), graph_iri=target)
                    await self._cp("in-graph")
                    off += self.chunk
            got = await _count(self.outer, f"GRAPH <{target}> {{ ?s ?p ?o }}")
            if got != total:
                if visible:  # 仮を捨てる。見えている版には触らない
                    await self.outer.sparql_update(f"DROP SILENT GRAPH <{target}>")
                raise OuterMirrorError(f"copy of {graph} is short: inner {total} / outer {got}")
            if visible:
                await self._cp("before-move")
                await self._gate_swap(graph, target)  # 同じ名前の版の差し替えで引けなくなる ID の回
                await self.outer.sparql_update(f"MOVE SILENT GRAPH <{target}> TO GRAPH <{graph}>")
            return total

        total, mark, stable = await self._stable_mark(graph, _go)
        if stable:
            await self._record_synced(graph, mark, total, "")

    # -- ハブ（外側に在る物だけから作る） ----------------------------------------------

    def _perspective_of(self, hub_key: str) -> str:
        name = substrate.hub_perspective_name(hub_key)
        return name if name else "composition"

    async def _rebuild_hubs(
        self, plan: Plan, res: SyncResult, *, only: list[str] | None, gate: bool = True
    ) -> None:
        if self.hub_builder is None:
            return
        targets = list(only) if only is not None else list(plan.hubs)
        t0 = time.monotonic()
        if only is None:
            self.hub_skipped.clear()
        for hk in targets:
            t = _rt.RecordTicket(kind=_rt.TICKET_MACHINE, entry=_rt.ENTRY_HUB_REBUILD)
            tmp = f"{OUTER_TMP_BASE}hub-{_sha([hk])[:16]}"
            stage = _HubStage(self.outer, hk, tmp)
            await self.outer.sparql_update(f"DROP SILENT GRAPH <{tmp}>")
            try:
                made = await self.hub_builder(stage, self._perspective_of(hk), t)  # type: ignore[arg-type]
                if made is not False:
                    # 作り終えた物を 1 回の更新で差し替える（空なら、ハブを空にする）
                    if await _has_triples(self.outer, tmp):
                        if gate:
                            await self._gate_swap(hk, tmp)
                        await self.outer.sparql_update(f"MOVE SILENT <{tmp}> TO <{hk}>")
                    else:
                        if gate:
                            await self._gate_swap(hk, None)
                        await self.outer.sparql_update(f"DROP SILENT GRAPH <{hk}>")
            finally:
                await self.outer.sparql_update(f"DROP SILENT GRAPH <{tmp}>")
            if made is False:
                self.hub_skipped[hk] = "ハブの設定が無い（作る物が無い）"
                continue
            self.hub_skipped.pop(hk, None)
            res.hubs_rebuilt.append(hk)
        if targets:
            self.last_hub_seconds = time.monotonic() - t0
        if only is None:
            sig = await self._hub_signature(plan)
            await self._record_synced(HUB_SIGNATURE_KEY, None, 0, sig)

    async def _drop_unwanted_hubs(self, plan: Plan, res: SyncResult) -> None:
        out_ctl = await self._outer_control()
        for hk in sorted(k for k in out_ctl if substrate.is_hub_graph(k) and k not in plan.hubs):
            await self.outer.sparql_update(
                f"DELETE WHERE {{ GRAPH <{substrate.CONTROL_GRAPH_IRI}> {{ <{hk}> ?p ?o }} }}"
            )
            await substrate.chunked_drop_graph(self.outer, hk)
            res.dropped.append(hk)

    async def _prune_synced(self, plan: Plan) -> None:
        """在るべきでなくなったグラフの控えを消す。"""
        keep = set(plan.versions) | set(plan.smalls) | {HUB_SIGNATURE_KEY}
        if plan.verification is not None:
            keep.add(plan.verification.graph)
        synced = await self._synced()
        stale = [g for g in synced if g not in keep]
        if stale:
            stmts = [
                f"DELETE WHERE {{ GRAPH <{OUTER_SYNCED_GRAPH}> {{ <{g}> ?p ?o }} }}" for g in stale
            ]
            await self.outer.sparql_update(" ; ".join(stmts))

    # -- 追記（内側へ足した束を、続けて外側の同じ版へ足す） ----------------------------------

    @contextlib.asynccontextmanager
    async def appending(self, client: Any, graph: str) -> AsyncIterator[_AppendTee]:
        """追記の書き込みを、印で挟み、内側へ入れた束を続けて外側の同じ版へ足す。

        外側が追記の前に同じ（控えの印が内側の印と同じ）だったときだけ、足して控えを更新する。
        外側へ足せなかった・前から遅れていたときは、追記は成功のまま遅れとして残る（あとの合わせが
        版を写し直す）。"""
        m0 = (await outer_marks.read_marks(client)).get(graph)
        rec_ = (await self._synced()).get(graph, {})
        try:
            present = graph in await self._outer_graph_names()
        except Exception:
            present = False
        tee = _AppendTee(self, client, graph, present and rec_.get(SYNCED_MARK) == (m0 or ""))
        await outer_marks.mark_writing(client, [graph])
        yield tee
        await outer_marks.mark_settled(client, [graph])
        await tee.finish()

    # -- 外す向き（外側が先） ----------------------------------------------------------------

    async def withdraw_dataset(self, dataset_id: str) -> None:
        """取り下げ・削除の先に呼ぶ（外側が先）。順に:

        1. 外側の旗を外す（1 回の更新）
        2. そのデータセットの ``ontology``・``meta``・``moved`` を外側から落とす（控えも同じ更新で消す）
        3. 線のグラフを「その ID を公開中の一覧から除いた在るべき姿」へ仮経由で差し替える
        4. 外側のハブからその版の寄与を抜く

        どれかが失敗したら :class:`OuterWithdrawError`（呼び手は操作を失敗にする）。版の本体だけ、
        あとの合わせが消す（旗が無いので読み範囲に入らない）。内側が失敗したときは、次の合わせが
        外側へ戻す（線のグラフ・控えが遅れとして見つかる）。"""
        key = substrate.canonical_graph_iri(dataset_id)
        names = [
            substrate.ontology_graph_iri(dataset_id),
            substrate.meta_graph_iri(dataset_id),
            substrate.moved_graph_iri(dataset_id),
        ]
        try:
            async with self._lock:
                plan = await self.plan(exclude={dataset_id})
                stmts = [
                    f"DELETE WHERE {{ GRAPH <{substrate.CONTROL_GRAPH_IRI}> {{ <{key}> ?p ?o }} }}",
                    # ハブの署名の控えも消す（内側が失敗したとき、次の合わせでハブの寄与が戻る）
                    f"DELETE WHERE {{ GRAPH <{OUTER_SYNCED_GRAPH}> {{ <{HUB_SIGNATURE_KEY}> ?p ?o }} }}",
                ]
                for g in names:
                    stmts.append(f"DROP SILENT GRAPH <{g}>")
                    stmts.append(f"DELETE WHERE {{ GRAPH <{OUTER_SYNCED_GRAPH}> {{ <{g}> ?p ?o }} }}")
                await self.outer.sparql_update(" ;\n".join(stmts))
                await self._cp("after-withdraw-flag")
                spec = plan.smalls.get(substrate.ALIGNMENT_GRAPH)
                if spec is not None:
                    await self._copy_small(spec, gate=False)
                else:
                    await self.outer.sparql_update(
                        f"DROP SILENT GRAPH <{substrate.ALIGNMENT_GRAPH}> ;\n"
                        f"DELETE WHERE {{ GRAPH <{OUTER_SYNCED_GRAPH}> {{ "
                        f"<{substrate.ALIGNMENT_GRAPH}> ?p ?o }} }}"
                    )
                # 外した版・線を主語にする確かめの行も一緒に外す（外す側＝待たせてよい小さい更新）
                await self.outer.sparql_update(
                    self._verification_prune_update(
                        dataset_id=dataset_id, remaining_versions=sorted(plan.versions)
                    )
                )
                self._verif_gen += 1  # 外した更新のあとに上げる
                hub_plan = Plan()
                out_ctl = await self._outer_control()
                hub_plan.hubs = sorted(k for k in out_ctl if substrate.is_hub_graph(k))
                await self._rebuild_hubs(hub_plan, SyncResult(), only=hub_plan.hubs, gate=False)
        except Exception as exc:
            raise OuterWithdrawError(
                f"公開データから外せませんでした（操作は行っていません）: {type(exc).__name__}"
            ) from exc
        self.schedule_verification()  # 外した分を反映して作り直す（裏）
        # 旗を外した直後に、版の本体の削除まで試みる（旗が無いので読み範囲には入らない）。失敗・時間切れは
        # 「消し残り」として数え（check・/health）、次の合わせが消す。操作は失敗にしない。
        await self._drop_bodies(dataset_id)
        await self._release_pending()

    # -- 錠・外側が最新か（契約 §7.3）-------------------------------------------------------

    @contextlib.asynccontextmanager
    async def _locked_for_op(self) -> AsyncIterator[None]:
        """外す操作が、写す役の錠を待つ。上限（``lock_wait_s``）を超えたら、操作を失敗にする。"""
        try:
            await asyncio.wait_for(self._lock.acquire(), self.lock_wait_s)
        except TimeoutError as exc:
            raise OuterWithdrawError(LOCK_WAIT_MESSAGE) from exc
        try:
            yield
        finally:
            self._lock.release()

    async def _lagging(self, plan: Plan, own: set[str]) -> list[str]:
        """差の取り方に効くグラフ（公開中の版・定義・線・旗）のうち、外側が遅れている物。ハブの遅れと、
        無関係なデータセットの追記の途中（``w-`` の印）は数えない。``own`` は、操作の対象のグラフ。"""
        synced = await self._synced()
        marks = await outer_marks.read_marks(self.inner)
        names = await self._outer_graph_names()
        bad: list[str] = []

        def behind(g: str, scope: str | None) -> bool:
            rec = synced.get(g, {})
            im, sm = marks.get(g), rec.get(SYNCED_MARK)
            if g not in names or not rec:
                lagging = True
            else:
                lagging = (sm or "") != (im or "") or (
                    scope is not None and rec.get(SYNCED_SCOPE, "") != scope
                )
            if lagging and (im or "").startswith("w-") and g not in own:
                return False  # 無関係な追記の途中は数えない
            return lagging

        for g in sorted(plan.versions):
            if behind(g, None):
                bad.append(g)
        for g, spec in sorted(plan.smalls.items()):
            if spec.kind in ("ontology", "meta", "alignment") and behind(g, spec.scope):
                bad.append(g)
        want_c = fingerprint(self._expected_control_rows(plan))
        have_c = fingerprint(
            [
                r
                for r in await self._outer_control_rows()
                if not substrate.is_hub_graph(r[0].strip("<>"))
            ]
        )
        if want_c != have_c:
            bad.append(substrate.CONTROL_GRAPH_IRI)
        return bad

    async def _ensure_current_locked(self, own: Iterable[str] = ()) -> None:
        """錠の中で呼ぶ。差を取る前に、差に効くグラフが遅れていれば合わせる。合わせられなければ、
        操作を失敗にする（遅れた外側から差を取って、引けていた ID を取りこぼさない）。"""
        own_set = set(own)
        if not await self._lagging(await self.plan(), own_set):
            return
        res = await self._sync_locked(deep=False, full=False, defer_hub=True)
        if res.failed or await self._lagging(await self.plan(), own_set):
            raise OuterWithdrawError(NOT_CURRENT_MESSAGE)

    # -- 置き換えで消えた ID の回（契約 §7.2）------------------------------------------------

    async def _scope_graphs(
        self, ctl: dict[str, str | None] | None = None, names: set[str] | None = None
    ) -> list[str]:
        """外側で、``/describe`` が引けるグラフ（旗の立った版・ハブ・線・ontology）。共通の語彙と目録は入らない。"""
        ctl = ctl if ctl is not None else await self._outer_control()
        names = names if names is not None else await self._outer_graph_names()
        out = {(lg or key) for key, lg in ctl.items()}
        out |= {g for g in names if g.startswith(substrate.ONTOLOGY_GRAPH_BASE)}
        return sorted(g for g in out if g in names)

    async def _ids_in(self, graphs: Iterable[str]) -> set[str]:
        """グラフ群の IRI の全部（主語・目的語）。小さいグラフ（線・ハブ・ontology）の候補の絞りに使う。"""
        gl = sorted(set(graphs))
        out: set[str] = set()
        if not gl:
            return out
        gvals = " ".join(f"<{g}>" for g in gl)
        for pat in ("?i ?p ?o", "?s ?p ?i"):
            data = await self.outer.sparql_select(
                f"SELECT DISTINCT ?i WHERE {{ VALUES ?g {{ {gvals} }} GRAPH ?g {{ {pat} }} FILTER(isIRI(?i)) }}"
            )
            out.update(b["i"]["value"] for b in _bindings(data))
        return out

    async def scope_ids(self) -> set[str]:
        """外側で今引ける ID の全部（起動時の片付けが、書きかけの回の鍵と突き合わせる）。"""
        return await self._ids_in(await self._scope_graphs())

    async def _lost_ids(self, old: list[str], keep: list[str]) -> tuple[set[str], set[str]]:
        """``old`` で引けて、``keep`` では引けない ID（主語＝データが在った／目的語だけ＝指していただけ）。
        外側の 1 回の差（``MINUS``）で求める（1 つずつの ``NOT EXISTS`` より速い）。"""
        if not old:
            return set(), set()
        ogs = " ".join(f"<{g}>" for g in old)
        minus = ""
        if keep:
            kgs = " ".join(f"<{g}>" for g in keep)
            minus = (
                f"MINUS {{ VALUES ?kg {{ {kgs} }} "
                f"{{ GRAPH ?kg {{ ?i ?kp ?ko }} }} UNION {{ GRAPH ?kg {{ ?ks ?kq ?i }} }} }} "
            )
        held: set[str] = set()
        pointed: set[str] = set()
        for pat, bucket in (("?i ?p ?o", held), ("?s ?p ?i", pointed)):
            data = await self.outer.sparql_select(
                f"SELECT DISTINCT ?i WHERE {{ {{ SELECT DISTINCT ?i WHERE {{ VALUES ?og {{ {ogs} }} "
                f"GRAPH ?og {{ {pat} }} FILTER(isIRI(?i)) }} }} {minus}}}"
            )
            bucket.update(b["i"]["value"] for b in _bindings(data))
        return held, pointed - held

    async def _op_time(self) -> str:
        """この合わせの「いつ」: 公開の操作の時刻（内側の旗の近くに書いた物）のうち、いま切り替わる鍵の最新。
        無ければ（定義・線・ハブの置き直しだけ）、いまの時刻。"""
        if self._sync_at is not None:
            return self._sync_at
        at = ""
        try:
            plan = self._plan_guard
            if plan is not None:
                out_ctl = await self._outer_control()
                moving = {
                    k
                    for k, lg in plan.control.items()
                    if k not in out_ctl or out_ctl.get(k) != lg
                } | {k for k in out_ctl if k not in plan.control}
                data = await self.inner.sparql_select(
                    f"SELECT ?k ?t WHERE {{ GRAPH <{substrate.CONTROL_GRAPH_IRI}> {{ "
                    f"?k <{substrate.PUBLISHED_AT_PREDICATE}> ?t }} }}"
                )
                times = [
                    b["t"]["value"]
                    for b in _bindings(data)
                    if b["k"]["value"] in moving and retired_ids.is_iso(b["t"]["value"])
                ]
                at = max(times) if times else ""
        except Exception:
            logger.warning("outer: could not read the publish time", exc_info=True)
        self._sync_at = at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        return self._sync_at

    async def _gate(self, old: list[str], keep: list[str]) -> None:
        """``old`` が ``keep`` に置き換わる前に、引けなくなる ID の回（書きかけ）を、内側→外側の順で置く。
        書けなければ例外（呼び手は外側を切り替えない＝遅れのまま残る）。"""
        factory = self.retire_job_factory
        if factory is None or not old:
            return
        held, pointed = await self._lost_ids(old, keep)
        if not held and not pointed:
            return
        rep = self._rep
        if rep is None:
            job = factory(retired_ids.KIND_REPLACED, await self._op_time())
            if job is None:
                if self.on_unrecorded is not None and not self._unrec_counted:
                    self._unrec_counted = True
                    self.on_unrecorded()
                return
            rep = self._rep = _Replace(job=job)
        held -= rep.held
        pointed -= rep.held | rep.pointed
        try:
            rep.run = await rep.job.write_run(held, pointed, graph=rep.run)
        except BaseException:
            if rep.run is None:
                self._rep = None  # 何も書けていない回は持ち越さない
            raise
        rep.held |= held
        rep.pointed |= pointed
        if self._plan_guard is not None:
            self._plan_guard.smalls[rep.run] = self._whole(rep.run, "retired")
        await self._copy_run(rep.run)
        await self._cp("replace-after-run")

    async def _gate_swap(self, old_graph: str, new_graph: str | None) -> None:
        """1 つのグラフの差し替え（``MOVE``／``DROP``）の直前。引けているグラフだけが対象。"""
        if self.retire_job_factory is None:
            return
        scope = await self._scope_graphs()
        if old_graph not in scope:
            return
        keep = [g for g in scope if g != old_graph]
        if new_graph is not None:
            keep.append(new_graph)
        await self._gate([old_graph], keep)

    async def _gate_flip(self, plan: Plan) -> None:
        """旗の切り替えの直前。旗が外れて引けなくなる版（置き換えられた古い版）の回。"""
        if self.retire_job_factory is None:
            return
        out_ctl = await self._outer_control()
        names = await self._outer_graph_names()
        olds: list[str] = []
        news: list[str] = []
        for key, lg in out_ctl.items():
            if substrate.is_hub_graph(key):
                continue
            old_g = lg or key
            new_g = (plan.control[key] or key) if key in plan.control else None
            if new_g == old_g or old_g not in names:
                continue
            olds.append(old_g)
            if new_g is not None and new_g in names:
                news.append(new_g)
        if not olds:
            return
        scope = await self._scope_graphs(out_ctl, names)
        await self._gate(olds, [g for g in scope if g not in olds] + news)

    async def _replace_finish(self, plan: Plan | None = None) -> None:
        """合わせの最後。外側で「いま引ける」候補を回から外し、回を成り立たせる（空なら回を消す）。"""
        rep = self._rep
        if rep is None:
            return
        if rep.run is None:
            self._rep = None
            return
        scope = await self._scope_graphs()
        still = await self._retrievable(rep.held | rep.pointed, scope)
        if still:
            await rep.job.drop_keys(rep.run, still)
        if await retired_ids.run_key_count(self.inner, rep.run) == 0:
            await rep.job.drop_run(rep.run)
            await self._drop_outer_run(rep.run)
            if plan is not None:
                plan.smalls.pop(rep.run, None)
            self._rep = None
            return
        await rep.job.set_state(rep.run, retired_ids.STATE_SETTLED)
        await self._copy_run(rep.run)
        self._rep = None

    # -- 消えた ID の控え（契約 §7.1 の ①〜⑤）------------------------------------------------

    def _bookkeeping(self) -> set[str]:
        return {substrate.CONTROL_GRAPH_IRI, STORE_ROLE_GRAPH, OUTER_SYNCED_GRAPH, OUTER_BUILT_GRAPH}

    async def _iris_of(self, graphs: Iterable[str]) -> tuple[set[str], set[str]]:
        """グラフ群の IRI を、主語（その ID のデータが在る）と、目的語だけ（指されているだけ）に分ける。"""
        held: set[str] = set()
        pointed: set[str] = set()
        for g in graphs:
            for var, bucket in (("s", held), ("o", pointed)):
                pat = "?s ?p ?o"
                data = await self.outer.sparql_select(
                    f"SELECT DISTINCT ?{var} WHERE {{ GRAPH <{g}> {{ {pat} }} FILTER(isIRI(?{var})) }}"
                )
                bucket.update(b[var]["value"] for b in _bindings(data))
        return held, pointed - held

    async def _retrievable(self, ids: Iterable[str], graphs: list[str]) -> set[str]:
        """``ids`` のうち、外側の ``graphs`` でいま引ける物（主語か目的語として在る物）。
        1 つずつ ``EXISTS`` で引く（索引が効く。``VALUES`` と ``UNION`` の結合は、版が大きいと遅い）。"""
        todo = sorted(ids)
        found: set[str] = set()
        if not graphs or not todo:
            return found
        probe = " || ".join(
            f"EXISTS {{ GRAPH <{g}> {{ ?i ?p1 ?o1 }} }} || EXISTS {{ GRAPH <{g}> {{ ?s2 ?p2 ?i }} }}"
            for g in graphs
        )
        for k in range(0, len(todo), 300):
            vals = " ".join(f"<{x}>" for x in todo[k : k + 300])
            data = await self.outer.sparql_select(
                f"SELECT ?i WHERE {{ VALUES ?i {{ {vals} }} FILTER({probe}) }}"
            )
            found.update(b["i"]["value"] for b in _bindings(data))
        return found

    async def _copy_run(self, graph: str) -> None:
        """内側の回のグラフを、外側へ写す（仮経由で 1 回の更新で差し替える）。"""
        await self._copy_small(self._whole(graph, "retired"))

    async def _drop_outer_run(self, graph: str) -> None:
        await substrate.chunked_drop_graph(self.outer, graph)
        await self.outer.sparql_update(
            f"DELETE WHERE {{ GRAPH <{OUTER_SYNCED_GRAPH}> {{ <{graph}> ?p ?o }} }}"
        )

    def is_run_active(self, run: str) -> bool:
        """進行中の操作（取り下げ・削除・戻す・取り外し）が使っている回か。捨ててはいけない回の確かめ。"""
        return run in self._active_runs

    @contextlib.asynccontextmanager
    async def retiring(
        self, dataset_id: str, job: retired_ids.RetireJob
    ) -> AsyncIterator[str]:
        """取り下げ・削除の外側を外し、消える ID の控えを残す（①〜⑤）。``async with`` の中で、呼び手が
        内側の正（旗・登録簿・墓標）を書く。中で失敗したら、外側を元へ戻して回を消す。出られたら回を
        成り立たせる（⑤）。外側に届かなければ :class:`OuterWithdrawError`（何も変えない）。"""
        key = substrate.canonical_graph_iri(dataset_id)
        run: str | None = None
        started: list[bool] = []  # 何かを書き始めたか（錠の待ち・外側を最新にする段の失敗は、戻す物が無い）
        try:
            async with self._locked_for_op():
                run = await self._retire_begin(dataset_id, key, job, started)
                self._retiring.add(dataset_id)
                self._active_runs.add(run)
        except BaseException as exc:
            if started:
                self._retiring.discard(dataset_id)
                await self._retire_abort(job, key, run)
                if run is not None:
                    self._active_runs.discard(run)
            if isinstance(exc, OuterWithdrawError):
                raise
            if isinstance(exc, Exception):
                raise OuterWithdrawError(
                    f"公開データから外せませんでした（操作は行っていません）: {type(exc).__name__}"
                ) from exc
            raise
        token = _OPEN_RUN.set(_OpenRun(self, job, run))
        try:
            try:
                # 錠の外（外側の旗を外したあと、呼び手が内側の正を書くまで）。ほかの合わせが入りうる
                await self._cp("retire-gap-after-begin")
                yield run
            finally:
                _OPEN_RUN.reset(token)
        except BaseException:
            self._retiring.discard(dataset_id)  # 外側を元（内側の今の姿）へ戻す合わせには、このデータセットを含める
            try:
                await self._retire_abort(job, key, run)
            finally:
                self._active_runs.discard(run)
            raise
        try:
            await self._retire_settle(job, dataset_id, run)
        finally:
            self._retiring.discard(dataset_id)
            self._active_runs.discard(run)

    async def _retire_begin(
        self, dataset_id: str, key: str, job: retired_ids.RetireJob, started: list[bool]
    ) -> str:
        names = [
            substrate.ontology_graph_iri(dataset_id),
            substrate.meta_graph_iri(dataset_id),
            substrate.moved_graph_iri(dataset_id),
        ]
        ctl = await self._outer_control()
        # 差を取る前に、差に効くグラフが遅れていれば合わせる（合わせられなければ、操作を失敗にする）
        await self._ensure_current_locked({ctl.get(key) or key, *names})
        started.append(True)
        # 索引の回が、今の操作の対象の版の物か。違えば（古い回・別の版の回）捨てて、今の版から作り直す
        live = await substrate.live_graph_of(self.inner, key) or key
        old_run = await job.index_get(key)
        if old_run is not None and await job.index_target(key) != job.target_hash(live):
            await job.drop_run(old_run)
            await self._drop_outer_run(old_run)
            await job.index_drop(key)
        self._targets[key] = live
        ctl = await self._outer_control()
        outer_names = await self._outer_graph_names()
        gone = [g for g in names if g in outer_names]
        if key in ctl:
            gone.append(ctl[key] or key)
        gone += sorted(h for h in ctl if substrate.is_hub_graph(h))
        if substrate.ALIGNMENT_GRAPH in outer_names:
            gone.append(substrate.ALIGNMENT_GRAPH)
        # ① 回を、内側へ書きかけで書く。候補は、外す版・定義・線・ハブの ID のうち、ほかのデータセットの
        #    版・定義で引ける物を除いた物（線とハブは作り直したあとでないと分からないので、全部を候補にする
        #    ＝上位集合。あとの ④ で、メモリの上で絞る）
        scope0 = await self._scope_graphs(ctl, outer_names)
        gone_set = set(gone)
        keep0 = [g for g in scope0 if g not in gone_set]
        held, pointed = await self._lost_ids(gone, keep0)
        run = await job.write_run(held, pointed)
        await job.index_set(key, run, self._targets.get(key))
        await self._cp("retire-1-after-inner-run")
        # ② 外側へも、同じ候補の回（書きかけ）。データが在る ID は 200 のまま（返事の順は「データ → 控え」）なので、
        #    旗を外す更新より先に置いても、偽の 410 にはならない（消えた ID が、控えなしで引けなくなる間も作らない）
        await self._copy_run(run)
        await self._cp("retire-2-after-outer-run")
        plan = await self.plan(exclude={dataset_id})
        stmts = [
            f"DELETE WHERE {{ GRAPH <{substrate.CONTROL_GRAPH_IRI}> {{ <{key}> ?p ?o }} }}",
            f"DELETE WHERE {{ GRAPH <{OUTER_SYNCED_GRAPH}> {{ <{HUB_SIGNATURE_KEY}> ?p ?o }} }}",
        ]
        for g in names:
            stmts.append(f"DROP SILENT GRAPH <{g}>")
            stmts.append(f"DELETE WHERE {{ GRAPH <{OUTER_SYNCED_GRAPH}> {{ <{g}> ?p ?o }} }}")
        await self.outer.sparql_update(" ;\n".join(stmts))
        await self._cp("retire-2-after-flag")
        # ③ 線・ハブ・ほかの引っ越しの案内の作り直し
        spec = plan.smalls.get(substrate.ALIGNMENT_GRAPH)
        if spec is not None:
            await self._copy_small(spec, gate=False)
        else:
            await self.outer.sparql_update(
                f"DROP SILENT GRAPH <{substrate.ALIGNMENT_GRAPH}> ;\n"
                f"DELETE WHERE {{ GRAPH <{OUTER_SYNCED_GRAPH}> {{ <{substrate.ALIGNMENT_GRAPH}> ?p ?o }} }}"
            )
        # 外した版・線を主語にする確かめの行も一緒に外し、作り直しを頼む（withdraw_dataset と同じ）
        await self.outer.sparql_update(
            self._verification_prune_update(
                dataset_id=dataset_id, remaining_versions=sorted(plan.versions)
            )
        )
        self._verif_gen += 1  # 外した更新のあとに上げる
        self.schedule_verification()
        for _g, sp in sorted(plan.smalls.items()):
            if sp.kind == "moved":
                await self._copy_small(sp, gate=False)
        hub_plan = Plan()
        out_ctl = await self._outer_control()
        hub_plan.hubs = sorted(k for k in out_ctl if substrate.is_hub_graph(k))
        await self._rebuild_hubs(hub_plan, SyncResult(), only=hub_plan.hubs, gate=False)
        await self._cp("retire-3-after-rebuild")
        # ④ いま引ける候補を、回から外す。作り直した線とハブ（と ontology）の ID を外側から読んで、メモリの
        #    候補と突き合わせる（版の本体は旗が無く、ほかのデータセットの物は ① で除いてある）
        ctl_after = await self._outer_control()
        names_after = await self._outer_graph_names()
        rebuilt = [
            k
            for k in ctl_after
            if (substrate.is_hub_graph(k) or k == substrate.ALIGNMENT_GRAPH) and k in names_after
        ]
        still = (await self._ids_in(rebuilt)) & (held | pointed)
        if still:
            await job.drop_keys(run, still)
            await self._copy_run(run)
        await self._cp("retire-4-after-narrow")
        return run

    async def _retire_abort(
        self, job: retired_ids.RetireJob, key: str, run: str | None
    ) -> None:
        """失敗した操作の片付け: 外側を元（内側の今の姿）へ戻す合わせ → 回を消す。戻せなければ、回は
        書きかけのまま残る（503。偽の 410 にも、理由の分からない 404 にもならない）。"""
        try:
            async with self._lock:
                await self._sync_locked(deep=False, full=False, defer_hub=False)
        except Exception:
            logger.warning("retire: outer restore failed (the run stays pending)", exc_info=True)
            return
        try:
            idx = await job.index_get(key)
            for g in {x for x in (run, idx) if x}:
                await job.drop_run(g)
                await self._drop_outer_run(g)
            await job.index_drop(key)
        except Exception:
            logger.warning("retire: could not drop the run after restore", exc_info=True)

    async def _retire_settle(self, job: retired_ids.RetireJob, dataset_id: str, run: str) -> None:
        """⑤ 内側の正が書けたあと、回を成り立たせる（内側 → 外側）。版の本体の削除もここで試みる。"""
        await job.set_state(run, retired_ids.STATE_SETTLED)
        await self._cp("retire-5-after-inner-settled")
        async with self._lock:
            await self._copy_run(run)
        await self._drop_bodies(dataset_id)
        await self._release_pending()

    async def rekind(
        self, run: str, job: retired_ids.RetireJob, kind: str, at: str
    ) -> None:
        """取り下げ → 戻さずに削除: 回の種類と「いつ」を書き換える（回のノードだけ。内側 → 外側）。"""
        await job.rewrite_kind(run, kind, at)
        async with self._lock:
            await self._copy_run(run)

    @contextlib.asynccontextmanager
    async def restoring(
        self, dataset_id: str, job: retired_ids.RetireJob
    ) -> AsyncIterator[None]:
        """公開へ戻す。最初に回を書きかけへ戻し（503）、外側の旗が切り替わったあとで回を外す
        （戻す途中に、内側が公開のまま 410 を返さない）。

        失敗の片付けは、**内側の今の正**を読んで決める: 公開に戻っていれば、回は書きかけのまま残す（503。
        成り立ったへ戻すと、公開なのに 410 になる）。外側の旗が切り替わったあとの合わせ・起動の片付けが外す。
        取り下げのままなら、成り立ったへ戻す。回を書きかけにした直後からの全部が、片付けの範囲。"""
        key = substrate.canonical_graph_iri(dataset_id)
        run = await job.index_get(key)
        self._restoring.add(key)
        if run is not None:
            self._active_runs.add(run)
        try:
            if run is not None:
                await job.set_state(run, retired_ids.STATE_PENDING)
                await self._cp("restore-1-after-pending")
                async with self._lock:
                    await self._copy_run(run)
                await self._cp("restore-1-after-outer-pending")
            yield
            await self._cp("restore-gap-after-body")  # 錠の外。内側の旗を書いたあと
            if run is not None:
                await self.sync(deep=False)
                if key not in await self._outer_control():
                    raise OuterMirrorError("outer flag was not switched")
                await self._cp("restore-2-after-flag")
        except BaseException:
            if run is not None:
                with contextlib.suppress(Exception):
                    if substrate.STATUS_PROMOTED not in (
                        await retired_ids.dataset_status(self.inner, key)
                    ):
                        await job.set_state(run, retired_ids.STATE_SETTLED)
                        async with self._lock:
                            await self._copy_run(run)
                    else:
                        self._restore_left.add(key)  # 公開へ戻った事が分かる回（外側の旗が切り替わったら外す）
            raise
        finally:
            self._restoring.discard(key)
            if run is not None:
                self._active_runs.discard(run)
        if run is not None:
            await job.drop_run(run)
            await job.index_drop(key)
            await self.sync(deep=False)

    async def _settle_restored(self) -> None:
        """公開へ戻ったデータセットの残った回（戻す途中の失敗で書きかけのまま残った物）を、外側の旗が
        切り替わっていれば外す。合わせの最後に呼ぶ。"""
        factory = self.retire_job_factory
        if factory is None:
            return
        entries = await retired_ids.index_entries(self.inner)
        if not entries:
            return
        out_ctl = await self._outer_control()
        for key, run in entries.items():
            if (
                substrate.dataset_id_of_key(key) is None
                or key not in out_ctl
                or key in self._restoring
                or key not in self._restore_left  # 戻すの操作が書きかけにした回だけ（取り下げ・削除の回は触らない）
                or run in self._active_runs
                or substrate.dataset_id_of_key(key) in self._retiring
            ):
                continue
            if retired_ids.STATUS_PROMOTED_WORD not in await retired_ids.dataset_status(self.inner, key):
                continue
            job = factory(retired_ids.KIND_WITHDRAWN, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
            if job is None:
                return
            await job.drop_run(run)
            await job.index_drop(key)
            await self._drop_outer_run(run)
            self._restore_left.discard(key)

    async def _sweep_pending(self) -> None:
        """置き換え・取り外しの書きかけの回（落ちた操作・失敗した合わせが残した物）から、外側で今も引ける ID を
        外し、残りが無ければ回を消し、残れば成り立たせる。進行中の操作の回と、索引に在る回（取り下げ・削除・
        戻す・取り外しの途中。起動の片付けと操作そのものが決める）は触らない。"""
        factory = self.retire_job_factory
        if factory is None:
            return
        skip = set(self._active_runs) | {
            run
            for key, run in (await retired_ids.index_entries(self.inner)).items()
            if substrate.dataset_id_of_key(key) is not None  # データセットの鍵の索引（取り下げ・削除・戻す）
        }
        if self._rep is not None and self._rep.run is not None:
            skip.add(self._rep.run)  # 失敗した合わせの回は、次の合わせが同じ回へ足して成り立たせる
        todo = [r.graph for r in await retired_ids.pending_runs(self.inner) if r.graph not in skip]
        if not todo:
            return
        job = factory(retired_ids.KIND_REPLACED, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        if job is None:
            return
        hashes = {job.key_of(i) for i in await self.scope_ids()}
        out = await retired_ids.refine_pending(self.inner, hashes, exclude=skip)
        for g in out["dropped"]:
            await self._drop_outer_run(g)
        for g in out["settled"]:
            await self._copy_run(g)

    async def _drop_bodies(self, dataset_id: str, *, timeout_s: float = 60.0) -> list[str]:
        """そのデータセットの版の本体（旗が無い物）を外側から消す。消し残った名前を返す。"""
        key = substrate.canonical_graph_iri(dataset_id)
        left: list[str] = []
        try:
            names = [
                g
                for g in await _graph_names_with_prefix(self.outer, key)
                if g == key or g.startswith(key + "/v")
            ]
        except Exception:
            logger.warning("outer: could not list leftover bodies of %s", dataset_id, exc_info=True)
            return [key]
        for g in sorted(names):
            try:
                await asyncio.wait_for(substrate.chunked_drop_graph(self.outer, g), timeout_s)
                await self.outer.sparql_update(
                    f"DELETE WHERE {{ GRAPH <{OUTER_SYNCED_GRAPH}> {{ <{g}> ?p ?o }} }}"
                )
            except Exception:
                logger.warning("outer: could not drop leftover body %s (left for the next sync)", g, exc_info=True)
                left.append(g)
        return left

    async def ensure_reachable(self) -> None:
        """外す向きを含む操作の最初に呼ぶ。外側に届かなければ、何も変える前に失敗にする。"""
        try:
            ok = await self.outer.ping()
        except Exception:
            ok = False
        if not ok:
            raise OuterWithdrawError(
                "公開データに届きません（操作は行っていません）。届くようになってから、もう一度押してください"
            )

    async def apply_removal(self, update: str, graphs: Iterable[str] = ()) -> None:
        """内側で行う**消す文**と同じ更新を、外側で先に行う（線を外す・用語を消す・目録から消す）。

        同じ 1 回の更新の中で、対象のグラフの控え（``outer-synced``）も消す。内側があとで失敗して
        も、そのグラフは「まだ写していない」＝遅れとして必ず見つかり、次の合わせが外側へ戻す。"""
        stmts = [update]
        for g in sorted(set(graphs)):
            stmts.append(f"DELETE WHERE {{ GRAPH <{OUTER_SYNCED_GRAPH}> {{ <{g}> ?p ?o }} }}")
        stmts.append(self._verification_prune_update())  # 外した線・用語・項目の確かめの行も外す
        try:
            async with self._locked_for_op():
                await self.outer.sparql_update(" ;\n".join(stmts))
                self._verif_gen += 1  # 外した更新のあとに上げる（外す更新が失敗したら上げない）
        except OuterWithdrawError:
            raise
        except Exception as exc:
            raise OuterWithdrawError(
                f"公開データから外せませんでした（操作は行っていません）: {type(exc).__name__}"
            ) from exc
        self.schedule_verification()
        await self._release_pending()

    @contextlib.asynccontextmanager
    async def detaching(self, update: str, graphs: Iterable[str] = ()) -> AsyncIterator[None]:
        """線・ハブを外す操作（契約 §7.4・種類「取り外した」）。外側の消す更新を先に流し、消える ID の回を
        残す。``async with`` の中で、呼び手が内側の更新を流す。

        * 削除の回（``retiring``）の本体の中なら、同じ回へ入れる（回は 1 つ）
        * そうでなければ、自分の回を作る（①〜⑤。書きかけ → 外側を外す → 絞る → 内側の正のあと成り立つ）
        * 引けるグラフ（版・ハブ・線・ontology）に当たらない更新（共通の語彙・目録）は、回が 0 件"""
        gs = sorted(set(graphs))
        open_ = _OPEN_RUN.get()
        factory = self.retire_job_factory
        stmts = [update] + [
            f"DELETE WHERE {{ GRAPH <{OUTER_SYNCED_GRAPH}> {{ <{g}> ?p ?o }} }}" for g in gs
        ]
        stmts.append(self._verification_prune_update())  # 外した線・用語の確かめの行も外す
        job = open_.job if open_ is not None else None
        if job is None and factory is not None:
            job = factory(
                retired_ids.KIND_DETACHED, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            )
        if job is None:
            if factory is not None and self.on_unrecorded is not None:
                try:
                    scope_now = set(await self._scope_graphs())
                    if any(g in scope_now for g in gs):
                        self.on_unrecorded()  # 秘密が使えず、控えなしで外す（回数を数える）
                except Exception:
                    logger.warning("outer: could not count an unrecorded removal", exc_info=True)
            await self.apply_removal(update, gs)
            yield
            return
        run: str | None = open_.run if open_ is not None else None
        try:
            async with self._locked_for_op():
                scope = await self._scope_graphs()
                old = [g for g in gs if g in scope]
                if old and open_ is None:
                    # 引ける物を外す操作だけ、差を取る前に外側を最新にする（共通の語彙・目録は 0 件なので要らない）
                    await self._ensure_current_locked()
                    scope = await self._scope_graphs()
                    old = [g for g in gs if g in scope]
                held: set[str] = set()
                pointed: set[str] = set()
                if old:
                    held, pointed = await self._iris_of(old)
                    if held or pointed:
                        run = await job.write_run(held, pointed, graph=run)
                        if open_ is None:
                            await job.index_set(gs[0], run)
                        await self._cp("detach-1-after-inner-run")
                        await self._copy_run(run)
                        await self._cp("detach-2-after-outer-run")
                if open_ is None and old:
                    self._detaching.update(gs)
                await self.outer.sparql_update(" ;\n".join(stmts))
                self._verif_gen += 1
                await self._cp("detach-3-after-outer-removal")
                self.schedule_verification()
                if run is not None and (held or pointed):
                    still = await self._retrievable(held | pointed, await self._scope_graphs())
                    if still:
                        await job.drop_keys(run, still)
                    await self._copy_run(run)
                await self._cp("detach-4-after-narrow")
        except BaseException as exc:
            self._detaching.difference_update(gs)
            if open_ is None and run is not None:
                await self._retire_abort(job, gs[0], run)
            if isinstance(exc, OuterWithdrawError) or not isinstance(exc, Exception):
                raise
            raise OuterWithdrawError(
                f"公開データから外せませんでした（操作は行っていません）: {type(exc).__name__}"
            ) from exc
        if open_ is not None:
            yield  # 削除の回の本体: 成り立たせるのは ``retiring`` の最後
            await self._release_pending()
            return
        if run is not None:
            self._active_runs.add(run)  # 内側の正を書き終えるまで、片付け・合わせが触らない
        try:
            await self._cp("detach-gap-before-inner-write")  # 錠の外。ほかの合わせが入りうる
            yield
        except BaseException:
            self._detaching.difference_update(gs)
            if run is not None:
                try:
                    await self._retire_abort(job, gs[0], run)
                finally:
                    self._active_runs.discard(run)
            raise
        self._detaching.difference_update(gs)
        if run is not None:
            self._active_runs.discard(run)
            if await retired_ids.run_key_count(self.inner, run) == 0:
                await job.drop_run(run)
                await self._drop_outer_run(run)
            else:
                await job.set_state(run, retired_ids.STATE_SETTLED)
                await self._cp("detach-5-after-inner-settled")
                async with self._lock:
                    await self._copy_run(run)
            await job.index_drop(gs[0])
        await self._release_pending()



class _AppendTee:
    """内側の書き口に見せかけて、外側の同じ版へも足す（追記の束）。"""

    def __init__(self, mirror: OuterMirror, inner: Any, graph: str, follow: bool) -> None:
        self._mirror = mirror
        self._inner = inner
        self._graph = graph
        self.follow = follow
        self.error: str | None = None

    async def post_turtle_bytes(self, payload: bytes, graph_iri: str | None = None) -> int:
        n = await self._inner.post_turtle_bytes(payload, graph_iri=graph_iri)
        if self.follow:
            try:
                async with self._mirror._lock:
                    await self._mirror.outer.post_turtle_bytes(payload, graph_iri=self._graph)
            except Exception as exc:  # 追記は成功のまま、遅れとして残す
                self.follow = False
                self.error = f"{type(exc).__name__}: {exc}"
                logger.warning("outer append failed (left as a lag): %s", self.error)
        return n

    async def post_turtle(self, path: Any, graph_iri: str | None = None) -> int:
        from pathlib import Path

        return await self.post_turtle_bytes(Path(path).read_bytes(), graph_iri)

    async def finish(self) -> None:
        if not self.follow:
            return
        try:
            async with self._mirror._lock:
                mark = (await outer_marks.read_marks(self._inner)).get(self._graph)
                n = await _count(self._mirror.outer, f"GRAPH <{self._graph}> {{ ?s ?p ?o }}")
                await self._mirror._record_synced(self._graph, mark, n, "")
        except Exception as exc:
            logger.warning("outer append: recording the sync failed (%s)", exc)


async def _moved_rows_reaching(
    outer: _Reader, rows: list[Row], version_graphs: list[str]
) -> list[Row]:
    """引っ越しの案内の行のうち、外側に在る ID へ辿り着く連鎖の行の全部。

    ``<旧> dcterms:isReplacedBy <新>``。新が外側の版に在る主語なら、その行は載る。新が別の行の
    旧なら、その先へ辿って、どこかが外側に在れば載る（途中の ID はどのグラフにも無い）。"""
    pred = _nt_iri(substrate.ID_MOVED_PREDICATE)
    edges: dict[str, list[str]] = {}
    row_of: list[tuple[str, str, Row]] = []
    for r in rows:
        if r[1] != pred or not r[0].startswith("<") or not r[2].startswith("<"):
            continue
        old, new = r[0][1:-1], r[2][1:-1]
        edges.setdefault(old, []).append(new)
        row_of.append((old, new, r))
    news = sorted({n for _, n, _ in row_of})
    present: set[str] = set()
    if version_graphs:
        for i in range(0, len(news), 500):
            batch = news[i : i + 500]
            vals = " ".join(f"<{n}>" for n in batch)
            from_ = " ".join(f"FROM <{g}>" for g in version_graphs)
            q = f"SELECT DISTINCT ?s {from_} WHERE {{ VALUES ?s {{ {vals} }} ?s ?p ?o }}"
            for b in _bindings(await outer.sparql_select(q)):
                present.add(b["s"]["value"])

    memo: dict[str, bool] = {}

    def reaches(node: str, seen: frozenset[str]) -> bool:
        if node in memo:
            return memo[node]
        if node in present:
            memo[node] = True
            return True
        if node in seen:
            return False
        ok = any(reaches(n, seen | {node}) for n in edges.get(node, []))
        memo[node] = ok
        return ok

    keep: list[Row] = []
    for _old, new, r in row_of:
        if reaches(new, frozenset({_old})):
            keep.append(r)
    return keep
