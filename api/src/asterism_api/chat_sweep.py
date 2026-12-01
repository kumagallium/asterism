"""話・論文の入口の、起動時の片づけの決まり（契約 §3.3・§12）。

書きかけ（``pending``）の確かめを、札ごと（＝まとまりの鍵ごと）に「閉じる／消す」へ振り分ける。
入口（``chat``・``paper``）の決まりとして ``chat_routes`` が登録する。

* **✓（確認）**: 札は①で、事実ごとに「何を新しく書くつもりか」を控える（``write``＝新しく置く線・
  ``evidence``＝今は線に無い根拠を足す・``nothing``＝何も足さない）。新しく書くつもりだった物が
  1 つでもストアにある（線は、欄のまとまりがこの札のまとまり）なら、札ごと閉じる。無ければ札ごと
  消す。新しく書く物が無い札（``nothing`` だけ）は、話の手番が確認済みなら閉じ・違えば消す
* **確認済みの手番の取り消し**: 札は①で、事実ごとに「何を外すつもりか」を控える
  （``remove``＝線を外す・``move``＝来歴を引き継ぎ先のまとまりへ移す・``remove-evidence``＝根拠だけ外す・``nothing``＝
  何も外さない）。そのどれかが起きていれば札ごと閉じ、どれも元のままなら消す。外す物が無い札は、
  手番が取り消し済みなら閉じ・違えば消す
* **未確認の返事を戻す（引っ込める）**: 札は①で、その手番のまとまりへの ``withdraw`` を書く
  （ストアには触らない）。手番が戻っていれば閉じ・違えば消す
* 版（公開）・画面の無い取り消し（テーマを取り除く）は、ストアが確かめの言葉のとおりかで
  決める（:func:`record_store.store_state_sweep`）

判断できない物（話が読めない・手番が見つからない）は書きかけのまま残す。何度走らせても同じ結果。
"""

from __future__ import annotations

import logging
from collections import defaultdict
from typing import Any

from asterism import chat_sessions, record_store, records
from asterism import record_ticket as rt

logger = logging.getLogger(__name__)

#: 取り消しの控え（``rec:intent``）の「根拠だけ外す」。確認の ``evidence``（足す）と区別する。
INTENT_REMOVE_EVIDENCE = "remove-evidence"
#: 確認済みの手番の取り消しの印（古い控えの値）。
INTENT_REVERT_LEGACY = "revert"


def _verdict(ok: bool) -> str:
    return record_store.SWEEP_SETTLE if ok else record_store.SWEEP_ABORT


async def _turn_state(root: Any, batch_key: str) -> str | None:
    """その手番の今の状態。話・手番が読めなければ ``None``。"""
    found = chat_sessions.turn_of_batch(root, batch_key)
    if found is None:
        return None
    sess = chat_sessions.load_session(root, found["session_id"]) or {}
    for t in sess.get("turns") or []:
        if t.get("id") == found["turn_id"]:
            return t.get("state")
    return None


def _info(ln: dict[str, Any]) -> dict[str, Any]:
    return {"batch": str(ln.get("batch") or ""), "evidence": set(ln.get("evidence") or [])}


async def _line_info(client: Any, items: list[record_store.PendingItem]) -> dict[str, Any]:
    """線の事実の ID → ``{"batch": …, "evidence": {…}}``（ストアにある線だけ）。"""
    from asterism.crosswalk_runtime import list_alignments

    want = {it.fact.id for it in items if it.fact is not None and it.fact.kind == records.FACT_LINE}
    if not want:
        return {}
    out: dict[str, Any] = {}
    for ln in await list_alignments(client):
        trip = (ln["source"], ln["relation"], ln["target"])
        fid = rt.line_fact(*trip).id
        if fid in want:
            out[fid] = _info(ln)
        # 向きの無い関係は、並べ替えた端点でも引けるようにする
        fid2 = rt.line_fact(trip[2], trip[1], trip[0]).id
        if fid2 in want and fid2 not in out:
            out[fid2] = _info(ln)
    return out


async def sweep(client: Any, root: Any, items: list[record_store.PendingItem]) -> dict[str, str]:
    """片づけの判定（``item.id`` → ``settle``／``abort``。決められない物は載せない）。"""
    out: dict[str, str] = {}
    # 版（公開）と、台帳の組でも線の確認でもない取り消し（テーマを取り除く）はストアの姿で決める
    by_store = [
        it
        for it in items
        if (it.fact is not None and it.fact.kind == records.FACT_DESIGN)
        or (it.verb == records.VERB_UNCONFIRM and not it.intent)
        or it.intent == rt.INTENT_PLACE  # 結べそうな線の確定: 線ごとに決める
    ]
    out.update(await record_store.store_state_sweep(client, by_store))
    rest = [it for it in items if it not in by_store]
    groups: dict[str, list[record_store.PendingItem]] = defaultdict(list)
    for it in rest:
        groups[it.batch_key].append(it)
    lines = await _line_info(client, rest)
    for key, group in sorted(groups.items()):
        withdrawing = [it for it in group if it.verb == records.VERB_WITHDRAW]
        reverting = [it for it in group if it.verb == records.VERB_UNCONFIRM]
        confirming = [
            it for it in group if it.verb not in (records.VERB_UNCONFIRM, records.VERB_WITHDRAW)
        ]
        if withdrawing:
            out.update(await _sweep_withdraw(root, key, withdrawing))
        if confirming:
            out.update(await _sweep_confirm(root, key, confirming, lines))
        if reverting:
            out.update(await _sweep_revert(root, key, reverting, lines))
    return out


def _theme_exists(root: Any, key: str, group: list[record_store.PendingItem]) -> bool | None:
    """手番が無いまとまりの確かめが指すテーマが、今あるか。読めなければ ``None``。

    まとまりの鍵が既定の形（``<テーマの ID>@<時刻>``）ならそのテーマの有無。画面から鍵を渡された
    ときは、確かめの線をどれかのテーマが持っているか（確定は、確かめを書いた線をテーマの関係に
    置く）で見る。"""
    from asterism import themes

    try:
        data = themes.load_themes_file(root)
    except Exception:
        return None
    if data is None:
        return None
    rows = data.get("themes") or []
    if "@" in key:
        return key.split("@", 1)[0] in {t.get("id") for t in rows}
    owned = {
        (r.get("from"), r.get("relation"), r.get("to"))
        for t in rows
        for r in t.get("relations") or []
    }
    parts = [
        it.fact.parts for it in group if it.fact is not None and it.fact.kind == records.FACT_LINE
    ]
    if not parts:
        return None
    return any((a, rel, b) in owned or (b, rel, a) in owned for a, b, rel in parts)


async def _sweep_confirm(
    root: Any,
    key: str,
    group: list[record_store.PendingItem],
    lines: dict[str, Any],
) -> dict[str, str]:
    writes: list[bool] = []
    for it in group:
        info = lines.get(it.fact.id) if it.fact is not None else None
        if it.intent == rt.INTENT_WRITE:
            # 線は、欄のまとまりがこの札のまとまり（別の操作が置いた同じ線は数えない）
            writes.append(info is not None and info["batch"] == key)
        elif it.intent == rt.INTENT_EVIDENCE:
            writes.append(info is not None and bool(info["evidence"] & set(it.evidence)))
    if writes:  # 新しく書くつもりだった物がある札: 1 つでもストアにあれば札ごと閉じる
        return {it.id: _verdict(any(writes)) for it in group}
    state = await _turn_state(root, key)
    if state is None:
        # 手番が無いまとまり（テーマを直に確定）: そのテーマが今あれば閉じ・無ければ消す
        exists = _theme_exists(root, key, group)
        if exists is None:  # 話もテーマも読めない。書きかけのまま
            return {it.id: record_store.keep("chat-and-theme-unreadable") for it in group}
        return {it.id: _verdict(exists) for it in group}
    return {it.id: _verdict(state == "confirmed") for it in group}


async def _sweep_revert(
    root: Any,
    key: str,
    group: list[record_store.PendingItem],
    lines: dict[str, Any],
) -> dict[str, str]:
    happened: list[bool] = []
    for it in group:
        info = lines.get(it.fact.id) if it.fact is not None else None
        if it.intent == rt.INTENT_REMOVE:
            happened.append(info is None)
        elif it.intent == rt.INTENT_MOVE:
            happened.append(info is None or info["batch"] != key)
        elif it.intent == INTENT_REMOVE_EVIDENCE:
            happened.append(info is None or not set(it.evidence) <= info["evidence"])
    if happened:  # 外すつもりだった物がある札: どれかが起きていれば札ごと閉じる
        return {it.id: _verdict(any(happened)) for it in group}
    state = await _turn_state(root, key)
    if state is None:
        return {it.id: record_store.keep("chat-turn-unreadable") for it in group}
    return {it.id: _verdict(state == "reverted") for it in group}


async def _sweep_withdraw(
    root: Any, key: str, group: list[record_store.PendingItem]
) -> dict[str, str]:
    """未確認の返事を戻す（まとまりへの ``withdraw``）。ストアには触らないので、手番が戻っていれば
    閉じ・違えば消す。"""
    state = await _turn_state(root, key)
    if state is None:
        return {it.id: record_store.keep("chat-turn-unreadable") for it in group}
    return {it.id: _verdict(state == "reverted") for it in group}
