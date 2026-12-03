# ruff: noqa: E501
"""消えた ID の控え（P0 Step 5・契約 §6〜§7。コード上の名前は ``retired_ids``）。

「操作の前は ``/describe`` で引けて、あとは引けなくなる ID」の全部に、控えを残す。
**Step 2 の ``RecordTicket``（記録の札）とは別の物**。利用者に見える文には、この仕組みの名前
（控え・札・回）を出さない（文は ``api`` の ``describe.py`` の表に在る）。

置き場の正は**内側**（回ごとのグラフ ``…/graph/retired-run/<乱数>``）。外側はその写しで、写す役
（:mod:`asterism.outer_mirror`）が在るべき姿に載せる。鍵は ID の HMAC-SHA256（鍵つきのハッシュ。
秘密は api のプロセスの中だけが持つ）。内側にもハッシュしか残さない。

回のノードは 2 つ（区分: その ID のデータが在った ``held``／その ID を指していただけ ``pointed``）。
1 ID 1 文。各ノードが 種類・区分・いつ・状態・秘密の指紋 を持つ。

このモジュールは**秘密を持たない**（鍵の計算は、呼び手が渡す関数 ``key_of`` で行う）。
外側へ書く口にも触れない（外側へ書くのは写す役だけ）。
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Final, Protocol

from asterism import outer_marks, substrate

#: 回ごとのグラフの名前の頭。名前の続きは乱数（データセットの ID を入れない）。
RETIRED_RUN_BASE: Final[str] = substrate.LIFECYCLE_GRAPH_BASE + "retired-run/"

_V: Final[str] = substrate.ASTERISM_NS
P_KEY: Final[str] = _V + "retiredKey"
P_KIND: Final[str] = _V + "retiredKind"
P_ROLE: Final[str] = _V + "retiredRole"
P_AT: Final[str] = _V + "retiredAt"
P_STATE: Final[str] = _V + "retiredState"
P_FINGERPRINT: Final[str] = _V + "retiredFingerprint"

# 種類（4 つ）・区分（2 つ）・状態（2 つ）。内側の値は決まった語。
KIND_WITHDRAWN: Final[str] = "withdrawn"
KIND_DELETED: Final[str] = "deleted"
KIND_REPLACED: Final[str] = "replaced"
KIND_DETACHED: Final[str] = "detached"
KINDS: Final[tuple[str, ...]] = (KIND_WITHDRAWN, KIND_DELETED, KIND_REPLACED, KIND_DETACHED)
ROLE_HELD: Final[str] = "held"
ROLE_POINTED: Final[str] = "pointed"
ROLES: Final[tuple[str, ...]] = (ROLE_HELD, ROLE_POINTED)
STATE_PENDING: Final[str] = "pending"
STATE_SETTLED: Final[str] = "settled"
#: 内側の旗の語（``promoted``）
STATUS_PROMOTED_WORD: Final[str] = substrate.STATUS_PROMOTED
STATUS_RETRACTED_WORD: Final[str] = substrate.STATUS_RETRACTED
STATES: Final[tuple[str, ...]] = (STATE_PENDING, STATE_SETTLED)

#: Turtle の 410 の機械向けの値（``ast:retiredKind``／``ast:retiredRole``）。決まった語の IRI。
VOCAB_VALUE_BASE: Final[str] = _V + "retired/"

_HEX = re.compile(r"^[0-9a-f]{64}$")
_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$")
#: 1 回の書き込みに入れる文の数の目安（N-Triples の小分け）
_CHUNK: Final[int] = 20_000


class _Client(Protocol):
    async def sparql_select(self, query: str) -> dict[str, object]: ...
    async def sparql_update(self, update: str) -> None: ...
    async def post_turtle_bytes(self, payload: bytes, graph_iri: str | None = None) -> int: ...


# ---------------------------------------------------------------------------
# 鍵・指紋（秘密は呼び手が持つ。ここは計算の式だけ）

_FINGERPRINT_WORD: Final[bytes] = b"asterism-retired-ids-fingerprint-v1"


def key_of(secret: bytes, iri: str) -> str:
    """ID の鍵つきのハッシュ（HMAC-SHA256 の 16 進）。ID は正規化しない（文字列が完全に同じときだけ当たる）。"""
    return hmac.new(secret, iri.encode("utf-8"), hashlib.sha256).hexdigest()


def fingerprint_of(secret: bytes) -> str:
    """秘密の指紋（秘密を鍵にした決まった語の HMAC の先頭 8 バイト＝16 進 16 字）。秘密は復元できない。"""
    return hmac.new(secret, _FINGERPRINT_WORD, hashlib.sha256).digest()[:8].hex()


def is_iso(value: str) -> bool:
    return bool(_ISO.match(value))


def is_key(value: str) -> bool:
    return bool(_HEX.match(value))


# ---------------------------------------------------------------------------
# 形（内側・外側の同じグラフの読み書き）


@dataclass(frozen=True)
class Retired:
    """1 つの ID の控え（引いた結果）。値・データセットの ID・名前は持たない。"""

    kind: str
    role: str
    at: str
    state: str
    graph: str


@dataclass(frozen=True)
class RunInfo:
    graph: str
    kind: str
    at: str
    state: str
    fingerprint: str
    held: int
    pointed: int


def new_run_graph() -> str:
    return RETIRED_RUN_BASE + secrets.token_hex(16)


def _node(graph: str, role: str, tag: str) -> str:
    # ノードの IRI は乱数（データセットの ID・ID の値を入れない）。同じ回の同じ区分は同じ値に決めるため、
    # グラフ名の乱数から決まった形で導く（書き換えるときに引ける）。
    return f"{graph}/n/{role}-{tag}"


def node_iri(graph: str, role: str) -> str:
    return _node(graph, role, hashlib.sha256((graph + role).encode()).hexdigest()[:16])


def _check_graph(graph: str, base: str) -> None:
    """書き先が回のグラフか。書き手は ``RETIRED_RUN_BASE`` を明示して呼ぶ（書き手の AST の検査が、
    外側へ写すグラフへ書く関数として見つけられる）。"""
    if not graph.startswith(base) or re.search(r"[<>\s\"]", graph):
        raise ValueError("not a retired-run graph")


def _lit(v: str) -> str:
    if not re.fullmatch(r"[0-9A-Za-z:+\-.]+", v):
        raise ValueError("unsafe literal")
    return f'"{v}"'


def _head_rows(graph: str, role: str, kind: str, at: str, state: str, fp: str) -> list[str]:
    if kind not in KINDS or role not in ROLES or state not in STATES:
        raise ValueError("bad retired vocabulary")
    if not _ISO.match(at):
        raise ValueError("at must be an ISO 8601 date-time")
    n = node_iri(graph, role)
    return [
        f"<{n}> <{P_KIND}> {_lit(kind)} .",
        f"<{n}> <{P_ROLE}> {_lit(role)} .",
        f"<{n}> <{P_AT}> {_lit(at)} .",
        f"<{n}> <{P_STATE}> {_lit(state)} .",
        f"<{n}> <{P_FINGERPRINT}> {_lit(fp)} .",
    ]


def _key_rows(graph: str, role: str, keys: Iterable[str]) -> Iterable[str]:
    n = node_iri(graph, role)
    for k in keys:
        if not is_key(k):
            raise ValueError("not a key hash")
        yield f'<{n}> <{P_KEY}> "{k}" .'


async def write_run(
    client: _Client,
    *,
    kind: str,
    at: str,
    held: Iterable[str],
    pointed: Iterable[str],
    fingerprint: str,
    state: str = STATE_PENDING,
    graph: str | None = None,
) -> str:
    """回を内側へ書く（``held``／``pointed`` は鍵のハッシュ）。書いたグラフの名前を返す。

    外側へ写すグラフなので、印で挟む。鍵の無い区分のノードは作らない。"""
    g = graph or new_run_graph()
    _check_graph(g, RETIRED_RUN_BASE)
    held_l, pointed_l = list(dict.fromkeys(held)), [
        k for k in dict.fromkeys(pointed) if k not in set(held)
    ]
    async with outer_marks.marking(client, g):
        for role, keys in ((ROLE_HELD, held_l), (ROLE_POINTED, pointed_l)):
            if not keys:
                continue
            rows = _head_rows(g, role, kind, at, state, fingerprint)
            rows.extend(_key_rows(g, role, keys))
            for i in range(0, len(rows), _CHUNK):
                await client.post_turtle_bytes(
                    ("\n".join(rows[i : i + _CHUNK]) + "\n").encode(), g
                )
    return g


async def set_state(client: _Client, graph: str, state: str) -> None:
    """回の状態を、書きかけ／成り立った に置き換える（回のノードだけ）。"""
    _check_graph(graph, RETIRED_RUN_BASE)
    if state not in STATES:
        raise ValueError(state)
    async with outer_marks.marking(client, graph):
        await client.sparql_update(
            f"DELETE {{ GRAPH <{graph}> {{ ?n <{P_STATE}> ?o }} }} "
            f'INSERT {{ GRAPH <{graph}> {{ ?n <{P_STATE}> "{state}" }} }} '
            f"WHERE {{ GRAPH <{graph}> {{ ?n <{P_STATE}> ?o }} }}"
        )


async def rewrite_kind(client: _Client, graph: str, kind: str, at: str) -> None:
    """取り下げ → 戻さずに削除: 回の種類を書き換え、「いつ」を削除の時刻にする（回のノードだけ）。"""
    _check_graph(graph, RETIRED_RUN_BASE)
    if kind not in KINDS or not _ISO.match(at):
        raise ValueError("bad kind or time")
    async with outer_marks.marking(client, graph):
        await client.sparql_update(
            f"DELETE {{ GRAPH <{graph}> {{ ?n <{P_KIND}> ?k . ?n <{P_AT}> ?a }} }} "
            f'INSERT {{ GRAPH <{graph}> {{ ?n <{P_KIND}> "{kind}" . ?n <{P_AT}> "{at}" }} }} '
            f"WHERE {{ GRAPH <{graph}> {{ ?n <{P_KIND}> ?k . ?n <{P_AT}> ?a }} }}"
        )


async def drop_keys(client: _Client, graph: str, keys: Iterable[str]) -> None:
    """回から、引ける物（鍵）を外す（④ で、外側でまだ引ける物を絞る）。"""
    _check_graph(graph, RETIRED_RUN_BASE)
    ks = [k for k in keys if is_key(k)]
    async with outer_marks.marking(client, graph):
        for i in range(0, len(ks), 500):
            vals = " ".join(f'"{k}"' for k in ks[i : i + 500])
            await client.sparql_update(
                f"DELETE {{ GRAPH <{graph}> {{ ?n <{P_KEY}> ?k }} }} "
                f"WHERE {{ GRAPH <{graph}> {{ ?n <{P_KEY}> ?k }} VALUES ?k {{ {vals} }} }}"
            )


async def drop_run(client: _Client, graph: str) -> None:
    """回を消す（失敗の片付け・公開へ戻す・起動時の片付け）。"""
    _check_graph(graph, RETIRED_RUN_BASE)
    async with outer_marks.marking(client, graph):
        await client.sparql_update(f"DROP SILENT GRAPH <{graph}>")


def _rows(data: dict[str, Any]) -> list[dict[str, dict[str, str]]]:
    res = data.get("results", {})
    return list(res.get("bindings", [])) if isinstance(res, dict) else []


async def run_graphs(reader: Any) -> list[str]:
    data = await reader.sparql_select(
        f'SELECT DISTINCT ?g WHERE {{ GRAPH ?g {{}} FILTER(STRSTARTS(STR(?g), "{RETIRED_RUN_BASE}")) }} ORDER BY ?g'
    )
    return [b["g"]["value"] for b in _rows(data)]


async def runs_exist(reader: Any) -> bool:
    data = await reader.sparql_select(
        f'SELECT ?g WHERE {{ GRAPH ?g {{ ?s <{P_KEY}> ?o }} FILTER(STRSTARTS(STR(?g), "{RETIRED_RUN_BASE}")) }} LIMIT 1'
    )
    return bool(_rows(data))


async def list_runs(reader: Any) -> list[RunInfo]:
    """回の一覧（回ごとに、ノードの欄と、鍵の件数）。"""
    data = await reader.sparql_select(
        f"SELECT ?g ?role ?kind ?at ?state ?fp (COUNT(?k) AS ?c) WHERE {{ GRAPH ?g {{ "
        f"?n <{P_ROLE}> ?role ; <{P_KIND}> ?kind ; <{P_AT}> ?at ; <{P_STATE}> ?state ; <{P_FINGERPRINT}> ?fp . "
        f"OPTIONAL {{ ?n <{P_KEY}> ?k }} }} "
        f'FILTER(STRSTARTS(STR(?g), "{RETIRED_RUN_BASE}")) }} '
        f"GROUP BY ?g ?role ?kind ?at ?state ?fp ORDER BY ?g"
    )
    by: dict[str, dict[str, Any]] = {}
    for b in _rows(data):
        g = b["g"]["value"]
        d = by.setdefault(
            g,
            {
                "kind": b["kind"]["value"],
                "at": b["at"]["value"],
                "state": b["state"]["value"],
                "fp": b["fp"]["value"],
                ROLE_HELD: 0,
                ROLE_POINTED: 0,
            },
        )
        d[b["role"]["value"]] = int(b["c"]["value"])
        if b["state"]["value"] == STATE_PENDING:  # 1 つでも書きかけなら、回は書きかけ
            d["state"] = STATE_PENDING
    return [
        RunInfo(g, d["kind"], d["at"], d["state"], d["fp"], d[ROLE_HELD], d[ROLE_POINTED])
        for g, d in sorted(by.items())
    ]


async def lookup(reader: Any, key: str) -> Retired | None:
    """鍵に当たる控えを引く（外側・内側のどちらの読み手でも）。同じ ID が 2 つの回に在るときは、
    最後の回（「いつ」が新しい物）が勝つ。同じ時刻なら、書きかけが成り立ったより優先（偽の 410 を出さない）。"""
    if not is_key(key):
        return None
    data = await reader.sparql_select(
        f"SELECT ?g ?role ?kind ?at ?state WHERE {{ GRAPH ?g {{ "
        f'?n <{P_KEY}> "{key}" ; <{P_ROLE}> ?role ; <{P_KIND}> ?kind ; <{P_AT}> ?at ; <{P_STATE}> ?state }} '
        f'FILTER(STRSTARTS(STR(?g), "{RETIRED_RUN_BASE}")) }}'
    )
    hits = [
        Retired(
            b["kind"]["value"],
            b["role"]["value"],
            b["at"]["value"],
            b["state"]["value"],
            b["g"]["value"],
        )
        for b in _rows(data)
    ]
    if not hits:
        return None
    hits.sort(key=lambda r: (r.at, 1 if r.state == STATE_PENDING else 0, r.graph))
    return hits[-1]


async def counts(reader: Any, fingerprint: str | None) -> dict[str, int]:
    """``/health`` 用: 回の数・書きかけの回の数・指紋が今の秘密と違う回の数。"""
    runs = await list_runs(reader)
    return {
        "runs": len(runs),
        "pending": sum(1 for r in runs if r.state == STATE_PENDING),
        "other_fingerprint": sum(
            1 for r in runs if fingerprint is not None and r.fingerprint != fingerprint
        ),
    }


# ---------------------------------------------------------------------------
# 操作ごとの書き手（api が作って、写す役へ渡す）。写す役そのものは、内側へ書く口を持たないまま

#: データセット → その操作の回のグラフ（取り下げ → 戻す・取り下げ → 削除で、同じ回を引くための索引）。
#: 外側へは写さない（内側だけ）。回のグラフの名前は乱数のままで、ID を入れない。
INDEX_GRAPH: Final[str] = substrate.LIFECYCLE_GRAPH_BASE + "retired-index"
P_RUN: Final[str] = _V + "retiredRunGraph"
#: 索引の行が指す回が、どの版を対象にしたか（版のグラフの名前の鍵つきハッシュ。生の名前は持たない）
P_TARGET: Final[str] = _V + "retiredTarget"


@dataclass
class RetireJob:
    """1 回の操作（取り下げ・削除・戻す…）の、内側への書き手。秘密は ``key_of`` の中だけ。"""

    client: Any
    key_of: Any  # Callable[[str], str]
    fingerprint: str
    kind: str
    at: str

    def keys(self, iris: Iterable[str]) -> list[str]:
        return [self.key_of(i) for i in iris]

    async def write_run(
        self,
        held_iris: Iterable[str],
        pointed_iris: Iterable[str],
        state: str = STATE_PENDING,
        graph: str | None = None,
    ) -> str:
        """回を書く。``graph`` を渡すと、その回へ足す（置き換え・取り外しが、同じ回へ候補を足す）。"""
        return await write_run(
            self.client,
            kind=self.kind,
            at=self.at,
            held=self.keys(held_iris),
            pointed=self.keys(pointed_iris),
            fingerprint=self.fingerprint,
            state=state,
            graph=graph,
        )

    async def drop_keys(self, graph: str, iris: Iterable[str]) -> None:
        """回から、いま引ける物を外す（候補を絞る）。"""
        await drop_keys(self.client, graph, self.keys(iris))

    async def set_state(self, graph: str, state: str) -> None:
        await set_state(self.client, graph, state)

    async def drop_run(self, graph: str) -> None:
        await drop_run(self.client, graph)

    async def rewrite_kind(self, graph: str, kind: str, at: str) -> None:
        await rewrite_kind(self.client, graph, kind, at)

    def target_hash(self, version_graph: str) -> str:
        return self.key_of(version_graph)

    async def index_set(self, dataset_key: str, graph: str, target: str | None = None) -> None:
        """索引へ（データセットの鍵 → 回）。``target`` は対象の版のグラフの名前（鍵つきのハッシュにして持つ）。"""
        extra = f' ; <{P_TARGET}> "{self.target_hash(target)}"' if target else ""
        await self.client.sparql_update(
            f"DELETE WHERE {{ GRAPH <{INDEX_GRAPH}> {{ <{dataset_key}> ?p ?o }} }} ; "
            f"INSERT DATA {{ GRAPH <{INDEX_GRAPH}> {{ <{dataset_key}> <{P_RUN}> <{graph}>{extra} }} }}"
        )

    async def index_get(self, dataset_key: str) -> str | None:
        return await index_get(self.client, dataset_key)

    async def index_drop(self, dataset_key: str) -> None:
        await index_forget(self.client, dataset_key)

    async def index_target(self, dataset_key: str) -> str | None:
        return await index_target(self.client, dataset_key)


async def index_get(reader: Any, dataset_key: str) -> str | None:
    data = await reader.sparql_select(
        f"SELECT ?g WHERE {{ GRAPH <{INDEX_GRAPH}> {{ <{dataset_key}> <{P_RUN}> ?g }} }} LIMIT 1"
    )
    rows = _rows(data)
    return rows[0]["g"]["value"] if rows else None


async def migrate_withdrawn(client: Any, make_job: Any) -> list[str]:
    """上げた直後（契約 §6.7）: 取り下げ済みで、まだ控えの無いデータセットに、成り立った控えを作る。
    本体が内側に在るので作れる（「いつ」は旗の取り下げの時刻）。削除済みの物・型の前に外した線と用語は作れない
    （残す穴）。順は、秘密 → 内側の控え →（そのあとで）孤児の片付け・掃除・外側の合わせ。冪等（索引で見分ける）。

    ``make_job(at) -> RetireJob``。作った物のデータセットの鍵を返す。"""
    data = await client.sparql_select(
        f"SELECT ?k ?t ?lg WHERE {{ GRAPH <{substrate.CONTROL_GRAPH_IRI}> {{ "
        f'?k <{substrate.STATUS_PREDICATE}> "{substrate.STATUS_RETRACTED}" ; '
        f"<{substrate.INVALIDATED_PREDICATE}> ?t . "
        f"OPTIONAL {{ ?k <{substrate.LIVE_GRAPH_PREDICATE}> ?lg }} }} }} ORDER BY ?k"
    )
    made: list[str] = []
    for b in _rows(data):
        key, at = b["k"]["value"], b["t"]["value"]
        did = substrate.dataset_id_of_key(key)
        if did is None or not _ISO.match(at):
            continue
        job = make_job(at)
        if await index_get(client, key) is not None:
            continue
        graphs = [
            b["lg"]["value"] if "lg" in b else key,
            substrate.ontology_graph_iri(did),
            substrate.meta_graph_iri(did),
            substrate.moved_graph_iri(did),
        ]
        held: set[str] = set()
        pointed: set[str] = set()
        for g in graphs:
            for var, bucket in (("s", held), ("o", pointed)):
                d = await client.sparql_select(
                    f"SELECT DISTINCT ?{var} WHERE {{ GRAPH <{g}> {{ ?s ?p ?o }} FILTER(isIRI(?{var})) }}"
                )
                bucket.update(x[var]["value"] for x in _rows(d))
        pointed -= held
        if not held and not pointed:
            continue
        run = await job.write_run(held, pointed, STATE_SETTLED)
        await job.index_set(key, run)
        made.append(key)
    return made


async def pending_runs(client: Any) -> list[RunInfo]:
    """書きかけの回の一覧（起動時の片付けが読む）。"""
    return [r for r in await list_runs(client) if r.state == STATE_PENDING]


async def run_key_count(reader: Any, graph: str) -> int:
    """回に残っている鍵の数（候補を絞って 0 になった回は消す）。"""
    _check_graph(graph, RETIRED_RUN_BASE)
    data = await reader.sparql_select(
        f"SELECT (COUNT(?k) AS ?c) WHERE {{ GRAPH <{graph}> {{ ?n <{P_KEY}> ?k }} }}"
    )
    rows = _rows(data)
    return int(rows[0]["c"]["value"]) if rows else 0


async def index_forget(client: Any, dataset_key: str) -> None:
    """索引の行を消す（片付けた回の分）。"""
    await client.sparql_update(
        f"DELETE WHERE {{ GRAPH <{INDEX_GRAPH}> {{ <{dataset_key}> ?p ?o }} }}"
    )


async def index_target(reader: Any, dataset_key: str) -> str | None:
    data = await reader.sparql_select(
        f"SELECT ?t WHERE {{ GRAPH <{INDEX_GRAPH}> {{ <{dataset_key}> <{P_TARGET}> ?t }} }} LIMIT 1"
    )
    rows = _rows(data)
    return rows[0]["t"]["value"] if rows else None


async def dataset_status(reader: Any, key: str) -> set[str]:
    """内側の旗（``promoted``／``retracted`` …）。無ければ空。"""
    data = await reader.sparql_select(
        f"SELECT ?s WHERE {{ GRAPH <{substrate.CONTROL_GRAPH_IRI}> {{ "
        f"<{key}> <{substrate.STATUS_PREDICATE}> ?s }} }}"
    )
    return {b["s"]["value"] for b in _rows(data)}


async def refine_pending(
    client: Any, scope_hashes: set[str], exclude: Iterable[str] = ()
) -> dict[str, list[str]]:
    """起動時の片付けの後半（外側の合わせのあと）。置き換え・取り外しの書きかけの回から、外側で今も
    引ける ID（鍵のハッシュが一致する物）を外す。残りが無ければ回を消す（操作は成り立たなかった）。
    残れば成り立たせる。ID の値は要らない（回の鍵と、外側の ID のハッシュを突き合わせる）。"""
    out: dict[str, list[str]] = {"dropped": [], "settled": []}
    skip = set(exclude)  # 進行中の操作の回（触らない）
    for r in await pending_runs(client):
        if r.graph in skip:
            continue
        data = await client.sparql_select(
            f"SELECT ?k WHERE {{ GRAPH <{r.graph}> {{ ?n <{P_KEY}> ?k }} }}"
        )
        keys = {b["k"]["value"] for b in _rows(data)}
        still = keys & scope_hashes
        if still:
            await drop_keys(client, r.graph, still)
        if len(keys) - len(still) <= 0:
            await drop_run(client, r.graph)
            out["dropped"].append(r.graph)
        else:
            await set_state(client, r.graph, STATE_SETTLED)
            out["settled"].append(r.graph)
    return out


async def index_entries(reader: Any) -> dict[str, str]:
    """索引の全部（鍵 → 回のグラフ）。"""
    data = await reader.sparql_select(
        f"SELECT ?k ?g WHERE {{ GRAPH <{INDEX_GRAPH}> {{ ?k <{P_RUN}> ?g }} }}"
    )
    return {b["k"]["value"]: b["g"]["value"] for b in _rows(data)}


async def resolve_pending(client: Any) -> dict[str, list[str]]:
    """起動時の片付け（契約 §7.1）の前半（外側の合わせの前）。

    * 取り下げ・削除の回（索引にデータセットの鍵が在る）: 内側が公開のまま → 回と索引を消す（成り立った回の
      取り残しも。秘密が止まっている間に戻した場合を含む）／取り下げ済み → 書きかけなら回を消して、あとの
      移行（``migrate_withdrawn``）が内側の本体から作り直す／それ以外（墓標＝削除済み）→ 書きかけなら成り立たせる。
    * 置き換え・取り外しの書きかけの回は、ここでは触らない（``deferred``）。外側の合わせのあと
      :func:`refine_pending` が、外側で今も引ける ID を外してから成り立たせる（操作が成り立たなかったなら消える）。
    索引は、片付けた回の分を消す。何をしたかを返す（``dropped``・``rebuilt``・``settled``・``deferred``）。"""
    out: dict[str, list[str]] = {"dropped": [], "rebuilt": [], "settled": [], "deferred": []}
    entries = await index_entries(client)
    pend = {r.graph: r for r in await pending_runs(client)}
    for key, run in sorted(entries.items()):
        if substrate.dataset_id_of_key(key) is None:
            continue
        status = await dataset_status(client, key)
        if substrate.STATUS_PROMOTED in status:
            await drop_run(client, run)
            await index_forget(client, key)
            out["dropped"].append(run)
            pend.pop(run, None)
        elif run in pend:
            if substrate.STATUS_RETRACTED in status:
                await drop_run(client, run)
                await index_forget(client, key)
                out["rebuilt"].append(run)
            else:
                await set_state(client, run, STATE_SETTLED)
                await index_forget(client, key)
                out["settled"].append(run)
            pend.pop(run, None)
    for run in pend:
        out["deferred"].append(run)
    # 置き換え・取り外しの回に付いた索引（取り外しの一時の索引）は、外側の合わせのあとで消える
    return out
