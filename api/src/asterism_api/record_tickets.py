"""記録の札を、アプリの入口で開く・内部の呼びが運ぶ（api の層）。

ADR ``docs/architecture/proposal-confirmation-model.md`` §「記録の札」。ルートの本体は
``async with record_tickets.person(...)`` の中で、低い関数に札を渡す。内部の呼び（アプリの中から
自分のルートを叩く）は、開いている札の ID を、プロセスの中だけの合言葉つきのヘッダ
（:func:`carry`）で運ぶ。ルートは、合言葉が合えばその札に乗る（新しい札を開かず・閉じもしない）。
"""

from __future__ import annotations

import contextlib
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
    auto_decide: bool = False,
) -> AbstractAsyncContextManager[rt.RecordTicket]:
    """人の操作の札（合言葉つきの札があればそれに乗る）。

    ``auto_decide`` ＝ルートが「人が決めた」確かめを自分で宣言してよい入口。札を運ばれずに
    自分で開いたときだけ札の ``auto_decide`` が真になる（運ばれた札の持ち主が宣言する）。"""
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

    if not auto_decide:
        return record_store.adopt_or_open(client, header, _open)

    @contextlib.asynccontextmanager
    async def _mark() -> Any:
        async with record_store.adopt_or_open(client, header, _open) as t:
            if header is None:
                t.auto_decide = True
            yield t

    return _mark()


def decision(
    verb: str,
    fact: rt.FactRef,
    at: str,
    *,
    single_user: bool,
    on: str = "fact",
    basis: str = rec.BASIS_NO_SCREEN,
    says: str = "",
    outcome: str = "",
    replaces: tuple[rt.FactRef, ...] = (),
    proposer: tuple[str, str] | None = None,
    self_reported: bool = False,
) -> rt.Declaration:
    """「人が決めた」確かめ（人の操作はあったが、見た中身を確かめられない）の宣言。"""
    return rt.Declaration(
        verb=verb,
        fact=fact,
        at=at,
        on=on,
        says=says,
        kind=rec.KIND_DECIDED_BY_PERSON,
        basis=basis,
        outcome=outcome,
        replaces=replaces,
        proposer=proposer or confirmer(single_user),
    )


async def decide(client: Any, ticket: rt.RecordTicket, *decls: rt.Declaration) -> None:
    """①: 自分で開いた人の札だけ、確かめを宣言して書きかけで書く。運ばれた札・機械の札には
    何もしない。書けなければ 503（今の正には何も書いていない）。"""
    if client is None or not ticket.is_person or not ticket.auto_decide or not decls:
        return
    from fastapi import HTTPException

    for d in decls:
        ticket.declare(d)
    try:
        await record_store.begin(client, ticket)
    except Exception as exc:
        raise HTTPException(503, "確かめの記録を書けませんでした") from exc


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
