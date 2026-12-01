"""台帳の関係を人が確認する口（PR 14e-1・契約書 §1.2）。

* ``POST /api/knowledge-copies/{source}/relations/review`` — 確認・確認を取り消す・「違う」・戻す
  （1 回に 1〜50 件の鍵。「全部」の指定は無い）。
* ``POST /api/knowledge-copies/{source}/relations/assign`` — 候補に、人が関係を付ける。

台帳の書き換えは :mod:`asterism.pair_relations` の純関数（決定論）。ここは、同じ取り込み元の
作業（写す・関係を選ぶ・取り込み・外す）と排他にして（``busy_kind`` の印 ``review`` を短く握る）、
台帳を読む → 書き換える → ``finalize`` して保存する。AI は呼ばない。MCP には出さない。
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from asterism import knowledge_bundle as kb
from asterism import outer_marks, record_store, records
from asterism import pair_relations as pr
from asterism import record_ticket as rt
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from asterism_api import record_tickets, registry
from asterism_api.knowledge_copy import busy_kind, copy_is_current, find_copy_dataset
from asterism_api.knowledge_import import _hold, _release
from asterism_api.knowledge_store import pair_keys, sync_ledger

logger = logging.getLogger(__name__)

__all__ = ["MAX_KEYS", "register_knowledge_review_routes"]

#: 1 回に送れる鍵の数（「全部」の指定は無い）。
MAX_KEYS = 50
_KIND = "review"

#: 人が関係を付けるのを断った理由（人が読める文）。
_REASONS: dict[str, dict[str, str]] = {
    "ja": {
        "unknown": "この組は台帳にありません",
        "already_related": "この組にはもう関係が付いています。先に「違う」にしてください",
        "relation": "この関係は選べません",
        "retired": "この関係は使うのをやめています。新しくは付けられません",
        "direction": "主語を選んでください",
        "term": "語が写しにありません",
        "same": "同じ語どうしは結べません",
        "mixed": "この関係は、語の種類が合いません",
        "target_not_property": "この関係の相手は項目 (物性) でなければなりません",
        "role_mismatch": "この関係は、語の役割が合いません",
        "cycle": "「一種」「一部」の輪になるので付けられません",
        "rejected": "同じ関係を「違う」としています。先に戻してください",
    },
    "en": {
        "unknown": "This pair is not in the ledger",
        "already_related": "This pair already has a relation. Mark it as wrong first",
        "relation": "This relation cannot be chosen",
        "retired": "This relation is retired and cannot be newly assigned",
        "direction": "Choose the subject",
        "term": "A term is missing from the copy",
        "same": "A term cannot be related to itself",
        "mixed": "The kinds of the two terms do not fit this relation",
        "target_not_property": "The target of this relation must be a property",
        "role_mismatch": "The roles of the two terms do not fit this relation",
        "cycle": "This would make a loop of 'kind of' or 'part of'",
        "rejected": "You marked this same relation as wrong. Restore it first",
    },
}


async def sweep_ledger_items(
    root: Path, items: list[record_store.PendingItem]
) -> dict[str, str]:
    """書きかけの知識の確かめ（台帳の組の事実）を、台帳の今の状態で閉じる・消す。"""
    out: dict[str, str] = {}
    ledgers: dict[str, dict | None] = {}
    norm = records.normalize_time
    for it in items:
        f = it.fact
        if f is None or f.kind != records.FACT_LEDGER_PAIR or len(f.parts) != 3:
            out[it.id] = record_store.keep(f"not-a-ledger-pair:{it.verb}")
            continue
        source, pk, rel = f.parts
        if source not in ledgers:
            try:
                ledgers[source] = await asyncio.to_thread(pr.load_ledger, root, source)
            except Exception:
                ledgers[source] = None
        led = ledgers[source]
        if led is None:  # 台帳が読めない。書きかけのまま
            out[it.id] = record_store.keep(f"ledger-unreadable:{source}")
            continue
        e = (led.get("pairs") or {}).get(pk) or {}
        conf = e.get("confirmed") or None
        at = norm(it.at)
        rej = [r for r in e.get("rejected") or [] if str(r.get("rel")) == rel]
        if it.verb == records.VERB_CONFIRM:
            ok = bool(conf) and str(conf.get("rel")) == rel and norm(conf.get("at")) == at
        elif it.verb == records.VERB_UNCONFIRM:
            ok = not conf or str(conf.get("rel")) != rel or norm(conf.get("at")) > at
        elif it.verb == records.VERB_DENY:
            ok = any(norm(r.get("at")) == at for r in rej)
        elif it.verb == records.VERB_RESTORE:
            ok = not rej
        else:
            out[it.id] = record_store.keep(f"no-rule:{it.verb}")
            continue
        out[it.id] = record_store.SWEEP_SETTLE if ok else record_store.SWEEP_ABORT
    return out


async def sweep_withdraw_items(
    root: Path, items: list[record_store.PendingItem]
) -> dict[str, str]:
    """取り込み元を外す（まとまりへの ``withdraw``）。まとまりの鍵＝取り込み元の名前。台帳に
    未確認の組が残っていなければ（台帳が無い・確認済みと「違う」の記録だけが残る）閉じ、残って
    いれば（外す操作は起きていない）消す。"""
    out: dict[str, str] = {}
    for it in items:
        source = it.batch_key
        try:
            ledger = await asyncio.to_thread(pr.load_ledger, root, source)
            _, removed = pr.strip_unconfirmed(ledger)
        except Exception:
            out[it.id] = record_store.keep(f"ledger-unreadable:{source}")
            continue
        done = not removed["relations"]
        out[it.id] = record_store.SWEEP_SETTLE if done else record_store.SWEEP_ABORT
    return out


def make_ledger_reader(root: Path) -> Any:
    """検査 X3 の入力: 台帳で確認済み（``confirmed.at`` が T0 より後）の組の事実の一覧。
    読めない台帳は飛ばして数を返す。"""

    async def read(t0: str) -> tuple[list[dict[str, Any]], int]:
        folder = Path(root) / "vocab-shared" / "knowledge"
        found: list[dict[str, Any]] = []
        unreadable = 0
        if not folder.is_dir():
            return found, 0
        cut = records.normalize_time(t0)
        for path in sorted(folder.glob("*.json")):
            try:
                data = json.loads(await asyncio.to_thread(path.read_text, encoding="utf-8"))
                source = str(data["source"])
                pairs = data.get("pairs") or {}
            except Exception:
                unreadable += 1
                continue
            for pk, e in sorted(pairs.items()):
                c = (e or {}).get("confirmed")
                if not c or records.normalize_time(c.get("at")) <= cut:
                    continue
                found.append(
                    {
                        "fact": rt.ledger_pair_fact(source, pk, str(c.get("rel"))),
                        "at": records.normalize_time(c.get("at")),
                    }
                )
        return found, unreadable

    return read


def _now() -> str:
    return datetime.now(UTC).isoformat()


class ShownRelation(BaseModel):
    """画面に出していた関係（鍵ごと）。台帳の今の関係と突き合わせる。"""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    rel: str
    from_: str = Field(alias="from")
    to: str

    def triple(self) -> tuple[str, str, str]:
        return (self.rel, self.from_, self.to)


class ReviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["confirm", "unconfirm", "reject", "restore"]
    keys: list[str] = Field(min_length=1, max_length=MAX_KEYS)
    #: 足すだけの任意の欄。鍵ごとの、画面に出していた関係。無ければ確かめの記録は
    #: ``decided-by-person``・``no-fingerprint``。確認（confirm）で台帳の今の関係と違えば、
    #: その鍵は確認しない
    shown: dict[str, ShownRelation] | None = None
    #: 足すだけの任意の欄。答えの帯が「文に名前を出していなかった」と送る鍵。
    #: その鍵は ``decided-by-person``・``unnamed``（欄 ``shown`` より先に見る）
    unnamed: list[str] | None = None


class AssignBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1)
    rel: str
    subject: Literal["a", "b"]
    lang: Literal["ja", "en"] = "ja"
    shown: ShownRelation | None = None


def _same_relation(shown: ShownRelation, tri: tuple[str, str, str]) -> bool:
    """画面に出していた関係が、台帳の今の関係と同じか。向きの無い関係は、両端を並べ替えてから
    比べる（並べ替えは、台帳が組を置く関数 ``pair_relations._order`` と同じ関係の目録）。"""
    rel, frm, to = tri
    return (shown.rel, *pr._order(shown.rel, shown.from_, shown.to)) == (
        rel,
        *pr._order(rel, frm, to),
    )


def register_knowledge_review_routes(
    app: FastAPI, cfg: Any, *, write_auth: Sequence[Any] = ()
) -> None:
    """確認と関係付けの口を登録する（``register_knowledge_relations_routes`` の後）。"""
    deps = list(write_auth)
    root: Path = cfg.registry_root

    async def _sweep(_client: Any, items: list[record_store.PendingItem]) -> dict[str, str]:
        """起動時の片づけの決まり（契約 §3.3「知識」）。台帳のその組の状態が、確かめの言葉の
        とおり（確かめた時刻も同じ）なら閉じ・違えば消す。台帳が読めなければ書きかけのまま。"""
        def of(kind: str) -> list[record_store.PendingItem]:
            return [it for it in items if it.fact is not None and it.fact.kind == kind]

        pairs = of(records.FACT_LEDGER_PAIR)
        withdraws = [it for it in items if it.verb == records.VERB_WITHDRAW]
        designs = of(records.FACT_DESIGN)
        out = await sweep_ledger_items(root, pairs)
        out.update(await sweep_withdraw_items(root, withdraws))
        # 外した取り込み元の写しの版（取り下げ）は、ストアの旗の姿で決める
        out.update(await record_store.store_state_sweep(_client, designs))
        return out

    if not hasattr(app.state, "record_sweepers"):
        app.state.record_sweepers = {}
    app.state.record_sweepers[records.ENTRY_KNOWLEDGE] = _sweep

    def _current(source: str) -> tuple[str, Path]:
        """写しのデータセット id と source の置き場。無ければ 404・作り直しの途中なら 409。"""
        dataset_id = find_copy_dataset(root, source)
        if dataset_id is None:
            raise HTTPException(404, f"{source} の写しがありません")
        meta = registry.load_meta(root, dataset_id) or {}
        if not copy_is_current(meta):
            raise HTTPException(409, f"{source} の写しは作り直している途中です")
        src = registry.source_dir(root, dataset_id)
        if src is None:
            raise HTTPException(404, f"{source} の写しがありません")
        return dataset_id, src

    def _proposer(source: str, entry: dict, single_user: bool) -> tuple[str, str]:
        """提案した誰が。人が付けた関係は person・取り込み元の行は home・AI の件は ai（model）。"""
        by = entry.get("by")
        if by == "user":
            return record_tickets.confirmer(single_user)
        if by == "origin":
            return (records.AGENT_HOME, source)
        return (records.AGENT_AI, str(entry.get("model") or "unknown-model"))

    async def _declarations(
        client: Any,
        source: str,
        action: str,
        before: dict,
        after: dict,
        changed: list[str],
        shown: dict[str, ShownRelation | None],
        at: str,
        single_user: bool,
        *,
        assigned: bool = False,
        unnamed: frozenset[str] = frozenset(),
    ) -> tuple[list[rt.Declaration], list[str]]:
        """台帳の組の事実への確かめ（①で書く）。返りは ``(宣言, 押した組の鍵)``。"""
        decls: list[rt.Declaration] = []
        pushed: list[str] = []
        proposals: dict[str, list[str]] = {}
        if action == "unconfirm":
            # 取り消す相手の提案は、記録への 1 回の問いでまとめて引く（鍵の数で読みが増えない）
            wanted: list[str] = []
            for key in changed:
                t = pr.confirmed_triple(before, key)
                if t is not None:
                    wanted.append(rt.ledger_pair_fact(source, pair_keys([key])[0], t[0]).id)
            proposals = await record_store.proposal_ids_of_facts(client, wanted)
        for key in changed:
            pk = pair_keys([key])[0]
            if action in ("confirm", "assign"):
                tri = pr.confirmed_triple(after, key)
            elif action == "unconfirm":
                tri = pr.confirmed_triple(before, key)
            elif action == "reject":
                tri = pr.key_triple(before, key)
            else:
                tri = pr.removed_rejection_triple(before, after, key)
            if tri is None:
                continue  # 関係が分からない件は確かめを書かない
            rel = tri[0]
            fact = rt.ledger_pair_fact(source, pk, rel)
            seen = shown.get(key)
            if key in unnamed:
                kind, basis = records.KIND_DECIDED_BY_PERSON, records.BASIS_UNNAMED
            elif seen is not None and _same_relation(seen, tri):
                kind, basis = records.KIND_SEEN_BY_PERSON, ""
            else:
                kind, basis = records.KIND_DECIDED_BY_PERSON, records.BASIS_NO_FINGERPRINT
            pushed.append(pk)
            if action in ("confirm", "assign"):
                entry = (after.get("pairs") or {}).get(pk) or {}
                conf = entry.get("confirmed") or {}
                text = str(entry.get("reason") or entry.get("note") or "")
                decls.append(
                    rt.Declaration(
                        verb=records.VERB_CONFIRM,
                        fact=fact,
                        at=at,
                        says="relation",
                        kind=kind,
                        basis=basis,
                        evidence=tuple(str(c) for c in conf.get("evidence") or []),
                        evidence_text=text,
                        proposer=_proposer(source, entry, single_user),
                    )
                )
            elif action == "unconfirm":
                pids = proposals.get(fact.id, [])
                if not pids:
                    # この PR より前に確認された組（記録に提案が無い）: 前の確かめは作らず、
                    # その組の事実への言葉だけを書く（契約 §4.3）
                    decls.append(
                        rt.Declaration(
                            verb=records.VERB_UNCONFIRM,
                            fact=fact,
                            at=at,
                            on="fact",
                            kind=kind,
                            basis=basis,
                        )
                    )
                for pid in pids:
                    decls.append(
                        rt.Declaration(
                            verb=records.VERB_UNCONFIRM,
                            fact=fact,
                            at=at,
                            proposal_id=pid,
                            kind=kind,
                            basis=basis,
                        )
                    )
            else:
                decls.append(
                    rt.Declaration(
                        verb=records.VERB_DENY if action == "reject" else records.VERB_RESTORE,
                        fact=fact,
                        at=at,
                        on="fact",
                        kind=kind,
                        basis=basis,
                    )
                )
        return decls, pushed

    async def _apply(
        source: str,
        request: Request,
        op: Callable[[dict, kb.KnowledgeCopy], tuple[dict, dict]],
        *,
        action: str,
        shown: dict[str, ShownRelation | None],
        at: str,
        assigned: bool = False,
        unnamed: frozenset[str] = frozenset(),
    ) -> tuple[dict, dict]:
        """握る → 台帳と写しを読む → ``op`` → ①確かめを書きかけで書く → 台帳を保存 → 同期 →
        ③閉じる。返りは ``(結果, 台帳)``。①が失敗したら操作も失敗（台帳は変わらない）。"""
        dataset_id, src = _current(source)
        if busy_kind(app, source) == _KIND:
            raise HTTPException(409, "別の確認の操作が終わってから、もう一度やってください")
        _hold(app, source, _KIND)  # 走っている作業があれば 409
        client = getattr(request.app.state, "client", None)
        single_user = bool(getattr(cfg, "single_user", True))
        try:
            try:
                copy = await asyncio.to_thread(kb.read_copy, src)
            except kb.BundleError as exc:
                raise HTTPException(409, f"写しが読めません: {exc}") from exc
            try:
                ledger = await asyncio.to_thread(pr.load_ledger, root, source)
            except pr.LedgerError as exc:
                raise HTTPException(409, "台帳が読めません") from exc
            if client is None:  # ストアが無い（記録も置く先も無い）
                return await _run(
                    None, None, source, dataset_id, copy, ledger, op, action, shown, at,
                    single_user, assigned, unnamed,
                )  # fmt: skip
            # 台帳を保存する前に、外側へ届くかを確かめる（届かなければ何も変えずに 503）。台帳を先に
            # 保存してからストアを同期する道なので、外せないまま台帳だけ変わる形を作らない
            await outer_marks.require_outer(client)
            async with record_tickets.person(
                request, records.ENTRY_KNOWLEDGE, single_user=single_user
            ) as ticket:
                return await _run(
                    client, ticket, source, dataset_id, copy, ledger, op, action, shown, at,
                    single_user, assigned, unnamed,
                )  # fmt: skip
        finally:
            _release(app, source, _KIND)

    async def _run(
        client: Any,
        ticket: rt.RecordTicket | None,
        source: str,
        dataset_id: str,
        copy: kb.KnowledgeCopy,
        ledger: dict,
        op: Callable[[dict, kb.KnowledgeCopy], tuple[dict, dict]],
        action: str,
        shown: dict[str, ShownRelation | None],
        at: str,
        single_user: bool,
        assigned: bool,
        unnamed: frozenset[str] = frozenset(),
    ) -> tuple[dict, dict]:
        new, result = op(ledger, copy)
        pushed: list[str] = []
        if result["changed"]:
            final = pr.finalize(new, copy, dataset_id=ledger.get("dataset_id") or dataset_id)
            if ticket is not None:
                decls, pushed = await _declarations(
                    client, source, action, ledger, final, result["changed"], shown, at,
                    single_user, assigned=assigned, unnamed=unnamed,
                )  # fmt: skip
                for d in decls:
                    ticket.declare(d)
                try:
                    await record_store.begin(client, ticket)  # ①（失敗したら操作も失敗）
                except Exception as exc:
                    logger.warning("knowledge review: could not write the record", exc_info=True)
                    raise HTTPException(503, "確かめの記録を書けませんでした") from exc
            try:
                await asyncio.to_thread(pr.save_ledger, root, final, at=_now())
            except OSError as exc:
                logger.warning("knowledge review: could not save the ledger", exc_info=True)
                raise HTTPException(500, "台帳を更新できませんでした") from exc
            new = final
        # 14e-1b: 確認済みをストアの正本に合わせる（変わった件を先に・未処理は最大 50 件）。
        # 失敗しても review は通す（台帳の確認は残っている）
        new, store = await sync_ledger(
            app, root, new, copy, dataset_id, focus=pair_keys(result["changed"]), ticket=ticket
        )
        if ticket is not None:
            # 押した組の結び先の線は ``declared``（同期が置くほかの組の線は ``machine-added``）
            keys = set(pushed)
            for pair, line in ticket.resolutions:
                if len(pair.parts) == 3 and pair.parts[0] == source and pair.parts[1] in keys:
                    ticket.mark_declared(line.id)
        result = {**result, "store": store}
        return result, new

    @app.post("/api/knowledge-copies/{source}/relations/review", dependencies=deps)
    async def knowledge_relations_review(
        source: str, body: ReviewBody, request: Request
    ) -> dict[str, Any]:
        """確認・確認を取り消す・「違う」・戻す。本文 ``{action, keys, shown?}``（1〜50 件）。
        返りは ``{changed, skipped, stale, summary}``（鍵が合わない・状態が合わない件は
        ``skipped``。``shown`` が台帳の今の関係と違う確認は、その鍵だけ ``skipped``（理由
        ``changed``）にして ``stale`` に挙げる）。"""
        keys = list(dict.fromkeys(body.keys))
        at = _now()
        shown: dict[str, ShownRelation | None] = dict(body.shown or {})
        stale: list[str] = []

        def op(ledger: dict, _copy: kb.KnowledgeCopy) -> tuple[dict, dict]:
            use = keys
            if body.action == "confirm" and body.shown is not None:
                use = []
                for k in keys:
                    cur = pr.key_triple(ledger, k)
                    s = body.shown.get(k)
                    # 画面に出した関係が、台帳の今の関係と違う確認は通さない（見ていない関係を
                    # 確認済みにしない）。今の関係が無い鍵は、今までの理由（unknown など）に任せる
                    if s is not None and cur is not None and not _same_relation(s, cur):
                        stale.append(k)
                    else:
                        use.append(k)
            if body.action == "confirm":
                new, res = pr.confirm(ledger, use, at=at)
            elif body.action == "unconfirm":
                new, res = pr.unconfirm(ledger, use)
            elif body.action == "reject":
                new, res = pr.reject(ledger, use, at=at)
            else:
                new, res = pr.restore(ledger, use)
            if stale:
                res = {
                    **res,
                    "skipped": [*res["skipped"], *({"key": k, "reason": "changed"} for k in stale)],
                }
            return new, res

        result, ledger = await _apply(
            source, request, op, action=body.action, shown=shown, at=at,
            unnamed=frozenset(body.unnamed or ()),
        )  # fmt: skip
        return {**result, "stale": stale, "summary": pr.summarize(ledger)}

    @app.post("/api/knowledge-copies/{source}/relations/assign", dependencies=deps)
    async def knowledge_relations_assign(source: str, body: AssignBody, request: Request) -> Any:
        """候補に人が関係を付ける。本文 ``{key, rel, subject, lang?, shown?}``。検査に落ちたら
        422 と理由（``{detail: 人が読める文, reason: 記号}``）。組が台帳に無ければ 404。"""
        at = _now()

        def op(ledger: dict, copy: kb.KnowledgeCopy) -> tuple[dict, dict]:
            return pr.assign(ledger, copy.terms, body.key, body.rel, body.subject, at=at)

        result, ledger = await _apply(
            source, request, op, action="assign", shown={body.key: body.shown}, at=at,
            assigned=True,
        )  # fmt: skip
        if result["skipped"]:
            reason = result["skipped"][0]["reason"]
            if reason == "unknown":
                raise HTTPException(404, _REASONS[body.lang]["unknown"])
            msgs = _REASONS[body.lang]
            return JSONResponse(
                status_code=400 if reason == "retired" else 422,
                content={"detail": msgs.get(reason, reason), "reason": reason},
            )
        return {**result, "summary": pr.summarize(ledger)}
