# ruff: noqa: E501
"""外側の合わせ（写す役）の失敗の型。写す役（``outer_mirror``）の本体を import せずに、操作の側
（``themes`` など）が型だけを使えるように分けた（外側の部品から ``outer_mirror``・``store_copy`` へ
import の鎖が届かないようにする。ADR proposal-confirmation-model.md §14）。"""

from __future__ import annotations


class OuterMirrorError(RuntimeError):
    """外側へ合わせられなかった。"""


class OuterWithdrawError(OuterMirrorError):
    """外す向きで、外側から外せなかった（呼び手の操作も失敗にする）。"""


# ---------------------------------------------------------------------------
# 外側の口が 503 のとき、「待てば開く」と「閉じたまま」を分ける（P0 Step 4d）。文・コード・状態の語は
# ここ 1 か所（戸口・``/describe``・MCP の道具・束・画面の文の言い回し）。

#: 待てば開く（出来ている最中・確かめ中・短い間の停止）。今までどおりのコードと文
CODE_NOT_READY = "outer_store.not_ready"
NOT_READY_MESSAGE = "外側のストアは準備中です。出来てから、もう一度お試しください"
#: 閉じたまま（待っても開かない）。別のコード・別の文・``Retry-After`` は付けない
CODE_CLOSED = "outer_store.closed"
CLOSED_STATES = frozenset({"net_open", "net_unknown", "unset"})
CLOSED_BODY_JA = "公開データを読み出せません。待っても変わりません。管理する人に、この語を伝えてください:"
CLOSED_BODY_EN = "The published data cannot be read. Waiting will not change this. Tell the administrator this word:"
RETRY_AFTER_S = "5"


def is_closed_state(state: str | None) -> bool:
    return state in CLOSED_STATES


def refusal_for(state: str | None) -> tuple[str, str, bool]:
    """外側の口が開かない状態 → ``(コード, 文, 待てば開くか)``。"""
    if is_closed_state(state):
        return CODE_CLOSED, f"{CLOSED_BODY_JA} {state}", False
    return CODE_NOT_READY, NOT_READY_MESSAGE, True
