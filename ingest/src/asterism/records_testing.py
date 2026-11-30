"""テスト用の記録の札の補助。

**製品のコードはこのモジュールを import しない**（検査で固定: ``test_record_ticket.py``）。
低い関数を直に呼ぶテストが、札を渡すために使う。
"""

from __future__ import annotations

from asterism import record_ticket as rt


def testing_ticket(*, person: bool = False, entry: str = rt.ENTRY_TEST) -> rt.RecordTicket:
    """ストアに触らない札（開く・閉じる処理を持たない）。置いた・外した事実は札に溜まるだけ。"""
    if person:
        return rt.RecordTicket(
            kind=rt.TICKET_PERSON, entry=entry, confirmer=("person", "local-user")
        )
    return rt.RecordTicket(kind=rt.TICKET_MACHINE, entry=entry)
