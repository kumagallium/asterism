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


async def design_decision(
    client: Any,
    verb: str,
    dataset_id: str,
    meta: dict[str, Any],
    at: str,
    *,
    single_user: bool,
    version: str | None = None,
    basis: str = rec.BASIS_NO_SCREEN,
    outcome: str = "",
) -> rt.Declaration:
    """版の事実への「人が決めた」確かめの宣言（公開・取り下げ・戻す・削除）。公開は前の版を
    ``replaces`` に持つ。"""
    from asterism import substrate

    live = version or meta.get("live_graph") or substrate.canonical_graph_iri(dataset_id)
    fact = rt.design_fact(dataset_id, live)
    prev = meta.get("live_graph") if meta.get("promoted") else None
    if verb == rec.VERB_CONFIRM and not prev:
        try:  # 登録簿の印より、ストアの今の版を正とする
            prev = await substrate.live_graph_of(client, substrate.canonical_graph_iri(dataset_id))
        except Exception:
            prev = None
        if prev == substrate.canonical_graph_iri(dataset_id):
            prev = None  # 版のグラフではない（まだ公開していない）
    replaces = (
        (rt.design_fact(dataset_id, prev),)
        if verb == rec.VERB_CONFIRM and prev and prev != live
        else ()
    )
    return decision(
        verb,
        fact,
        at,
        single_user=single_user,
        on="proposal" if verb == rec.VERB_CONFIRM else "fact",
        basis=basis,
        says="design" if verb == rec.VERB_CONFIRM else "",
        outcome=outcome,
        replaces=replaces,
        proposer=(rec.AGENT_UNKNOWN, "unknown") if verb == rec.VERB_CONFIRM else None,
    )


async def decide(
    client: Any, ticket: rt.RecordTicket, *decls: rt.Declaration, owner: bool = False
) -> list[str]:
    """①: 自分で開いた人の札だけ、確かめを宣言して書きかけで書く。運ばれた札・機械の札には
    何もしない。書けなければ 503（今の正には何も書いていない）。返り = 書いた確かめの IRI
    （宣言と同じ順。②で一部が不成立のとき :func:`drop` で取りやめる）。

    ``owner`` ＝この札の持ち主（札を開いた ✓ のルート）が、運んだ内部の呼びの中身（公開）の
    確かめを宣言するとき。``auto_decide`` を見ない（運ばれた札の側のルートは、持ち主の宣言を
    重ねない）。"""
    if client is None or not ticket.is_person or not decls:
        return []
    if not owner and not ticket.auto_decide:
        return []
    from fastapi import HTTPException

    before = len(ticket.written_confirmations)
    for d in decls:
        ticket.declare(d)
    try:
        await record_store.begin(client, ticket)
    except Exception as exc:
        raise HTTPException(503, "確かめの記録を書けませんでした") from exc
    return ticket.written_confirmations[before:]


async def drop(client: Any, ticket: rt.RecordTicket, iris: list[str]) -> None:
    """②で不成立だった物の確かめを取りやめる（①で書いた分のうち ``iris``）。

    取りやめに失敗したら、札を書きかけで残す（``leave_pending``）。起動時の片づけが、ストアの姿で
    決める（外れていない線の ``unconfirm``・置かれていない線の ``confirm`` を閉じない）。"""
    if client is None or not iris:
        return
    try:
        await record_store.discard_written(client, ticket, iris)
    except Exception:
        import logging

        ticket.leave_pending = True
        logging.getLogger(__name__).warning(
            "record: could not drop declarations (left pending)", exc_info=True
        )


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
