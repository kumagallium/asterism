"""畳み方（``fold``）が見立てを読む範囲（Step 3 への 2 回目の反証 F5）。

確かめの記録が 1 件でも在る事実（今は取り消されていても）は、見立てを読まない。
出どころは置いた記録のまま（人の操作が置き直した物は ``declared``）で、
見立ての値（``unknown`` など）にも、置き直したあとに型の前（``pre-model``）にも戻らない。
"""

from __future__ import annotations

from asterism import records as rec

T = "2026-11-01T00:00:00+00:00"
U = "2026-12-01T00:00:00+00:00"
V = "2026-12-02T00:00:00+00:00"


def _placed(fact: str, at: str = T, origin: str = rec.ORIGIN_PRE_MODEL) -> rec.PlacementRecord:
    return rec.PlacementRecord(
        fact=fact, outcome=rec.PLACED, at=at, id=f"pl-{fact}-{at}", origin=origin
    )


def _fold(
    confirmations: list[rec.ConfirmationRecord],
    placements: list[rec.PlacementRecord],
) -> rec.Folded:
    return rec.fold(
        [rec.ProposalRecord(id="pr1", fact="f1", fact_kind=rec.FACT_LINE)],
        confirmations,
        placements,
        [],
        [
            rec.ReadingRecord("f1", rec.ORIGIN_UNKNOWN, "dataset-gone"),
            rec.ReadingRecord("f2", rec.ORIGIN_UNKNOWN, "dataset-gone"),
        ],
    )


def _confirm_then_unconfirm() -> list[rec.ConfirmationRecord]:
    return [
        rec.ConfirmationRecord(verb=rec.VERB_CONFIRM, target="pr1", confirmed_at=U, id="c1"),
        rec.ConfirmationRecord(verb=rec.VERB_UNCONFIRM, target="pr1", confirmed_at=V, id="c2"),
    ]


def test_a_fact_without_any_confirmation_reads_its_reading() -> None:
    f = _fold([], [_placed("f1"), _placed("f2")])
    assert f.placed_origin["f1"] == rec.ORIGIN_UNKNOWN
    assert f.placed_origin["f2"] == rec.ORIGIN_UNKNOWN


def test_a_withdrawn_confirmation_does_not_read_the_leftover_reading() -> None:
    f = _fold(_confirm_then_unconfirm(), [_placed("f1"), _placed("f2")])
    assert "f1" not in f.checked
    assert f.placed_origin["f1"] == rec.ORIGIN_PRE_MODEL  # 置いた記録のまま。見立てではない
    assert f.placed_origin["f2"] == rec.ORIGIN_UNKNOWN  # 確かめの無い事実は今までどおり


def test_a_fact_the_person_re_placed_stays_declared_and_never_goes_back() -> None:
    placements = [_placed("f1"), _placed("f1", V, rec.ORIGIN_DECLARED), _placed("f2")]
    f = _fold(_confirm_then_unconfirm(), placements)
    assert f.placed_not_checked["f1"] == rec.ORIGIN_DECLARED  # pre-model にも unknown にも戻らない
    assert f.placed_not_checked["f2"] == rec.ORIGIN_UNKNOWN


def test_a_denied_fact_does_not_read_the_leftover_reading() -> None:
    deny = rec.ConfirmationRecord(verb=rec.VERB_DENY, target="f2", confirmed_at=U, id="c3")
    f = _fold([deny], [_placed("f1"), _placed("f2")])
    assert f.placed_origin["f2"] == rec.ORIGIN_PRE_MODEL
