"""台帳の「確認済み」の関係を、ストアの正本に置く（PR 14e-1b・``pair-relations.md`` §7）。

人が確認した関係（:func:`asterism.pair_relations.confirm`）は、台帳に書くだけでは MCP・チャットの
答えにならない。ここは、台帳の ``confirmed`` の全件を「あるべき状態」として、ストアを合わせる。

* :func:`plan` — 純関数。台帳・写し・ストアの今（用語・線）から、置く・外す・作る用語を決める
* :func:`apply` — 決めたことをストアに書く（外す → 語を作る → 置く → 要らなくなった語を外す）
* :func:`record` — 結果を台帳に写す（件の ``store``・``stored_terms``）
* :func:`sync` — 上の 3 つ＋ストアの読み取りを 1 つにした入口（api が呼ぶ）

決まり（契約 ``pr14e1b-contract.md`` §1）:

* 語の slug は写しの語の id から機械的に（``t-<12 桁>`` → ``kt_<12 桁>``）。同じ名前・同じ種別の
  用語が既にあれば乗り（既存の用語は書き換えない）、対応は台帳の ``stored_terms`` に固定する。
* 線の来歴の ``batch`` は ``knowledge:<取り込み元>``。外すのは「どの台帳も確認していない
  ``knowledge:`` の線」だけ（話・人が置いた線・ほかの取り込み元が確認している線は外さない）。
* 何度流しても同じ（``assert_alignment`` の冪等・用語は在れば作らない）。失敗した件は ``store`` に
  理由を残し、ほかの件は進める（台帳の確認は消さない）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from asterism import knowledge_sources as ks
from asterism import pair_relations as pr
from asterism import record_ticket as _rt
from asterism import shared_vocab as sv
from asterism import substrate
from asterism.crosswalk import XW
from asterism.crosswalk_runtime import (
    BATCH_MAX,
    REASON_MAX,
    ROLES,
    assert_alignment,
    canonical_ends,
    remove_alignment,
)
from asterism.knowledge_bundle import KN_NS, KnowledgeCopy
from asterism.outer_mirror import OuterWithdrawError
from asterism.themes import ThemeError, _match_existing, load_themes_file, relation_predicate

logger = logging.getLogger(__name__)

__all__ = [
    "BATCH_PREFIX",
    "MAX_PUTS",
    "MAX_TRIES",
    "REASONS",
    "Holders",
    "Plan",
    "Report",
    "apply",
    "batch_name",
    "holders_of_others",
    "is_stage_slug",
    "plan",
    "record",
    "slug_for",
    "sync",
]

BATCH_PREFIX = "knowledge:"
#: 1 回で置く件数の上限（残りは次の回の「追い付き」）。
MAX_PUTS = 50
#: ``store.reason`` の記号（置けなかった理由）。
REASONS = ("role_mismatch", "kind_mismatch", "cycle", "self", "error")
DEFAULT_REASON = "取り込み元の知見から、人が確認した関係"

_TERM_ID = re.compile(r"^t-([0-9a-f]{12})\Z")
_STAGE_SLUG = re.compile(r"^kt_[0-9a-f]{12}\Z")
#: 確認が変わらないまま ``error`` で落ち続けた件を、試すのをやめる回数
MAX_TRIES = 3
_DRAFTED_BY = {"ai": "ai", "user": "human", "origin": "machine"}

#: 線の鍵 ``(source IRI, 述語の名前, target IRI)``（向きの無い関係は :func:`canonical_ends` の順）
Line = tuple[str, str, str]


def batch_name(source: str) -> str:
    """``knowledge:<取り込み元>``。100 字（``BATCH_MAX``）を超えたら切り詰めてハッシュを付ける。"""
    full = f"{BATCH_PREFIX}{source}"
    if len(full) <= BATCH_MAX and not any(ord(c) < 32 for c in full):
        return full
    digest = hashlib.sha1(source.encode("utf-8", "surrogatepass")).hexdigest()[:12]
    head = "".join(c for c in source if ord(c) >= 32)[: BATCH_MAX - len(BATCH_PREFIX) - 13]
    return f"{BATCH_PREFIX}{head}-{digest}"


def slug_for(term_id: str) -> str:
    """写しの語の id → 用語の slug。``t-<12 桁>`` → ``kt_<12 桁>``（それ以外の id は sha1）。"""
    m = _TERM_ID.match(term_id)
    return "kt_" + (m.group(1) if m else hashlib.sha1(term_id.encode("utf-8")).hexdigest()[:12])


def is_stage_slug(slug: str) -> bool:
    """この段が作る語の slug の形（``kt_`` ＋ 12 桁）か。どの取り込み元が作ったかには依らない。"""
    return bool(_STAGE_SLUG.match(slug or ""))


def _line_str(line: Line) -> str:
    return "|".join(line)


def _line_of(text: Any) -> Line | None:
    parts = str(text or "").split("|")
    return (parts[0], parts[1], parts[2]) if len(parts) == 3 and all(parts) else None


# ---- 計画 ---------------------------------------------------------------------------------------


@dataclass
class Holders:
    """ほかの取り込み元の台帳が持っているもの。``complete`` が False（読めない台帳がある）なら、
    ほかの取り込み元の線かもしれない物は外さない。"""

    lines: set[Line] = field(default_factory=set)
    terms: set[str] = field(default_factory=set)
    complete: bool = True


@dataclass
class Put:
    key: str
    source: str
    target: str
    relation: str
    drafted_by: str
    at: str
    reason: str
    evidence: list[str]
    batch: str

    @property
    def line(self) -> Line:
        return (self.source, self.relation, self.target)


@dataclass
class Mint:
    id: str
    slug: str
    kind: str
    label: str
    aliases: list[str]
    role: str | None
    at: str


@dataclass
class Plan:
    source: str
    batch: str
    mints: list[Mint] = field(default_factory=list)
    puts: list[Put] = field(default_factory=list)
    #: 既にストアにある（置き直さない）件 ``key → 線``
    kept: dict[str, Line] = field(default_factory=dict)
    #: 決めた時点で置けない件 ``key → 理由の記号``
    failed: dict[str, str] = field(default_factory=dict)
    #: 前の結果のまま変えない件 ``key → store``
    unchanged: dict[str, dict] = field(default_factory=dict)
    drops: list[Line] = field(default_factory=list)
    #: 台帳に残す語の対応（``stored_terms``）
    mapping: dict[str, dict] = field(default_factory=dict)
    #: この回に回せなかった件数（上限を超えた）
    remaining: int = 0
    #: 確認が外れた件（``store`` を消す）
    cleared: list[str] = field(default_factory=list)
    #: 回した件の確認の時刻 ``key → confirmed.at``（``store.of``。確認が変わったかの見分け）
    of: dict[str, str] = field(default_factory=dict)
    #: 今の確認で、ストアにあるべき線（置けた件・既にある件）
    wanted: set[Line] = field(default_factory=set)
    #: 前に ``error`` で落ちた回数（確認が変わっていなければ引き継ぐ）``key → n``
    tries: dict[str, int] = field(default_factory=dict)
    #: ストアにあるこの段の語（``kt_…``）と、この回に作る語。要らなければ外す候補
    stage_slugs: set[str] = field(default_factory=set)
    #: ほかの取り込み元・話が使っている語（外さない）
    protected: set[str] = field(default_factory=set)
    #: この回に試した件数
    attempted: int = 0
    at: str = ""
    #: 回した件の関係の名前 ``key → rel``（台帳の組の事実の鍵に使う）
    rels: dict[str, str] = field(default_factory=dict)


@dataclass
class Report:
    placed: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    failed: list[dict] = field(default_factory=list)
    minted: list[str] = field(default_factory=list)
    used: list[str] = field(default_factory=list)
    removed_terms: list[str] = field(default_factory=list)
    remaining: int = 0
    attempted: int = 0
    #: 件ごとの ``store``（台帳に写す）
    store: dict[str, dict] = field(default_factory=dict)
    cleared: list[str] = field(default_factory=list)
    mapping: dict[str, dict] = field(default_factory=dict)

    def summary(self) -> dict:
        """口の返りに載せる形 ``{placed, removed, failed: [{key, reason}]}``。"""
        return {
            "placed": len(self.placed),
            "removed": len(self.removed),
            "failed": [dict(f) for f in self.failed],
        }


def _stored_terms(ledger: Mapping[str, Any]) -> dict[str, dict]:
    raw = ledger.get("stored_terms")
    out: dict[str, dict] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if isinstance(v, dict) and isinstance(v.get("slug"), str) and v["slug"]:
                out[str(k)] = {"slug": v["slug"], "minted": is_stage_slug(v["slug"])}
    return out


def plan(
    ledger: Mapping[str, Any],
    copy: KnowledgeCopy,
    *,
    existing_terms: Iterable[sv.SharedTerm],
    other_holders: Holders,
    lines: Mapping[Line, str | None] | None = None,
    claim_iris: Iterable[str] | None = None,
    focus: Iterable[str] = (),
    limit: int = MAX_PUTS,
    now: str | None = None,
) -> Plan:
    """台帳の確認済みの全件に対する、ストアの「あるべき状態」との差を決める（純関数）。

    ``lines`` はストアの今の線 ``{線の鍵: batch}``（無ければ「無い」として扱う）。``claim_iris`` は
    公開中の写しに在る知見の IRI（``None`` なら外さない）。``focus`` の鍵を先に回し、回すのは
    1 回に ``limit`` 件まで（超えた分は ``remaining``）。"""
    source = str(ledger.get("source") or "")
    out = Plan(source=source, batch=batch_name(source), at=now or datetime.now(UTC).isoformat())
    lines = lines or {}
    existing = list(existing_terms)
    by_slug = {t.slug: t for t in existing}
    terms = {str(t["id"]): t for t in copy.terms if "id" in t}
    claim_iri = {str(c["id"]): str(c["iri"]) for c in copy.claims if "id" in c and c.get("iri")}
    present = None if claim_iris is None else set(claim_iris)
    mapping = _stored_terms(ledger)
    minting: dict[str, Mint] = {}
    pairs = ledger.get("pairs") or {}
    focus_set = set(focus)

    def resolve(tid: str, at: str) -> tuple[str, str] | None:
        """語の id → ``(slug, kind)``。決められなければ ``None``。"""
        t = terms.get(tid)
        cur = mapping.get(tid)
        if cur is not None:
            slug = cur["slug"]
            have = by_slug.get(slug)
            if have is not None:
                return slug, have.kind
            if t is None:
                return None
            if is_stage_slug(slug):  # この段の語が外された: もう一度作る
                minting.setdefault(slug, _mint(tid, slug, t, at))
                return slug, "property" if t.get("kind") == "property" else "class"
            del mapping[tid]  # 乗っていた既存の語が無くなった: 決め直す
        if t is None:
            return None
        kind = "property" if t.get("kind") == "property" else "class"
        name = str(t.get("name") or "")
        hit = _match_existing(name, "", [str(a) for a in t.get("aliases") or []], kind, existing)
        if hit is not None:
            mapping[tid] = {"slug": hit[0].slug, "minted": is_stage_slug(hit[0].slug)}
            return hit[0].slug, kind
        slug = slug_for(tid)
        mapping[tid] = {"slug": slug, "minted": True}
        if slug not in by_slug:
            minting.setdefault(slug, _mint(tid, slug, t, at))
        return slug, kind

    todo: list[str] = []
    rank: dict[str, int] = {}
    for key in sorted(pairs):
        e = pairs[key]
        c = e.get("confirmed") if isinstance(e, dict) else None
        if not c:
            if isinstance(e, dict) and e.get("store") is not None:
                out.cleared.append(key)
            continue
        st = e.get("store") if isinstance(e.get("store"), dict) else None
        if st and st.get("of") == c.get("at"):
            line = _line_of(st.get("line"))
            if st.get("ok") and line is not None and line in lines:
                out.kept[key] = line
                out.wanted.add(line)
                out.unchanged[key] = dict(st)
                continue
            if not st.get("ok") and st.get("reason") != "error":
                out.unchanged[key] = dict(st)  # 同じ確認の断りは、確認が変わるまで置き直さない
                continue
            if not st.get("ok"):  # error: 3 回落ちたら確認が変わるまで試さない
                n = int(st.get("tries") or 1)
                out.tries[key] = n
                if n >= MAX_TRIES:
                    out.unchanged[key] = dict(st)
                    continue
        # 回す順: まだ試していない件 → 確認が変わった件 → 前に error だった件
        rank[key] = 0 if st is None else (1 if st.get("of") != c.get("at") else 2)
        todo.append(key)
    todo.sort(key=lambda k: (k not in focus_set, rank[k], k))
    out.remaining = max(0, len(todo) - max(0, limit))
    out.attempted = min(len(todo), max(0, limit))
    for key in todo[: max(0, limit)]:
        e = pairs[key]
        c = e["confirmed"]
        frm, to, rel = str(c.get("from")), str(c.get("to")), str(c.get("rel"))
        at = str(c.get("at") or out.at)
        out.of[key] = c.get("at")
        out.rels[key] = rel
        a, b = resolve(frm, at), resolve(to, at)
        if a is None or b is None:
            out.failed[key] = "error"
            continue
        try:
            pred = relation_predicate(rel, a[1], b[1])
        except ThemeError:
            out.failed[key] = "kind_mismatch"
            continue
        s, t = canonical_ends(pred, sv.term_iri(a[0]), sv.term_iri(b[0]))
        line = (s, pred, t)
        if line in lines:  # 既にある（自分でも・話・ほかの取り込み元でも）。置き直さない
            out.kept[key] = line
            out.wanted.add(line)
            out.unchanged[key] = {"ok": True, "at": out.at, "of": at, "line": _line_str(line)}
            continue
        wanted_claims = [claim_iri[str(i)] for i in c.get("evidence") or [] if str(i) in claim_iri]
        if present is not None:
            wanted_claims = [i for i in wanted_claims if i in present]
        reason = " ".join(str(e.get("reason") or "").split())[:REASON_MAX] or DEFAULT_REASON
        out.puts.append(
            Put(
                key=key,
                source=s,
                target=t,
                relation=pred,
                drafted_by=_DRAFTED_BY.get(str(e.get("by")), "human"),
                at=at,
                reason=reason,
                evidence=wanted_claims,
                batch=out.batch,
            )
        )
    out.mints = [minting[k] for k in sorted(minting)]
    # 台帳に残す対応: 確認済みの件が使う語だけ
    used_ids = {
        str(x)
        for e in pairs.values()
        if isinstance(e, dict) and e.get("confirmed")
        for x in (e["confirmed"].get("from"), e["confirmed"].get("to"))
    }
    out.mapping = {k: v for k, v in mapping.items() if k in used_ids}
    out.stage_slugs = {t.slug for t in existing if is_stage_slug(t.slug)} | set(minting)
    out.protected = set(other_holders.terms)
    # 外す線: ``knowledge:`` の線のうち、どの台帳も確認していないもの
    keep = set(out.wanted) | {p.line for p in out.puts} | other_holders.lines
    # 回せなかった件（上限の外）の線は、前の結果にある物を残す
    for key in todo[max(0, limit) :]:
        st = (pairs[key].get("store") or {}) if isinstance(pairs[key], dict) else {}
        line = _line_of(st.get("line")) if st.get("ok") else None
        if line is not None:
            keep.add(line)
            out.wanted.add(line)
    for line, batch in sorted(lines.items()):
        if line in keep or not isinstance(batch, str) or not batch.startswith(BATCH_PREFIX):
            continue
        if batch == out.batch or other_holders.complete:
            out.drops.append(line)
    return out


def _mint(tid: str, slug: str, t: Mapping[str, Any], at: str) -> Mint:
    kind = "property" if t.get("kind") == "property" else "class"
    role = t.get("role") if kind == "class" and t.get("role") in ROLES else None
    return Mint(
        id=tid,
        slug=slug,
        kind=kind,
        label=str(t.get("name") or slug),
        aliases=[str(a) for a in t.get("aliases") or []],
        role=role,
        at=at,
    )


# ---- 書く ---------------------------------------------------------------------------------------


def _reason_of(exc: ValueError) -> str:
    msg = str(exc)
    if msg == "cycle":
        return "cycle"
    if msg.startswith("kind mismatch"):
        return "kind_mismatch"
    if msg.startswith("role mismatch"):
        return "role_mismatch"
    if msg == "self relation":
        return "self"
    return "error"


async def apply(
    client: Any,
    root: Path | str,
    plan: Plan,
    *,
    source: str,
    claim_graph: str | None = None,
    verify_claims: bool = True,
    ticket: _rt.RecordTicket,
) -> Report:
    """計画をストアに書く。外す → 語を作る → 置く → 要らなくなったこの段の語（``kt_…``）を外す →
    線が変わったら ``recompute_wired``。1 件の失敗は ``Report.failed`` に入れて続ける（何度流しても
    同じ・次の回でやり直せる）。根拠の知見は、置く件の分だけを 1 回で確かめ、公開中の写しに無い物は
    外す（``verify_claims``）。

    ``ticket`` (必須) — 記録の札（機械の札）。置いた・外した事実を知らせる。置けないと断った組は
    台帳の組の事実に「断られた」を、置いた・既にある組には結び先の線を知らせる。"""
    ticket = _rt.require_ticket(ticket, "confirmed_store.apply")
    rep = Report(remaining=plan.remaining, attempted=plan.attempted, cleared=list(plan.cleared))
    at = plan.at
    wanted = set(plan.wanted)

    for line in plan.drops:
        try:
            await remove_alignment(client, line[0], line[2], line[1], ticket=ticket)
            rep.removed.append(_line_str(line))
        except OuterWithdrawError:
            raise  # 外側から外せなかった: 握らず上げる（503）
        except Exception:
            logger.warning("confirmed_store: could not remove a line", exc_info=True)

    bad_terms: set[str] = set()
    for m in plan.mints:
        try:
            await sv.mint_term(
                client,
                root,
                slug=m.slug,
                kind=m.kind,
                label=m.label,
                cqs=[],
                at=m.at,
                aliases=m.aliases,
                theme_id=f"knowledge:{source}",
                role=m.role,
                role_by="machine" if m.role else None,
                ticket=ticket,
            )
            rep.minted.append(m.slug)
        except sv.TermExists:
            pass
        except OuterWithdrawError:
            raise  # 外側から外せなかった: 握らず上げる（503）
        except Exception:
            logger.warning("confirmed_store: could not mint a term", exc_info=True)
            bad_terms.add(m.slug)

    if verify_claims:
        wanted_claims = {i for p in plan.puts for i in p.evidence}
        if wanted_claims:
            try:
                present = await present_claims(client, wanted_claims, claim_graph)
                for p in plan.puts:
                    p.evidence = [i for i in p.evidence if i in present]
            except Exception:
                logger.warning("confirmed_store: could not check the claims", exc_info=True)
                for p in plan.puts:
                    p.evidence = []

    failed: dict[str, str] = dict(plan.failed)
    for p in plan.puts:
        ends = {sv.slug_of(p.source), sv.slug_of(p.target)}
        if ends & bad_terms:
            failed[p.key] = "error"
            continue
        try:
            await assert_alignment(
                client,
                p.source,
                p.target,
                p.relation,
                at=p.at,
                drafted_by=p.drafted_by,
                batch=p.batch,
                reason=p.reason,
                evidence=p.evidence,
                ticket=ticket,
            )
            rep.placed.append(p.key)
            _note_resolution(ticket, plan, source, p.key, p.line)
            wanted.add(p.line)
            rep.store[p.key] = {
                "ok": True, "at": at, "of": p.at, "line": _line_str(p.line)
            }
        except ValueError as exc:
            failed[p.key] = _reason_of(exc)
        except OuterWithdrawError:
            raise  # 外側から外せなかった: 握らず上げる（503）
        except Exception:
            logger.warning("confirmed_store: could not place a line", exc_info=True)
            failed[p.key] = "error"

    for key, line in plan.kept.items():
        _note_resolution(ticket, plan, source, key, line)
    for key, st in plan.unchanged.items():
        rep.store.setdefault(key, st)
    for key, reason in failed.items():
        if reason != "error" and key in plan.rels:
            # 置けないと断った（輪・種類・役割・自分自身）。台帳の組の事実に「断られた」を知らせる
            ticket.note_refused(_rt.ledger_pair_fact(source, key, plan.rels[key]), reason)
        st = {"ok": False, "reason": reason, "at": at, "of": plan.of.get(key)}
        if reason == "error":
            st["tries"] = plan.tries.get(key, 0) + 1  # 確認が変わらないまま落ちた回数
        rep.store[key] = st
        rep.failed.append({"key": key, "reason": reason})

    # 要らなくなったこの段の語（slug が ``kt_…``）を外す。外す条件は「どの台帳の置けた件も使わず、
    # 話にも使われず、ストアで線が 1 本も触れていない」（線が触れていれば remove_term が断る）
    used_slugs = {s for ln in wanted for s in (sv.slug_of(ln[0]), sv.slug_of(ln[2])) if s}
    for slug in sorted(plan.stage_slugs - used_slugs - plan.protected - bad_terms):
        try:
            await sv.remove_term(client, root, slug, ticket=ticket)
            rep.removed_terms.append(slug)
        except sv.TermNotFound:
            pass
        except sv.TermHasLines:
            pass
        except OuterWithdrawError:
            raise  # 外側から外せなかった: 握らず上げる（503）
        except Exception:
            logger.warning("confirmed_store: could not remove a term", exc_info=True)
    if rep.placed or rep.removed:
        try:  # 線が変わった回は最後に数え直す（話の確定・取り消しと同じ）
            await sv.recompute_wired(client, root)
        except Exception:
            logger.warning("confirmed_store: could not recompute the counts", exc_info=True)
    mapping = {k: dict(v) for k, v in plan.mapping.items()}
    rep.used = sorted({v["slug"] for v in mapping.values() if not v["minted"]} & used_slugs)
    rep.mapping = mapping
    return rep


def _note_resolution(
    ticket: _rt.RecordTicket, plan: Plan, source: str, key: str, line: Line
) -> None:
    """台帳の組の結び先の線を札に知らせる（結び先が変わったときだけ書く判定は写しがする）。"""
    rel = plan.rels.get(key)
    if rel is None:
        return
    ticket.note_resolution(
        _rt.ledger_pair_fact(source, key, rel), _rt.line_fact(line[0], line[1], line[2])
    )


# ---- 台帳へ写す ---------------------------------------------------------------------------------


def record(ledger: Mapping[str, Any], report: Report) -> dict:
    """結果を台帳に写した新しい台帳を返す（入力は変えない）。件の ``store``（確認が外れた件は
    消す）と ``stored_terms``。"""
    import copy as _copy

    out = _copy.deepcopy(dict(ledger))
    pairs = out.get("pairs") or {}
    for key, st in report.store.items():
        if key in pairs and pairs[key].get("confirmed"):
            pairs[key]["store"] = st
    for key in report.cleared:
        if key in pairs:
            pairs[key].pop("store", None)
    if report.mapping or out.get("stored_terms"):
        out["stored_terms"] = report.mapping
    return out


# ---- ストアの読み取り・ほかの台帳 ---------------------------------------------------------------


async def read_lines(client: Any) -> dict[Line, str | None]:
    """alignment graph の全部の線 ``{(source, 述語の名前, target): batch}``（1 回の問い合わせ）。"""
    res = await client.sparql_select(
        f"SELECT ?s ?r ?t ?b WHERE {{ GRAPH <{substrate.ALIGNMENT_GRAPH}> {{ "
        f"?a a <{XW}Alignment> ; <{XW}alignSource> ?s ; <{XW}alignTarget> ?t ; "
        f"<{XW}alignRelation> ?r . OPTIONAL {{ ?a <{XW}batch> ?b }} }} }}"
    )
    rows = (res.get("results") or {}).get("bindings", []) if isinstance(res, dict) else []
    out: dict[Line, str | None] = {}
    for b in rows:
        s, r, t = (b.get(k, {}).get("value") for k in ("s", "r", "t"))
        if s and r and t:
            out[(s, r, t)] = (b.get("b") or {}).get("value")
    return out


async def present_claims(client: Any, iris: Iterable[str], graph: str | None) -> set[str]:
    """公開中の写しの graph に ``kn:Claim`` として在る IRI（1 回の問い合わせ）。
    graph が分からなければ全 graph から探す。"""
    wanted = sorted({i for i in iris if re.fullmatch(r'https?://[^\s<>"{}|\\^`]+', i)})
    if not wanted:
        return set()
    values = " ".join(f"<{i}>" for i in wanted)
    inner = f"?c a <{KN_NS}Claim>"
    where = f"GRAPH <{graph}> {{ {inner} }}" if graph else f"GRAPH ?g {{ {inner} }}"
    res = await client.sparql_select(
        f"SELECT DISTINCT ?c WHERE {{ VALUES ?c {{ {values} }} {where} }}"
    )
    rows = (res.get("results") or {}).get("bindings", []) if isinstance(res, dict) else []
    return {b["c"]["value"] for b in rows if "c" in b}


def holders_of_others(root: Path | str, source: str) -> Holders:
    """ほかの取り込み元の台帳が置いている線と使っている用語（台帳のファイルだけを読む）。"""
    out = Holders()
    folder = Path(root) / "vocab-shared" / "knowledge"
    mine = pr.ledger_path(root, source)
    if not folder.is_dir():
        return out
    for path in sorted(folder.glob("*.json")):
        if path == mine:
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            out.complete = False
            continue
        if not isinstance(data, dict) or not isinstance(data.get("pairs"), dict):
            continue
        for e in data["pairs"].values():
            if not isinstance(e, dict) or not e.get("confirmed"):
                continue
            st = e.get("store")
            line = _line_of(st.get("line")) if isinstance(st, dict) and st.get("ok") else None
            if line is not None:
                out.lines.add(line)
    # 外さない語: ほかの取り込み元が置いた線の端（台帳の対応が残っているだけでは守らない）と、
    # 話が使っている・作った語
    for ln in out.lines:
        out.terms.update(x for x in (sv.slug_of(ln[0]), sv.slug_of(ln[2])) if x)
    for theme in (load_themes_file(root) or {}).get("themes", []):
        for k in ("uses", "minted"):
            out.terms.update(str(x) for x in theme.get(k) or [] if isinstance(x, str))
    return out


async def sync(
    client: Any,
    root: Path | str,
    ledger: Mapping[str, Any],
    copy: KnowledgeCopy,
    *,
    claim_graph: str | None = None,
    focus: Iterable[str] = (),
    limit: int = MAX_PUTS,
    now: str | None = None,
    title: str | None = None,
    save: Callable[[dict], Any] | None = None,
    ticket: _rt.RecordTicket,
) -> tuple[dict, Report]:
    """ほかの台帳を読む → :func:`plan` → :func:`apply`（置く・外す）→ :func:`record` →
    ``save``（自分の台帳の保存）→ ``knowledge_sources.json`` の作り直し。
    返りは ``(新しい台帳, 結果)``。
    呼び手は、これ全部を 1 つの排他の中で呼ぶ（保存が終わるまで別の取り込み元の同期を挟ませない。
    挟むと、置いたばかりの線を「どの台帳も確認していない線」と見て外される）。``save`` が無ければ
    台帳は保存しない（呼び手が保存する）。"""
    source = str(ledger.get("source") or "")
    holders = holders_of_others(root, source)
    existing = await sv._read_terms(client)
    lines = await read_lines(client)
    p = plan(
        ledger,
        copy,
        existing_terms=existing,
        other_holders=holders,
        lines=lines,
        focus=focus,
        limit=limit,
        now=now,
    )
    rep = await apply(client, root, p, source=source, claim_graph=claim_graph, ticket=ticket)
    new = record(ledger, rep)
    if save is not None:
        res = save(new)
        if hasattr(res, "__await__"):
            await res
    try:  # 置けた件から、この取り込み元の知識の問いを作り直す（落ちても置いた結果は残す）
        ks.update_source(
            root, source, new, copy, mapping=rep.mapping, title=title, now=p.at
        )
    except Exception:
        logger.warning("confirmed_store: could not rebuild the knowledge questions", exc_info=True)
    return new, rep
