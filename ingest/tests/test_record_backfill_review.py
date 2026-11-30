"""型の前からある物への記録付け（Step 3）への反証（1 回目）の直しを、場合ごとに固定する。

* 1 データセットを削除すると、公開の副作用の当てはめの線が「人がつながりを作った」にならない
* 2 registry の場所が違う・空なら書かない／見立ては読み直せる
* 3 見立ては、確かめの記録が 1 件も無い事実にだけ
* 5 確かめる人は最初の実行で決まる
* 7 理由の符号（T0 以降の台帳の確認・「違う」）
* 8 同梱の見本は印が無くても同梱
* 9 分け方は別スレッド
* 話のファイルが無い線: 欄から言える物は人が決めた
"""

from __future__ import annotations

import threading
from typing import Any

import pytest
from test_record_backfill import (  # noqa: F401
    FAR,
    GONE,
    QK,
    SID,
    V,
    World,
    _all_statements,
    _ledger,
    _meta,
    _one_add,
    _one_reading,
    _pair,
    _put_design,
    _put_line,
    _put_term,
    _reader,
    _t,
    _turn,
    build_world,
    real_server,
)
from test_record_backfill import client as _client_fixture

from asterism import record_backfill as bf
from asterism import record_store as rs
from asterism import record_ticket as rt
from asterism import records as rec
from asterism import substrate
from asterism.dataset_summary import DEMO_DATASET_ID

pytest.importorskip("pyoxigraph")

client = _client_fixture  # 同じ 2 通り（代役・本物）のストアで走らせる
DS = "https://example.org/datasets/{n}/ontology#"


async def _onto(client: Any, dsid: str, *words: str) -> None:
    body = " ".join(f"<{w}> a <http://www.w3.org/2000/01/rdf-schema#Class> ." for w in words)
    await client.sparql_update(
        f"INSERT DATA {{ GRAPH <{substrate.ontology_graph_iri(dsid)}> {{ {body} }} }}"
    )


async def _base(client: Any) -> World:
    """用語 2 つ（共通の語彙）だけの、小さな前から在る姿。"""
    w = World()
    await _put_term(client, "th", label="熱", generated_at=_t(1))
    await _put_term(client, "pr", label="価格", generated_at=_t(1, 1))
    return w


async def _first_copy(client: Any, w: World) -> None:
    await rs.first_copy(client)
    w.inputs.unreadable_chats = 0


# ---------------------------------------------------------------------------
# 1 まとまりの無い線・当てはめの線は、人にしない（データセットの語かどうかは問わない）


async def test_a_line_without_a_batch_is_never_a_human_line(client: Any) -> None:
    w = await _base(client)
    alive, dead, no_upper = DS.format(n="alive"), DS.format(n="dead"), DS.format(n="noupper")
    await _onto(client, "ds-alive", alive + "w1", alive + "w2")
    await _onto(
        client, "ds-noupper", no_upper + "w4"
    )  # dead の ontology のグラフは無い（削除済み）
    for did in ("ds-alive", "ds-noupper"):
        await _put_design(client, did, 1)
        w.inputs.metas[did] = _meta(1)
    w.inputs.upper_datasets = frozenset({"ds-alive"})
    w.inputs.uppers["ds-alive"] = [
        {
            "subject": "p/x",
            "term": V + "pr",
            "relation": "equivalentProperty",
            "applied_at": _t(5),
            "drafted_by": "human",
        }
    ]
    f = w.f
    f["applied"] = await _put_line(
        client, alive + "w1", "equivalentProperty", V + "pr", by="human", at=_t(5)
    )  # 当てはめの時刻と同じ
    f["human_alive"] = await _put_line(
        client, alive + "w2", "equivalentProperty", V + "pr", by="human", at=_t(6)
    )  # 当てはめの時刻と違う（人が作ったのかも知れないが、そう言える根拠は無い）
    f["both_vocab"] = await _put_line(client, V + "th", "isPartOf", V + "pr", by="human", at=_t(7))
    f["deleted"] = await _put_line(
        client, dead + "w3", "equivalentProperty", V + "pr", by="human", at=_t(11)
    )  # 削除したデータセットの語（当てはめの控えは registry と一緒に消えた）
    f["no_upper"] = await _put_line(
        client, no_upper + "w4", "equivalentProperty", V + "pr", by="human", at=_t(8)
    )  # データセットは在るが upper.json が無い
    f["deleted_suggest"] = await _put_line(
        client, dead + "w5", "equivalentClass", V + "th", by="machine", batch="suggest-1", at=_t(9)
    )  # ほかの道でも、削除したデータセットの語の線は人にしない
    f["standard"] = await _put_line(
        client, V + "th", "hasQuantityKind", QK + "X", by="human", at=_t(10)
    )  # 端点が標準の語の人の線は、人だと言える根拠が無い
    await _first_copy(client, w)
    p = await bf.make_plan(client, _reader(w))
    _one_reading(p, f["applied"], rec.ORIGIN_MACHINE_ADDED, "upper-applied:human")
    # まとまりの無い線は、当てはめの控えと合わなければ全部「分からない」。端点がデータセットの語か
    # 共通の語彙の用語かは問わない（当てはめの項目が同じ欄の形を作れる）
    for k in ("human_alive", "both_vocab", "deleted", "no_upper", "standard"):
        _one_reading(p, f[k], rec.ORIGIN_UNKNOWN, "no-batch")
    # 結べそうな線の口を直に叩いた確定は、人の操作でしか作れないので、削除したデータセットの語でも人
    _one_add(
        p,
        f["deleted_suggest"],
        entry=rec.ENTRY_SUGGESTED_LINES,
        proposer=("machine", "suggested-lines"),
    )


async def test_the_upper_match_does_not_depend_on_the_shape_of_the_iri(client: Any) -> None:
    """当てはめの判定は、読めた全部のデータセットの ``upper.json`` と線を突き合わせる。
    端点が共通の語彙の名前空間でも自前の IRI でも、まとまりが ``chat-`` でも、
    当てはめの控えと合えば機械が足した物。"""
    w = await _base(client)
    own = "https://example.org/onto#"
    await _put_design(client, "ds-own", 1)
    w.inputs.metas["ds-own"] = _meta(1)
    w.inputs.uppers["ds-own"] = [
        {"subject": V + "th", "term": V + "pr", "relation": "isPartOf", "applied_at": _t(5)},
        {
            "subject": own + "Sample",
            "term": V + "pr",
            "relation": "subClassOf",
            "applied_at": _t(6),
            "drafted_by": "ai",
            "batch": "chat-p9",
        },
    ]
    f = w.f
    f["sv"] = await _put_line(client, V + "th", "isPartOf", V + "pr", by="human", at=_t(5))
    f["own_consult"] = await _put_line(
        client, own + "Sample", "subClassOf", V + "pr", by="ai", batch="chat-p9", at=_t(6)
    )
    f["consult_nohit"] = await _put_line(
        client, own + "Other", "subClassOf", V + "pr", by="ai", batch="chat-p9", at=_t(7)
    )
    await _first_copy(client, w)
    p = await bf.make_plan(client, _reader(w))
    _one_reading(p, f["sv"], rec.ORIGIN_MACHINE_ADDED, "upper-applied")
    _one_reading(p, f["own_consult"], rec.ORIGIN_MACHINE_ADDED, "upper-applied:ai")
    _one_reading(p, f["consult_nohit"], rec.ORIGIN_UNKNOWN, "consult-or-applied")


# ---------------------------------------------------------------------------
# 話のファイルが無い線


async def test_lines_of_a_missing_chat_file_are_decided_only_when_the_fields_say_so(
    client: Any,
) -> None:
    w = await _base(client)
    f = w.f
    b = f"{GONE}:t1"
    f["reason"] = await _put_line(
        client, V + "th", "lowers", V + "pr", by="ai", batch=b, reason="r", at=_t(3)
    )
    f["bare_human"] = await _put_line(
        client, V + "pr", "lowers", V + "th", by="human", batch=b, at=_t(3, 1)
    )
    f["ground"] = await _put_line(
        client, V + "th", "hasQuantityKind", QK + "G", by="ai", batch=b, at=_t(3)
    )
    f["bind"] = await _put_line(
        client,
        V + "pr",
        "equivalentProperty",
        QK + "H",
        by="machine",
        batch=b,
        reason="名前の一致",
        at=_t(3),
    )
    f["bare_machine"] = await _put_line(
        client, V + "th", "isPartOf", V + "pr", by="machine", batch=b, at=_t(3, 2)
    )
    await _first_copy(client, w)
    p = await bf.make_plan(client, _reader(w))
    a = _one_add(p, f["reason"], entry=rec.ENTRY_CHAT, batch_key=b, detail="")
    assert a.proposer == ("ai", "unknown-model") and a.at == rec.normalize_time(_t(3))
    _one_add(p, f["bare_human"], batch_key=b)
    _one_reading(p, f["ground"], rec.ORIGIN_UNKNOWN, "chat-gone")
    # 誰が＝機械は、結べそうな線か結ぶ列かを話のファイル無しでは言えない
    _one_reading(p, f["bind"], rec.ORIGIN_UNKNOWN, "chat-gone")
    _one_reading(p, f["bare_machine"], rec.ORIGIN_UNKNOWN, "chat-gone")


# ---------------------------------------------------------------------------
# 2 registry の場所が違う・空


async def test_an_empty_registry_is_an_error_and_writes_nothing(client: Any) -> None:
    w = await _base(client)
    await _put_design(client, "ds-a", 1)
    await _first_copy(client, w)
    before = await _all_statements(client)
    with pytest.raises(bf.WrongRegistry):
        await bf.run(client, _reader(w), apply=True)  # metas が 0
    assert await _all_statements(client) == before
    assert await rs.backfill_done_at(client) is None
    # 版が 1 つも無いストアなら、registry が空でも誤りではない
    c2 = await _base(client)
    _ = c2


async def test_readings_are_re_readable(client: Any) -> None:
    w = await build_world(client)
    await rs.first_copy(client)
    w.inputs.unreadable_chats = 0
    w.inputs.unreadable_chat_ids = frozenset()
    chats = list(w.inputs.chats)
    w.inputs.chats = []  # 話のファイルが見えない間に走らせた（理由が chat-gone などになる）
    await bf.run(client, _reader(w), apply=True)
    stale = {r.fact: (r.origin, r.reason) for r in await rs.load_readings(client)}
    # 話が読めるようになって走らせ直す: 今の分け方と違う見立ては、消して足し直される
    w.inputs.chats = chats
    out = await bf.run(client, _reader(w), apply=True)
    assert out["written"]["readings"] > 0
    now = {r.fact: (r.origin, r.reason) for r in await rs.load_readings(client)}
    assert now != stale
    ids = [r.fact for r in await rs.load_readings(client)]
    assert len(ids) == len(set(ids))  # 1 つの事実に見立ては 1 件
    # 確かめの記録が在る事実には、見立てが残らない
    proposals, confirmations, _, _ = await rs.load_for_fold(client)
    confirmed = {p.fact for p in proposals} | {c.target for c in confirmations if c.on_fact}
    assert not (set(ids) & confirmed)
    chk = await rs.check(client, backfill_reader=_reader(w))
    assert chk["mismatches"]["X5"]["count"] == 0
    # もう一度走らせても何も変わらない
    stmts = await _all_statements(client, rec.RECORDS_GRAPH)
    await bf.run(client, _reader(w), apply=True)
    assert await _all_statements(client, rec.RECORDS_GRAPH) == stmts


async def test_a_reading_is_dropped_when_a_confirmation_appears(client: Any) -> None:
    w = await build_world(client)
    await rs.first_copy(client)
    w.inputs.unreadable_chats = 0
    w.inputs.unreadable_chat_ids = frozenset()
    await bf.run(client, _reader(w), apply=True)
    fa = w.f["other"]  # 見立て（other-batch）が付いた線
    assert any(r.fact == fa.id for r in await rs.load_readings(client))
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
    # 確かめが付いたあと、走らせ直すと見立てが消える（それまでは読まれないだけ）
    out = await bf.run(client, _reader(w), apply=True)
    assert out["written"]["deleted_readings"] == 1
    assert not any(r.fact == fa.id for r in await rs.load_readings(client))
    assert (await rs.check(client, backfill_reader=_reader(w)))["mismatches"]["X5"]["count"] == 0


@pytest.mark.parametrize("what", ["chat", "themes", "ledger", "dataset"])
async def test_removing_a_source_afterwards_keeps_x5_clean(client: Any, what: str) -> None:
    """話・テーマ・台帳・データセットを消したあとも X5 が 0 のまま（消しただけで食い違いに
    ならない）。確かめ済みの事実に見立ては付かない。"""
    w = await build_world(client)
    await rs.first_copy(client)
    w.inputs.unreadable_chats = 0
    w.inputs.unreadable_chat_ids = frozenset()
    await bf.run(client, _reader(w), apply=True)
    ok = lambda: rs.check(client, backfill_reader=_reader(w))  # noqa: E731
    assert (await ok())["mismatches"]["X5"]["count"] == 0
    if what == "chat":
        w.inputs.chats = []
    elif what == "themes":
        w.inputs.themes = []
    elif what == "ledger":
        w.inputs.ledgers = []
    else:
        w.inputs.metas.pop("ds-first")
    x5 = (await ok())["mismatches"]["X5"]
    # 確かめ済みの事実は数えない。確かめの無い事実の見立てが変わる分だけが、走らせ直しで直る
    assert x5["no_confirmation_or_reading"] == 0 and x5["duplicate_readings"] == 0
    await bf.run(client, _reader(w), apply=True)
    assert (await ok())["mismatches"]["X5"]["count"] == 0
    proposals, confirmations, _, _ = await rs.load_for_fold(client)
    confirmed = {p.fact for p in proposals} | {c.target for c in confirmations if c.on_fact}
    assert not ({r.fact for r in await rs.load_readings(client)} & confirmed)


# ---------------------------------------------------------------------------
# 5 確かめる人は最初の実行で決まる


async def test_the_confirmer_is_fixed_by_the_first_run(client: Any) -> None:
    w = await build_world(client)
    await rs.first_copy(client)
    w.inputs.unreadable_chats = 0
    w.inputs.unreadable_chat_ids = frozenset()
    await bf.run(client, _reader(w), apply=True, confirmer=("person", "local-user"))
    assert await rs.backfill_confirmer(client) == ("person", "local-user")
    with pytest.raises(bf.ConfirmerMismatch):
        await bf.run(client, _reader(w), apply=True, confirmer=("person", "key-holder"))
    # 下見・検査は、控えた人で数える（別の記録を足すと言わない）
    out = await bf.run(client, _reader(w), apply=False, confirmer=("person", "key-holder"))
    assert out["to_add"] == {"confirmations": 0, "readings": 0}
    assert out["confirmer"] == "local-user"


# ---------------------------------------------------------------------------
# 7 理由の符号・8 同梱の見本・9 別スレッド・X5 の失敗


async def test_after_t0_ledger_confirmation_and_rejection(client: Any) -> None:
    w = await _base(client)
    line = await _put_line(
        client, V + "th", "makes", V + "pr", by="ai", batch="knowledge:lab", at=_t(2)
    )
    lstr = "|".join((V + "th", "makes", V + "pr"))
    w.inputs.ledgers = [
        _ledger(
            "lab",
            {
                "a|b": _pair(
                    "a",
                    "b",
                    by="ai",
                    confirmed={"at": FAR, "by": "user", "rel": "makes", "from": "a", "to": "b"},
                    store={"ok": True, "at": FAR, "line": lstr, "of": FAR},
                ),
                "c|d": _pair(
                    "c", "d", by="ai", rejected=[{"rel": "eq", "from": "c", "to": "d", "at": FAR}]
                ),
            },
        )
    ]
    await _first_copy(client, w)
    p = await bf.make_plan(client, _reader(w))
    _one_reading(p, line, rec.ORIGIN_UNKNOWN, "after-t0")  # ledger-gone ではない
    assert not [a for a in p.adds if a.fact.kind == rec.FACT_LEDGER_PAIR]  # T0 のあとは数えない
    assert "ledger-pair" not in p.summary()


async def test_the_bundled_sample_is_built_in_without_the_mark(client: Any) -> None:
    w = await _base(client)
    await _put_design(client, DEMO_DATASET_ID, 1)
    w.inputs.metas[DEMO_DATASET_ID] = _meta(1)  # 印（sample）が無い
    await _first_copy(client, w)
    p = await bf.make_plan(client, _reader(w))
    fa = rt.design_fact(DEMO_DATASET_ID, substrate.versioned_graph_iri(DEMO_DATASET_ID, 1))
    _one_reading(p, fa, rec.ORIGIN_BUILT_IN, "sample")


async def test_classify_runs_off_the_event_loop(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = await _base(client)
    await _first_copy(client, w)
    seen: list[str] = []
    real = bf.classify

    def spy(*a: Any, **k: Any) -> Any:
        seen.append(threading.current_thread().name)
        return real(*a, **k)

    monkeypatch.setattr(bf, "classify", spy)
    await bf.make_plan(client, _reader(w))
    assert seen and seen[0] != threading.main_thread().name


async def test_a_failing_x5_does_not_take_the_whole_check_down(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = await _base(client)
    await _first_copy(client, w)
    await bf.mark_done(client, (await rs.first_copy_done_at(client)) or "")

    async def boom(*a: Any, **k: Any) -> Any:
        raise RuntimeError("/Users/secret/path")

    monkeypatch.setattr(bf, "make_plan", boom)
    chk = await rs.check(client, backfill_reader=_reader(w))
    assert chk["mismatches"]["X5"]["error"] is True
    assert "X1" in chk["mismatches"] and chk["ok_so_far"] is False
    assert "/Users/" not in str(chk)
