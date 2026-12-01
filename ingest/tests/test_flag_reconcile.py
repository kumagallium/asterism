"""起動時の旗の立て直しの決め方（取り下げの正はストアの旗）の検査。"""

from __future__ import annotations

import pytest

from asterism import flag_reconcile as fr
from asterism import substrate

KEY = substrate.canonical_graph_iri("ds")


def _meta(**kw: object) -> dict[str, object]:
    return {"id": "ds", "promoted": True, **kw}


@pytest.mark.parametrize(
    ("flag", "meta", "action"),
    [
        # 取り下げの旗 × meta が公開 → meta を取り下げに（公開へ戻さない）
        (fr.StoreFlag("retracted", True), _meta(), fr.ACTION_META_RETRACTED),
        # 取り下げの印だけが残っている（status が欠けた）も取り下げ扱い
        (fr.StoreFlag(None, True), _meta(), fr.ACTION_META_RETRACTED),
        # すでに meta も取り下げ → 何もしない
        (fr.StoreFlag("retracted", True), _meta(status="retracted"), None),
        # 削除の墓標 → 登録簿の削除をやり直す
        (fr.StoreFlag("deleted", True), _meta(), fr.ACTION_DELETE_UNFINISHED),
        # 墓標 × 未公開の meta（同じ ID で取り込み直した下書き）→ 何もしない
        (fr.StoreFlag("deleted", True), {"id": "ds", "promoted": False}, None),
        # 公開へ戻す書き込みの途中で落ちた（ストアは公開・meta は取り下げ）→ meta を公開に
        (fr.StoreFlag("promoted", False), _meta(status="retracted"), fr.ACTION_META_PROMOTED),
        # 公開 × 公開 → 今までどおり meta の版へ旗を揃える（入れ替えの途中で落ちた穴を起動が直す）
        (fr.StoreFlag("promoted", False), _meta(live_graph="https://x/new"), fr.ACTION_RESTORE),
        # ストアに旗が無い（作り直した）→ 今までどおり meta から立て直す
        (None, _meta(), fr.ACTION_RESTORE),
        # 旗が無く、meta も取り下げ → 何もしない
        (None, _meta(status="retracted"), None),
        # 旗が無く、meta も未公開 → 何もしない
        (None, {"id": "ds", "promoted": False}, None),
    ],
)
def test_plan_table(flag: fr.StoreFlag | None, meta: dict[str, object], action: str | None) -> None:
    flags = {KEY: flag} if flag is not None else {}
    out = fr.plan([meta], flags)
    assert [f.action for f in out] == ([action] if action else [])
    if out:
        assert out[0].reason  # 黙って直さない（理由つき）


def test_shared_vocab_is_skipped() -> None:
    assert fr.plan([{"id": "v", "is_shared_vocab": True, "promoted": True}], {}) == []


async def test_reinstate_is_one_update_and_leaves_no_half_state() -> None:
    """公開へ戻す書き込みは 1 回の更新（取り下げの印の削除と公開の書き込みを分けない）。"""
    from asterism import record_ticket as rt

    class _C:
        def __init__(self) -> None:
            self.updates: list[str] = []

        async def sparql_update(self, q: str) -> None:
            self.updates.append(q)

        async def sparql_select(self, q: str) -> dict[str, object]:
            return {"results": {"bindings": []}}

    c = _C()
    t = rt.RecordTicket(kind=rt.TICKET_MACHINE, entry=rt.ENTRY_TEST)
    await substrate.reinstate_canonical(c, KEY, ticket=t)
    ctl = [u for u in c.updates if substrate.CONTROL_GRAPH_IRI in u and "outer-marks" not in u]
    assert len(ctl) == 1
    assert substrate.INVALIDATED_PREDICATE in ctl[0] and '"promoted"' in ctl[0]
