"""外側の合わせ（写す役）の失敗の型。写す役（``outer_mirror``）の本体を import せずに、操作の側
（``themes`` など）が型だけを使えるように分けた（外側の部品から ``outer_mirror``・``store_copy`` へ
import の鎖が届かないようにする。ADR proposal-confirmation-model.md §14）。"""

from __future__ import annotations


class OuterMirrorError(RuntimeError):
    """外側へ合わせられなかった。"""


class OuterWithdrawError(OuterMirrorError):
    """外す向きで、外側から外せなかった（呼び手の操作も失敗にする）。"""
