"""記録の ID・指紋・状態の畳み方（純粋な関数）の検査。

契約の机上の例 A〜E（畳み方）と、ID の「同じ入力 → 同じ ID・違う入力 → 違う ID」。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from asterism import records as r
from asterism.records import (
    ConfirmationRecord as C,
)
from asterism.records import (
    PlacementRecord as Pl,
)
from asterism.records import (
    ProposalRecord as P,
)
from asterism.records import (
    ResolutionRecord as Rs,
)


def _t(n: int) -> str:
    return r.normalize_time(datetime(2026, 11, 30, 0, 0, n, tzinfo=UTC))


# ---------------------------------------------------------------------------
# 畳み方（机上の例 A〜E）


def test_example_a_second_proposal_keeps_the_fact_confirmed() -> None:
    # P1 を confirm(t1)・P2 を confirm(t2)・P1 を unconfirm(t3)（同じ線）→ 確認済み（P2 が支える）
    props = [P("p1", "L"), P("p2", "L")]
    cs = [
        C(r.VERB_CONFIRM, "p1", _t(1)),
        C(r.VERB_CONFIRM, "p2", _t(2)),
        C(r.VERB_UNCONFIRM, "p1", _t(3)),
    ]
    f = r.fold(props, cs)
    assert f.supporting == {"p2"}
    assert f.confirmed == {"L"}
    assert f.checked == {"L"}
    # もう 1 つ unconfirm すると未確認
    f2 = r.fold(props, [*cs, C(r.VERB_UNCONFIRM, "p2", _t(4))])
    assert f2.confirmed == frozenset()


def test_example_b_restore_to_confirmed() -> None:
    props = [P("p1", "L")]
    cs = [
        C(r.VERB_CONFIRM, "p1", _t(1)),
        C(r.VERB_DENY, "L", _t(2)),
        C(r.VERB_RESTORE, "L", _t(3)),
    ]
    assert r.fold(props, cs[:2]).confirmed == frozenset()  # 違う間は確認済みでない
    assert r.fold(props, cs[:2]).denied == {"L"}
    f = r.fold(props, cs)
    assert f.denied == frozenset()
    assert f.confirmed == {"L"}


def test_example_b_prime_restore_to_unconfirmed_also_unconfirms() -> None:
    # 「未確認へ戻った」＝同じ時に、その事実を支える提案の unconfirm も書く
    props = [P("p1", "L")]
    cs = [
        C(r.VERB_CONFIRM, "p1", _t(1)),
        C(r.VERB_DENY, "L", _t(2)),
        C(r.VERB_RESTORE, "L", _t(3)),
        C(r.VERB_UNCONFIRM, "p1", _t(3)),
    ]
    f = r.fold(props, cs)
    assert f.denied == frozenset()
    assert f.confirmed == frozenset()
    assert f.checked == frozenset()


def test_example_c_term_stays_while_a_line_uses_it() -> None:
    props = [P("pt", "T"), P("pl", "L", presupposes=("T",))]
    cs = [
        C(r.VERB_CONFIRM, "pt", _t(1)),
        C(r.VERB_CONFIRM, "pl", _t(2)),
        C(r.VERB_UNCONFIRM, "pt", _t(3)),
    ]
    f = r.fold(props, cs)
    assert "T" not in f.confirmed  # 自分への確かめは外れた
    assert "T" in f.checked  # 使う線があるので残る（前提としてだけ）
    assert "T" in f.premise_only
    f2 = r.fold(props, [*cs, C(r.VERB_UNCONFIRM, "pl", _t(4))])
    assert f2.checked == frozenset()


def test_example_d_kt_term_enters_only_as_a_premise() -> None:
    # 自分の確かめの無い語（提案も確かめも無い）は、使う線があるときだけ入る
    props = [P("pl", "L", presupposes=("KT",))]
    on = [C(r.VERB_CONFIRM, "pl", _t(1))]
    f = r.fold(props, on)
    assert f.checked == {"L", "KT"}
    assert "KT" not in f.confirmed
    off = r.fold(props, [*on, C(r.VERB_UNCONFIRM, "pl", _t(2))])
    assert off.checked == frozenset()


def test_example_e_publish_retract_reinstate() -> None:
    props = [P("pd", "D")]
    publish = C(r.VERB_CONFIRM, "pd", _t(1))
    assert r.fold(props, [publish]).checked == {"D"}
    retract = C(r.VERB_RETRACT, "D", _t(2))
    off = r.fold(props, [publish, retract])
    assert off.checked == frozenset()  # 取り下げた版は確かめが効かない
    assert off.confirmed == {"D"}  # 自分への確かめは確認済みのまま
    assert not off.is_valid("D")
    on = r.fold(props, [publish, retract, C(r.VERB_REINSTATE, "D", _t(3))])
    assert on.checked == {"D"}
    assert on.is_valid("D")


def test_fold_is_independent_of_input_order() -> None:
    props = [P("p1", "L"), P("p2", "L")]
    cs = [
        C(r.VERB_CONFIRM, "p1", _t(1), id="c1"),
        C(r.VERB_UNCONFIRM, "p1", _t(3), id="c3"),
        C(r.VERB_CONFIRM, "p2", _t(2), id="c2"),
    ]
    assert r.fold(props, cs) == r.fold(list(reversed(props)), list(reversed(cs)))


def test_pending_confirmations_are_not_read() -> None:
    props = [P("p1", "L")]
    cs = [C(r.VERB_CONFIRM, "p1", _t(1), state=r.STATE_PENDING)]
    assert r.fold(props, cs).confirmed == frozenset()


def test_unknown_time_loses_to_a_known_time() -> None:
    props = [P("p1", "L")]
    cs = [
        C(r.VERB_UNCONFIRM, "p1", r.UNKNOWN_TIME),
        C(r.VERB_CONFIRM, "p1", _t(1)),
    ]
    assert r.fold(props, cs).confirmed == {"L"}


def test_withdraw_does_not_change_facts() -> None:
    props = [P("p1", "L")]
    cs = [C(r.VERB_CONFIRM, "p1", _t(1)), C(r.VERB_WITHDRAW, "batch-x", _t(2))]
    assert r.fold(props, cs).confirmed == {"L"}


# ---------------------------------------------------------------------------
# ID


def test_same_input_same_id_different_input_different_id() -> None:
    assert r.digest32(["a", "b"]) == r.digest32(["a", "b"])
    assert r.digest32(["a", "b"]) != r.digest32(["a", "c"])
    assert len(r.digest32(["x"])) == 32
    int(r.digest32(["x"]), 16)  # 16 進


def test_length_prefix_keeps_split_points_apart() -> None:
    assert r.digest32(["ab", "c"]) != r.digest32(["a", "bc"])
    assert r.digest32(["a:b", "c"]) != r.digest32(["a", "b:c"])
    # 長さは文字数でなくバイト数（全角でも区切りに頼らない）
    assert r.length_prefixed(["あ"]) == "3:あ"


def test_id_parts_must_be_strings() -> None:
    with pytest.raises(TypeError):
        r.digest32(["a", 1])  # type: ignore[list-item]


def test_directionless_relation_sorts_endpoints() -> None:
    a = r.line_fact_id("https://e/x", "https://p/rel", "https://e/y", directionless=True)
    b = r.line_fact_id("https://e/y", "https://p/rel", "https://e/x", directionless=True)
    assert a == b
    c = r.line_fact_id("https://e/x", "https://p/rel", "https://e/y", directionless=False)
    d = r.line_fact_id("https://e/y", "https://p/rel", "https://e/x", directionless=False)
    assert c != d
    assert a == c  # すでに辞書順の端点なら、向きの有無で ID は変わらない


def test_unknown_direction_refuses_to_make_an_id() -> None:
    with pytest.raises(r.RelationDirectionUnknown):
        r.line_fact_id("https://e/x", "https://p/rel", "https://e/y", directionless=None)


def test_time_normalization() -> None:
    want = "2026-11-30T01:02:03.000000Z"
    assert r.normalize_time("2026-11-30T01:02:03+00:00") == want
    assert r.normalize_time("2026-11-30T01:02:03Z") == want
    assert r.normalize_time("2026-11-30T01:02:03.000000Z") == want
    assert r.normalize_time("2026-11-30T01:02:03") == want  # 時刻帯なしは UTC
    jst = timezone(timedelta(hours=9))
    assert r.normalize_time(datetime(2026, 11, 30, 10, 2, 3, tzinfo=jst)) == want
    assert r.normalize_time("2026-11-30T01:02:03.5+00:00") == "2026-11-30T01:02:03.500000Z"
    for bad in (None, "", "unknown", "not a time"):
        assert r.normalize_time(bad) == "unknown"


def test_confirmation_id_ignores_time_spelling_and_leaves_out_kind_and_proposal() -> None:
    a = r.confirmation_id("confirm", "F", "2026-11-30T01:02:03+00:00")
    b = r.confirmation_id("confirm", "F", "2026-11-30T01:02:03.000000Z")
    assert a == b
    assert a != r.confirmation_id("confirm", "F", "2026-11-30T01:02:04Z")
    assert a != r.confirmation_id("unconfirm", "F", "2026-11-30T01:02:03Z")
    assert a != r.confirmation_id("confirm", "G", "2026-11-30T01:02:03Z")


def test_proposal_and_batch_and_agent_ids() -> None:
    ag = r.agent_id("ai", "model-x", True)
    assert ag != r.agent_id("ai", "model-x", False)
    bt = r.batch_id("knowledge", "knowledge:abc")
    assert bt != r.batch_id("chat", "knowledge:abc")
    f = r.line_fact_id("s", "p", "t", directionless=False)
    p1 = r.proposal_id("relation", f, ag, bt)
    assert p1 == r.proposal_id("relation", f, ag, bt)
    # 同じ線を別の手番でもう一度確認＝まとまりが違うので別の提案
    assert p1 != r.proposal_id("relation", f, ag, r.batch_id("knowledge", "knowledge:def"))


def test_fingerprint_sorts_evidence_and_sees_text() -> None:
    key = r.fact_key("line", ["s", "t", "p"])
    a = r.fingerprint(key, ["e2", "e1"], "text")
    assert a == r.fingerprint(key, ["e1", "e2"], "text")
    assert a != r.fingerprint(key, ["e1", "e2"], "text2")
    assert a != r.fingerprint(key, ["e1"], "text")
    # 根拠の ID の末尾と文面の頭が区切りに頼らず混ざらない
    assert r.fingerprint(key, ["e1"], "2text") != r.fingerprint(key, ["e12"], "text")
    assert len(a) == 64


def test_resource_iri() -> None:
    assert r.resource_iri("proposal", "abc").endswith("/record/resource/proposal/abc")
    with pytest.raises(ValueError):
        r.resource_iri("nope", "abc")


def test_same_time_negative_wins_regardless_of_input_order() -> None:
    props = [P("p1", "L")]
    a = C(r.VERB_CONFIRM, "p1", _t(1), id="z")  # ID の順では確認が後ろ
    b = C(r.VERB_UNCONFIRM, "p1", _t(1), id="a")
    assert r.fold(props, [a, b]).confirmed == frozenset()
    assert r.fold(props, [b, a]).confirmed == frozenset()


def test_times_are_normalized_before_they_are_compared() -> None:
    props = [P("p1", "L")]
    # 書式が混ざっても、同じ時刻は同じ時刻として比べる
    a = C(r.VERB_CONFIRM, "p1", "2026-11-30T01:02:03.000001Z", id="a")
    b = C(r.VERB_UNCONFIRM, "p1", "2026-11-30T01:02:03Z", id="b")  # a の方が 1 マイクロ秒あと
    assert r.fold(props, [a, b]).confirmed == {"L"}
    # +09:00 の 10:02:03 は Z の 01:02:03 と同じ時刻 → 同時刻なら外す側が勝つ
    c = C(r.VERB_CONFIRM, "p1", "2026-11-30T10:02:03+09:00", id="c")
    d = C(r.VERB_UNCONFIRM, "p1", "2026-11-30T01:02:03Z", id="d")
    assert r.fold(props, [c, d]).confirmed == frozenset()
    # 文字列の並びだけで比べると「Z」(0x5A) が「.」(0x2E) の後ろに回って逆になる
    e = C(r.VERB_UNCONFIRM, "p1", "2026-11-30T01:02:03.5+00:00", id="e")
    f = C(r.VERB_CONFIRM, "p1", "2026-11-30T01:02:04Z", id="f")
    assert r.fold(props, [e, f]).confirmed == {"L"}


def test_a_string_that_is_not_a_time_is_an_error() -> None:
    with pytest.raises(ValueError):
        r.fold([P("p1", "L")], [C(r.VERB_CONFIRM, "p1", "yesterday")])


def test_unconfirmed_line_does_not_count_its_premises() -> None:
    # 「違う」と言われた線（支える提案はあるが確認済みでない）の前提は、答える範囲に入らない
    props = [P("pl", "L", presupposes=("KT",))]
    cs = [C(r.VERB_CONFIRM, "pl", _t(1)), C(r.VERB_DENY, "L", _t(2))]
    f = r.fold(props, cs)
    assert f.confirmed == frozenset()
    assert f.checked == frozenset()


def test_denied_premise_is_out_of_range_and_marks_dependents_for_recheck() -> None:
    props = [P("pt", "T"), P("pl", "L", presupposes=("T",)), P("pm", "M", presupposes=("T", "U"))]
    cs = [
        C(r.VERB_CONFIRM, "pt", _t(1)),
        C(r.VERB_CONFIRM, "pl", _t(2)),
        C(r.VERB_CONFIRM, "pm", _t(3)),
        C(r.VERB_DENY, "T", _t(4)),
    ]
    f = r.fold(props, cs)
    assert f.denied == {"T"}
    assert f.needs_recheck == {"L", "M"}
    # 違う語は、前提として使われていても答える範囲に入らない。乗っていた事実も外れる。
    # 乗っていた事実の前提（U）も、乗せていた事実が外れるので残らない
    assert f.checked == frozenset()
    # 「戻す」と、確かめ直しは要らなくなる
    back = r.fold(props, [*cs, C(r.VERB_RESTORE, "T", _t(5))])
    assert back.needs_recheck == frozenset()
    assert back.checked == {"T", "L", "M", "U"}


def test_retracted_premise_is_handled_as_before() -> None:
    # 取り下げた（有効でない）事実を前提にする物の扱いは変えない: 確かめ直しにはしない
    props = [P("pd", "D"), P("pl", "L", presupposes=("D",))]
    cs = [
        C(r.VERB_CONFIRM, "pd", _t(1)),
        C(r.VERB_CONFIRM, "pl", _t(2)),
        C(r.VERB_RETRACT, "D", _t(3)),
    ]
    f = r.fold(props, cs)
    assert f.needs_recheck == frozenset()
    assert f.checked == {"L"}  # 取り下げた前提は確かめが効かないが、使う線は確認済みのまま


# ---------------------------------------------------------------------------
# 2 つの軸（契約 §0・§6）


def _p(fact: str, outcome: str, n: int, origin: str = "", pid: str = "") -> Pl:
    return Pl(fact, outcome, _t(n), id=pid, origin=origin)


def test_the_two_axes_are_read_separately_and_crossed_in_four() -> None:
    props = [P("p1", "A"), P("p2", "B")]
    cs = [C(r.VERB_CONFIRM, "p1", _t(1)), C(r.VERB_CONFIRM, "p2", _t(1))]
    pls = [_p("A", r.PLACED, 2), _p("C", r.PLACED, 2, r.ORIGIN_MACHINE_ADDED)]
    f = r.fold(props, cs, pls)
    assert f.checked_and_placed == {"A"}  # 確認済みで置かれている
    assert f.checked_not_placed == {"B"}  # 確かめはあるのに置かれていない
    assert dict(f.placed_not_checked) == {"C": r.ORIGIN_MACHINE_ADDED}  # 置かれているが確かめが無い
    assert "D" not in f.checked and "D" not in f.placed  # 無い


def test_checked_does_not_depend_on_placements_and_placed_not_on_confirmations() -> None:
    props = [P("p1", "A")]
    cs = [C(r.VERB_CONFIRM, "p1", _t(1))]
    pls = [_p("A", r.PLACED, 2), _p("Z", r.PLACED, 2, r.ORIGIN_OBSERVED)]
    with_pl = r.fold(props, cs, pls)
    without = r.fold(props, cs)
    assert with_pl.checked == without.checked == {"A"}
    assert r.fold(props, [], pls).placed == with_pl.placed == {"A", "Z"}
    # 置いた記録で確かめを作らない: 確かめが無ければ、置かれていても確かめは無い
    assert r.fold(props, [], pls).checked == frozenset()
    assert r.fold(props, [], pls).answerable == {"A", "Z"}  # 答える範囲＝置かれている物


def test_latest_placement_wins_and_removal_wins_at_the_same_time() -> None:
    f = r.fold([], [], [_p("A", r.PLACED, 1), _p("A", r.REMOVED, 2), _p("A", r.PLACED, 3)])
    assert f.placed == {"A"}
    f = r.fold([], [], [_p("A", r.PLACED, 1), _p("A", r.REMOVED, 2)])
    assert f.placed == frozenset()
    # 同じ時刻なら外した側が勝つ（入力の順に依らない）
    a = _p("A", r.PLACED, 5, pid="z")
    b = _p("A", r.REMOVED, 5, pid="a")
    assert r.fold([], [], [a, b]).placed == frozenset()
    assert r.fold([], [], [b, a]).placed == frozenset()
    # 断られた（refused）は置かれていない
    assert r.fold([], [], [_p("A", r.REFUSED, 1)]).placed == frozenset()


def test_unconfirm_on_a_fact_ends_every_earlier_non_pair_proposal() -> None:
    props = [P("p1", "L"), P("p2", "L"), P("p3", "L")]
    cs = [
        C(r.VERB_CONFIRM, "p1", _t(1)),
        C(r.VERB_CONFIRM, "p2", _t(2)),
        C(r.VERB_UNCONFIRM, "L", _t(3), on_fact=True),
    ]
    assert r.fold(props, cs).checked == frozenset()
    assert r.fold(props, cs).supporting == frozenset()
    # あとの確認は効く
    again = [*cs, C(r.VERB_CONFIRM, "p3", _t(4))]
    f = r.fold(props, again)
    assert f.supporting == {"p3"}
    assert f.checked == {"L"}
    # 同じ時刻なら外す側が勝つ（入力の順に依らない）
    same = [
        C(r.VERB_CONFIRM, "p1", _t(3), id="z"),
        C(r.VERB_UNCONFIRM, "L", _t(3), on_fact=True, id="a"),
    ]
    assert r.fold(props, same).checked == frozenset()
    assert r.fold(props, list(reversed(same))).checked == frozenset()


def test_unconfirm_on_a_fact_does_not_touch_a_proposal_unconfirm() -> None:
    # 提案向きの unconfirm と事実向きの unconfirm は混ざらない（ID が同じ文字列でも）
    props = [P("X", "L"), P("p2", "X")]
    cs = [
        C(r.VERB_CONFIRM, "X", _t(1)),
        C(r.VERB_CONFIRM, "p2", _t(1)),
        C(r.VERB_UNCONFIRM, "X", _t(2), on_fact=True),  # 事実 X（提案 p2 の相手）に
    ]
    f = r.fold(props, cs)
    assert f.supporting == {"X"}  # 提案 X は提案向きの確かめ、生きている
    assert f.checked == {"L"}


def _pair_props(
    *extra: P,
) -> tuple[list[P], list[Rs]]:
    props = [P("pp", "K", fact_kind=r.FACT_LEDGER_PAIR), *extra]
    return props, [Rs("K", "L", _t(1))]


def test_ledger_pair_supports_its_resolved_line_and_is_placed_when_the_line_is() -> None:
    props, res = _pair_props()
    cs = [C(r.VERB_CONFIRM, "pp", _t(2))]
    f = r.fold(props, cs, [], res)
    assert f.checked == {"K", "L"}
    assert f.bridges == {"K"}
    assert f.checked_not_placed == {"K", "L"}  # 結び先が置かれていない
    f = r.fold(props, cs, [_p("L", r.PLACED, 3, r.ORIGIN_DECLARED)], res)
    assert f.placed == {"K", "L"}
    assert f.checked_and_placed == {"K", "L"}
    assert f.checked_not_placed == frozenset()
    assert f.placed_not_checked == {}
    # 結びが無い組は置かれていない（確かめだけ）
    f = r.fold(props, cs, [_p("L", r.PLACED, 3)], [])
    assert f.checked == {"K"}
    assert f.placed == {"L"}  # 線そのものは置かれているが、組は結ばれていない
    assert "K" not in f.placed


def test_ledger_pair_follows_the_latest_resolution() -> None:
    props, res = _pair_props()
    res.append(Rs("K", "M", _t(5)))
    cs = [C(r.VERB_CONFIRM, "pp", _t(2))]
    f = r.fold(props, cs, [_p("L", r.PLACED, 3), _p("M", r.PLACED, 6)], res)
    assert f.checked == {"K", "M"}  # 古い結び先の L は支えない
    assert f.placed == {"K", "L", "M"}


def test_deny_on_a_pair_only_affects_the_pair_example_i() -> None:
    # 話が置いた線 L を知識でも確認し、知識で「違う」→ 線は残り確認済み、組だけが「違う」
    props, res = _pair_props(P("pc", "L"))
    cs = [
        C(r.VERB_CONFIRM, "pc", _t(2)),
        C(r.VERB_CONFIRM, "pp", _t(3)),
        C(r.VERB_DENY, "K", _t(4)),
    ]
    f = r.fold(props, cs, [_p("L", r.PLACED, 2)], res)
    assert "K" in f.denied
    assert "K" not in f.checked
    assert "L" in f.checked and "L" in f.placed
    # 話の確かめが無ければ、組が違うと線は確認済みでなくなる
    only_pair = r.fold(props, [C(r.VERB_CONFIRM, "pp", _t(3)), C(r.VERB_DENY, "K", _t(4))], [], res)
    assert only_pair.checked == frozenset()


def test_example_a_refused_pair_stays_checked_but_not_placed() -> None:
    # 輪になる組を知識で確認 → 断られた（refused）→ 確かめはあるのに置かれていない
    props = [P("pp", "K", fact_kind=r.FACT_LEDGER_PAIR)]
    cs = [C(r.VERB_CONFIRM, "pp", _t(1))]
    f = r.fold(props, cs, [_p("K", r.REFUSED, 2)])
    assert f.checked == {"K"}
    assert f.checked_not_placed == {"K"}


def test_example_b_human_removal_then_resync() -> None:
    # 話の ✓ の線を知識でも確認 → 人が線を消す → 同期待ち → 置き直されて消える
    props, res = _pair_props(P("pc", "L"))
    cs = [C(r.VERB_CONFIRM, "pc", _t(1)), C(r.VERB_CONFIRM, "pp", _t(2))]
    gone = [_p("L", r.PLACED, 1), _p("L", r.REMOVED, 4)]
    unc = C(r.VERB_UNCONFIRM, "L", _t(4), on_fact=True)
    f = r.fold(props, [*cs, unc], gone, res)
    assert f.checked == {"K", "L"}  # 組が支える（事実への unconfirm は組に効かない）
    assert f.checked_not_placed == {"K", "L"}
    back = r.fold(props, [*cs, unc], [*gone, _p("L", r.PLACED, 5)], res)
    assert back.checked_not_placed == frozenset()


def test_example_c_other_entry_removes_the_line_chat_check_is_left() -> None:
    # 知識が置いた線に話の ✓ → 知識を取り消す → 線が消え、話の確かめが「置かれていない」
    props, res = _pair_props(P("pc", "L"))
    cs = [
        C(r.VERB_CONFIRM, "pp", _t(2)),
        C(r.VERB_CONFIRM, "pc", _t(3)),
        C(r.VERB_UNCONFIRM, "pp", _t(4)),
    ]
    f = r.fold(props, cs, [_p("L", r.PLACED, 2), _p("L", r.REMOVED, 5)], res)
    assert f.checked == {"L"}
    assert f.checked_not_placed == {"L"}


def test_example_d_evidence_turn_remains_after_the_first_turn_is_cancelled() -> None:
    # 手番 1 が線を置き、手番 2 が根拠を足す。手番 1 を取り消すと線は消えるが、手番 2 の確かめが残る
    props = [P("t1", "L"), P("t2", "L")]
    cs = [
        C(r.VERB_CONFIRM, "t1", _t(1)),
        C(r.VERB_CONFIRM, "t2", _t(2)),
        C(r.VERB_UNCONFIRM, "t1", _t(3)),
    ]
    f = r.fold(props, cs, [_p("L", r.PLACED, 1), _p("L", r.REMOVED, 4)])
    assert f.supporting == {"t2"}
    assert f.checked_not_placed == {"L"}


def test_example_e_pre_model_line_stays_without_any_check() -> None:
    # この PR より前の手番が支える線（確かめの記録は無い）。あとの手番を取り消しても線は残る
    props = [P("late", "L")]
    cs = [C(r.VERB_CONFIRM, "late", _t(2)), C(r.VERB_UNCONFIRM, "late", _t(3))]
    f = r.fold(props, cs, [_p("L", r.PLACED, 1, r.ORIGIN_PRE_MODEL)])
    assert f.checked == frozenset()
    assert dict(f.placed_not_checked) == {"L": r.ORIGIN_PRE_MODEL}


def test_example_g_second_source_pair_keeps_the_line_checked() -> None:
    # 2 つの取り込み元が同じ線を持つ。片方を取り消しても、もう片方の組が支える。
    # 読めない台帳の側の組は確かめが効いたまま、線が外れれば「置かれていない」
    props = [
        P("pa", "KA", fact_kind=r.FACT_LEDGER_PAIR),
        P("pb", "KB", fact_kind=r.FACT_LEDGER_PAIR),
    ]
    res = [Rs("KA", "L", _t(1)), Rs("KB", "L", _t(1))]
    cs = [
        C(r.VERB_CONFIRM, "pa", _t(2)),
        C(r.VERB_CONFIRM, "pb", _t(2)),
        C(r.VERB_UNCONFIRM, "pa", _t(3)),
    ]
    f = r.fold(props, cs, [_p("L", r.PLACED, 2), _p("L", r.REMOVED, 4)], res)
    assert f.checked == {"KB", "L"}
    assert f.checked_not_placed == {"KB", "L"}


def test_example_h_new_version_replaces_the_old_one() -> None:
    # 新しい版を公開 → 前の版は外れた・確かめの軸では置き換えられた（R1 に数えない）
    props = [P("d1", "D1"), P("d2", "D2", replaces=("D1",))]
    cs = [C(r.VERB_CONFIRM, "d1", _t(1)), C(r.VERB_CONFIRM, "d2", _t(2))]
    pls = [_p("D1", r.PLACED, 1), _p("D1", r.REMOVED, 3), _p("D2", r.PLACED, 3)]
    f = r.fold(props, cs, pls)
    assert f.replaced == {"D1"}
    assert f.checked == {"D2"}
    assert f.checked_not_placed == frozenset()
    assert f.placed == {"D2"}
    # 新しい版の確かめが取り消されると、前の版は置き換えられていない
    undone = r.fold(props, [*cs, C(r.VERB_UNCONFIRM, "d2", _t(4))], pls)
    assert undone.replaced == frozenset()
    assert undone.checked == {"D1"}


def test_retire_changes_the_effective_value_only() -> None:
    props = [P("pc", "CI")]
    cs = [C(r.VERB_CONFIRM, "pc", _t(1)), C(r.VERB_RETIRE, "CI", _t(2))]
    f = r.fold(props, cs, [_p("CI", r.PLACED, 1)])
    assert f.retired == {"CI"}
    assert f.checked == {"CI"}  # 確認済みのまま
    assert f.placed == {"CI"}  # 置かれているのも変わらない


def test_premise_term_is_checked_by_premise_only() -> None:
    props = [P("pl", "L", presupposes=("KT",))]
    cs = [C(r.VERB_CONFIRM, "pl", _t(1))]
    f = r.fold(props, cs, [_p("L", r.PLACED, 1), _p("KT", r.PLACED, 1, r.ORIGIN_MACHINE_ADDED)])
    assert f.premise_only == {"KT"}
    assert f.checked_and_placed == {"L", "KT"}


def test_new_ids_are_stable_and_separate() -> None:
    a = r.placement_id("F", r.PLACED, "2026-11-30T01:02:03+00:00")
    assert a == r.placement_id("F", r.PLACED, "2026-11-30T01:02:03.000000Z")
    assert a != r.placement_id("F", r.REMOVED, "2026-11-30T01:02:03Z")
    assert r.resolution_id("K", "L", _t(1)) != r.resolution_id("K", "M", _t(1))
    assert r.ledger_pair_fact_id("s", "k", "makes") != r.ledger_pair_fact_id("s", "k", "eq")
    assert r.catalog_item_fact_id("https://x/rel") != r.term_fact_id("https://x/rel")


def test_confirmation_kinds_and_the_era_is_separate() -> None:
    assert {"seen-by-person", "passed-by-rule", "from-home", "decided-by-person"} == r.KINDS
    assert {"no-fingerprint", "collapsed", "unnamed", "swept-by-other-turn", "no-screen",
            "pre-model"} == r.BASES  # fmt: skip
    assert "basis" in r.PROPS_CONFIRMATION
    assert {"pre-model"} == r.ERAS
    assert "breakdown" not in r.PROPS_CONFIRMATION
    assert "placedAt" not in r.PROPS_CONFIRMATION
    assert "era" in r.PROPS_CONFIRMATION


def test_a_confirmed_question_is_not_a_candidate_to_put_back() -> None:
    # 問いは置かれているかの軸に載らない。確認済みでも置いた記録が無いだけで「戻す候補」にしない
    props = [P("pq", "Q", fact_kind=r.FACT_QUESTION), P("pl", "L", fact_kind=r.FACT_LINE)]
    f = r.fold(props, [C(r.VERB_CONFIRM, "pq", _t(1)), C(r.VERB_CONFIRM, "pl", _t(1))])
    assert f.checked_not_placed == {"L"}
    assert f.checked_unplaceable == {"Q"}


def test_a_question_that_entered_only_as_a_premise_is_not_a_candidate_either() -> None:
    props = [P("pq", "Q", fact_kind=r.FACT_QUESTION), P("pl", "L", presupposes=("Q",))]
    f = r.fold(props, [C(r.VERB_CONFIRM, "pl", _t(1))])
    assert "Q" in f.premise_only
    assert f.checked_not_placed == {"L"}
    assert f.checked_unplaceable == {"Q"}


def test_a_term_premise_with_unknown_kind_still_counts_as_not_placed() -> None:
    props = [P("pl", "L", presupposes=("KT",))]
    f = r.fold(props, [C(r.VERB_CONFIRM, "pl", _t(1))])
    assert f.checked_not_placed == {"L", "KT"}
    assert f.checked_unplaceable == frozenset()


def test_undeclared_is_a_known_origin() -> None:
    assert r.ORIGIN_UNDECLARED in r.ORIGINS
