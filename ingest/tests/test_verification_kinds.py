# ruff: noqa: E501
"""外側の確かめのグラフ（Step 6a）の検査。記録 → 外側の行が、案どおりになる事。本物の Oxigraph 2 つ。

「型の前から在る・人の確認なしで入った」物が「人が見て確かめた」と読めない事（契約 §2.1 の最後）・
取り消すと確かめなしに戻る事・前提だけの用語に via が付き at が無い事・確認済みの知識の行に何も無い事。
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import AsyncIterator
from typing import Any

import pytest
from conftest import _Proc
from outer_world import EX, SV, Stores, build_world, lit, make_stores, put, toy_hub_builder

from asterism import crosswalk_runtime as cw
from asterism import record_ticket as rt
from asterism import records as rec
from asterism import relation_store, substrate
from asterism import verification_graph as vg
from asterism.outer_mirror import KN_REVIEW_STATE
from asterism.records_testing import RecordBuilder

KN = "https://kumagallium.github.io/asterism/knowledge/"
XW = "https://kumagallium.github.io/asterism/crosswalk/vocab#"
A, B = f"{EX}term/a", f"{EX}term/b"
V = vg.NS


def _v(name: str) -> str:
    return vg.value_iri(name)


async def _node(client: Any, rel: str, src: str = A, tgt: str = B) -> str:
    """線のノードを内側の線のグラフに足す（実在の形: 端点・関係の文字列を持つ）。"""
    src, tgt = cw.canonical_ends(rel, src, tgt)
    node = cw._alignment_iri(src, rel, tgt)
    await put(
        client,
        substrate.ALIGNMENT_GRAPH,
        f"<{src}> <http://www.w3.org/2000/01/rdf-schema#subClassOf> <{tgt}> . "
        f"<{node}> a <{XW}Alignment> ; <{XW}alignSource> <{src}> ; <{XW}alignTarget> <{tgt}> ; "
        f"<{XW}alignRelation> {lit(rel)} .",
    )
    return node


def _line(rel: str, src: str = A, tgt: str = B) -> rt.FactRef:
    return rt.line_fact(src, rel, tgt, directionless=rel == "competesWith")


async def _read(st: Stores) -> dict[str, dict[str, list[str]]]:
    """外側の確かめのグラフを、主語 → 述語 → 値 の辞書にする。"""
    data = await st.outer.sparql_select(
        f"SELECT ?s ?p ?o WHERE {{ GRAPH <{vg.GRAPH}> {{ ?s ?p ?o }} }}"
    )
    out: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for b in data["results"]["bindings"]:  # type: ignore[index]
        out[b["s"]["value"]][b["p"]["value"]].append(b["o"]["value"])
    return out


def _short(rows: dict[str, dict[str, list[str]]], subject: str, prop: str) -> str | None:
    vals = rows.get(subject, {}).get(prop, [])
    assert len(vals) <= 1, vals
    return vals[0].removeprefix(V) if vals else None


@pytest.fixture
async def world(oxi_pair: tuple[_Proc, _Proc]) -> AsyncIterator[tuple[Stores, dict[str, Any]]]:
    st = await make_stores(oxi_pair[0].url, oxi_pair[1].url, hub_builder=toy_hub_builder)
    n = await build_world(st.inner_client)
    c = st.inner_client
    nodes: dict[str, str] = {}
    for key, rel in (
        ("seen", "subClassOf"),
        ("noscreen", "hasProperty"),
        ("premodel", "isPartOf"),
        ("unreviewed", "lowers"),
        ("undone", "raises"),
        ("unknown_time", "affects"),
        ("sym", "competesWith"),
        ("weird", "weirdRelation"),
        ("plain_placed", "makes"),
    ):
        nodes[key] = await _node(c, rel)
    # 共通の語彙の用語 2 つ目・関係の目録の項目 2 つ
    await put(
        c,
        substrate.SHARED_VOCAB_GRAPH,
        f"<{SV}t2> a <http://www.w3.org/2000/01/rdf-schema#Class> .",
    )
    for i in (2, 3):
        await put(c, relation_store.CATALOG_GRAPH, f"<{EX}rel/{i}> a <{relation_store.RELATION_ENTRY}> .")
    # 知識の束の写しの行（版 ds-b に）: 確認済みでない主語と確認済みの主語
    await put(
        c,
        n["b_v1"],
        f"<{KN}c1> <{KN_REVIEW_STATE}> {lit('candidate')} . <{KN}c2> <{KN_REVIEW_STATE}> {lit('verified')} .",
    )
    n["nodes"] = nodes
    try:
        yield st, n
    finally:
        await st.aclose()


async def _records(st: Stores, n: dict[str, Any]) -> None:
    """各主語の種類ごとに、記録を書く。"""
    rb = RecordBuilder()
    t1 = rt.term_fact(f"{SV}t1")
    # 1 人が見て確かめた（線・確かめた時刻あり）。前提に共通の語彙の用語 t1
    rb.confirm(_line("subClassOf"), at="2026-12-01T09:00:00Z", presupposes=(t1,))
    rb.placement(_line("subClassOf"))
    rb.placement(t1)
    # 2 人が決めた（画面なし）
    rb.confirm(
        _line("hasProperty"), at="2026-12-01T10:00:00Z", kind=rec.KIND_DECIDED_BY_PERSON, basis=rec.BASIS_NO_SCREEN
    )
    rb.placement(_line("hasProperty"))
    # 3 型の前（確かめの種類の欄が seen でも、型の前の物は「人が見た」と読めない）
    rb.confirm(
        _line("isPartOf"),
        at="2026-10-01T00:00:00Z",
        kind=rec.KIND_SEEN_BY_PERSON,
        era=rec.ERA_PRE_MODEL,
        by=("unknown", "unknown"),
    )
    rb.placement(_line("isPartOf"), origin=rec.ORIGIN_PRE_MODEL)
    # 4 確かめなし: 置かれたが人の確認なしで入った（最初の写しで見つかった物＋見立て）
    rb.placement(_line("lowers"), origin=rec.ORIGIN_PRE_MODEL)
    rb.reading(_line("lowers"), rec.ORIGIN_UNREVIEWED_SOURCE)
    # 5 取り消した: 確かめたあと、その事実への unconfirm（確かめなしに戻る。取り消した事は外に出ない）
    rb.confirm(_line("raises"), at="2026-12-01T11:00:00Z")
    rb.placement(_line("raises"))
    rb.confirmation(rec.VERB_UNCONFIRM, fact=_line("raises"), at="2026-12-01T12:00:00Z")
    # 6 確かめた時刻が分からない
    rb.confirm(_line("affects"), at="unknown", kind=rec.KIND_DECIDED_BY_PERSON, basis=rec.BASIS_NO_FINGERPRINT)
    rb.placement(_line("affects"))
    # 7 向きの無い関係（端点を並べ替えた事実の ID でも同じ線）
    rb.confirm(rt.line_fact(B, "competesWith", A, directionless=True), at="2026-12-01T13:00:00Z")
    rb.placement(_line("competesWith"))
    # 8 関係の目録で向きが分からない線: 添えない
    rb.confirm(_line("weirdRelation"), at="2026-12-01T14:00:00Z")
    rb.placement(_line("weirdRelation"))
    # 9 置かれているだけ（機械が足した）
    rb.placement(_line("makes"), origin=rec.ORIGIN_MACHINE_ADDED)
    # 用語: 機械が足した・目録: 同梱と、人が見て確かめた
    rb.placement(rt.term_fact(f"{SV}t2"), origin=rec.ORIGIN_MACHINE_ADDED)
    rb.placement(rt.catalog_fact(f"{EX}rel/2"), origin=rec.ORIGIN_BUILT_IN)
    rb.confirm(rt.catalog_fact(f"{EX}rel/3"), at="2026-12-01T15:00:00Z", says="catalog-item")
    rb.placement(rt.catalog_fact(f"{EX}rel/3"))
    # 版（人が決めた・指紋なし）
    rb.confirm(
        rt.design_fact("ds-a", n["a_v1"]),
        at="2026-11-20T00:00:00Z",
        kind=rec.KIND_DECIDED_BY_PERSON,
        basis=rec.BASIS_NO_FINGERPRINT,
        says="design",
    )
    await rb.write(st.inner_client)


async def _build(st: Stores) -> None:
    """全部を作り、裏の仕事（確かめのグラフ）が済むのを待つ。"""
    await st.mirror.rebuild()
    await st.mirror.drain()


async def test_each_kind_of_subject_gets_the_effective_verification(
    world: tuple[Stores, dict[str, Any]],
) -> None:
    st, n = world
    await _records(st, n)
    await _build(st)
    rows = await _read(st)
    nodes = n["nodes"]
    # 人が見て確かめた（役は人・時刻つき）
    s = nodes["seen"]
    assert _short(rows, s, vg.KIND) == "seenByPerson"
    assert _short(rows, s, vg.ROLE) == "person"
    assert rows[s][vg.AT] == ["2026-12-01T09:00:00Z"]
    assert vg.BASIS not in rows[s]
    # 人が決めた（内訳）
    assert _short(rows, nodes["noscreen"], vg.KIND) == "decidedByPerson"
    assert _short(rows, nodes["noscreen"], vg.BASIS) == "noScreen"
    # 型の前の物は「人が見て確かめた」と読めない（種類の欄が seen でも）。役は分からない
    pm = nodes["premodel"]
    assert _short(rows, pm, vg.KIND) == "decidedByPerson"
    assert _short(rows, pm, vg.BASIS) == "preModel"
    assert _short(rows, pm, vg.ROLE) == "unknown"
    assert _v("seenByPerson") not in rows[pm][vg.KIND]
    # 人の確認なしで入った物（見立て）は確かめなし。人の確認なしで入った、と言う。役・時刻は無い
    un = nodes["unreviewed"]
    assert _short(rows, un, vg.KIND) == "unverified"
    assert _short(rows, un, vg.BASIS) == "unreviewedSource"
    assert vg.ROLE not in rows[un] and vg.AT not in rows[un]
    # 取り消すと確かめなしに戻る（内訳は置いた記録の出どころ＝人が宣言した物は「分からない」）
    assert _short(rows, nodes["undone"], vg.KIND) == "unverified"
    assert _short(rows, nodes["undone"], vg.BASIS) == "unknown"
    # 時刻が分からない確かめは at の欄ごと無い（写した時刻を代わりに入れない）
    assert _short(rows, nodes["unknown_time"], vg.KIND) == "decidedByPerson"
    assert vg.AT not in rows[nodes["unknown_time"]]
    # 向きの無い関係は端点の並びに依らず同じ線
    assert _short(rows, nodes["sym"], vg.KIND) == "seenByPerson"
    # 関係の目録で向きが分からない線には添えず、数える
    assert nodes["weird"] not in rows
    assert st.mirror.verification_skipped_lines >= 1
    # 機械が足した線
    assert _short(rows, nodes["plain_placed"], vg.BASIS) == "machineAdded"
    # 用語・目録・版
    assert _short(rows, f"{SV}t2", vg.BASIS) == "machineAdded"
    assert _short(rows, f"{EX}rel/2", vg.BASIS) == "builtIn"
    assert _short(rows, f"{EX}rel/3", vg.KIND) == "seenByPerson"
    assert _short(rows, n["a_v1"], vg.KIND) == "decidedByPerson"
    assert _short(rows, n["a_v1"], vg.BASIS) == "noFingerprint"


async def test_a_term_that_is_only_a_prerequisite_has_via_and_no_time(
    world: tuple[Stores, dict[str, Any]],
) -> None:
    st, n = world
    await _records(st, n)
    await _build(st)
    rows = await _read(st)
    t1 = rows[f"{SV}t1"]
    assert _short(rows, f"{SV}t1", vg.KIND) == "decidedByPerson"
    assert _short(rows, f"{SV}t1", vg.BASIS) == "asPrerequisite"
    assert vg.AT not in t1
    assert t1[vg.VIA] == [n["nodes"]["seen"]]  # その前提を求めた線のノード
    assert _short(rows, f"{SV}t1", vg.ROLE) == "person"


async def test_knowledge_rows_only_unverified_get_a_mark(
    world: tuple[Stores, dict[str, Any]],
) -> None:
    st, n = world
    await _records(st, n)
    await _build(st)
    rows = await _read(st)
    assert _short(rows, f"{KN}c1", vg.KIND) == "unverified"
    assert _short(rows, f"{KN}c1", vg.BASIS) == "unreviewedSource"
    assert f"{KN}c2" not in rows  # 確認済み（verified）の行には何も添えない（P3 の「家から来た」で埋める）


async def test_no_names_ids_or_accounts_are_copied(world: tuple[Stores, dict[str, Any]]) -> None:
    st, n = world
    rb = RecordBuilder()
    rb.confirm(
        _line("subClassOf"), at="2026-12-01T09:00:00Z", by=("person", "alice-the-chemist"), proposer=("ai", "gpt-secret-model")
    )
    rb.placement(_line("subClassOf"))
    await rb.write(st.inner_client)
    await _build(st)
    data = await st.outer.sparql_select(f"SELECT ?s ?p ?o WHERE {{ GRAPH <{vg.GRAPH}> {{ ?s ?p ?o }} }}")
    text = " ".join(
        b[k]["value"] for b in data["results"]["bindings"] for k in ("s", "p", "o")  # type: ignore[index]
    )
    for banned in ("alice-the-chemist", "gpt-secret-model", "local-user", "record/resource", "/graph/records"):
        assert banned not in text, banned
    rows = await _read(st)
    assert _short(rows, n["nodes"]["seen"], vg.ROLE) == "person"


async def test_every_value_has_labels_and_a_comment_in_the_same_graph(
    world: tuple[Stores, dict[str, Any]],
) -> None:
    st, n = world
    await _records(st, n)
    await _build(st)
    rows = await _read(st)
    langs = await st.outer.sparql_select(
        f"SELECT ?s ?l ?lang WHERE {{ GRAPH <{vg.GRAPH}> {{ ?s <{vg.RDFS_LABEL}> ?l . BIND(LANG(?l) AS ?lang) }} }}"
    )
    have = defaultdict(set)
    for b in langs["results"]["bindings"]:  # type: ignore[index]
        have[b["s"]["value"]].add(b["lang"]["value"])
    for name in vg.VALUE_NAMES:
        iri = _v(name)
        assert have[iri] == {"ja", "en"}, name
        assert len(rows[iri][vg.RDFS_COMMENT]) == 2, name
    # 値の IRI は仕様の一覧と一致（種類 5・内訳 11・役 2。unknown は内訳と役で同じ IRI）
    assert set(rec.VERIFICATION_KIND_VALUES) | set(rec.VERIFICATION_BASIS_VALUES) | set(rec.VERIFICATION_ROLE_VALUES) == set(vg.VALUE_NAMES)
    # 日本語の label は比喩を使わない（口・戸口・札・鍵などの語を出さない）
    for name in vg.VALUE_NAMES:
        for word in ("口", "札", "鍵", "箱", "窓"):
            assert word not in vg.value_label(name, "ja"), name


async def test_lag_is_seen_when_records_change_and_sync_fixes_it(
    world: tuple[Stores, dict[str, Any]],
) -> None:
    st, n = world
    await _records(st, n)
    await _build(st)
    rep = await st.mirror.check()
    assert rep["mismatch"] == 0 and rep["lag"] == 0, [r for r in rep["graphs"] if r["state"] != "ok"]
    vrow = next(r for r in rep["graphs"] if r["graph"] == vg.GRAPH)
    assert vrow["kind"] == "verification" and vrow["state"] == "ok"
    # 記録が変わる（取り消した線を、もう一度確かめた）。印の無い記録の変化を、署名が見つける
    rb = RecordBuilder()
    rb.confirm(_line("raises"), at="2026-12-03T00:00:00Z")
    await rb.write(st.inner_client)
    rep = await st.mirror.check(deep=False)
    assert rep["verification_lag"] is True  # 遅れは数に入れず、別に言う
    assert next(r for r in rep["graphs"] if r["graph"] == vg.GRAPH)["state"] == "lag"
    await st.mirror.sync()
    await st.mirror.drain()
    rep = await st.mirror.check()
    assert rep["mismatch"] == 0 and rep["lag"] == 0
    rows = await _read(st)
    assert _short(rows, n["nodes"]["undone"], vg.KIND) == "seenByPerson"  # 最後の確かめが効く


async def test_the_last_confirmation_wins_and_ties_follow_the_order_key(
    world: tuple[Stores, dict[str, Any]],
) -> None:
    st, n = world
    rb = RecordBuilder()
    rb.confirm(_line("subClassOf"), at="2026-12-01T09:00:00Z", kind=rec.KIND_DECIDED_BY_PERSON, basis=rec.BASIS_COLLAPSED, proposer=("ai", "m1"))
    rb.confirm(_line("subClassOf"), at="2026-12-02T09:00:00Z", proposer=("ai", "m2"))
    rb.placement(_line("subClassOf"))
    await rb.write(st.inner_client)
    await _build(st)
    rows = await _read(st)
    s = n["nodes"]["seen"]
    assert _short(rows, s, vg.KIND) == "seenByPerson"  # 時刻が後の物が効く
    assert rows[s][vg.AT] == ["2026-12-02T09:00:00Z"]


async def test_no_records_means_no_graph(oxi_pair: tuple[_Proc, _Proc]) -> None:
    st = await make_stores(oxi_pair[0].url, oxi_pair[1].url, hub_builder=toy_hub_builder)
    try:
        await build_world(st.inner_client)  # 型の無い行だけの「記録」（本物の記録ではない）
        await _build(st)
        plan = await st.mirror.plan()
        assert vg.GRAPH not in plan.smalls
    finally:
        await st.aclose()


# ---- 純粋な関数（fold の結果から決める） ---------------------------------------------


def _c(verb: str, target: str, at: str, **kw: Any) -> rec.ConfirmationRecord:
    return rec.ConfirmationRecord(verb=verb, target=target, confirmed_at=at, id=f"{verb}-{target}-{at}", **kw)


def test_pure_function_ties_follow_the_order_key_and_pre_model_wins() -> None:
    p1 = rec.ProposalRecord(id="p1", fact="f1")
    p2 = rec.ProposalRecord(id="p2", fact="f1")
    t = "2026-12-01T00:00:00Z"
    # 同じ時刻の 2 つ: 確かめの ID が大きい方（_order_key の最後の要素）
    cs = [
        _c("confirm", "p1", t, kind=rec.KIND_SEEN_BY_PERSON, by_kind="person"),
        _c("confirm", "p2", t, kind=rec.KIND_DECIDED_BY_PERSON, basis=rec.BASIS_UNNAMED, by_kind="person"),
    ]
    got = rec.effective_verifications([p1, p2], cs)["f1"]
    want_last = max(cs, key=rec._order_key)
    assert got.kind == ("seenByPerson" if want_last.target == "p1" else "decidedByPerson")
    # 時期の印 pre-model は、種類が何でも「人が決めた＋型の前」
    cs2 = [_c("confirm", "p1", t, kind=rec.KIND_FROM_HOME, era=rec.ERA_PRE_MODEL, by_kind="unknown")]
    v = rec.effective_verifications([p1], cs2)["f1"]
    assert (v.kind, v.basis, v.role) == ("decidedByPerson", "preModel", "unknown")


def test_pure_function_pending_confirmations_do_not_count() -> None:
    p1 = rec.ProposalRecord(id="p1", fact="f1")
    cs = [_c("confirm", "p1", "2026-12-01T00:00:00Z", state=rec.STATE_PENDING)]
    assert "f1" not in rec.effective_verifications([p1], cs)


def _p(pid: str, fact: str, *pre: str, replaces: tuple[str, ...] = ()) -> rec.ProposalRecord:
    return rec.ProposalRecord(id=pid, fact=fact, presupposes=tuple(pre), replaces=replaces, fact_kind="line")


def test_via_picks_the_premise_asker_with_the_latest_confirmation() -> None:
    props = [_p("p1", "L1", "T"), _p("p2", "L2", "T")]
    cs = [
        _c("confirm", "p1", "2026-12-01T00:00:00Z", by_kind="person"),
        _c("confirm", "p2", "2026-12-02T00:00:00Z", by_kind="person"),
    ]
    t = rec.effective_verifications(props, cs)["T"]
    assert (t.kind, t.basis, t.at, t.via_facts) == ("decidedByPerson", "asPrerequisite", None, ("L2",))
    # 時刻が逆なら選びも逆
    cs[0] = _c("confirm", "p1", "2026-12-03T00:00:00Z", by_kind="person")
    assert rec.effective_verifications(props, cs)["T"].via_facts == ("L1",)


def test_via_never_points_at_a_retracted_replaced_or_recheck_subject() -> None:
    t0, t1 = "2026-12-01T00:00:00Z", "2026-12-02T00:00:00Z"
    base_cs = [_c("confirm", "p1", t0, by_kind="person"), _c("confirm", "p2", t1, by_kind="person")]
    # p2（新しい）の線 L2 を取り下げた → 古い p1 の L1 を選ぶ
    props = [_p("p1", "L1", "T"), _p("p2", "L2", "T")]
    cs = [*base_cs, _c("retract", "L2", "2026-12-03T00:00:00Z", on_fact=True)]
    v = rec.effective_verifications(props, cs)
    assert v["T"].via_facts == ("L1",) and "L2" not in v
    # 全部取り下げた → 前提としての種類は残るが via は無い
    cs2 = [*cs, _c("retract", "L1", "2026-12-03T00:00:00Z", on_fact=True)]
    t = rec.effective_verifications(props, cs2)["T"]
    assert t.basis == "asPrerequisite" and t.via_facts == ()
    # 新しい版の確認済みの提案に置き換えられた L2 も選ばない
    props3 = [*props, _p("p3", "L3", replaces=("L2",))]
    cs3 = [*base_cs, _c("confirm", "p3", "2026-12-03T00:00:00Z", by_kind="person")]
    v3 = rec.effective_verifications(props3, cs3)
    assert v3["T"].via_facts == ("L1",) and "L2" not in v3
    # 「違う」と言われた用語 D を前提にする L2 は確かめ直しが要る（外れる）。L1 を選ぶ
    props4 = [_p("p1", "L1", "T"), _p("p2", "L2", "T", "D")]
    cs4 = [*base_cs, _c("deny", "D", "2026-12-03T00:00:00Z", on_fact=True)]
    v4 = rec.effective_verifications(props4, cs4)
    assert v4["T"].via_facts == ("L1",) and "L2" not in v4


def test_a_re_resolved_ledger_pair_follows_the_latest_line() -> None:
    pair = rec.ProposalRecord(id="pp", fact="PAIR", fact_kind=rec.FACT_LEDGER_PAIR)
    rs_ = [
        rec.ResolutionRecord(pair="PAIR", line="La", at="2026-12-01T00:00:00Z", id="r1"),
        rec.ResolutionRecord(pair="PAIR", line="Lb", at="2026-12-02T00:00:00Z", id="r2"),
    ]
    cs = [_c("confirm", "pp", "2026-12-03T00:00:00Z", by_kind="person")]
    v = rec.effective_verifications([pair], cs, resolutions=rs_)
    assert v["Lb"].kind == "seenByPerson" or v["Lb"].kind == "decidedByPerson"
    assert "La" not in v  # 古い結び先には効かない


def test_a_retracted_fact_is_not_reported_as_verified() -> None:
    props = [_p("p1", "D1")]
    cs = [
        _c("confirm", "p1", "2026-12-01T00:00:00Z", by_kind="person"),
        _c("retract", "D1", "2026-12-02T00:00:00Z", on_fact=True),
    ]
    assert "D1" not in rec.effective_verifications(props, cs)
