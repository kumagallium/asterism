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
    ProposalRecord as P,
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
    assert f.placed_outside == {"L"}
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
    assert f.placed_outside == frozenset()


def test_example_c_term_stays_while_a_line_uses_it() -> None:
    props = [P("pt", "T"), P("pl", "L", presupposes=("T",))]
    cs = [
        C(r.VERB_CONFIRM, "pt", _t(1)),
        C(r.VERB_CONFIRM, "pl", _t(2)),
        C(r.VERB_UNCONFIRM, "pt", _t(3)),
    ]
    f = r.fold(props, cs)
    assert "T" not in f.confirmed  # 自分への確かめは外れた
    assert "T" in f.answerable  # 使う線があるので残る
    assert "T" in f.placed_outside
    f2 = r.fold(props, [*cs, C(r.VERB_UNCONFIRM, "pl", _t(4))])
    assert f2.answerable == frozenset()


def test_example_d_kt_term_enters_only_as_a_premise() -> None:
    # 自分の確かめの無い語（提案も確かめも無い）は、使う線があるときだけ入る
    props = [P("pl", "L", presupposes=("KT",))]
    on = [C(r.VERB_CONFIRM, "pl", _t(1))]
    f = r.fold(props, on)
    assert f.answerable == {"L", "KT"}
    assert "KT" not in f.confirmed
    off = r.fold(props, [*on, C(r.VERB_UNCONFIRM, "pl", _t(2))])
    assert off.answerable == frozenset()


def test_example_e_publish_retract_reinstate() -> None:
    props = [P("pd", "D")]
    publish = C(r.VERB_CONFIRM, "pd", _t(1))
    assert r.fold(props, [publish]).placed_outside == {"D"}
    retract = C(r.VERB_RETRACT, "D", _t(2))
    off = r.fold(props, [publish, retract])
    assert off.placed_outside == frozenset()
    assert off.confirmed == {"D"}  # 確認済みのまま・外側に置かないだけ
    assert not off.is_valid("D")
    on = r.fold(props, [publish, retract, C(r.VERB_REINSTATE, "D", _t(3))])
    assert on.placed_outside == {"D"}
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
    assert f.answerable == frozenset()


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
    assert f.answerable == frozenset()
    assert f.placed_outside == frozenset()
    # 「戻す」と、確かめ直しは要らなくなる
    back = r.fold(props, [*cs, C(r.VERB_RESTORE, "T", _t(5))])
    assert back.needs_recheck == frozenset()
    assert back.answerable == {"T", "L", "M", "U"}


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
    assert f.answerable == {"D", "L"}
    assert f.placed_outside == {"L"}
