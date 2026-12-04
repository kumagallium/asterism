"""記録をストアへ書く・読む部品。

ADR ``docs/architecture/proposal-confirmation-model.md`` §「記録の札」「置かれているかの写し」。
内側のストアの記録のグラフ :data:`asterism.records.RECORDS_GRAPH` に書く。

* ``person_ticket`` / ``machine_ticket`` — 札を開き、閉じるときに確かめを閉じて（``settle``）、
  置かれているかを写す。操作が失敗したら取りやめる（``abort``）。**札を閉じる書き込みの失敗は
  操作を失敗にしない**（今の正は書けている。起動時の片づけが追いつく）
* :func:`begin` — ①確かめを書きかけで書く（1 回の更新）
* :func:`sync_placements` — 置かれているかの写し。ストアの 4 種類を読み、最新の置いた記録との
  差だけを足す。**読みから書きまでをプロセスに 1 つの錠の中で**行う
* :func:`first_copy` — 最初の写し（前から在る物に ``pre-model``）と、済んだ印 T0
* 読む関数（引く口が使う）と、検査 :func:`check`

置いた記録は、確かめの記録を読まず・作らず・変えない。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import weakref
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from asterism import outer_marks
from asterism import record_ticket as rt
from asterism import records as rec
from asterism.crosswalk import XW

logger = logging.getLogger(__name__)

_PROV: Final[str] = "http://www.w3.org/ns/prov#"
_XSD: Final[str] = "http://www.w3.org/2001/XMLSchema#"
_RDF_TYPE: Final[str] = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"

#: 最初の写しが済んだ印（記録のグラフに 1 件）。
FIRST_COPY_NODE: Final[str] = rec.RESOURCE_BASE + "state/first-copy"
FIRST_COPY_PROP: Final[str] = rec.rec("firstCopyDoneAt")
#: 型の前からある物への記録付け（Step 3）が済んだ印（記録のグラフに 1 件。値は T0）。
BACKFILL_NODE: Final[str] = rec.RESOURCE_BASE + "state/backfill"
BACKFILL_PROP: Final[str] = rec.rec("backfillDoneAt")
#: 最初に記録付けを実行したときの確かめる人（``<種類>:<名前>``）。ID に入るので、あとから変えない。
BACKFILL_CONFIRMER_PROP: Final[str] = rec.rec("backfillConfirmer")

#: 置かれているかの種類 → 事実の種類
_FACT_KIND_OF: Final[dict[str, str]] = {
    rt.KIND_LINES: rec.FACT_LINE,
    rt.KIND_TERMS: rec.FACT_TERM,
    rt.KIND_VERSIONS: rec.FACT_DESIGN,
    rt.KIND_CATALOG: rec.FACT_CATALOG_ITEM,
}

_CHUNK: Final[int] = 1500  # 最初の写しの 1 回の更新に入れる置いた記録の数


# ---------------------------------------------------------------------------
# 小さな部品


def _lit(value: str) -> str:
    esc = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{esc}"'


def _time_lit(value: str) -> str:
    return f'"{value}"^^<{_XSD}dateTime>'


def _iri(kind: str, rid: str) -> str:
    return rec.resource_iri(kind, rid)


def _check_iri(value: str) -> str:
    if any(c in value for c in '<>"{}|\\^` \n\r\t'):
        raise ValueError(f"unsafe IRI for a record: {value!r}")
    return value


_LOCKS: weakref.WeakKeyDictionary[Any, asyncio.Lock] = weakref.WeakKeyDictionary()
_last_at: list[str] = [""]


def _lock() -> asyncio.Lock:
    """写しの錠。イベントループごとに 1 つ（プロセスに 1 つの錠として働く）。"""
    loop = asyncio.get_running_loop()
    lock = _LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _LOCKS[loop] = lock
    return lock


def now_iso() -> str:
    """写した時刻。プロセスの中で単調に増える（同じ時刻を 2 度出さない）。"""
    cur = rec.normalize_time(datetime.now(UTC))
    if cur <= _last_at[0]:
        prev = datetime.strptime(_last_at[0], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
        cur = rec.normalize_time(prev + timedelta(microseconds=1))
    _last_at[0] = cur
    return cur


async def _rows(client: Any, query: str) -> list[dict[str, Any]]:
    res = await client.sparql_select(query)
    if not isinstance(res, dict):
        return []
    return list(res.get("results", {}).get("bindings", []))


async def _ask(client: Any, query: str) -> bool:
    data = await client.sparql_select(query)
    return bool(data.get("boolean")) if isinstance(data, dict) else False


def _v(row: dict[str, Any], name: str) -> str:
    cell = row.get(name)
    return str(cell.get("value", "")) if isinstance(cell, dict) else ""


# ---------------------------------------------------------------------------
# 事実のノード


def _fact_triples(fact: rt.FactRef) -> str:
    iri = _check_iri(_iri(rec.RESOURCE_FACT, fact.id))
    out = [
        f"<{iri}> <{_RDF_TYPE}> <{rec.rec(rec.CLASS_FACT)}> ; "
        f"<{rec.rec('factKind')}> {_lit(fact.kind)} ; <{rec.rec('factKey')}> {_lit(fact.key)}"
    ]
    p = fact.parts
    if fact.kind == rec.FACT_LINE:
        out.append(
            f"<{rec.rec('source')}> {_lit(p[0])} ; <{rec.rec('target')}> {_lit(p[1])} ; "
            f"<{rec.rec('relation')}> {_lit(p[2])}"
        )
    elif fact.kind == rec.FACT_TERM:
        out.append(f"<{rec.rec('term')}> {_lit(p[0])}")
    elif fact.kind == rec.FACT_DESIGN:
        out.append(f"<{rec.rec('dataset')}> {_lit(p[0])} ; <{rec.rec('version')}> {_lit(p[1])}")
    elif fact.kind == rec.FACT_QUESTION:
        out.append(f"<{rec.rec('question')}> {_lit(p[0])}")
    elif fact.kind == rec.FACT_LEDGER_PAIR:
        out.append(
            f"<{rec.rec('source')}> {_lit(p[0])} ; <{rec.rec('pairKey')}> {_lit(p[1])} ; "
            f"<{rec.rec('relation')}> {_lit(p[2])} ; <{rec.rec('bridge')}> true"
        )
    elif fact.kind == rec.FACT_CATALOG_ITEM:
        out.append(f"<{rec.rec('catalogItem')}> {_lit(p[0])}")
    return " ; ".join(out) + " ."


def _placement_triples(
    fact: rt.FactRef,
    outcome: str,
    at: str,
    *,
    by: str,
    reason: str,
    origin: str,
) -> tuple[str, str]:
    pid = rec.placement_id(fact.id, outcome, at)
    piri = _check_iri(_iri(rec.RESOURCE_PLACEMENT, pid))
    firi = _iri(rec.RESOURCE_FACT, fact.id)
    body = (
        f"<{piri}> <{_RDF_TYPE}> <{rec.rec(rec.CLASS_PLACEMENT)}> ; "
        f"<{rec.rec('fact')}> <{firi}> ; <{rec.rec('outcome')}> {_lit(outcome)} ; "
        f"<{_PROV}atTime> {_time_lit(at)} ; <{rec.rec('by')}> {_lit(by)} ; "
        f"<{rec.rec('reason')}> {_lit(reason)}"
    )
    if outcome == rec.PLACED:
        body += f" ; <{rec.rec('origin')}> {_lit(origin)}"
    return pid, body + " ."


# ---------------------------------------------------------------------------
# 置かれているかの読み（ストアの 4 種類）


async def read_store_facts(client: Any, store_kind: str) -> dict[str, rt.FactRef]:
    """ストアの種類ごとに、今ある事実を読む（問い 1 回）。"""
    from asterism import relation_store, shared_vocab, substrate
    from asterism.crosswalk_runtime import ALIGNMENT_GRAPH

    out: dict[str, rt.FactRef] = {}
    if store_kind == rt.KIND_LINES:
        rows = await _rows(
            client,
            f"SELECT ?s ?t ?r WHERE {{ GRAPH <{ALIGNMENT_GRAPH}> {{ "
            f"?a a <{XW}Alignment> ; <{XW}alignSource> ?s ; <{XW}alignTarget> ?t ; "
            f"<{XW}alignRelation> ?r }} }}",
        )
        for b in rows:
            s, t, r = _v(b, "s"), _v(b, "t"), _v(b, "r")
            if s and t and r:
                f = rt.line_fact(s, r, t)
                out[f.id] = f
    elif store_kind == rt.KIND_TERMS:
        rows = await _rows(
            client,
            f"SELECT DISTINCT ?s WHERE {{ GRAPH <{shared_vocab.SHARED_VOCAB_GRAPH}> {{ "
            f"?s a ?t . VALUES ?t {{ <http://www.w3.org/2000/01/rdf-schema#Class> "
            f"<http://www.w3.org/1999/02/22-rdf-syntax-ns#Property> }} }} }}",
        )
        for b in rows:
            iri = _v(b, "s")
            if iri:
                f = rt.term_fact(iri)
                out[f.id] = f
    elif store_kind == rt.KIND_VERSIONS:
        rows = await _rows(
            client,
            f"SELECT ?c ?lg WHERE {{ GRAPH <{substrate.CONTROL_GRAPH_IRI}> {{ "
            f'?c <{substrate.STATUS_PREDICATE}> "{substrate.STATUS_PROMOTED}" . '
            f"OPTIONAL {{ ?c <{substrate.LIVE_GRAPH_PREDICATE}> ?lg }} }} }}",
        )
        for b in rows:
            key = _v(b, "c")
            did = substrate.dataset_id_of_key(key)
            if did is None:
                continue  # 線のグラフ・ハブの旗は版の事実ではない
            f = rt.design_fact(did, _v(b, "lg") or key)
            out[f.id] = f
    elif store_kind == rt.KIND_CATALOG:
        rows = await _rows(
            client,
            f"SELECT DISTINCT ?s WHERE {{ GRAPH <{relation_store.CATALOG_GRAPH}> {{ "
            f"?s a <{relation_store.RELATION_ENTRY}> }} }}",
        )
        for b in rows:
            iri = _v(b, "s")
            if iri:
                f = rt.catalog_fact(iri)
                out[f.id] = f
    else:
        raise ValueError(f"unknown store kind: {store_kind}")
    return out


async def read_last_placements(
    client: Any, fact_kinds: Iterable[str]
) -> dict[str, tuple[str, str, str]]:
    """事実ごとの、最新の置いた記録 ``(結果, 写した時刻, 記録の ID)``。同じ時刻は外した側が勝つ。"""
    kinds = " ".join(_lit(k) for k in sorted(set(fact_kinds)))
    rows = await _rows(
        client,
        f"SELECT ?f ?o ?at ?pl WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ "
        f"?pl a <{rec.rec(rec.CLASS_PLACEMENT)}> ; <{rec.rec('fact')}> ?f ; "
        f"<{rec.rec('outcome')}> ?o ; <{_PROV}atTime> ?at . "
        f"?f <{rec.rec('factKind')}> ?k . VALUES ?k {{ {kinds} }} }} }}",
    )
    best: dict[str, tuple[tuple[str, int, str], tuple[str, str, str]]] = {}
    for b in rows:
        firi, outcome, at, pl = _v(b, "f"), _v(b, "o"), _v(b, "at"), _v(b, "pl")
        fid = firi.rsplit("/", 1)[-1]
        key = (rec.normalize_time(at), 0 if outcome == rec.PLACED else 1, pl)
        prev = best.get(fid)
        if prev is None or key > prev[0]:
            best[fid] = (key, (outcome, at, pl.rsplit("/", 1)[-1]))
    return {fid: v for fid, (_, v) in best.items()}


async def first_copy_done_at(client: Any) -> str | None:
    rows = await _rows(
        client,
        f"SELECT ?t WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ "
        f"<{FIRST_COPY_NODE}> <{FIRST_COPY_PROP}> ?t }} }}",
    )
    return _v(rows[0], "t") if rows else None


async def backfill_done_at(client: Any) -> str | None:
    """記録付け（Step 3）が済んだ印。無ければ ``None``。"""
    rows = await _rows(
        client,
        f"SELECT ?t WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ "
        f"<{BACKFILL_NODE}> <{BACKFILL_PROP}> ?t }} }}",
    )
    return _v(rows[0], "t") if rows else None


async def backfill_confirmer(client: Any) -> tuple[str, str] | None:
    """最初に実行したときの確かめる人。まだ実行していなければ ``None``。"""
    rows = await _rows(
        client,
        f"SELECT ?t WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ "
        f"<{BACKFILL_NODE}> <{BACKFILL_CONFIRMER_PROP}> ?t }} }}",
    )
    if not rows:
        return None
    kind, _, name = _v(rows[0], "t").partition(":")
    return (kind, name)


# ---------------------------------------------------------------------------
# 置かれているかの写し


class CopyResult:
    """写しの結果（足した置いた記録の数）。"""

    def __init__(self) -> None:
        self.placed = 0
        self.removed = 0
        self.refused = 0
        self.updates = 0


def _owner_of(
    fid: str,
    ticket: rt.RecordTicket | None,
    note_of: Any,
) -> tuple[rt.RecordTicket | None, Any]:
    """差の持ち主の札と知らせ。自分の札に知らせが無ければ、開いているほかの札を引く。

    ほかの札が先に閉じて写しを走らせたとき、まだ開いている札が置いた物を ``observed`` に
    しないため。どの札にも無いときだけ ``(None, None)``（呼び手が ``observed`` にする）。
    """
    if ticket is not None:
        note = note_of(ticket, fid)
        if note is not None:
            return ticket, note
    for other in rt.open_tickets():
        if other is ticket:
            continue
        note = note_of(other, fid)
        if note is not None:
            return other, note
    return None, None


async def sync_placements(
    client: Any,
    ticket: rt.RecordTicket | None = None,
    *,
    kinds: Iterable[str] | None = None,
    extra_update: str = "",
) -> CopyResult:
    """置かれているかを写す。**錠の中で読みから書きまでを行う**。差だけを 1 回の更新で足す。

    ``kinds`` が無ければ札が触った種類（札も無ければ 4 種類）。``extra_update`` は、同じ更新に
    乗せる別の文（確かめを ``settled`` にする文）。差が無く ``extra_update`` も無ければ書かない。
    """
    result = CopyResult()
    todo = sorted(
        set(kinds if kinds is not None else (ticket.touched if ticket else rt.STORE_KINDS))
    )
    refused = list(ticket.refused.values()) if ticket else []
    resolutions = list(ticket.resolutions) if ticket else []
    if not todo and not extra_update and not refused and not resolutions:
        return result
    async with _lock():
        pre_model = (await first_copy_done_at(client)) is None if todo else False
        parts: list[str] = []
        at = now_iso()
        by_ticket = ticket.by_label() if ticket else "observed"
        for sk in todo:
            store = await read_store_facts(client, sk)
            last = await read_last_placements(client, [_FACT_KIND_OF[sk]])
            for fid, f in sorted(store.items()):
                cur = last.get(fid)
                if cur is not None and cur[0] == rec.PLACED:
                    continue
                owner, note = _owner_of(fid, ticket, rt.RecordTicket.placed_note)
                if pre_model:
                    origin = rec.ORIGIN_PRE_MODEL
                elif owner is not None and note is not None:
                    origin = owner.origin_for(fid)
                else:
                    origin = rec.ORIGIN_OBSERVED
                _, body = _placement_triples(
                    f,
                    rec.PLACED,
                    at,
                    by=owner.by_label() if owner is not None else "observed",
                    reason=note.reason if note is not None else "",
                    origin=origin,
                )
                parts.append(_fact_triples(f))
                parts.append(body)
                result.placed += 1
            gone = [
                fid
                for fid, cur in sorted(last.items())
                if cur[0] == rec.PLACED and fid not in store
            ]
            known = await _known_facts(client, sk, gone) if gone else {}
            for fid in gone:
                f = known.get(fid)
                if f is None:
                    continue
                owner, note = _owner_of(fid, ticket, rt.RecordTicket.removed_note)
                _, body = _placement_triples(
                    f,
                    rec.REMOVED,
                    at,
                    by=owner.by_label() if owner is not None else "observed",
                    reason=note.reason if note is not None else "",
                    origin="",
                )
                parts.append(body)
                result.removed += 1
        if refused:
            last_pairs = await _last_for_facts(client, [n.fact.id for n in refused])
        for note in refused:
            cur = last_pairs.get(note.fact.id)
            if cur is not None and cur[0] == rec.REFUSED and cur[3] == note.reason:
                continue  # 台帳の `store` 欄が変わっていない（同じ断り）
            _, body = _placement_triples(
                note.fact, rec.REFUSED, at, by=by_ticket, reason=note.reason, origin=""
            )
            parts.append(_fact_triples(note.fact))
            parts.append(body)
            result.refused += 1
        if resolutions:
            last_res = await _last_resolutions(client, [pair.id for pair, _ in resolutions])
        for pair, line in dict(((p.id, (p, ln)) for p, ln in resolutions)).values():
            if last_res.get(pair.id) == line.id:
                continue  # 結び先が変わっていない
            rid = rec.resolution_id(pair.id, line.id, at)
            parts.append(_fact_triples(pair))
            parts.append(_fact_triples(line))
            parts.append(
                f"<{_iri(rec.RESOURCE_RESOLUTION, rid)}> <{_RDF_TYPE}> "
                f"<{rec.rec(rec.CLASS_RESOLUTION)}> ; "
                f"<{rec.rec('pair')}> <{_iri(rec.RESOURCE_FACT, pair.id)}> ; "
                f"<{rec.rec('line')}> <{_iri(rec.RESOURCE_FACT, line.id)}> ; "
                f"<{_PROV}atTime> {_time_lit(at)} ."
            )
        statements: list[str] = []
        if parts:
            statements.append(
                f"INSERT DATA {{ GRAPH <{rec.RECORDS_GRAPH}> {{ {' '.join(parts)} }} }}"
            )
        if extra_update:
            statements.append(extra_update)
        if statements:
            await client.sparql_update(" ;\n".join(statements))
            result.updates = 1
    return result


async def _last_for_facts(client: Any, fact_ids: list[str]) -> dict[str, tuple[str, str, str, str]]:
    """指定した事実の最新の置いた記録 ``(結果, 時刻, 記録の ID, 理由)``。"""
    values = " ".join(f"<{_iri(rec.RESOURCE_FACT, f)}>" for f in sorted(set(fact_ids)))
    rows = await _rows(
        client,
        f"SELECT ?f ?o ?at ?pl ?re WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ "
        f"?pl a <{rec.rec(rec.CLASS_PLACEMENT)}> ; <{rec.rec('fact')}> ?f ; "
        f"<{rec.rec('outcome')}> ?o ; <{_PROV}atTime> ?at ; <{rec.rec('reason')}> ?re . "
        f"VALUES ?f {{ {values} }} }} }}",
    )
    best: dict[str, tuple[tuple[str, int, str], tuple[str, str, str, str]]] = {}
    for b in rows:
        fid = _v(b, "f").rsplit("/", 1)[-1]
        o, at, pl = _v(b, "o"), _v(b, "at"), _v(b, "pl")
        key = (rec.normalize_time(at), 0 if o == rec.PLACED else 1, pl)
        prev = best.get(fid)
        if prev is None or key > prev[0]:
            best[fid] = (key, (o, at, pl.rsplit("/", 1)[-1], _v(b, "re")))
    return {fid: v for fid, (_, v) in best.items()}


async def _last_resolutions(client: Any, pair_ids: list[str]) -> dict[str, str]:
    """組ごとの、最新の結び先の線の事実の ID。"""
    values = " ".join(f"<{_iri(rec.RESOURCE_FACT, f)}>" for f in sorted(set(pair_ids)))
    rows = await _rows(
        client,
        f"SELECT ?pa ?li ?at ?r WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ "
        f"?r a <{rec.rec(rec.CLASS_RESOLUTION)}> ; <{rec.rec('pair')}> ?pa ; "
        f"<{rec.rec('line')}> ?li ; <{_PROV}atTime> ?at . VALUES ?pa {{ {values} }} }} }}",
    )
    best: dict[str, tuple[tuple[str, str], str]] = {}
    for b in rows:
        pa = _v(b, "pa").rsplit("/", 1)[-1]
        key = (rec.normalize_time(_v(b, "at")), _v(b, "r"))
        if pa not in best or key > best[pa][0]:
            best[pa] = (key, _v(b, "li").rsplit("/", 1)[-1])
    return {pa: v for pa, (_, v) in best.items()}


async def _known_facts(client: Any, store_kind: str, gone: list[str]) -> dict[str, rt.FactRef]:
    """外した記録を書くために、事実のノードの鍵の部品を記録から読み戻す（問い 1 回）。"""
    values = " ".join(f"<{_iri(rec.RESOURCE_FACT, fid)}>" for fid in gone)
    rows = await _rows(
        client,
        f"SELECT ?f ?k ?p ?o WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ "
        f"?f <{rec.rec('factKind')}> ?k . ?f ?p ?o . VALUES ?f {{ {values} }} }} }}",
    )
    acc: dict[str, dict[str, str]] = defaultdict(dict)
    kinds: dict[str, str] = {}
    for b in rows:
        fid = _v(b, "f").rsplit("/", 1)[-1]
        kinds[fid] = _v(b, "k")
        acc[fid][_v(b, "p")] = _v(b, "o")
    out: dict[str, rt.FactRef] = {}
    for fid in gone:
        d = acc.get(fid)
        if not d:
            continue
        ref = _ref_from_props(kinds[fid], d)
        if ref is not None:
            out[fid] = ref
    return out


def _ref_from_props(kind: str, d: dict[str, str]) -> rt.FactRef | None:
    g = lambda name: d.get(rec.rec(name), "")  # noqa: E731
    if kind == rec.FACT_LINE:
        return rt.FactRef(kind, (g("source"), g("target"), g("relation")))
    if kind == rec.FACT_TERM:
        return rt.FactRef(kind, (g("term"),))
    if kind == rec.FACT_DESIGN:
        return rt.FactRef(kind, (g("dataset"), g("version")))
    if kind == rec.FACT_CATALOG_ITEM:
        return rt.FactRef(kind, (g("catalogItem"),))
    if kind == rec.FACT_QUESTION:
        return rt.FactRef(kind, (g("question"),))
    if kind == rec.FACT_LEDGER_PAIR:
        return rt.FactRef(kind, (g("source"), g("pairKey"), g("relation")), bridge=True)
    return None


async def first_copy(client: Any) -> dict[str, int]:
    """最初の写し。印（T0）が無いときだけ、前から在る物の全部に「置かれた・``pre-model``」を足す。

    小分けの更新（途中で止めても、次の起動が続きから足りない分を足す）。終わったら印を 1 件書く。
    **どの札よりも先に**走らせる。印があれば何もしない。"""
    done = await first_copy_done_at(client)
    if done is not None:
        return {"skipped": 1}
    counts: dict[str, int] = {}
    async with _lock():
        for sk in rt.STORE_KINDS:
            store = await read_store_facts(client, sk)
            last = await read_last_placements(client, [_FACT_KIND_OF[sk]])
            need = [
                f for fid, f in sorted(store.items()) if (last.get(fid) or ("",))[0] != rec.PLACED
            ]
            counts[sk] = len(need)
            for i in range(0, len(need), _CHUNK):
                at = now_iso()
                parts: list[str] = []
                for f in need[i : i + _CHUNK]:
                    parts.append(_fact_triples(f))
                    parts.append(
                        _placement_triples(
                            f, rec.PLACED, at, by="observed", reason="", origin=rec.ORIGIN_PRE_MODEL
                        )[1]
                    )
                await client.sparql_update(
                    f"INSERT DATA {{ GRAPH <{rec.RECORDS_GRAPH}> {{ {' '.join(parts)} }} }}"
                )
        t0 = now_iso()
        await client.sparql_update(
            f"INSERT DATA {{ GRAPH <{rec.RECORDS_GRAPH}> {{ "
            f"<{FIRST_COPY_NODE}> <{FIRST_COPY_PROP}> {_time_lit(t0)} }} }}"
        )
    return counts


# ---------------------------------------------------------------------------
# 確かめ（①と③・取りやめ）


def _agent_iri(kind: str, name: str, self_reported: bool = False) -> tuple[str, str]:
    aid = rec.agent_id(kind, name, self_reported)
    iri = _iri(rec.RESOURCE_AGENT, aid)
    return iri, (
        f"<{iri}> <{_RDF_TYPE}> <{rec.rec(rec.CLASS_AGENT)}> ; "
        f"<{rec.rec('agentKind')}> {_lit(kind)} ; <{rec.rec('agentName')}> {_lit(name)} ; "
        f"<{rec.rec('selfReported')}> {'true' if self_reported else 'false'} ."
    )


def _confirmation_triples(
    ticket: rt.RecordTicket, now: str, start: int = 0, *, state: str = rec.STATE_PENDING
) -> tuple[str, list[str], list[str]]:
    """確かめの宣言（``start`` 番目から）から、①で書く文（1 つの ``INSERT DATA`` の中身）と、
    確かめ・提案の IRI。"""
    if ticket.confirmer is None:
        raise ValueError("a person ticket needs a confirmer")
    parts: list[str] = []
    confirmations: list[str] = []
    proposals: list[str] = []
    entry = ticket.entry if ticket.entry in rec.ENTRIES else rec.ENTRY_UNKNOWN
    bkey = ticket.batch_key or f"ticket:{ticket.id}"
    bid = rec.batch_id(entry, bkey)
    biri = _iri(rec.RESOURCE_BATCH, bid)
    s_iri, s_trip = _agent_iri(*ticket.sender)
    parts.append(s_trip)
    btrip = (
        f"<{biri}> <{_RDF_TYPE}> <{rec.rec(rec.CLASS_BATCH)}> ; "
        f"<{rec.rec('entry')}> {_lit(entry)} ; <{rec.rec('batchKey')}> {_lit(bkey)} ; "
        f"<{_PROV}startedAtTime> {_time_lit(ticket.opened_at or now)} ; "
        f"<{rec.rec('sender')}> <{s_iri}>"
    )
    if ticket.round_kind:
        btrip += f" ; <{rec.rec('roundKind')}> {_lit(ticket.round_kind)}"
    if ticket.count is not None:
        btrip += f" ; <{rec.rec('count')}> {ticket.count}"
    parts.append(btrip + " .")
    by_iri, by_trip = _agent_iri(*ticket.confirmer)
    parts.append(by_trip)
    for d in ticket.declarations[start:]:
        target_id: str
        triple_target: str
        if d.on == "proposal":
            if d.proposal_id:
                target_id = d.proposal_id
            else:
                if d.fact is None:
                    raise ValueError("a proposal declaration needs a fact")
                p_iri, p_trip = _agent_iri(*d.proposer)
                parts.append(p_trip)
                parts.append(_fact_triples(d.fact))
                pid = rec.proposal_id(
                    d.says or "relation",
                    d.fact.id,
                    rec.agent_id(d.proposer[0], d.proposer[1], False),
                    bid,
                )
                piri = _iri(rec.RESOURCE_PROPOSAL, pid)
                ptrip = (
                    f"<{piri}> <{_RDF_TYPE}> <{rec.rec(rec.CLASS_PROPOSAL)}> ; "
                    f"<{rec.rec('says')}> {_lit(d.says or 'relation')} ; "
                    f"<{rec.rec('fact')}> <{_iri(rec.RESOURCE_FACT, d.fact.id)}> ; "
                    f"<{rec.rec('by')}> <{p_iri}> ; <{rec.rec('batch')}> <{biri}>"
                )
                for e in d.evidence:
                    ptrip += f" ; <{rec.rec('evidence')}> {_lit(e)}"
                if d.evidence_text:
                    ptrip += f" ; <{rec.rec('evidenceText')}> {_lit(d.evidence_text)}"
                for f in d.presupposes:
                    parts.append(_fact_triples(f))
                    ptrip += f" ; <{rec.rec('presupposes')}> <{_iri(rec.RESOURCE_FACT, f.id)}>"
                for f in d.replaces:
                    parts.append(_fact_triples(f))
                    ptrip += f" ; <{rec.rec('replaces')}> <{_iri(rec.RESOURCE_FACT, f.id)}>"
                if d.detail:
                    ptrip += f" ; <{rec.rec('detail')}> {_lit(d.detail)}"
                parts.append(ptrip + " .")
                proposals.append(piri)
                target_id = pid
            triple_target = f"<{rec.rec('of')}> <{_iri(rec.RESOURCE_PROPOSAL, target_id)}>"
        elif d.on == "fact":
            if d.fact is None:
                raise ValueError("a fact declaration needs a fact")
            parts.append(_fact_triples(d.fact))
            target_id = d.fact.id
            triple_target = f"<{rec.rec('aboutFact')}> <{_iri(rec.RESOURCE_FACT, target_id)}>"
        elif d.on == "batch":
            tb = rec.batch_id(d.batch_entry or entry, d.batch_key or bkey)
            target_id = tb
            triple_target = f"<{rec.rec('aboutBatch')}> <{_iri(rec.RESOURCE_BATCH, tb)}>"
        else:
            raise ValueError(f"unknown declaration target: {d.on}")
        cid = rec.confirmation_id(d.verb, target_id, d.at)
        ciri = _iri(rec.RESOURCE_CONFIRMATION, cid)
        ctrip = (
            f"<{ciri}> <{_RDF_TYPE}> <{rec.rec(rec.CLASS_CONFIRMATION)}> ; "
            f"<{rec.rec('verb')}> {_lit(d.verb)} ; {triple_target} ; "
            f"<{rec.rec('kind')}> {_lit(d.kind)} ; <{rec.rec('by')}> <{by_iri}> ; "
            f"<{rec.rec('confirmedAt')}> {_time_lit(rec.normalize_time(d.at))} ; "
            f"<{_PROV}generatedAtTime> {_time_lit(now)} ; "
            f"<{rec.rec('state')}> {_lit(state)}"
        )
        if d.era:
            ctrip += f" ; <{rec.rec('era')}> {_lit(d.era)}"
        if d.basis:
            ctrip += f" ; <{rec.rec('basis')}> {_lit(d.basis)}"
        if d.intent:
            ctrip += f" ; <{rec.rec('intent')}> {_lit(d.intent)}"
        if d.outcome:
            ctrip += f" ; <{rec.rec('outcome')}> {_lit(d.outcome)}"
        if d.count is not None:
            ctrip += f" ; <{rec.rec('count')}> {d.count}"
        if d.fact is not None and d.on == "proposal":
            ctrip += (
                f" ; <{rec.rec('fingerprint')}> "
                f"{_lit(rec.fingerprint(d.fact.key, d.evidence, d.evidence_text))}"
            )
        ctrip += f" ; <{rec.rec('inBatch')}> <{biri}>"
        parts.append(ctrip + " .")
        confirmations.append(ciri)
    return " ".join(parts), confirmations, proposals


async def begin(client: Any, ticket: rt.RecordTicket) -> None:
    """①確かめを書きかけ（``pending``）で書く。**1 回の更新**。宣言が無ければ何も書かない。

    失敗は呼び手へ上げる（その操作を失敗にする。今の正には何も書いていない）。

    1 つの札で複数回呼べる（論文の ✓ は、版の確かめを公開の前に・行の確かめを下書きの確定の前に
    書く）。2 回目からは、まだ書いていない宣言だけを書く。"""
    start = ticket.begun
    if len(ticket.declarations) <= start:
        return
    if start == 0:
        # 再送: 同じ入口・同じ事実に残っている古い書きかけを先に片づける（失敗しても操作は続ける）
        try:
            await sweep_stale_for(client, ticket)
        except Exception:
            logger.warning("record: could not sweep stale pending records", exc_info=True)
    body, confirmations, proposals = _confirmation_triples(ticket, now_iso(), start)
    await client.sparql_update(f"INSERT DATA {{ GRAPH <{rec.RECORDS_GRAPH}> {{ {body} }} }}")
    ticket.written_confirmations = [*ticket.written_confirmations, *confirmations]
    ticket.written_proposals = [*ticket.written_proposals, *proposals]
    ticket.begun = len(ticket.declarations)


async def discard_written(client: Any, ticket: rt.RecordTicket, iris: list[str]) -> None:
    """①で書いた確かめのうち ``iris`` を、閉じる前に取りやめる（②が不成立で確かめが要らなく
    なったとき。札が ``settle`` で一緒に閉じてしまわないように）。書いた提案のうち、ほかの確かめが
    相手にしていない物も消す。"""
    iris = [i for i in iris if i in ticket.written_confirmations]
    if not iris:
        return
    stmt = _abort_by_iris(iris, await _proposals_of(client, iris))
    await client.sparql_update(stmt)
    ticket.written_confirmations = [i for i in ticket.written_confirmations if i not in iris]


def _settle_statement(ticket: rt.RecordTicket) -> str:
    return _settle_by_iris(ticket.written_confirmations)


def _settle_by_iris(iris: list[str]) -> str:
    if not iris:
        return ""
    values = " ".join(f"<{c}>" for c in iris)
    state = rec.rec("state")
    return (
        f"DELETE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ ?c <{state}> {_lit(rec.STATE_PENDING)} }} }} "
        f"INSERT {{ GRAPH <{rec.RECORDS_GRAPH}> {{ ?c <{state}> {_lit(rec.STATE_SETTLED)} }} }} "
        f"WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ ?c <{state}> {_lit(rec.STATE_PENDING)} }} "
        f"VALUES ?c {{ {values} }} }}"
    )


def _abort_statement(ticket: rt.RecordTicket) -> str:
    return _abort_by_iris(ticket.written_confirmations, ticket.written_proposals)


def _abort_by_iris(iris: list[str], proposals: list[str] | None = None) -> str:
    if not iris:
        return ""
    values = " ".join(f"<{c}>" for c in iris)
    stmt = (
        f"DELETE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ ?c ?p ?o }} }} "
        f"WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ ?c ?p ?o }} VALUES ?c {{ {values} }} }}"
    )
    if proposals:
        pv = " ".join(f"<{p}>" for p in proposals)
        # 別の確かめが相手にしている提案は消さない
        stmt += (
            f" ;\nDELETE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ ?p ?q ?r }} }} "
            f"WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ ?p ?q ?r }} VALUES ?p {{ {pv} }} "
            f"FILTER NOT EXISTS {{ GRAPH <{rec.RECORDS_GRAPH}> {{ ?c2 <{rec.rec('of')}> ?p }} }} }}"
        )
    return stmt


async def settle(client: Any, ticket: rt.RecordTicket) -> CopyResult:
    """③閉じる。確かめを ``settled`` に・置いた記録を足す。**1 回の更新**。"""
    return await sync_placements(client, ticket, extra_update=_settle_statement(ticket))


async def abort(client: Any, ticket: rt.RecordTicket) -> CopyResult:
    """②が失敗した。①で書いた確かめを消し、置かれているかの写しだけ行う（途中まで書かれた物・
    巻き戻された物を、そのまま写す）。**1 回の更新**。宣言していた事実が置かれていれば、その
    ``rec:origin`` は ``declared`` でなく ``aborted``。"""
    ticket.aborted = True
    return await sync_placements(client, ticket, extra_update=_abort_statement(ticket))


async def _close(client: Any, ticket: rt.RecordTicket, *, ok: bool) -> None:
    try:
        if ticket.leave_pending:
            await sync_placements(client, ticket)
        elif ok:
            await settle(client, ticket)
        else:
            await abort(client, ticket)
    except Exception:  # 閉じる書き込みの失敗は操作を失敗にしない（起動時の写しが追いつく）
        logger.warning(
            "record ticket %s: closing failed (will be caught up)", ticket.id, exc_info=True
        )
    finally:
        ticket.closed = True
        rt.unregister(ticket)
    # 足す向き: 札が触った物を外側へ合わせる。失敗しても操作は成功のまま（遅れとして残る）
    if ticket.touched or ticket.mirror_touched:
        await outer_marks.after_write(
            client, (), hub=outer_marks.MIRROR_HUB in ticket.mirror_touched
        )
    # 確かめの記録を書いた札は、置く・外すを伴わなくても、外側の確かめのグラフの作り直しを頼む
    # （裏の仕事・待たない）
    if ticket.written_confirmations:
        outer_marks.after_records(client)


async def _close_shielded(client: Any, ticket: rt.RecordTicket, *, ok: bool) -> None:
    """閉じる処理を、取り消し（スコープの取り消し・タスクの取り消し）から守って走らせる。

    取り消された操作の札を閉じ損ねると、途中まで書かれた物が置いた記録に写らない。
    """
    try:
        import anyio
    except ImportError:  # anyio が無い環境は asyncio の盾に落とす
        await asyncio.shield(_close(client, ticket, ok=ok))
        return
    with anyio.CancelScope(shield=True):
        await _close(client, ticket, ok=ok)


@contextlib.asynccontextmanager
async def _open(
    client: Any, ticket: rt.RecordTicket, *, do_begin: bool
) -> AsyncIterator[rt.RecordTicket]:
    ticket.opened_at = now_iso()
    rt.register_open(ticket)
    try:
        yield ticket
        if do_begin and ticket.declarations and not ticket.written_confirmations:
            # ①を書かずに宣言だけして閉じた（呼び手の誤り）。確かめは書かない
            logger.warning("record ticket %s: declarations were never begun", ticket.id)
    except BaseException:
        await _close_shielded(client, ticket, ok=False)
        raise
    else:
        await _close_shielded(client, ticket, ok=True)


def person_ticket(
    client: Any,
    entry: str,
    *,
    confirmer: tuple[str, str] = ("person", "local-user"),
    batch_key: str | None = None,
    sender: tuple[str, str] = (rec.AGENT_PERSON, "local-user"),
    round_kind: str = "",
    count: int | None = None,
) -> contextlib.AbstractAsyncContextManager[rt.RecordTicket]:
    """人の操作の札を開く（``async with``）。確かめを運べる。"""
    t = rt.RecordTicket(
        kind=rt.TICKET_PERSON,
        entry=entry,
        batch_key=batch_key,
        confirmer=confirmer,
        sender=sender,
        round_kind=round_kind,
        count=count,
    )
    return _open(client, t, do_begin=True)


def machine_ticket(
    client: Any,
    entry: str,
    *,
    origin: str = rec.ORIGIN_MACHINE_ADDED,
    batch_key: str | None = None,
) -> contextlib.AbstractAsyncContextManager[rt.RecordTicket]:
    """機械の処理の札を開く（``async with``）。確かめを持たない。``scripts/`` は入口 ``script``。"""
    t = rt.RecordTicket(
        kind=rt.TICKET_MACHINE, entry=entry, batch_key=batch_key, default_origin=origin
    )
    return _open(client, t, do_begin=False)


@contextlib.asynccontextmanager
async def adopt_or_open(
    client: Any,
    header_value: str | None,
    open_new: Any,
) -> AsyncIterator[rt.RecordTicket]:
    """ルートの入口。合言葉つきの札の ID が合えば、その札に乗る（新しい札を開かず、閉じもしない）。
    無ければ ``open_new()``（``person_ticket`` か ``machine_ticket`` の結果）で開く。"""
    matched, carried = rt.parse_header(header_value)
    if carried is not None:
        yield carried
        return
    if matched:
        # 合言葉は合うが札が閉じている・登録に無い。新しい札を開かず失敗する
        raise rt.TicketClosed("合言葉の合う記録の札は、もう閉じています")
    async with open_new() as t:
        yield t


# ---------------------------------------------------------------------------
# 読む（引く口・検査）


async def load_for_fold(
    client: Any, *, lean: bool = False
) -> tuple[
    list[rec.ProposalRecord],
    list[rec.ConfirmationRecord],
    list[rec.PlacementRecord],
    list[rec.ResolutionRecord],
]:
    """記録の全部を ``fold`` の入力にする。

    4 つの問い（提案・確かめ・置いた記録・結び）は並べて流す。``lean`` は、畳み方と外側へ添える
    確かめが読まない欄（置いた記録の ``rec:by``・``rec:reason``）を引かない（大きい記録の読みを
    軽くする。``PlacementRecord.by``・``reason`` は空になる）。"""
    R = rec.rec
    placement_cols = "?pl ?f ?o ?at ?og" if lean else "?pl ?f ?o ?at ?by ?re ?og"
    placement_required = (
        "" if lean else f"<{R('by')}> ?by ; <{R('reason')}> ?re ; "
    )
    prop_q = (
        f"SELECT ?p ?f ?k ?pre ?rep WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ "
        f"?p a <{R('Proposal')}> ; <{R('fact')}> ?f . ?f <{R('factKind')}> ?k . "
        f"OPTIONAL {{ ?p <{R('presupposes')}> ?pre }} "
        f"OPTIONAL {{ ?p <{R('replaces')}> ?rep }} }} }}"
    )
    conf_q = (
        f"SELECT ?c ?v ?of ?af ?ab ?at ?st ?kd ?bs ?era ?byk "
        f"WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ "
        f"?c a <{R('Confirmation')}> ; <{R('verb')}> ?v ; <{R('confirmedAt')}> ?at ; "
        f"<{R('state')}> ?st . OPTIONAL {{ ?c <{R('of')}> ?of }} "
        f"OPTIONAL {{ ?c <{R('aboutFact')}> ?af }} OPTIONAL {{ ?c <{R('aboutBatch')}> ?ab }} "
        # 足すだけの欄（外側へ添える確かめの種類）。畳み方は読まない
        f"OPTIONAL {{ ?c <{R('kind')}> ?kd }} OPTIONAL {{ ?c <{R('basis')}> ?bs }} "
        f"OPTIONAL {{ ?c <{R('era')}> ?era }} "
        f"OPTIONAL {{ ?c <{R('by')}> ?cby . ?cby <{R('agentKind')}> ?byk }} }} }}"
    )
    place_q = (
        f"SELECT {placement_cols} WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ "
        f"?pl a <{R('Placement')}> ; <{R('fact')}> ?f ; <{R('outcome')}> ?o ; "
        f"{placement_required}<{_PROV}atTime> ?at . "
        f"OPTIONAL {{ ?pl <{R('origin')}> ?og }} }} }}"
    )
    res_q = (
        f"SELECT ?r ?pa ?li ?at WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ "
        f"?r a <{R('Resolution')}> ; <{R('pair')}> ?pa ; <{R('line')}> ?li ; "
        f"<{_PROV}atTime> ?at }} }}"
    )
    prop_rows, c_rows, p_rows, r_rows = await asyncio.gather(
        _rows(client, prop_q), _rows(client, conf_q), _rows(client, place_q), _rows(client, res_q)
    )
    acc: dict[str, dict[str, Any]] = {}
    for b in prop_rows:
        pid = _v(b, "p").rsplit("/", 1)[-1]
        d = acc.setdefault(
            pid,
            {"fact": _v(b, "f").rsplit("/", 1)[-1], "kind": _v(b, "k"), "pre": set(), "rep": set()},
        )
        if _v(b, "pre"):
            d["pre"].add(_v(b, "pre").rsplit("/", 1)[-1])
        if _v(b, "rep"):
            d["rep"].add(_v(b, "rep").rsplit("/", 1)[-1])
    proposals = [
        rec.ProposalRecord(
            id=pid,
            fact=d["fact"],
            presupposes=tuple(sorted(d["pre"])),
            replaces=tuple(sorted(d["rep"])),
            fact_kind=d["kind"],
        )
        for pid, d in sorted(acc.items())
    ]
    confirmations: list[rec.ConfirmationRecord] = []
    for b in c_rows:
        cid = _v(b, "c").rsplit("/", 1)[-1]
        if _v(b, "of"):
            target, on_fact = _v(b, "of").rsplit("/", 1)[-1], False
        elif _v(b, "af"):
            target, on_fact = _v(b, "af").rsplit("/", 1)[-1], True
        else:
            target, on_fact = _v(b, "ab").rsplit("/", 1)[-1], False
        confirmations.append(
            rec.ConfirmationRecord(
                verb=_v(b, "v"),
                target=target,
                confirmed_at=_v(b, "at"),
                state=_v(b, "st"),
                id=cid,
                on_fact=on_fact,
                kind=_v(b, "kd"),
                basis=_v(b, "bs"),
                era=_v(b, "era"),
                by_kind=_v(b, "byk"),
            )
        )
    placements = [
        rec.PlacementRecord(
            fact=_v(b, "f").rsplit("/", 1)[-1],
            outcome=_v(b, "o"),
            at=_v(b, "at"),
            id=_v(b, "pl").rsplit("/", 1)[-1],
            origin=_v(b, "og"),
            by=_v(b, "by"),
            reason=_v(b, "re"),
        )
        for b in p_rows
    ]
    resolutions = [
        rec.ResolutionRecord(
            pair=_v(b, "pa").rsplit("/", 1)[-1],
            line=_v(b, "li").rsplit("/", 1)[-1],
            at=_v(b, "at"),
            id=_v(b, "r").rsplit("/", 1)[-1],
        )
        for b in r_rows
    ]
    return proposals, confirmations, placements, resolutions


async def load_readings(client: Any) -> list[rec.ReadingRecord]:
    """出どころの見立て（Step 3）。畳み方（:func:`asterism.records.fold`）の入力。"""
    R = rec.rec
    rows = await _rows(
        client,
        f"SELECT ?f ?o ?re WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ "
        f"?r a <{R(rec.CLASS_ORIGIN_READING)}> ; <{R('fact')}> ?f ; <{R('origin')}> ?o . "
        f"OPTIONAL {{ ?r <{R('reason')}> ?re }} }} }}",
    )
    return [
        rec.ReadingRecord(
            fact=_v(b, "f").rsplit("/", 1)[-1], origin=_v(b, "o"), reason=_v(b, "re")
        )
        for b in rows
    ]


async def load_verifications(client: Any) -> tuple[dict[str, rec.Verification], str | None]:
    """事実の ID → いま効いている 1 つの確かめ（``records.effective_verifications``）と、
    どの記録の時点か（読んだ記録の最も新しい時刻。記録から決まる値）。記録の全部を読んで畳む
    （外側へ添える確かめの種類の元）。"""
    (proposals, confirmations, placements, resolutions), readings = await asyncio.gather(
        load_for_fold(client, lean=True), load_readings(client)
    )
    times = [
        rec.normalize_time(c.confirmed_at) for c in confirmations if c.state == rec.STATE_SETTLED
    ]
    times += [rec.normalize_time(p.at) for p in placements]
    times += [rec.normalize_time(r.at) for r in resolutions]
    known = [t for t in times if t != rec.UNKNOWN_TIME]
    verifications = rec.effective_verifications(
        proposals, confirmations, placements, resolutions, readings
    )
    return verifications, (max(known) if known else None)


async def _fact_index(client: Any) -> dict[str, dict[str, Any]]:
    """事実の ID → ``{kind, parts(dict), bridge}``。"""
    rows = await _rows(
        client,
        f"SELECT ?f ?p ?o WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ "
        f"?f a <{rec.rec(rec.CLASS_FACT)}> ; ?p ?o }} }}",
    )
    out: dict[str, dict[str, Any]] = defaultdict(dict)
    for b in rows:
        fid = _v(b, "f").rsplit("/", 1)[-1]
        out[fid][_v(b, "p")] = _v(b, "o")
    view: dict[str, dict[str, Any]] = {}
    for fid, d in out.items():
        kind = d.get(rec.rec("factKind"), "")
        ref = _ref_from_props(kind, d)
        view[fid] = {
            "id": fid,
            "kind": kind,
            "key": d.get(rec.rec("factKey"), ""),
            "parts": list(ref.parts) if ref else [],
            "bridge": d.get(rec.rec("bridge"), "") == "true",
        }
    return view


async def list_placements(
    client: Any,
    *,
    fact: str | None = None,
    kind: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """置いた記録の行 ``{at, fact, outcome, by, reason, origin}``（新しい順）。"""
    _, _, placements, _ = await load_for_fold(client)
    index = await _fact_index(client)
    rows = []
    s = rec.normalize_time(since) if since else ""
    u = rec.normalize_time(until) if until else ""
    for p in placements:
        f = index.get(p.fact, {"id": p.fact, "kind": "", "key": "", "parts": [], "bridge": False})
        if fact and p.fact != fact:
            continue
        if kind and f["kind"] != kind:
            continue
        at = rec.normalize_time(p.at)
        if (s and at < s) or (u and at > u):
            continue
        rows.append(
            {
                "at": at,
                "fact": f,
                "outcome": p.outcome,
                "by": p.by,
                "reason": p.reason,
                "origin": p.origin,
                "id": p.id,
            }
        )
    rows.sort(key=lambda r: (r["at"], r["id"]), reverse=True)
    return rows[offset : offset + max(0, limit)]


def _tail(iri: str) -> str:
    return iri.rsplit("#", 1)[-1].rsplit("/", 1)[-1] or iri


def display_name(fact: dict[str, Any] | None) -> str:
    """事実の表示名（内側の口の見出し。線＝両端と関係の名前）。外へは出さない。"""
    if not fact:
        return ""
    p = list(fact.get("parts") or [])
    kind = fact.get("kind")
    if kind == rec.FACT_LINE and len(p) == 3:
        return f"{_tail(p[0])} -{_tail(p[2])}- {_tail(p[1])}"
    if kind == rec.FACT_LEDGER_PAIR and len(p) == 3:
        return f"{p[0]}: {p[1]} ({_tail(p[2])})"
    if kind == rec.FACT_DESIGN and p:
        return str(p[0])
    if p:
        return _tail(str(p[0]))
    return ""


def _with_display(fact: dict[str, Any] | None) -> dict[str, Any] | None:
    if fact is None:
        return None
    return {**fact, "display": display_name(fact)}


async def list_confirmations(
    client: Any,
    *,
    fact: str | None = None,
    entry: str | None = None,
    batch: str | None = None,
    verb: str | None = None,
    kind: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """確かめの行（どの入口でも同じ形）。新しい順。"""
    R = rec.rec
    rows = await _rows(
        client,
        f"SELECT ?c ?v ?kd ?era ?basis ?at ?gen ?st ?oc ?ccount ?of ?af ?ab ?pf ?says ?etext "
        f"?bk ?be ?bs ?bsk ?bsn ?bcount ?brk ?bstart ?by ?byk ?byn ?pbk ?pbn WHERE {{ "
        f"GRAPH <{rec.RECORDS_GRAPH}> {{ "
        f"?c a <{R('Confirmation')}> ; <{R('verb')}> ?v ; <{R('kind')}> ?kd ; "
        f"<{R('confirmedAt')}> ?at ; <{_PROV}generatedAtTime> ?gen ; <{R('state')}> ?st ; "
        f"<{R('by')}> ?by . ?by <{R('agentKind')}> ?byk ; <{R('agentName')}> ?byn . "
        f"OPTIONAL {{ ?c <{R('era')}> ?era }} OPTIONAL {{ ?c <{R('outcome')}> ?oc }} "
        f"OPTIONAL {{ ?c <{R('basis')}> ?basis }} OPTIONAL {{ ?c <{R('count')}> ?ccount }} "
        f"OPTIONAL {{ ?c <{R('of')}> ?of . ?of <{R('fact')}> ?pf ; <{R('says')}> ?says ; "
        f"<{R('by')}> ?pby . ?pby <{R('agentKind')}> ?pbk ; <{R('agentName')}> ?pbn . "
        f"OPTIONAL {{ ?of <{R('evidenceText')}> ?etext }} }} "
        f"OPTIONAL {{ ?c <{R('inBatch')}> ?pb . ?pb <{R('batchKey')}> ?bk ; <{R('entry')}> ?be ; "
        f"<{_PROV}startedAtTime> ?bstart . OPTIONAL {{ ?pb <{R('count')}> ?bcount }} "
        f"OPTIONAL {{ ?pb <{R('roundKind')}> ?brk }} "
        f"OPTIONAL {{ ?pb <{R('sender')}> ?bs . ?bs <{R('agentKind')}> ?bsk ; "
        f"<{R('agentName')}> ?bsn }} }} "
        f"OPTIONAL {{ ?c <{R('aboutFact')}> ?af }} OPTIONAL {{ ?c <{R('aboutBatch')}> ?ab }} "
        f"}} }}",
    )
    ev_rows = await _rows(
        client,
        f"SELECT ?p ?e WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ "
        f"?p a <{R('Proposal')}> ; <{R('evidence')}> ?e }} }}",
    )
    evidence_of: dict[str, list[str]] = defaultdict(list)
    for b in ev_rows:
        evidence_of[_v(b, "p")].append(_v(b, "e"))
    index = await _fact_index(client)
    _, _, placements, _ = await load_for_fold(client)
    last: dict[str, tuple[tuple[str, int, str], str]] = {}
    for p in placements:
        key = (rec.normalize_time(p.at), 0 if p.outcome == rec.PLACED else 1, p.id)
        cur = last.get(p.fact)
        if cur is None or key > cur[0]:
            last[p.fact] = (key, p.outcome)
    s = rec.normalize_time(since) if since else ""
    u = rec.normalize_time(until) if until else ""
    out: list[dict[str, Any]] = []
    # 同じまとまりを別の札が開き直すと開始時刻が複数になり、行が重なる。確かめごとに 1 行にし、
    # 開始時刻は早い方を取る
    seen_rows: dict[str, dict[str, Any]] = {}
    for b in rows:
        cid = _v(b, "c")
        prev = seen_rows.get(cid)
        if prev is None or (_v(b, "bstart") and _v(b, "bstart") < _v(prev, "bstart")):
            seen_rows[cid] = b
    for b in seen_rows.values():
        fid = (_v(b, "pf") or _v(b, "af")).rsplit("/", 1)[-1]
        f = index.get(fid)
        at = rec.normalize_time(_v(b, "at"))
        if fact and fid != fact:
            continue
        if verb and _v(b, "v") != verb:
            continue
        if kind and _v(b, "kd") != kind:
            continue
        if entry and _v(b, "be") != entry:
            continue
        if batch and _v(b, "bk") != batch:
            continue
        if (s and at < s) or (u and at > u):
            continue
        out.append(
            {
                "when": at,
                "recorded_at": rec.normalize_time(_v(b, "gen")),
                "who": {"kind": _v(b, "byk"), "name": _v(b, "byn")},
                "verb": _v(b, "v"),
                "kind": _v(b, "kd"),
                "era": _v(b, "era"),
                "basis": _v(b, "basis"),
                "fact": _with_display(f),
                "proposal": {
                    "says": _v(b, "says"),
                    "by": {"kind": _v(b, "pbk"), "name": _v(b, "pbn")},
                    "evidence": sorted(evidence_of.get(_v(b, "of"), [])),
                    "evidence_text": _v(b, "etext"),
                }
                if _v(b, "says")
                else None,
                "batch": {
                    "entry": _v(b, "be"),
                    "key": _v(b, "bk"),
                    "sender": {"kind": _v(b, "bsk"), "name": _v(b, "bsn")}
                    if _v(b, "bsk")
                    else None,
                    "round_kind": _v(b, "brk"),
                    "started_at": _v(b, "bstart"),
                    "count": int(_v(b, "bcount")) if _v(b, "bcount") else None,
                }
                if _v(b, "bk")
                else None,
                "state": _v(b, "st"),
                "outcome": _v(b, "oc"),
                # 確かめが運ぶ件数（まとまりへの「引っ込める」の、戻した行・消える組の数）
                "count": int(_v(b, "ccount")) if _v(b, "ccount") else None,
                "placed": (last.get(fid) or ((), ""))[1] == rec.PLACED if fid else None,
                "id": _v(b, "c").rsplit("/", 1)[-1],
            }
        )
    out.sort(key=lambda r: (r["when"], r["id"]), reverse=True)
    return out[offset : offset + max(0, limit)]


async def fact_detail(client: Any, fact_id: str) -> dict[str, Any]:
    """1 つの事実の全部（提案・確かめ・置いた記録・結び）と、2 つの軸の今の状態。"""
    proposals, confirmations, placements, resolutions = await load_for_fold(client)
    index = await _fact_index(client)
    readings = await load_readings(client)
    folded = rec.fold(proposals, confirmations, placements, resolutions, readings)
    mine_props = [p for p in proposals if p.fact == fact_id]
    pids = {p.id for p in mine_props}
    return {
        "fact": index.get(fact_id),
        "proposals": [
            {"id": p.id, "presupposes": list(p.presupposes), "replaces": list(p.replaces)}
            for p in mine_props
        ],
        "confirmations": [
            {"id": c.id, "verb": c.verb, "at": c.confirmed_at, "state": c.state}
            for c in confirmations
            if c.target in pids or c.target == fact_id
        ],
        "placements": [
            {
                "id": p.id,
                "outcome": p.outcome,
                "at": p.at,
                "by": p.by,
                "reason": p.reason,
                "origin": p.origin,
            }
            for p in sorted(placements, key=lambda p: rec.normalize_time(p.at))
            if p.fact == fact_id
        ],
        "resolutions": [
            {"id": r.id, "pair": r.pair, "line": r.line, "at": r.at}
            for r in resolutions
            if fact_id in (r.pair, r.line)
        ],
        # 出どころの見立て（置いた記録の ``pre-model`` は書き換えず、見立てを別に持つ）。
        # ``origin`` は今の出どころ（確かめが効いていれば見立ては読まず置いた記録の値）
        "readings": [
            {"origin": r.origin, "reason": r.reason} for r in readings if r.fact == fact_id
        ],
        "origin": folded.placed_origin.get(fact_id),
        "axes": {
            "checked": fact_id in folded.checked,
            "placed": fact_id in folded.placed,
            "denied": fact_id in folded.denied,
            "retracted": fact_id in folded.retracted,
            "needs_recheck": fact_id in folded.needs_recheck,
        },
    }


async def pending_confirmations(client: Any) -> list[str]:
    """書きかけ（``pending``）の確かめの ID。片づけ（起動時）と検査 X2 が使う。"""
    rows = await _rows(
        client,
        f"SELECT ?c WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ "
        f"?c a <{rec.rec(rec.CLASS_CONFIRMATION)}> ; <{rec.rec('state')}> "
        f"{_lit(rec.STATE_PENDING)} }} }}",
    )
    return sorted(_v(b, "c").rsplit("/", 1)[-1] for b in rows)


@dataclass
class PendingItem:
    """片づけが入口の決まりに渡す、書きかけの確かめ 1 件。"""

    id: str
    iri: str
    verb: str
    at: str
    on: str  # proposal / fact / batch
    entry: str
    batch_key: str
    intent: str = ""
    outcome: str = ""
    count: int | None = None
    kind: str = ""
    fact: rt.FactRef | None = None
    proposal: str = ""  # 提案の IRI（``on == "proposal"``）
    evidence: tuple[str, ...] = ()  # 提案の根拠（``intent == "evidence"`` の片づけが使う）
    detail: str = ""  # 提案の ``rec:detail``（役割の値・直した項目の値など、片づけが比べる中身）


#: 片づけの判定。``settle``（閉じる）／``abort``（消す）／``keep``（判断できない・書きかけのまま）。
SWEEP_SETTLE: Final[str] = "settle"
SWEEP_ABORT: Final[str] = "abort"
SWEEP_KEEP: Final[str] = "keep"
#: 入口の決まり。入口の側が登録する（``record_store`` は台帳や話のファイルを直に知らない）。
Sweeper = Callable[[Any, list[PendingItem]], Awaitable[dict[str, str]]]


async def proposal_ids_of_fact(client: Any, fact_id: str) -> list[str]:
    """その事実への提案の ID（取り消しの相手を探す。無ければ空）。"""
    rows = await _rows(
        client,
        f"SELECT DISTINCT ?p WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ "
        f"?p a <{rec.rec('Proposal')}> ; "
        f"<{rec.rec('fact')}> <{_iri(rec.RESOURCE_FACT, fact_id)}> }} }}",
    )
    return sorted(_v(b, "p").rsplit("/", 1)[-1] for b in rows)


async def proposal_ids_of_facts(client: Any, fact_ids: list[str]) -> dict[str, list[str]]:
    """:func:`proposal_ids_of_fact` を事実の集まりに対して**1 回の問い**で引く
    （``{事実の ID: [提案の ID]}``。提案が無い事実は載らない）。"""
    if not fact_ids:
        return {}
    values = " ".join(f"<{_iri(rec.RESOURCE_FACT, f)}>" for f in sorted(set(fact_ids)))
    rows = await _rows(
        client,
        f"SELECT DISTINCT ?f ?p WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ "
        f"?p a <{rec.rec('Proposal')}> ; <{rec.rec('fact')}> ?f . VALUES ?f {{ {values} }} }} }}",
    )
    out: dict[str, list[str]] = defaultdict(list)
    for b in rows:
        out[_v(b, "f").rsplit("/", 1)[-1]].append(_v(b, "p").rsplit("/", 1)[-1])
    return {f: sorted(p) for f, p in out.items()}


async def confirmed_proposals_in_batch_key(client: Any, batch_key: str) -> list[str]:
    """そのまとまりの鍵（入口は問わない）の提案のうち、確かめ（``confirm``）がある物の ID。
    話の確認済みの手番の取り消しが相手にする（提案が無ければ空＝何も書かない）。"""
    if not batch_key:
        return []
    R = rec.rec
    rows = await _rows(
        client,
        f"SELECT DISTINCT ?p WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ "
        f"?p a <{R('Proposal')}> ; <{R('batch')}> ?b . ?b <{R('batchKey')}> {_lit(batch_key)} . "
        f"?c <{R('of')}> ?p ; <{R('verb')}> {_lit(rec.VERB_CONFIRM)} ; "
        f"<{R('state')}> {_lit(rec.STATE_SETTLED)} }} }}",
    )
    return sorted(_v(b, "p").rsplit("/", 1)[-1] for b in rows)


async def confirmed_proposals_of_fact_in_batch(
    client: Any, fact_id: str, batch_key: str
) -> list[str]:
    """その事実への提案のうち、そのまとまりの鍵（入口は問わない）で、確かめ（``confirm``・確定）
    がある物の ID。テーマを取り除くが「そのテーマのまとまりの提案」を探すのに使う。"""
    if not batch_key:
        return []
    R = rec.rec
    rows = await _rows(
        client,
        f"SELECT DISTINCT ?p WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ "
        f"?p a <{R('Proposal')}> ; <{R('fact')}> <{_iri(rec.RESOURCE_FACT, fact_id)}> ; "
        f"<{R('batch')}> ?b . ?b <{R('batchKey')}> {_lit(batch_key)} . "
        f"?c <{R('of')}> ?p ; <{R('verb')}> {_lit(rec.VERB_CONFIRM)} ; "
        f"<{R('state')}> {_lit(rec.STATE_SETTLED)} }} }}",
    )
    return sorted(_v(b, "p").rsplit("/", 1)[-1] for b in rows)


async def confirmed_proposal_facts_in_batch_key(client: Any, batch_key: str) -> dict[str, str]:
    """:func:`confirmed_proposals_in_batch_key` と同じ提案を、``{提案の ID: 事実の ID}`` で返す
    （取り消しが、提案ごとに「何を外すつもりか」を控えるのに使う）。"""
    if not batch_key:
        return {}
    R = rec.rec
    rows = await _rows(
        client,
        f"SELECT DISTINCT ?p ?f WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ "
        f"?p a <{R('Proposal')}> ; <{R('fact')}> ?f ; <{R('batch')}> ?b . "
        f"?b <{R('batchKey')}> {_lit(batch_key)} . "
        f"?c <{R('of')}> ?p ; <{R('verb')}> {_lit(rec.VERB_CONFIRM)} ; "
        f"<{R('state')}> {_lit(rec.STATE_SETTLED)} }} }}",
    )
    return {_v(b, "p").rsplit("/", 1)[-1]: _v(b, "f").rsplit("/", 1)[-1] for b in rows}


async def facts_confirmed_in_batch(client: Any, batch_key: str, fact_ids: list[str]) -> set[str]:
    """そのまとまりの鍵（入口は問わない）の提案に、**取り消されていない**確かめ（``confirm``・
    書きかけを含む）がある事実の ID。返事全体の ✓ が、前に 1 行ずつ ✓ 済みの行に確かめを重ねて
    書かないために引く（契約 §4.2）。別の手番・別の入口のまとまりの確かめ、取り消し済みの確かめは
    数えない（取り消しは提案か事実への ``unconfirm``。同じ時刻は外す側が勝つ）。
    """
    if not fact_ids or not batch_key:
        return set()
    R = rec.rec
    values = " ".join(f"<{_iri(rec.RESOURCE_FACT, f)}>" for f in sorted(set(fact_ids)))
    rows = await _rows(
        client,
        f"SELECT DISTINCT ?f WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ "
        f"?p a <{R('Proposal')}> ; <{R('fact')}> ?f ; <{R('batch')}> ?b . "
        f"?b <{R('batchKey')}> {_lit(batch_key)} . "
        f"?c <{R('of')}> ?p ; <{R('verb')}> {_lit(rec.VERB_CONFIRM)} ; "
        f"<{R('confirmedAt')}> ?ct . VALUES ?f {{ {values} }} "
        f"FILTER NOT EXISTS {{ ?u <{R('verb')}> {_lit(rec.VERB_UNCONFIRM)} ; "
        f"<{R('confirmedAt')}> ?ut . "
        f"{{ ?u <{R('of')}> ?p }} UNION {{ ?u <{R('aboutFact')}> ?f }} "
        f"FILTER(?ut >= ?ct) }} }} }}",
    )
    return {_v(b, "f").rsplit("/", 1)[-1] for b in rows}


async def pending_details(client: Any) -> list[PendingItem]:
    R = rec.rec
    rows = await _rows(
        client,
        f"SELECT ?c ?v ?at ?of ?af ?ab ?ib ?oc ?cnt ?it ?kd WHERE {{ "
        f"GRAPH <{rec.RECORDS_GRAPH}> {{ "
        f"?c a <{R('Confirmation')}> ; <{R('state')}> {_lit(rec.STATE_PENDING)} ; "
        f"<{R('verb')}> ?v ; <{R('confirmedAt')}> ?at ; <{R('kind')}> ?kd . "
        f"OPTIONAL {{ ?c <{R('of')}> ?of }} OPTIONAL {{ ?c <{R('aboutFact')}> ?af }} "
        f"OPTIONAL {{ ?c <{R('aboutBatch')}> ?ab }} OPTIONAL {{ ?c <{R('inBatch')}> ?ib }} "
        f"OPTIONAL {{ ?c <{R('outcome')}> ?oc }} OPTIONAL {{ ?c <{R('count')}> ?cnt }} "
        f"OPTIONAL {{ ?c <{R('intent')}> ?it }} }} }}",
    )
    index = await _fact_index(client)
    batches = await _rows(
        client,
        f"SELECT ?b ?e ?k WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ ?b a <{R('Batch')}> ; "
        f"<{R('entry')}> ?e ; <{R('batchKey')}> ?k }} }}",
    )
    batch_of = {_v(b, "b"): (_v(b, "e"), _v(b, "k")) for b in batches}
    pf = await _rows(
        client,
        f"SELECT ?p ?f WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ ?p a <{R('Proposal')}> ; "
        f"<{R('fact')}> ?f }} }}",
    )
    fact_of_proposal = {_v(b, "p"): _v(b, "f").rsplit("/", 1)[-1] for b in pf}
    ev_rows = await _rows(
        client,
        f"SELECT ?p ?e WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ ?p a <{R('Proposal')}> ; "
        f"<{R('evidence')}> ?e }} }}",
    )
    evidence_of: dict[str, list[str]] = defaultdict(list)
    for b in ev_rows:
        evidence_of[_v(b, "p")].append(_v(b, "e"))
    detail_rows = await _rows(
        client,
        f"SELECT ?p ?d WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ ?p a <{R('Proposal')}> ; "
        f"<{R('detail')}> ?d }} }}",
    )
    detail_of = {_v(b, "p"): _v(b, "d") for b in detail_rows}
    out: list[PendingItem] = []
    for b in rows:
        iri = _v(b, "c")
        if _v(b, "of"):
            on, fid = "proposal", fact_of_proposal.get(_v(b, "of"), "")
        elif _v(b, "af"):
            on, fid = "fact", _v(b, "af").rsplit("/", 1)[-1]
        else:
            on, fid = "batch", ""
        info = index.get(fid)
        fact = (
            _ref_from_props_view(info) if info is not None else None
        )
        entry, key = batch_of.get(_v(b, "ib") or _v(b, "ab"), ("", ""))
        out.append(
            PendingItem(
                id=iri.rsplit("/", 1)[-1],
                iri=iri,
                verb=_v(b, "v"),
                at=_v(b, "at"),
                on=on,
                entry=entry,
                batch_key=key,
                intent=_v(b, "it"),
                outcome=_v(b, "oc"),
                count=int(_v(b, "cnt")) if _v(b, "cnt") else None,
                kind=_v(b, "kd"),
                fact=fact,
                proposal=_v(b, "of"),
                evidence=tuple(sorted(evidence_of.get(_v(b, "of"), []))),
                detail=detail_of.get(_v(b, "of"), ""),
            )
        )
    return sorted(out, key=lambda i: i.id)


def _ref_from_props_view(info: dict[str, Any]) -> rt.FactRef | None:
    if not info.get("kind"):
        return None
    return rt.FactRef(info["kind"], tuple(info.get("parts") or ()), bridge=bool(info.get("bridge")))


def keep(reason: str) -> str:
    """片づけの決まりが「決められない」と返す判定。理由つき（検査 X2 に出る）。"""
    return f"{SWEEP_KEEP}:{reason}"


def _split_verdict(v: str) -> tuple[str, str]:
    head, _, reason = v.partition(":")
    return head, reason


async def sweep_pending(
    client: Any,
    sweepers: Mapping[str, Sweeper] | None = None,
    *,
    where: Callable[[PendingItem], bool] | None = None,
    reasons: dict[str, str] | None = None,
) -> dict[str, Any]:
    """書きかけ（``pending``）の確かめを、入口ごとの決まり（``sweepers``）で閉じる・消す。
    決まりが無い入口・判断できない物は書きかけのまま残し、**理由**を返す（``undecidable``＝理由ごとの
    件数・``reasons`` に渡した辞書に確かめの ID → 理由）。何度走らせても同じ結果（閉じた物・
    消した物は次は ``pending`` でない）。

    ``where`` を渡すと、その条件に合う物だけを片づける（起動時の全件ではなく、再送の前に同じ事実の
    古い書きかけだけを片づけるのに使う）。今開いている札が書いた確かめ（操作の途中）は触らない。"""
    items = await pending_details(client)
    in_flight = {iri for t in rt.open_tickets() for iri in t.written_confirmations}
    items = [it for it in items if it.iri not in in_flight and (where is None or where(it))]
    result: dict[str, Any] = {
        "pending": len(items),
        "settled": 0,
        "aborted": 0,
        "kept": 0,
        "undecidable": {},
    }
    by_entry: dict[str, list[PendingItem]] = defaultdict(list)
    for it in items:
        by_entry[it.entry].append(it)
    settle: list[str] = []
    abort: list[str] = []
    undecidable: dict[str, int] = defaultdict(int)
    for entry, group in sorted(by_entry.items()):
        fn = (sweepers or {}).get(entry)
        verdicts: dict[str, str] = {}
        fail = ""
        if fn is None:
            fail = f"no-rule:{entry}"
        else:
            try:
                verdicts = await fn(client, group)
            except Exception as exc:
                logger.warning("sweep %s failed (left pending)", entry, exc_info=True)
                fail = f"sweeper-failed:{entry}:{type(exc).__name__}"
        for it in group:
            head, why = _split_verdict(verdicts.get(it.id, SWEEP_KEEP))
            if head == SWEEP_SETTLE:
                settle.append(it.iri)
            elif head == SWEEP_ABORT:
                abort.append(it.iri)
            else:
                result["kept"] += 1
                why = fail or why or f"no-verdict:{it.verb}"
                undecidable[why] += 1
                if reasons is not None:
                    reasons[it.id] = why
                continue
            if reasons is not None:
                reasons.pop(it.id, None)
    stmts: list[str] = []
    if settle:
        stmts.append(_settle_by_iris(settle))
    if abort:
        # 消す確かめが相手にしていた提案のうち、ほかの確かめが相手にしていない物も消す
        stmts.append(_abort_by_iris(abort, await _proposals_of(client, abort)))
    if stmts:
        await client.sparql_update(" ;\n".join(stmts))
    result["settled"], result["aborted"] = len(settle), len(abort)
    result["undecidable"] = dict(undecidable)
    return result


async def sweep_stale_for(client: Any, ticket: rt.RecordTicket) -> None:
    """①の前に、**同じ入口・同じ事実**に残っている古い書きかけを、その入口の片づけの決まりで
    閉じる・消す（起動時の片づけと同じ関数を、事実を絞って呼ぶ）。再送のあと、確かめが
    ``settled`` と古い ``pending`` の 2 つにならないようにする。

    記録への更新は、古い書きかけが在るときだけ（まず、同じ入口の書きかけが在るかを 1 回の
    軽い問いで見る）。片づけの決まりが登録されていなければ何もしない。"""
    sweepers = getattr(client, "record_sweepers", None)
    entry = ticket.entry if ticket.entry in rec.ENTRIES else rec.ENTRY_UNKNOWN
    if not sweepers or sweepers.get(entry) is None:
        return
    R = rec.rec
    if not await _ask(
        client,
        f"ASK {{ GRAPH <{rec.RECORDS_GRAPH}> {{ ?c a <{R('Confirmation')}> ; "
        f"<{R('state')}> {_lit(rec.STATE_PENDING)} ; <{R('inBatch')}> ?b . "
        f"?b <{R('entry')}> {_lit(entry)} }} }}",
    ):
        return
    bkey = ticket.batch_key or f"ticket:{ticket.id}"
    facts = {d.fact.id for d in ticket.declarations if d.fact is not None}
    proposals = {d.proposal_id for d in ticket.declarations if d.proposal_id}
    verbs_on_batch = {d.verb for d in ticket.declarations if d.on == "batch"}

    def mine(it: PendingItem) -> bool:
        if it.entry != entry:
            return False
        if it.fact is not None and it.fact.id in facts:
            return True
        if it.proposal and it.proposal.rsplit("/", 1)[-1] in proposals:
            return True
        return it.on == "batch" and it.verb in verbs_on_batch and it.batch_key == bkey

    stale = [it for it in await pending_details(client) if mine(it)]
    if not stale:
        return
    # 同じ札が書いた物は、まとまりごと片づける（札ごとに閉じる・消す決まりを割らない）
    keys = {(it.entry, it.batch_key) for it in stale}
    await sweep_pending(
        client, sweepers, where=lambda it: (it.entry, it.batch_key) in keys
    )


_EXPECT_PRESENT: Final[frozenset[str]] = frozenset({rec.VERB_CONFIRM, rec.VERB_REINSTATE})
_EXPECT_ABSENT: Final[frozenset[str]] = frozenset({rec.VERB_UNCONFIRM, rec.VERB_RETRACT})


#: 提案の ``rec:detail`` で、用語の役割の札の設定を言う印（``role:<値>``。外すときは ``role:``）。
DETAIL_ROLE: Final[str] = "role:"


async def _term_roles(client: Any) -> dict[str, str]:
    """共通の語彙の、用語の IRI → 役割の札（札の無い用語は入らない）。問い 1 回。"""
    from asterism import shared_vocab

    rows = await _rows(
        client,
        f"SELECT ?s ?r WHERE {{ GRAPH <{shared_vocab.SHARED_VOCAB_GRAPH}> {{ "
        f"?s <{XW}role> ?r }} }}",
    )
    return {_v(b, "s"): _v(b, "r") for b in rows}


async def _control_status(client: Any, design_key: str) -> str:
    """旗のグラフに残る、そのデータセットの印（``promoted``・``retracted``・``deleted``）。"""
    from asterism import substrate

    rows = await _rows(
        client,
        f"SELECT ?st WHERE {{ GRAPH <{substrate.CONTROL_GRAPH_IRI}> {{ "
        f"<{design_key}> <{substrate.STATUS_PREDICATE}> ?st }} }}",
    )
    return _v(rows[0], "st") if rows else ""


async def store_state_sweep(client: Any, items: list[PendingItem]) -> dict[str, str]:
    """線・用語・版の入口に共通の片づけの決まり（契約 §3.3「線のそのほかの道・用語」「公開」
    「取り下げ・戻す・削除」）。ストアが確かめの言葉のとおりなら閉じ・違えば消す。
    確認・戻す＝その事実がストアにある／取り消し・取り下げ・削除＝無い。

    **「在る・無いだけ」で決めない物**（その事実が在る・無い事が「この操作が起きた」を意味しない）:

    * 用語の役割の札の設定（提案の ``detail`` ＝ ``role:<値>``）: 用語の今の役割が、その値と
      合うときだけ閉じる
    * 版の削除（``outcome == "deleted"``）: 取り下げ済みの版は「無い」が前から続くので、旗のグラフに
      ``deleted`` の印があるときだけ閉じる

    決められない物は、理由つきで返す（:func:`keep`）。"""
    from asterism import substrate

    cache: dict[str, dict[str, rt.FactRef]] = {}
    roles: dict[str, str] | None = None
    out: dict[str, str] = {}
    for it in items:
        f = it.fact
        sk = f.store_kind if f is not None else None
        if f is None:
            out[it.id] = keep(f"no-fact:{it.verb}")
            continue
        if sk is None or sk == rt.KIND_CATALOG:
            out[it.id] = keep(f"not-a-store-fact:{f.kind}")
            continue
        if it.verb in _EXPECT_PRESENT:
            expect = True
        elif it.verb in _EXPECT_ABSENT:
            expect = False
        else:
            out[it.id] = keep(f"no-rule:{it.verb}")
            continue
        if sk not in cache:
            cache[sk] = await read_store_facts(client, sk)
        present = f.id in cache[sk]
        if present != expect:
            if sk == rt.KIND_VERSIONS and not expect and await _rebuilt_after(client, f.id, it.at):
                # 取り下げは起きて（旗が外れた）、この起動の旗の立て直しが公開へ戻した（契約 §3.3）
                out[it.id] = SWEEP_SETTLE
            else:
                out[it.id] = SWEEP_ABORT
            continue
        ok = True
        if sk == rt.KIND_TERMS and expect and it.detail.startswith(DETAIL_ROLE) and f.parts:
            if roles is None:
                roles = await _term_roles(client)
            ok = roles.get(f.parts[0], "") == it.detail[len(DETAIL_ROLE) :]
        elif sk == rt.KIND_VERSIONS and not expect and it.outcome == "deleted" and f.parts:
            ok = await _control_status(client, substrate.canonical_graph_iri(f.parts[0])) == (
                substrate.STATUS_DELETED
            )
        out[it.id] = SWEEP_SETTLE if ok else SWEEP_ABORT
    return out


async def _rebuilt_after(client: Any, fact_id: str, at: str) -> bool:
    """その版が、確かめの時刻以降に「外れた」と写り、そのあと「置かれた」と写り直したか
    （取り下げが起きて、旗の立て直しが戻した形）。"""
    rows = await _rows(
        client,
        f"SELECT ?o ?at WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ "
        f"?pl a <{rec.rec(rec.CLASS_PLACEMENT)}> ; "
        f"<{rec.rec('fact')}> <{_iri(rec.RESOURCE_FACT, fact_id)}> ; "
        f"<{rec.rec('outcome')}> ?o ; <{_PROV}atTime> ?at }} }}",
    )
    cut = rec.normalize_time(at)
    seq = sorted((rec.normalize_time(_v(b, "at")), _v(b, "o")) for b in rows)
    after = [o for t, o in seq if t >= cut]
    return bool(after) and after[-1] == rec.PLACED and rec.REMOVED in after


async def _proposals_of(client: Any, conf_iris: list[str]) -> list[str]:
    values = " ".join(f"<{c}>" for c in conf_iris)
    rows = await _rows(
        client,
        f"SELECT DISTINCT ?p WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ "
        f"?c <{rec.rec('of')}> ?p . VALUES ?c {{ {values} }} }} }}",
    )
    return [_v(b, "p") for b in rows]


async def record_batch(
    client: Any,
    *,
    entry: str,
    batch_key: str,
    sender: tuple[str, str],
    round_kind: str,
    count: int | None,
    self_reported: bool = False,
    at: str | None = None,
) -> str:
    """まとまりだけを書く（確かめは作らない）。追記・上げ直し・置き場の見張り用（契約 §4.4）。
    札の形に合わない（確かめも置いた記録も無い）ので、小さな関数で 1 回の更新。
    返りはまとまりの ID。"""
    if entry not in rec.ENTRIES:
        entry = rec.ENTRY_UNKNOWN
    if round_kind and round_kind not in rec.ROUND_KINDS:
        raise ValueError(f"unknown round kind: {round_kind}")
    bid = rec.batch_id(entry, batch_key)
    biri = _iri(rec.RESOURCE_BATCH, bid)
    s_iri, s_trip = _agent_iri(sender[0], sender[1], self_reported)
    body = (
        f"<{biri}> <{_RDF_TYPE}> <{rec.rec(rec.CLASS_BATCH)}> ; "
        f"<{rec.rec('entry')}> {_lit(entry)} ; <{rec.rec('batchKey')}> {_lit(batch_key)} ; "
        f"<{_PROV}startedAtTime> {_time_lit(at or now_iso())} ; <{rec.rec('sender')}> <{s_iri}>"
    )
    if round_kind:
        body += f" ; <{rec.rec('roundKind')}> {_lit(round_kind)}"
    if count is not None:
        body += f" ; <{rec.rec('count')}> {int(count)}"
    await client.sparql_update(
        f"INSERT DATA {{ GRAPH <{rec.RECORDS_GRAPH}> {{ {s_trip} {body} . }} }}"
    )
    return bid


async def try_record_batch(client: Any, **kw: Any) -> None:
    """:func:`record_batch` を、失敗しても操作を失敗にしない形で呼ぶ（追記・上げ直し・見張りは、
    置いた記録も確かめも作らない。まとまりの記録だけが書けなかったときはログに残す）。"""
    if client is None:
        return
    try:
        await record_batch(client, **kw)
    except Exception:
        logger.warning("record batch (%s) could not be written", kw.get("entry"), exc_info=True)


#: X4 が見張る入口（別の正を持たない入口）。
X4_WATCHES: Final[tuple[str, ...]] = (
    rec.ENTRY_MANUAL_LINE,  # つながり
    rec.ENTRY_VOCAB,  # 用語
    rec.ENTRY_RELATION_CATALOG,  # 関係の目録
    rec.ENTRY_TABLE,  # 公開
    rec.ENTRY_PUBLISH_APPLY,
    rec.ENTRY_SUGGESTED_LINES,  # 結べそうな線
    rec.ENTRY_CONSULT,  # 相談の図
    rec.ENTRY_CHAT,  # テーマを直に確定・取り除く（話の ✓ と同じ入口）
)

#: X3 の入力を読む口（入口の側が渡す）。``(確認済みの組の事実の一覧, 読めない台帳の数)``。
#: 一覧の各要素は ``{fact: FactRef, at: 確かめた時刻}``（T0 より後の物だけ読む側が選ぶ）。
LedgerReader = Callable[[str], Awaitable[tuple[list[dict[str, Any]], int]]]


async def _latest_confirmation(client: Any, fid: str) -> dict[str, Any] | None:
    rows = await list_confirmations(client, fact=fid, limit=1)
    return rows[0] if rows else None


async def _r1(
    client: Any,
    folded: rec.Folded,
    placements: list[rec.PlacementRecord],
    resolutions: list[rec.ResolutionRecord],
    index: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """確かめはあるのに、置かれていない事実（戻す候補）。原因ごとの内訳と例 3 件。"""
    last: dict[str, tuple[tuple[str, int, str], rec.PlacementRecord]] = {}
    for p in placements:
        k = (rec.normalize_time(p.at), 0 if p.outcome == rec.PLACED else 1, p.id)
        if p.fact not in last or k > last[p.fact][0]:
            last[p.fact] = (k, p)
    line_of_pair: dict[str, tuple[tuple[str, str], str]] = {}
    for r in resolutions:
        k2 = (rec.normalize_time(r.at), r.id)
        if r.pair not in line_of_pair or k2 > line_of_pair[r.pair][0]:
            line_of_pair[r.pair] = (k2, r.line)
    # 結んだ組が**今も確かめの軸で効いている**線だけを、組の側の数え方に任せて候補から除く
    # （組への「違う」・取り消しで組の確かめが無いなら、線の確かめを数える。契約 §8 (c)）
    resolved_lines = {
        line for pair, (_, line) in line_of_pair.items() if pair in folded.checked
    } - set(folded.own_checked)  # 自分の（組でない）確かめも持つ線は、線として数える
    cands = sorted(
        f
        for f in folded.checked_not_placed
        if f in folded.bridges or f not in resolved_lines
    )
    by_cause: dict[str, int] = defaultdict(int)
    examples: list[dict[str, Any]] = []
    for fid in cands:
        lp = last.get(fid)
        if fid in folded.bridges:
            if lp is not None and lp[1].outcome == rec.REFUSED:
                cause = f"refused:{lp[1].reason}"
            else:
                cause = "awaiting-sync"
            if fid in line_of_pair:
                lp = last.get(line_of_pair[fid][1], lp)
        elif lp is not None and lp[1].outcome == rec.REMOVED:
            cause = "removed-by-other-entry"
        else:
            cause = "unknown"
        by_cause[cause.split(":")[0]] += 1
        if len(examples) < 3:
            conf = await _latest_confirmation(client, fid)
            examples.append(
                {
                    "fact": _with_display(index.get(fid)),
                    "cause": cause,
                    "confirmed": {"when": conf["when"], "who": conf["who"]} if conf else None,
                    "last_placement": {
                        "at": lp[1].at,
                        "outcome": lp[1].outcome,
                        "by": lp[1].by,
                        "reason": lp[1].reason,
                    }
                    if lp is not None
                    else None,
                }
            )
    return {
        "count": len(cands),
        "by_cause": dict(by_cause),
        "examples": examples,
        "implemented": True,
        "unplaceable": len(folded.checked_unplaceable),
    }


#: X3 の話の側の入力を読む口。``(T0 より後の 1 行の ✓ の一覧, 読めない話の数)``。
#: 各要素は ``{batch: 手番のまとまりの鍵, at: ✓ の時刻}``（手番の ``confirmed`` の控え）。
ChatReader = Callable[[str], Awaitable[tuple[list[dict[str, Any]], int]]]


async def _x5(
    client: Any,
    proposals: list[rec.ProposalRecord],
    confirmations: list[rec.ConfirmationRecord],
    placements: list[rec.PlacementRecord],
    resolutions: list[rec.ResolutionRecord],
    readings: list[rec.ReadingRecord],
    backfill_reader: Any,
    confirmer: tuple[str, str],
) -> dict[str, Any]:
    """X5（記録付け＝Step 3 が済んだあとだけ）。(a) ``pre-model`` で置かれた事実は、確かめの記録
    （今も効いているかは問わない）か見立てを持つ (b) 1 つの事実に見立てが 2 件以上無い
    (c) 下見が「足す」と言う記録が 0（人の操作の正が言う、型の前の確かめが全部記録に在る）。"""
    done = await backfill_done_at(client)
    # (c) は下見を全部走らせる物で、既定の検査では見ない（``deep`` のときだけ）。返事で分かるように
    deep = backfill_reader is not None
    if done is None:
        return {
            "count": 0,
            "implemented": True,
            "applies": False,
            "deep": deep,
            "c_checked": False,
        }
    last: dict[str, tuple[tuple[str, int, str], rec.PlacementRecord]] = {}
    for p in placements:
        key = (rec.normalize_time(p.at), 0 if p.outcome == rec.PLACED else 1, p.id)
        cur = last.get(p.fact)
        if cur is None or key > cur[0]:
            last[p.fact] = (key, p)
    pre = {
        f
        for f, (_, p) in last.items()
        if p.outcome == rec.PLACED and p.origin == rec.ORIGIN_PRE_MODEL
    }
    confirmed_proposals = {c.target for c in confirmations if not c.on_fact}
    have = {p.fact for p in proposals if p.id in confirmed_proposals}
    have |= {c.target for c in confirmations if c.on_fact}
    have |= {r.line for r in resolutions}  # 台帳の組の確かめが覆う線
    seen: dict[str, int] = defaultdict(int)
    for r in readings:
        seen[r.fact] += 1
    missing = sorted(f for f in pre if f not in have and f not in seen)
    duplicate = sorted(f for f, n in seen.items() if n >= 2)
    to_add: int | None = None
    if backfill_reader is not None:
        from asterism import record_backfill as bf

        plan = await bf.make_plan(client, backfill_reader, confirmer=confirmer)
        to_add = await bf.pending_work(client, plan)
    return {
        "count": len(missing) + len(duplicate) + int(to_add or 0),
        "implemented": True,
        "applies": True,
        "deep": deep,
        "c_checked": deep,
        "done_at": done,
        "no_confirmation_or_reading": len(missing),
        "duplicate_readings": len(duplicate),
        "to_add": to_add,
        "examples": (missing + duplicate)[:3],
    }


async def check(
    client: Any,
    *,
    ledger_reader: LedgerReader | None = None,
    chat_reader: ChatReader | None = None,
    sweep_reasons: Mapping[str, str] | None = None,
    backfill_reader: Any = None,
    confirmer: tuple[str, str] = (rec.AGENT_PERSON, "local-user"),
) -> dict[str, Any]:
    """検査（読むだけ）。X1・X2・X3（``ledger_reader`` があるとき）・X4・X5（記録付けが済んだ
    あと）・R1・R2・R3。``backfill_reader`` があれば X5 の (c)（下見が足す記録が 0）も見る。"""
    x1: dict[str, Any] = {}
    total_diff = 0
    for sk in rt.STORE_KINDS:
        store = set(await read_store_facts(client, sk))
        # 種類ごとの最新の置いた記録が「置かれた」の事実の集合
        kind_facts = await read_last_placements(client, [_FACT_KIND_OF[sk]])
        placed = {fid for fid, v in kind_facts.items() if v[0] == rec.PLACED}
        only_store = sorted(store - placed)
        only_records = sorted(placed - store)
        x1[sk] = {
            "ok": not only_store and not only_records,
            "store_only": len(only_store),
            "records_only": len(only_records),
            "examples": (only_store + only_records)[:3],
        }
        total_diff += len(only_store) + len(only_records)
    pending = await pending_confirmations(client)
    pending_items = await pending_details(client) if pending else []
    proposals, confirmations, placements, resolutions = await load_for_fold(client)
    readings = await load_readings(client)
    folded = rec.fold(proposals, confirmations, placements, resolutions, readings)
    index = await _fact_index(client)
    r2: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    examples: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for fid, origin in folded.placed_not_checked.items():
        kind = (index.get(fid) or {}).get("kind", "")
        r2[kind][origin] += 1
        if len(examples[origin]) < 3:
            examples[origin].append({"fact": index.get(fid), "origin": origin})
    # 前提としてだけ確認済みで置かれている事実を、最新の「置かれた」の origin ごとに数える
    premise_origins: dict[str, int] = defaultdict(int)
    for fid in folded.premise_only & folded.placed:
        premise_origins[folded.placed_origin.get(fid, "")] += 1
    x3: dict[str, Any] = {"count": None, "implemented": False, "covers": []}
    # X4: 人の操作の札が置いたのに、確かめの宣言が（残って）いない事実。別の正（台帳・話の手番）を
    # 持たない入口の穴（つながり・用語・目録・公開・結べそうな線・テーマ・相談の図）を見張る
    undeclared_facts = sorted(
        fid
        for fid, origin in folded.placed_not_checked.items()
        if origin in rec.ORIGINS_WITHOUT_DECLARATION
    )
    x4 = {
        "count": len(undeclared_facts),
        "implemented": True,
        "watches": list(X4_WATCHES),
        "by_origin": {
            o: sum(1 for f in undeclared_facts if folded.placed_not_checked[f] == o)
            for o in sorted(rec.ORIGINS_WITHOUT_DECLARATION)
        },
        "examples": [_with_display(index.get(f)) for f in undeclared_facts[:3]],
    }
    t0 = await first_copy_done_at(client)
    if ledger_reader is not None and t0 is not None:
        pairs, unreadable = await ledger_reader(t0)
        missing = [
            p for p in pairs if p["fact"].id not in folded.checked
        ]
        x3 = {
            "count": len(missing),
            "implemented": True,
            #: X3 が突き合わせる入口（話・論文の手番の突き合わせは、確かめを書く道が揃ってから）
            "covers": ["knowledge"],
            "checked_pairs": len(pairs),
            "unreadable_ledgers": unreadable,
            "examples": [
                {"fact": _with_display(index.get(m["fact"].id)) or m["fact"].key, "at": m["at"]}
                for m in missing[:3]
            ],
        }
    if chat_reader is not None and t0 is not None:
        asked, unreadable_chats = await chat_reader(t0)
        have: dict[tuple[str, str], int] = defaultdict(int)  # まとまり・時刻ごとの確かめの数
        have_lines: dict[tuple[str, str], int] = defaultdict(int)  # うち線の事実
        for r in await list_confirmations(client, limit=1_000_000):
            if r.get("batch") and r["verb"] == rec.VERB_CONFIRM:
                k = (r["batch"]["key"], r["when"])
                have[k] += 1
                if (r.get("fact") or {}).get("kind") == rec.FACT_LINE:
                    have_lines[k] += 1
        missing_chat = []
        for a in asked:
            k = (a["batch"], rec.normalize_time(a["at"]))
            expected = a.get("expected")
            # 控えが有る手番は、書いた数が控えの数に足りるか／控えが無い物は 1 件以上
            if (have_lines[k] < int(expected)) if expected else (have[k] < 1):
                missing_chat.append(a)
        base = x3 if x3["implemented"] else {"count": 0, "implemented": True, "covers": []}
        x3 = {
            **base,
            "count": int(base["count"] or 0) + len(missing_chat),
            "covers": [*base.get("covers", []), "chat-one-row", "chat-turn"],
            "checked_chat_rows": len(asked),
            "unreadable_chats": unreadable_chats,
            "chat_examples": missing_chat[:3],
        }
    try:
        x5 = await _x5(
            client,
            proposals,
            confirmations,
            placements,
            resolutions,
            readings,
            backfill_reader,
            confirmer,
        )
    except Exception:
        # X5 が失敗しても、検査の全体は落とさない（例外の文字列・パスは返さない）
        logger.warning("record check: X5 failed")
        x5 = {
            "count": None,
            "implemented": True,
            "applies": True,
            "error": True,
            "deep": backfill_reader is not None,
            "c_checked": False,
        }
    r1 = await _r1(client, folded, placements, resolutions, index)
    r3_facts = sorted(folded.retracted & folded.placed)
    r3 = {
        "count": len(r3_facts),
        "implemented": True,
        "examples": [_with_display(index.get(f)) for f in r3_facts[:3]],
    }
    x3_count = x3["count"] or 0
    ok_so_far = (
        total_diff == 0
        and not pending
        and x3_count == 0
        and x4["count"] == 0
        and x5["count"] == 0
    )
    # X3（台帳・話の 1 行・話と論文の手番）と R1・R3 が全部入った（入口の読み手が揃っているとき）
    implemented_all = ledger_reader is not None and chat_reader is not None and t0 is not None
    return {
        "mismatches": {
            "X1": {"count": total_diff, "by_kind": x1},
            "X2": {
                "count": len(pending),
                "examples": pending[:3],
                # 残っている書きかけごとの理由。片づけが決められなかった物は
                # ``undecidable: <理由>``。まだ見ていない物は ``not-swept-yet``
                "items": [
                    {
                        "id": it.id,
                        "entry": it.entry,
                        "verb": it.verb,
                        "reason": (
                            f"undecidable: {sweep_reasons[it.id]}"
                            if sweep_reasons and it.id in sweep_reasons
                            else "not-swept-yet"
                        ),
                    }
                    for it in pending_items
                ],
            },
            "X3": x3,
            "X4": x4,
            "X5": x5,
        },
        "reports": {
            "R1": r1,
            "R2": {
                "count": len(folded.placed_not_checked),
                "by_kind": {k: dict(v) for k, v in r2.items()},
                "examples": {k: v for k, v in examples.items()},
                "premise_only": {
                    "count": sum(premise_origins.values()),
                    "by_origin": dict(premise_origins),
                },
            },
            "R3": r3,
        },
        # 未実装の項があるうちは全体の合否を言わない（実装済みの項だけの合否は ok_so_far）
        "ok": ok_so_far if implemented_all else None,
        "ok_so_far": ok_so_far,
        "implemented_all": implemented_all,
    }
