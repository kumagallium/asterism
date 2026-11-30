"""型の前からある物に記録を付ける（P0 Step 3）の検査。

契約 ``prP0-step3-contract.md`` §6 の達成条件と §9 の場合を 1 つずつ。pyoxigraph の Store（代役）
と、本物の Oxigraph（``ASTERISM_OXIGRAPH_BIN``）の両方で動かす。前から在る姿は、ストアに痕跡を直に
置き、記録のグラフが空のまま最初の写し（``first_copy``）を走らせて作る（置いた記録だけが
``pre-model`` で在る姿）。人の操作の正（台帳・話・テーマ・meta・upper）は、呼び手が渡す入力の
形で作る（ファイルを読む所は api の側。ここでは入力の形を直に渡す）。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from test_record_store import _Counting, _PyOx, real_server  # noqa: F401

from asterism import record_backfill as bf
from asterism import record_store as rs
from asterism import record_ticket as rt
from asterism import records as rec
from asterism import relation_store, substrate
from asterism import shared_vocab as sv
from asterism.crosswalk import XW
from asterism.crosswalk_runtime import ALIGNMENT_GRAPH
from asterism.oxigraph_client import OxigraphClient, OxigraphConfig

pytest.importorskip("pyoxigraph")


@pytest.fixture(params=["pyoxigraph", "real"])
async def client(request: pytest.FixtureRequest):
    if request.param == "pyoxigraph":
        yield _Counting(_PyOx())
        return
    url = request.getfixturevalue("real_server")
    inner = OxigraphClient(OxigraphConfig(base_url=url))
    await inner.sparql_update("CLEAR ALL")
    yield _Counting(inner)
    await inner.sparql_update("CLEAR ALL")
    await inner.aclose()


SVN = sv.SHARED_VOCAB_GRAPH  # 使わない（名前の確認用）
V = "https://kumagallium.github.io/asterism/vocab/shared#"
QK = "http://qudt.org/vocab/quantitykind/"
EXO = "https://example.org/datasets/ds1/ontology#"
PROV = "http://www.w3.org/ns/prov#"
XSD = "http://www.w3.org/2001/XMLSchema#"

# 当時の時刻（全部、今より前）
T = "2026-01-{d:02d}T00:00:{s:02d}+00:00"


def _t(d: int, s: int = 0) -> str:
    return T.format(d=d, s=s)


FAR = "2999-01-01T00:00:00+00:00"  # T0 より後


# ---------------------------------------------------------------------------
# 前から在る姿を作る（記録を書く前のストア）


async def _put_line(
    client: Any,
    s: str,
    r: str,
    t: str,
    *,
    by: str | None = None,
    batch: str | None = None,
    reason: str = "",
    at: str | None = None,
    evidence: tuple[str, ...] = (),
) -> rt.FactRef:
    n = f"https://example.org/node/{rec.digest32([s, r, t])}"
    body = (
        f"<{n}> a <{XW}Alignment> ; <{XW}alignSource> <{s}> ; <{XW}alignTarget> <{t}> ; "
        f'<{XW}alignRelation> "{r}"'
    )
    if by:
        body += f' ; <{XW}draftedBy> "{by}"'
    if batch:
        body += f' ; <{XW}batch> "{batch}"'
    if reason:
        body += f' ; <{XW}reason> "{reason}"'
    if at:
        body += f' ; <{PROV}endedAtTime> "{rec.normalize_time(at)}"^^<{XSD}dateTime>'
    for e in evidence:
        body += f" ; <{PROV}wasDerivedFrom> <{e}>"
    await client.sparql_update(f"INSERT DATA {{ GRAPH <{ALIGNMENT_GRAPH}> {{ {body} . }} }}")
    return rt.line_fact(s, r, t)


async def _put_term(
    client: Any,
    slug: str,
    *,
    label: str = "",
    drafted_by: str | None = None,
    confirmed_at: str | None = None,
    generated_at: str | None = None,
) -> str:
    iri = V + slug
    body = f"<{iri}> a <http://www.w3.org/2000/01/rdf-schema#Class>"
    if label:
        body += f' ; <http://www.w3.org/2000/01/rdf-schema#label> "{label}"'
    if drafted_by:
        body += f' ; <{XW}draftedBy> "{drafted_by}"'
    if confirmed_at:
        body += f' ; <{XW}confirmedAt> "{rec.normalize_time(confirmed_at)}"^^<{XSD}dateTime>'
    if generated_at:
        body += f' ; <{PROV}generatedAtTime> "{rec.normalize_time(generated_at)}"^^<{XSD}dateTime>'
    await client.sparql_update(f"INSERT DATA {{ GRAPH <{sv.SHARED_VOCAB_GRAPH}> {{ {body} . }} }}")
    return iri


async def _put_design(client: Any, did: str, version: int) -> None:
    key = substrate.canonical_graph_iri(did)
    live = substrate.versioned_graph_iri(did, version)
    await client.sparql_update(
        f"INSERT DATA {{ GRAPH <{substrate.CONTROL_GRAPH_IRI}> {{ "
        f'<{key}> <{substrate.STATUS_PREDICATE}> "{substrate.STATUS_PROMOTED}" ; '
        f"<{substrate.LIVE_GRAPH_PREDICATE}> <{live}> . }} }}"
    )


async def _put_catalog(
    client: Any,
    name: str,
    *,
    builtin: bool,
    added_by: str,
    generated_at: str,
    retired_at: str | None = None,
) -> None:
    iri = f"{XW}{name}"
    body = (
        f"<{iri}> a <{relation_store.RELATION_ENTRY}> ; <{XW}builtin> "
        f'{"true" if builtin else "false"} ; <{XW}addedBy> "{added_by}" ; '
        f'<{PROV}generatedAtTime> "{rec.normalize_time(generated_at)}"^^<{XSD}dateTime>'
    )
    if retired_at:
        body += f' ; <{XW}retiredAt> "{rec.normalize_time(retired_at)}"^^<{XSD}dateTime>'
    await client.sparql_update(
        f"INSERT DATA {{ GRAPH <{relation_store.CATALOG_GRAPH}> {{ {body} . }} }}"
    )


def _meta(version: int = 1, *, extra: dict[str, Any] | None = None, n: int | None = None) -> dict:
    vs = [{"version": i, "promoted_at": _t(10 + i)} for i in range(1, (n or version) + 1)]
    return {
        "version": version,
        "promoted_at": _t(10 + version),
        "versions": vs,
        "status": "active",
        **(extra or {}),
    }


def _ledger(source: str, pairs: dict[str, dict]) -> dict:
    return {"version": 1, "source": source, "pairs": pairs, "origin": []}


def _pair(a: str, b: str, **kw: Any) -> dict:
    return {"a": a, "b": b, "key": f"{a}|{b}", **kw}


def _conf(rel: str, at: str, frm: str = "x", to: str = "y") -> dict:
    return {"at": at, "by": "user", "rel": rel, "from": frm, "to": to, "evidence": []}


def _store_ok(line: str, at: str) -> dict:
    return {"ok": True, "at": at, "line": line, "of": at}


def _turn(tid: str, sid: str, **kw: Any) -> dict:
    return {"id": tid, "batch": f"{sid}:{tid}", "state": "confirmed", "by": "ai", **kw}


class World:
    """作った前から在る姿の、事実と入力の控え。"""

    def __init__(self) -> None:
        self.inputs = bf.BackfillInputs()
        self.f: dict[str, rt.FactRef] = {}


SID = "c1aaaaaaaa"  # 話の id（``c`` ＋ 英数字 9 桁）
SID2 = "c2bbbbbbbb"
GONE = "c9ccccccccc"  # 話のファイルが無い
BAD = "c8dddddddd"  # 話のファイルが読めない
DUP1 = V + "dup1"
DUP2 = V + "dup2"


async def build_world(client: Any) -> World:
    w = World()
    f = w.f
    # ---- 用語
    await _put_term(client, "th", label="熱", generated_at=_t(1, 1))
    await _put_term(client, "pr", label="価格", generated_at=_t(1, 2))
    await _put_term(client, "lat", label="格子", generated_at=_t(1, 3))
    await _put_term(client, "lat2", label="格子2", generated_at=_t(1, 4))
    await _put_term(client, "kt_0123456789ab", label="機械の語", generated_at=_t(1, 5))
    await _put_term(
        client, "ai1", label="AI の下書き", drafted_by="ai", confirmed_at=_t(2), generated_at=_t(2)
    )
    await _put_term(client, "dup1", label="重複", generated_at=_t(1, 6))
    await _put_term(client, "dup2", label="重複", generated_at=_t(1, 7))
    await _put_term(client, "late", label="遅い語", generated_at=FAR)
    await _put_term(client, "nodate", label="日付無し")
    # ---- 目録
    await _put_catalog(client, "rel_builtin", builtin=True, added_by="machine", generated_at=_t(1))
    await _put_catalog(
        client, "u_human", builtin=False, added_by="human", generated_at=_t(3), retired_at=_t(4)
    )
    await _put_catalog(client, "u_human2", builtin=False, added_by="human", generated_at=_t(3, 5))
    # ---- 版
    inp = w.inputs
    # データセット ds-first の ontology の語（線の端点）。グラフに居る＝データセットが在る
    onto = " ".join(
        f"<{EXO}{x}> a <http://www.w3.org/2000/01/rdf-schema#Class> ."
        for x in ("subj", "a", "b", "col", "col2")
    )
    await client.sparql_update(
        f"INSERT DATA {{ GRAPH <{substrate.ontology_graph_iri('ds-first')}> {{ {onto} }} }}"
    )
    inp.upper_datasets = frozenset({"ds-first"})
    for did, ver, meta in (
        ("ds-first", 1, _meta(1)),
        ("ds-second", 2, _meta(2)),
        ("ds-knowledge", 1, _meta(1, extra={"knowledge_source": "lab"})),
        ("ds-sample", 1, _meta(1, extra={"sample": "demo"})),
        ("ds-nometa", 1, None),
        ("ds-attached", 2, _meta(2)),  # 話に添えた表の ✓ が 2 つ目の版を公開した
        ("ds-table", 1, _meta(1)),
    ):
        await _put_design(client, did, ver)
        inp.metas[did] = meta
    # ---- 線（人の操作の正が無い道＝線の欄だけ）
    f["manual"] = await _put_line(client, V + "th", "isPartOf", V + "pr", by="human", at=_t(5))
    f["upper"] = await _put_line(
        client, EXO + "subj", "equivalentProperty", V + "pr", by="human", at=_t(6)
    )
    inp.uppers["ds-first"] = [
        {
            "subject": "property:r/x",
            "term": V + "pr",
            "relation": "equivalentProperty",
            "applied_at": _t(6),
            "drafted_by": "human",
        }
    ]
    f["suggest"] = await _put_line(
        client,
        EXO + "a",
        "equivalentClass",
        V + "th",
        by="machine",
        batch="suggest-20260107T000000",
        at=_t(7),
    )
    f["consult"] = await _put_line(
        client, V + "lat", "lowers", V + "th", by="ai", batch="chat-p1abc", reason="相談", at=_t(8)
    )
    # テーマの直の確定（呼び手がまとまりの名前を渡した）
    inp.themes = [
        {
            "id": "th1",
            "created_at": _t(9),
            "relations": [
                {"from": V + "lat2", "relation": "lowers", "to": V + "th"},
                {"from": V + "th", "relation": "hasQuantityKind", "to": QK + "Heat"},
                {"from": V + "lat", "relation": "isPartOf", "to": V + "pr"},
            ],
        }
    ]
    f["theme_named"] = await _put_line(
        client, V + "lat2", "lowers", V + "th", by="ai", batch="my-batch", reason="r", at=_t(9)
    )
    f["theme_ground"] = await _put_line(
        client, V + "th", "hasQuantityKind", QK + "Heat", by="human", batch=f"th1@{_t(9)}", at=_t(9)
    )
    f["theme_bare"] = await _put_line(
        client, V + "lat", "isPartOf", V + "pr", by="human", batch=f"th1@{_t(9)}", at=_t(9)
    )
    f["theme_ext"] = await _put_line(
        client,
        V + "pr",
        "isPartOf",
        V + "th",
        by="human",
        batch="th1@2026-01-10T00:00:00",
        at=_t(10),
    )
    f["other"] = await _put_line(
        client, V + "pr", "lowers", V + "lat", by="human", batch="weird", reason="r", at=_t(10, 1)
    )
    f["supported"] = await _put_line(
        client, V + "lat2", "raises", V + "pr", by="ai", batch="weird2", reason="r", at=_t(10, 3)
    )
    f["nobatch_ai"] = await _put_line(client, V + "pr", "raises", V + "lat", by="ai", at=_t(10, 2))
    f["after"] = await _put_line(client, V + "pr", "affects", V + "lat", by="human", at=FAR)
    # ---- 話 SID（1 つ目の話）
    chat_lines: dict[str, rt.FactRef] = {}
    c1, c3, c7 = _t(11), _t(12), _t(13)
    chat = {
        "id": SID,
        "version": 1,
        "turns": [
            _turn(  # 手番 t0: 操作だけ（✓ されず、あとの手番に掃き込まれる）
                "t0",
                SID,
                state="proposed",
                reply={
                    "ops": [
                        {"op": "add_concept", "key": "k1", "label_ja": "熱", "kind": "property"},
                        {"op": "add_concept", "key": "k2", "label_ja": "格子", "kind": "class"},
                        {"op": "add_concept", "key": "k3", "label_ja": "重複", "kind": "class"},
                        {"op": "add_relation", "from": "k2", "rel": "eq", "to": "standard:Foo"},
                    ]
                },
            ),
            _turn(  # 手番 t1: 返事全体の ✓（理由つき・両端が語彙内・接地・標準の語を言う線・曖昧）
                "t1",
                SID,
                commit={"batch": f"{SID}:t1", "at": c1, "lines": 5, "supported": []},
                reply={
                    "ops": [{"op": "add_relation", "from": "k2", "rel": "eq", "to": "standard:Own"}]
                },
            ),
            _turn(  # 手番 t2: 1 行だけ ✓（返事全体は ✓ していない）
                "t2",
                SID,
                state="proposed",
                confirmed=[{"batch": f"{SID}:t2", "at": _t(14)}],
                reply={"ops": []},
            ),
            _turn(  # 手番 t3: 取り消された（線は引き継ぎで t4 のまとまりへ移った）
                "t3",
                SID,
                state="reverted",
                commit={"batch": f"{SID}:t3", "at": c3, "lines": 1, "supported": []},
                reply={"ops": []},
            ),
            _turn(
                "t4",
                SID,
                commit={"batch": f"{SID}:t4", "at": _t(15), "lines": 1, "supported": []},
                reply={"ops": []},
            ),
            _turn(  # 手番 t5: 機械の手番（結べそうな線）の ✓
                "t5",
                SID,
                by="machine",
                commit={"applied": 1},
                reply={
                    "suggestions": [
                        {"subject": EXO + "b", "term": V + "lat", "relation": "equivalentClass"}
                    ]
                },
            ),
            _turn(  # 手番 t6: 話に添えた表の ✓（結ぶ列）
                "t6",
                SID,
                by="machine",
                attachment={"kind": "table", "dataset_id": "ds-table"},
                commit={"dataset_id": "ds-table", "published_at": _t(11)},
                reply={
                    "bindings": [
                        {"term": V + "pr", "relation": "eq", "decided": "bind", "subject": "p/x"}
                    ]
                },
            ),
            _turn(  # 手番 t7: 掃き込まれた手番の操作を言う線（返事全体の ✓）
                "t7",
                SID,
                commit={"batch": f"{SID}:t7", "at": c7, "lines": 1, "supported": []},
                reply={"ops": []},
            ),
            _turn(  # 手番 t8: 論文を添えた手番の ✓（根拠だけ足した線）
                "t8",
                SID,
                attachment={"kind": "paper", "dataset_id": "ds-attached"},
                commit={
                    "batch": f"{SID}:t8",
                    "at": _t(16),
                    "dataset_id": "ds-attached",
                    "published_at": _t(12),
                    "supported": [
                        {
                            "source": V + "lat2",
                            "relation": "raises",
                            "target": V + "pr",
                            "drafted_by": "ai",
                        }
                    ],
                },
                reply={"ops": []},
            ),
        ],
    }
    inp.chats.append(chat)
    # t1 の線
    b1 = f"{SID}:t1"
    chat_lines["reason"] = await _put_line(
        client, V + "lat", "isPartOf", V + "th", by="ai", batch=b1, reason="格子 + 電子", at=c1
    )
    chat_lines["both_in"] = await _put_line(
        client, V + "lat2", "isPartOf", V + "th", by="ai", batch=b1, at=c1
    )
    chat_lines["ground"] = await _put_line(
        client, V + "th", "hasQuantityKind", QK + "Foo2", by="ai", batch=b1, at=c1
    )
    chat_lines["said"] = await _put_line(
        client, V + "lat", "equivalentClass", "standard:Foo", by="ai", batch=b1, at=c1
    )
    chat_lines["said_own"] = await _put_line(
        client, V + "lat", "equivalentClass", "standard:Own", by="ai", batch=b1, at=c1
    )
    chat_lines["ambiguous"] = await _put_line(
        client, DUP1, "hasQuantityKind", QK + "Foo3", by="ai", batch=b1, at=c1
    )
    # t2: 1 行の ✓ の線と、時刻が合わない線
    chat_lines["one_row"] = await _put_line(
        client, V + "lat", "lowers", V + "lat2", by="ai", batch=f"{SID}:t2", at=_t(14)
    )
    chat_lines["no_time_match"] = await _put_line(
        client, V + "lat2", "lowers", V + "lat", by="ai", batch=f"{SID}:t2", at=_t(14, 5)
    )
    # t3 は取り消し・線は t4 へ引き継がれた
    chat_lines["moved"] = await _put_line(
        client, V + "th", "isPartOf", V + "lat", by="ai", batch=f"{SID}:t4", reason="r", at=_t(15)
    )
    # 取り消された手番（t3）のまとまりを持ったまま残った線: その手番の確かめは作らない
    chat_lines["reverted_left"] = await _put_line(
        client, V + "pr", "raises", V + "th", by="ai", batch=f"{SID}:t3", reason="r", at=c3
    )
    # t5 / t6
    chat_lines["suggested"] = await _put_line(
        client, EXO + "b", "equivalentClass", V + "lat", by="machine", batch=f"{SID}:t5", at=_t(17)
    )
    chat_lines["binding"] = await _put_line(
        client,
        EXO + "col",
        "equivalentProperty",
        V + "pr",
        by="machine",
        batch=f"{SID}:t6",
        at=_t(18),
    )
    chat_lines["unbound"] = await _put_line(
        client,
        EXO + "col2",
        "equivalentProperty",
        V + "lat",
        by="machine",
        batch=f"{SID}:t6",
        at=_t(18),
    )
    # t7: 標準の語。t0（別の手番）の操作が言う
    chat_lines["swept"] = await _put_line(
        client, V + "lat", "equivalentClass", "standard:Foo", by="ai", batch=f"{SID}:t7", at=c7
    )
    chat_lines.pop("swept")  # 同じ線は 1 つ。t1 の「said」を t7 にも使わない（下で別の線にする）
    chat_lines["swept"] = await _put_line(
        client, V + "lat", "equivalentClass", "standard:Foo2", by="ai", batch=f"{SID}:t7", at=c7
    )
    inp.chats[0]["turns"][0]["reply"]["ops"].append(
        {"op": "add_relation", "from": "k2", "rel": "eq", "to": "standard:Foo2"}
    )
    f.update({f"chat_{k}": v for k, v in chat_lines.items()})
    # 話が無い・読めない話
    f["chat_gone"] = await _put_line(
        client, V + "pr", "isPartOf", V + "lat2", by="ai", batch=f"{GONE}:t1", at=_t(20)
    )
    f["chat_gone_ground"] = await _put_line(
        client, V + "th", "hasQuantityKind", QK + "G2", by="ai", batch=f"{GONE}:t1", at=_t(20)
    )
    f["chat_bad"] = await _put_line(
        client, V + "pr", "isPartOf", V + "lat", by="ai", batch=f"{BAD}:t1", at=_t(20)
    )
    inp.unreadable_chats = 1
    inp.unreadable_chat_ids = frozenset({BAD})
    # ---- 台帳（知識）
    k1, k3, k4, k5, k6 = _t(21), _t(22), _t(23), _t(24), _t(25)
    store_lines = {}
    for name, (s, r, t) in {
        "p1": (V + "th", "makes", V + "lat"),
        "p3": (V + "lat", "makes", V + "pr"),
        "p5": (V + "pr", "hasProperty", V + "th"),
        "p6": (V + "lat2", "makes", V + "pr"),
    }.items():
        store_lines[name] = await _put_line(
            client, s, r, t, by="ai", batch="knowledge:lab", reason="確認", at=_t(21)
        )
    f["gone_knowledge"] = await _put_line(
        client, V + "lat2", "makes", V + "th", by="ai", batch="knowledge:lab", at=_t(21)
    )
    f.update({f"k_{k}": v for k, v in store_lines.items()})

    def lstr(fr: rt.FactRef) -> str:
        return "|".join((fr.parts[0], fr.parts[2], fr.parts[1]))

    lab = _ledger(
        "lab",
        {
            "a|b": _pair(
                "a",
                "b",
                by="ai",
                model="m1",
                confirmed=_conf("makes", k1),
                store=_store_ok(lstr(store_lines["p1"]), k1),
            ),
            "a|c": _pair("a", "c", by="ai", model="m1", confirmed=_conf("makes", k1)),
            "u|v": _pair(
                "u",
                "v",
                by="user",
                confirmed=_conf("makes", k3),
                store=_store_ok(lstr(store_lines["p3"]), k3),
            ),
            "d|e": _pair(
                "d",
                "e",
                by="ai",
                confirmed=None,
                rejected=[{"rel": "eq", "from": "d", "to": "e", "at": k4}],
            ),
            "o|r": _pair(
                "o",
                "r",
                by="origin",
                confirmed=_conf("hasProperty", k5),
                store=_store_ok(lstr(store_lines["p5"]), k5),
            ),
        },
    )
    lab2 = _ledger(
        "lab2",
        {
            "a|b": _pair(
                "a",
                "b",
                by="ai",
                confirmed=_conf("makes", k6),
                store=_store_ok(lstr(store_lines["p6"]), k6),
            )
        },
    )
    inp.ledgers = [lab, lab2]
    return w


async def _prepare(client: Any) -> World:
    """前から在る姿を作る（記録のグラフは空）→ 最初の写し（T0）。"""
    w = await build_world(client)
    await rs.first_copy(client)
    return w


def _reader(w: World) -> Any:
    async def read() -> bf.BackfillInputs:
        return w.inputs

    return read


async def _plan(client: Any, w: World, **kw: Any) -> bf.Plan:
    return await bf.make_plan(client, _reader(w), **kw)


def _where(plan: bf.Plan, fact: rt.FactRef) -> tuple[list[bf.Add], list[bf.Reading]]:
    return (
        [a for a in plan.adds if a.fact.id == fact.id],
        [r for r in plan.readings if r.fact.id == fact.id],
    )


def _one_add(plan: bf.Plan, fact: rt.FactRef, **expect: Any) -> bf.Add:
    adds, readings = _where(plan, fact)
    assert adds, f"no add for {fact.parts}; readings={readings}"
    assert not readings, f"unexpected reading for {fact.parts}: {readings}"
    a = adds[0]
    for k, v in expect.items():
        assert getattr(a, k) == v, f"{k}: {getattr(a, k)!r} != {v!r} for {fact.parts}"
    return a


def _one_reading(plan: bf.Plan, fact: rt.FactRef, origin: str, reason: str) -> None:
    adds, readings = _where(plan, fact)
    assert not adds, f"unexpected add for {fact.parts}: {adds}"
    assert [(r.origin, r.reason) for r in readings] == [(origin, reason)], (
        f"{fact.parts}: {readings}"
    )


# ---------------------------------------------------------------------------
# 下見: 種類ごと・内訳ごとの件数と、道ごとの決め方


async def test_preview_counts_each_kind_and_bucket(client: Any) -> None:
    w = await _prepare(client)
    plan = await _plan(client, w)
    s = plan.summary()
    # 線
    assert s["line"]["decided"] >= 12
    assert s["line"]["machine-added"] >= 4
    assert s["line"]["covered-by-pair"] == 4  # 台帳の確認済みの組が結ぶ線（組が数える）
    assert s["line"]["unknown:chat-gone"] == 1  # 欄から言えない物（接地の線）
    assert s["line"]["unknown:ledger-gone"] == 1
    # 台帳の組（lab 4 件＋ lab2 1 件の確認と、「違う」1 件）
    assert s["ledger-pair"] == {"decided": 5, "denied": 1}
    # 版: 知識の束の写し＝人の確認なしで入った・同梱の見本＝同梱
    assert s["design"]["unreviewed-source"] == 1
    assert s["design"]["built-in"] == 1
    assert s["design"]["unknown:no-meta"] == 1
    assert s["design"]["unknown:republished-or-resynced"] == 1
    assert s["design"]["decided"] == 3  # 最初の版・表の ✓・論文の ✓
    # 用語・目録
    assert s["term"]["machine-added"] == 1
    assert s["catalog-item"]["built-in"] == 1
    assert s["catalog-item"]["decided"] == 2
    # 例は 3 件まで
    assert all(len(v) <= 3 for kinds in plan.examples_out().values() for v in kinds.values())
    # 下見は何も書かない
    out = await bf.run(client, _reader(w), apply=False)
    assert out["applied"] is False and out["done"] is False
    assert out["to_add"]["confirmations"] > 0 and out["to_add"]["readings"] > 0
    adds, _ = await bf.pending_adds(client, plan)
    assert len(adds) == len(plan.adds)  # 記録のグラフに、まだ何も足していない


async def test_each_road_of_a_line(client: Any) -> None:
    w = await _prepare(client)
    p = await _plan(client, w)
    f = w.f
    # 線の欄だけの道（§9.4）
    # まとまりの無い線は、人がつながりを作った線も、当てはめの項目が書ける同じ欄の形＝人にしない
    _one_reading(p, f["manual"], rec.ORIGIN_UNKNOWN, "no-batch")
    _one_reading(p, f["upper"], rec.ORIGIN_MACHINE_ADDED, "upper-applied:human")  # H17
    _one_add(
        p, f["suggest"], entry=rec.ENTRY_SUGGESTED_LINES, proposer=("machine", "suggested-lines")
    )
    # 相談の図の線（ホームか、データセットの側の相談の当てはめか）は、欄からは言えない
    _one_reading(p, f["consult"], rec.ORIGIN_UNKNOWN, "consult-or-applied")
    # テーマの直の確定で、呼び手がまとまりの名前を渡した線
    _one_add(p, f["theme_named"], entry=rec.ENTRY_CHAT, batch_key="my-batch")
    _one_reading(p, f["theme_ground"], rec.ORIGIN_MACHINE_ADDED, "grounding-line")
    _one_reading(p, f["theme_bare"], rec.ORIGIN_UNKNOWN, "unmapped-row")
    _one_reading(p, f["theme_ext"], rec.ORIGIN_UNKNOWN, "theme-extended")
    _one_reading(p, f["other"], rec.ORIGIN_UNKNOWN, "other-batch")
    _one_reading(p, f["nobatch_ai"], rec.ORIGIN_UNKNOWN, "no-batch")
    # T0 のあとに書き換わった線には足さない（見立て unknown after-t0）
    _one_reading(p, f["after"], rec.ORIGIN_UNKNOWN, "after-t0")
    # 話
    _one_add(p, f["chat_reason"], entry=rec.ENTRY_CHAT, detail="whole-reply", batch_key=f"{SID}:t1")
    _one_add(p, f["chat_both_in"], detail="whole-reply")
    _one_reading(p, f["chat_ground"], rec.ORIGIN_MACHINE_ADDED, "grounding-line")
    _one_add(p, f["chat_said_own"], detail="whole-reply")  # 同じ手番の操作が言う線（標準の語）
    _one_add(p, f["chat_said"], detail="swept")  # 別の手番（t0）の操作が言う線
    _one_reading(p, f["chat_ambiguous"], rec.ORIGIN_UNKNOWN, "unmapped-row")
    _one_add(p, f["chat_one_row"], detail="one-by-one", batch_key=f"{SID}:t2")
    _one_reading(p, f["chat_no_time_match"], rec.ORIGIN_UNKNOWN, "unmapped-row")
    # 引き継ぎ: 元の手番（t3）の確かめは作らず、引き継ぎ先（t4）の確かめになる
    moved = _one_add(p, f["chat_moved"], batch_key=f"{SID}:t4", detail="whole-reply")
    assert not [a for a in p.adds if a.batch_key == f"{SID}:t3"]
    _one_reading(p, f["chat_reverted_left"], rec.ORIGIN_UNKNOWN, "unmapped-row")
    assert moved.at == rec.normalize_time(_t(15))
    # 結べそうな線・結ぶ列・結ぶ列に対応しない機械の線
    _one_add(p, f["chat_suggested"], entry=rec.ENTRY_SUGGESTED_LINES)
    _one_add(p, f["chat_binding"], entry=rec.ENTRY_TABLE, proposer=("machine", "bindings"))
    _one_reading(p, f["chat_unbound"], rec.ORIGIN_MACHINE_ADDED, "upper-applied")
    # 掃き込まれた手番の操作が言う線
    _one_add(p, f["chat_swept"], detail="swept")
    # 話を消した線・読めない話の線（読めない話は飛ばす＝見立ても作らない）
    # 話のファイルが無くても、欄から言える物は人が決めた（理由が在る・両端が語彙内で AI/人）
    _one_add(p, f["chat_gone"], entry=rec.ENTRY_CHAT, batch_key=f"{GONE}:t1", detail="")
    # 接地の線・結ぶ列・結べそうな線は欄から言えない（誰が＝機械・標準の語で理由が無い）
    _one_reading(p, f["chat_gone_ground"], rec.ORIGIN_UNKNOWN, "chat-gone")
    assert _where(p, f["chat_bad"]) == ([], [])
    assert p.pending == 1
    # 根拠だけ足した線（commit.supported）
    sup = [a for a in p.adds if a.says == "evidence-added"]
    assert len(sup) == 1 and sup[0].entry == rec.ENTRY_PAPER and sup[0].detail == "whole-reply"
    assert sup[0].fact.id == f["supported"].id
    # 知識の線: 台帳の組が覆う線と、どの台帳の組の結び先でもない線
    _one_reading(p, f["gone_knowledge"], rec.ORIGIN_UNKNOWN, "ledger-gone")
    assert all(_where(p, f[k]) == ([], []) for k in ("k_p1", "k_p3", "k_p5", "k_p6"))


async def test_terms_catalog_and_designs(client: Any) -> None:
    w = await _prepare(client)
    p = await _plan(client, w)
    by_iri = {
        fa.parts[0]: fa for fa in (rt.term_fact(V + s) for s in ("th", "ai1", "late", "nodate"))
    }
    _one_add(p, by_iri[V + "th"], entry=rec.ENTRY_VOCAB, proposer=("person", "local-user"))
    _one_add(p, by_iri[V + "ai1"], proposer=("ai", "unknown-model"))
    assert _where(p, by_iri[V + "ai1"])[0][0].at == rec.normalize_time(_t(2))
    _one_reading(p, by_iri[V + "late"], rec.ORIGIN_UNKNOWN, "after-t0")
    _one_reading(p, by_iri[V + "nodate"], rec.ORIGIN_UNKNOWN, "no-time")
    # kt_ の語・同梱の目録・知識の束の写し・同梱の見本には確かめを作らない
    _one_reading(p, rt.term_fact(V + "kt_0123456789ab"), rec.ORIGIN_MACHINE_ADDED, "kt-term")
    _one_reading(p, rt.catalog_fact(XW + "rel_builtin"), rec.ORIGIN_BUILT_IN, "builtin-catalog")
    human = _where(p, rt.catalog_fact(XW + "u_human"))[0]
    assert {a.verb for a in human} == {rec.VERB_CONFIRM, rec.VERB_RETIRE}  # やめた物は retire も

    # 版
    def design(did: str, ver: int) -> rt.FactRef:
        return rt.design_fact(did, substrate.versioned_graph_iri(did, ver))

    _one_add(p, design("ds-first", 1), entry=rec.ENTRY_TABLE, batch_key="pre-model:ds-first")
    _one_reading(p, design("ds-second", 2), rec.ORIGIN_UNKNOWN, "republished-or-resynced")
    _one_reading(p, design("ds-knowledge", 1), rec.ORIGIN_UNREVIEWED_SOURCE, "knowledge-copy")
    _one_reading(p, design("ds-sample", 1), rec.ORIGIN_BUILT_IN, "sample")
    _one_reading(p, design("ds-nometa", 1), rec.ORIGIN_UNKNOWN, "no-meta")
    # 最初の版と 2 つ目以降の版: 話に添えた表・論文の ✓ が公開した版は、2 つ目でも人が決めた
    _one_add(p, design("ds-table", 1))
    att = _one_add(p, design("ds-attached", 2), at=rec.normalize_time(_t(12)))
    assert att.replaces and att.replaces[0].parts[0] == "ds-attached"


async def test_ledger_roads(client: Any) -> None:
    """知識: 台帳の組ごとに当時の ``confirmed.at`` で確かめが付く。2 つの取り込み元が同じ組を
    持つとき両方に付く・「違う」は deny・壊れた台帳は飛ばして件数が出る。"""
    w = await _prepare(client)
    p = await _plan(client, w)

    def pair_adds(source: str, key: str) -> list[bf.Add]:
        return [
            a
            for a in p.adds
            if a.fact.kind == rec.FACT_LEDGER_PAIR and a.fact.parts[:2] == (source, key)
        ]

    ab = pair_adds("lab", "a|b")[0]
    assert ab.verb == rec.VERB_CONFIRM and ab.at == rec.normalize_time(_t(21))
    assert ab.proposer == ("ai", "m1") and ab.resolution_line is not None
    assert ab.detail == "same-request"  # 同じ時刻の組が 2 つ（a|b と a|c）
    ac = pair_adds("lab", "a|c")[0]
    assert ac.resolution_line is None  # 台帳が「置いた」と言わない組には結びを足さない
    uv = pair_adds("lab", "u|v")[0]
    assert uv.proposer == ("person", "local-user") and uv.detail == ""  # 1 つだけ＝書かない
    assert pair_adds("lab", "o|r")[0].proposer == ("home", "lab")
    # 2 つの取り込み元が同じ組を持つ: 両方に付く（組の事実の ID が別）
    assert pair_adds("lab2", "a|b")[0].fact.id != ab.fact.id
    # 「違う」
    deny = pair_adds("lab", "d|e")[0]
    assert deny.verb == rec.VERB_DENY and deny.at == rec.normalize_time(_t(23))
    # 壊れた台帳: 飛ばして件数が出る・済んだ印は付かない
    w.inputs.unreadable_ledgers = 1
    out = await bf.run(client, _reader(w), apply=True)
    assert out["unreadable"]["ledgers"] == 1 and out["done"] is False
    assert await rs.backfill_done_at(client) is None


async def test_unreadable_inputs_are_skipped_not_emptied(client: Any) -> None:
    w = await _prepare(client)
    w.inputs.themes_readable = False
    p = await _plan(client, w)
    # テーマが読めないと、テーマの直の確定かを言えない線は決めずに飛ばす
    assert _where(p, w.f["theme_named"]) == ([], [])
    assert p.unreadable["themes"] == 1 and p.pending >= 1
    out = await bf.run(client, _reader(w), apply=True)
    assert out["done"] is False


# ---------------------------------------------------------------------------
# 実行: X1〜X5 が 0・2 回目で文の数が変わらない・今の正に何も書かない


async def _all_statements(client: Any, graph: str | None = None) -> set[tuple[str, ...]]:
    g = f"GRAPH <{graph}> {{ ?s ?p ?o }}" if graph else "GRAPH ?g { ?s ?p ?o }"
    rows = await rs._rows(client, f"SELECT ?s ?p ?o WHERE {{ {g} }}")
    return {(rs._v(b, "s"), rs._v(b, "p"), rs._v(b, "o")) for b in rows}


async def _non_record_counts(client: Any) -> dict[str, int]:
    rows = await rs._rows(
        client, "SELECT ?g (COUNT(*) AS ?n) WHERE { GRAPH ?g { ?s ?p ?o } } GROUP BY ?g"
    )
    return {rs._v(b, "g"): int(rs._v(b, "n")) for b in rows if rs._v(b, "g") != rec.RECORDS_GRAPH}


async def test_apply_then_check_is_clean_and_writes_only_records(client: Any) -> None:
    w = await _prepare(client)
    before = await _non_record_counts(client)
    out = await bf.run(client, _reader(w), apply=True)
    assert out["applied"] is False or out["applied"] is True
    # 読めない話が 1 つ在る入力なので、済んだ印は付かない → 読めるようにして走らせ直す
    assert out["done"] is False
    w.inputs.unreadable_chats = 0
    w.inputs.unreadable_chat_ids = frozenset()
    out = await bf.run(client, _reader(w), apply=True)
    assert out["done"] is True and out["to_add"] == {"confirmations": 0, "readings": 0}
    # 今の正（記録のグラフ以外の全部のグラフ）に何も書かない
    assert await _non_record_counts(client) == before
    # 検査: X1〜X5 が 0
    chk = await rs.check(client, backfill_reader=_reader(w))
    m = chk["mismatches"]
    assert [m[k]["count"] for k in ("X1", "X2", "X4", "X5")] == [0, 0, 0, 0], m["X5"]
    assert m["X5"]["applies"] is True and m["X5"]["to_add"] == 0
    # 2 回目の実行で、記録のグラフの文の数が変わらない
    stmts = await _all_statements(client, rec.RECORDS_GRAPH)
    out2 = await bf.run(client, _reader(w), apply=True)
    assert out2["written"] == {
        "confirmations": 0,
        "readings": 0,
        "deleted_readings": 0,
        "updates": 0,
    }
    assert await _all_statements(client, rec.RECORDS_GRAPH) == stmts


async def test_no_false_confirmations(client: Any) -> None:
    """人が決めていない物（機械が足した・同梱・人の確認なしで入った・分からない）に確かめが付かない。
    確かめが付くのは、計画が「人が決めた」とした事実だけ。"""
    w = await _prepare(client)
    p = await _plan(client, w)
    w.inputs.unreadable_chats = 0
    w.inputs.unreadable_chat_ids = frozenset()
    await bf.run(client, _reader(w), apply=True)
    proposals, confirmations, _, _ = await rs.load_for_fold(client)
    by_pid = {pp.id: pp.fact for pp in proposals}
    confirmed_facts = {by_pid.get(c.target, c.target) for c in confirmations}
    readings = {r.fact.id for r in p.readings}
    f = w.f
    for key in (
        "upper",
        "theme_ground",
        "chat_ground",
        "chat_unbound",
        "other",
        "chat_gone_ground",
    ):
        assert f[key].id in readings and f[key].id not in confirmed_facts, key
    for fa in (
        rt.term_fact(V + "kt_0123456789ab"),
        rt.catalog_fact(XW + "rel_builtin"),
        rt.design_fact("ds-sample", substrate.versioned_graph_iri("ds-sample", 1)),
        rt.design_fact("ds-knowledge", substrate.versioned_graph_iri("ds-knowledge", 1)),
    ):
        assert fa.id not in confirmed_facts
    # 確かめは全部 decided-by-person・pre-model・settled。「見て確かめた」は 1 件も無い
    rows = await rs.list_confirmations(client, limit=100000)
    assert rows
    assert {(r["kind"], r["basis"], r["era"], r["state"]) for r in rows} == {
        (rec.KIND_DECIDED_BY_PERSON, rec.BASIS_PRE_MODEL, rec.ERA_PRE_MODEL, rec.STATE_SETTLED)
    }
    # 記録に、個人の名前・手元のパスが入らない
    text = " ".join(" ".join(t) for t in await _all_statements(client, rec.RECORDS_GRAPH))
    assert "/Users/" not in text and "masaya" not in text.lower()
    # 見立ては、確かめが効いていなければ置いた記録の pre-model の代わりに読まれる
    _, _, placements, resolutions = await rs.load_for_fold(client)
    folded = rec.fold(
        proposals, confirmations, placements, resolutions, await rs.load_readings(client)
    )
    assert folded.placed_origin[f["upper"].id] == rec.ORIGIN_MACHINE_ADDED
    detail = await rs.fact_detail(client, f["upper"].id)
    assert detail["origin"] == rec.ORIGIN_MACHINE_ADDED
    assert detail["placements"][0]["origin"] == rec.ORIGIN_PRE_MODEL  # 置いた記録は書き換えない
    assert [r["reason"] for r in detail["readings"]] == ["upper-applied:human"]


async def test_checked_facts_do_not_read_the_reading(client: Any) -> None:
    """あとで人が確かめを書いても、見立ては消さない（確かめが効いていれば読まれないだけ）。"""
    w = await _prepare(client)
    w.inputs.unreadable_chats = 0
    w.inputs.unreadable_chat_ids = frozenset()
    await bf.run(client, _reader(w), apply=True)
    fa = w.f["upper"]
    async with rs.person_ticket(client, rec.ENTRY_MANUAL_LINE) as t:
        t.declare(
            rt.Declaration(
                verb=rec.VERB_CONFIRM,
                fact=fa,
                at=rs.now_iso(),
                says="relation",
                kind=rec.KIND_DECIDED_BY_PERSON,
                basis=rec.BASIS_NO_SCREEN,
            )
        )
        await rs.begin(client, t)
    proposals, confirmations, placements, resolutions = await rs.load_for_fold(client)
    folded = rec.fold(
        proposals, confirmations, placements, resolutions, await rs.load_readings(client)
    )
    assert fa.id in folded.checked
    assert folded.placed_origin[fa.id] == rec.ORIGIN_PRE_MODEL  # 見立ては読まない
    assert len(await rs.load_readings(client)) == len(
        {r.fact for r in await rs.load_readings(client)}
    )


async def test_a_line_revoked_before_the_run_ends_up_unchecked(client: Any) -> None:
    """走らせる前に人が型の前の線を取り消し → あとで実行。確かめた（当時）→取り消した（今）の順で、
    確かめの軸で効いていない。"""
    w = await _prepare(client)
    w.inputs.unreadable_chats = 0
    w.inputs.unreadable_chat_ids = frozenset()
    fa = w.f["suggest"]
    async with rs.person_ticket(client, rec.ENTRY_SUGGESTED_LINES) as t:
        t.declare(
            rt.Declaration(
                verb=rec.VERB_UNCONFIRM,
                fact=fa,
                at=rs.now_iso(),
                on="fact",
                kind=rec.KIND_DECIDED_BY_PERSON,
                basis=rec.BASIS_NO_SCREEN,
            )
        )
        await rs.begin(client, t)
    await bf.run(client, _reader(w), apply=True)
    proposals, confirmations, placements, resolutions = await rs.load_for_fold(client)
    folded = rec.fold(
        proposals, confirmations, placements, resolutions, await rs.load_readings(client)
    )
    mine = [c for c in confirmations if c.target in {pp.id for pp in proposals if pp.fact == fa.id}]
    assert [c.verb for c in mine] == [rec.VERB_CONFIRM]  # 当時の確かめは書かれた
    assert fa.id not in folded.checked  # 今は効いていない（取り消したほうが後）
    chk = await rs.check(client, backfill_reader=_reader(w))
    assert chk["mismatches"]["X5"]["count"] == 0


# ---------------------------------------------------------------------------
# 途中で止めても続きから・同時に 2 つ走らせても同じ


async def test_interrupted_run_resumes_to_the_same_statements(client: Any) -> None:
    w = await _prepare(client)
    w.inputs.unreadable_chats = 0
    w.inputs.unreadable_chat_ids = frozenset()
    # 基準: 1 回で走らせた結果（同じ内容を別のストアに作るのは重いので、この世界で先に走らせ、
    # 記録のグラフだけを消して、止めた走りと比べる）
    await bf.run(client, _reader(w), apply=True)
    full = await _all_statements(client, rec.RECORDS_GRAPH)
    only_backfill = {t for t in full}
    # 記録付けで足した物だけを消す（最初の写しと T0 は残す）: 見立て・確かめ・提案・まとまり・結び
    await client.sparql_update(
        f"DELETE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ ?s ?p ?o }} }} "
        f"WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ "
        f"?s ?p ?o . ?s a ?t . VALUES ?t {{ <{rec.rec('Confirmation')}> <{rec.rec('Proposal')}> "
        f"<{rec.rec('Batch')}> <{rec.rec('OriginReading')}> <{rec.rec('Resolution')}> "
        f"<{rec.rec('Agent')}> }} }} }} ;\n"
        f"DELETE WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ <{rs.BACKFILL_NODE}> ?p ?o }} }}"
    )
    assert await rs.backfill_done_at(client) is None
    # 小分け（1 回の更新に 2 件）で、3 つ目の更新を落とす
    real_update = client.sparql_update
    calls = {"n": 0}

    async def flaky(update: str) -> None:
        if f"<{rec.rec('Confirmation')}>" in update and rec.RECORDS_GRAPH in update:
            calls["n"] += 1
            if calls["n"] == 3:
                raise RuntimeError("stopped halfway")
        await real_update(update)

    client.sparql_update = flaky  # type: ignore[method-assign]
    plan = await _plan(client, w)
    with pytest.raises(RuntimeError, match="stopped halfway"):
        await bf.write(client, plan, chunk=2)
    client.sparql_update = real_update  # type: ignore[method-assign]
    partial = await _all_statements(client, rec.RECORDS_GRAPH)
    assert partial != full and await rs.backfill_done_at(client) is None
    # 走らせ直すと、1 回で走らせた結果と同じ文の集合になる
    await bf.run(client, _reader(w), apply=True)
    assert await _all_statements(client, rec.RECORDS_GRAPH) == full == only_backfill


async def test_two_concurrent_runs_end_the_same(client: Any) -> None:
    w = await _prepare(client)
    w.inputs.unreadable_chats = 0
    w.inputs.unreadable_chat_ids = frozenset()
    await asyncio.gather(
        bf.run(client, _reader(w), apply=True), bf.run(client, _reader(w), apply=True)
    )
    both = await _all_statements(client, rec.RECORDS_GRAPH)
    out = await bf.run(client, _reader(w), apply=True)
    assert out["written"]["confirmations"] == 0 and out["written"]["readings"] == 0
    assert await _all_statements(client, rec.RECORDS_GRAPH) == both


# ---------------------------------------------------------------------------
# 新しい検査 X5 は、わざと壊すと落ちる


async def test_x5_fails_when_broken_on_purpose(client: Any) -> None:
    w = await _prepare(client)
    w.inputs.unreadable_chats = 0
    w.inputs.unreadable_chat_ids = frozenset()
    await bf.run(client, _reader(w), apply=True)
    assert (await rs.check(client, backfill_reader=_reader(w)))["mismatches"]["X5"]["count"] == 0
    # (a) 見立てを 1 件消す → 確かめも見立ても持たない事実が出る
    victim = w.f["upper"]
    rid = rs._iri(rec.RESOURCE_READING, rec.reading_id(victim.id))
    await client.sparql_update(
        f"DELETE WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ <{rid}> ?p ?o }} }}"
    )
    x5 = (await rs.check(client, backfill_reader=_reader(w)))["mismatches"]["X5"]
    assert x5["no_confirmation_or_reading"] == 1 and x5["count"] >= 1
    # (c) 下見が「足す」と言う記録が残る（消した見立ては下見が足すと言う）
    assert x5["to_add"] >= 1
    await bf.run(client, _reader(w), apply=True)  # 走らせ直すと戻る
    assert (await rs.check(client, backfill_reader=_reader(w)))["mismatches"]["X5"]["count"] == 0
    # (b) 1 つの事実に見立てが 2 件
    rid2 = rs._iri(rec.RESOURCE_READING, "dup" + "0" * 29)
    await client.sparql_update(
        f"INSERT DATA {{ GRAPH <{rec.RECORDS_GRAPH}> {{ <{rid2}> a <{rec.rec('OriginReading')}> ; "
        f"<{rec.rec('fact')}> <{rs._iri(rec.RESOURCE_FACT, victim.id)}> ; "
        f'<{rec.rec("origin")}> "unknown" ; <{rec.rec("reason")}> "x" . }} }}'
    )
    x5 = (await rs.check(client, backfill_reader=_reader(w)))["mismatches"]["X5"]
    assert x5["duplicate_readings"] == 1 and x5["count"] >= 1
    await client.sparql_update(
        f"DELETE WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ <{rid2}> ?p ?o }} }}"
    )
    # (c) だけが原因: 「やめた」の確かめを 1 件消す（同じ事実の別の確かめは残る＝(a) は 0）
    cid = rec.confirmation_id(
        rec.VERB_RETIRE, rt.catalog_fact(XW + "u_human").id, rec.normalize_time(_t(4))
    )
    await client.sparql_update(
        f"DELETE WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ "
        f"<{rs._iri(rec.RESOURCE_CONFIRMATION, cid)}> ?p ?o }} }}"
    )
    x5 = (await rs.check(client, backfill_reader=_reader(w)))["mismatches"]["X5"]
    assert x5["no_confirmation_or_reading"] == 0 and x5["to_add"] == 1 and x5["count"] == 1
    await bf.run(client, _reader(w), apply=True)
    # 済んだ印が無ければ X5 は何も言わない（まだ走らせていない）
    await client.sparql_update(
        f"DELETE WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ <{rs.BACKFILL_NODE}> ?p ?o }} }}"
    )
    assert (await rs.check(client))["mismatches"]["X5"] == {
        "count": 0,
        "implemented": True,
        "applies": False,
        "deep": False,
        "c_checked": False,
    }


async def test_classify_skips_facts_with_a_live_confirmation_after_t0(client: Any) -> None:
    """T0 のあとに人が上書きした線（時刻が T0 より後で、生きた確かめが付いた線）には足さない。"""
    w = await _prepare(client)
    after = w.f["after"]
    plan = await _plan(client, w, confirmer=("person", "key-holder"))
    _one_reading(plan, after, rec.ORIGIN_UNKNOWN, "after-t0")
    t0 = await rs.first_copy_done_at(client)
    assert t0 is not None
    store = await bf.read_store_view(client)
    pre = await bf.pre_model_facts(client)
    plan2 = bf.classify(
        t0,
        store,
        w.inputs,
        pre_model=pre,
        live_facts={after.id},
        confirmer=("person", "key-holder"),
    )
    assert _where(plan2, after) == ([], [])
    # 確かめる人は今の決まり（サーバ＝key-holder）
    assert {a.proposer for a in plan.adds if a.proposer[0] == "person"} == {
        ("person", "key-holder")
    }


async def test_not_ready_before_the_first_copy(client: Any) -> None:
    w = await build_world(client)
    with pytest.raises(bf.NotReady):
        await bf.run(client, _reader(w))


def test_the_reader_stays_out_of_ingest_and_the_vocabulary_is_stable() -> None:
    assert rec.RESOURCE_READING in rec.RESOURCE_KINDS
    assert rec.CLASS_ORIGIN_READING in rec.CLASSES
    assert rec.reading_id("f") == rec.reading_id("f") != rec.reading_id("g")
    assert {"machine-added", "built-in", "unreviewed-source", "unknown"} == rec.READING_ORIGINS
    with open(bf.__file__, encoding="utf-8") as fh:
        src = fh.read()
    assert "asterism_api" not in src  # ingest は api を知らない
