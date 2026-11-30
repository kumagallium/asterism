"""記録の札を、アプリの入口で開く・内部の呼びが運ぶ（api の層）。

ADR ``docs/architecture/proposal-confirmation-model.md`` §「記録の札」。ルートの本体は
``async with record_tickets.person(...)`` の中で、低い関数に札を渡す。内部の呼び（アプリの中から
自分のルートを叩く）は、開いている札の ID を、プロセスの中だけの合言葉つきのヘッダ
（:func:`carry`）で運ぶ。ルートは、合言葉が合えばその札に乗る（新しい札を開かず・閉じもしない）。
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager
from typing import Any

from asterism import record_store
from asterism import record_ticket as rt
from asterism import records as rec


def confirmer(single_user: bool) -> tuple[str, str]:
    """確かめる人。デスクトップ（単一ユーザー）は ``local-user``、サーバは ``key-holder``。
    個人の名前は書かない。"""
    return (rec.AGENT_PERSON, "local-user" if single_user else "key-holder")


def person(
    request: Any,
    entry: str,
    *,
    single_user: bool = True,
    batch_key: str | None = None,
    sender: tuple[str, str] | None = None,
) -> AbstractAsyncContextManager[rt.RecordTicket]:
    """人の操作の札（合言葉つきの札があればそれに乗る）。"""
    # 起動前（テスト）は None。札を閉じる書き込みの失敗は握る（操作を失敗にしない）
    client = getattr(request.app.state, "client", None)
    header = request.headers.get(rt.TICKET_HEADER)

    def _open() -> AbstractAsyncContextManager[rt.RecordTicket]:
        return record_store.person_ticket(
            client,
            entry,
            confirmer=confirmer(single_user),
            batch_key=batch_key,
            sender=sender or confirmer(single_user),
        )

    return record_store.adopt_or_open(client, header, _open)


def machine(
    request: Any,
    entry: str,
    *,
    origin: str = rec.ORIGIN_MACHINE_ADDED,
    batch_key: str | None = None,
) -> AbstractAsyncContextManager[rt.RecordTicket]:
    """機械の処理の札（合言葉つきの札があればそれに乗る）。"""
    # 起動前（テスト）は None。札を閉じる書き込みの失敗は握る（操作を失敗にしない）
    client = getattr(request.app.state, "client", None)
    header = request.headers.get(rt.TICKET_HEADER)

    def _open() -> AbstractAsyncContextManager[rt.RecordTicket]:
        return record_store.machine_ticket(client, entry, origin=origin, batch_key=batch_key)

    return record_store.adopt_or_open(client, header, _open)


def carry(ticket: rt.RecordTicket, headers: Mapping[str, str] | None = None) -> dict[str, str]:
    """内部の呼びが付けるヘッダ（開いている札の ID ＋ プロセスの中だけの合言葉）。"""
    return {**(headers or {}), **rt.carry_headers(ticket)}
