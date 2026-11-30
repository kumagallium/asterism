"""記録の形（事実・提案・確かめ）の語彙・ID・状態の畳み方。

ADR ``docs/architecture/proposal-confirmation-model.md`` §5。内側のストアのグラフ
:data:`RECORDS_GRAPH` に置く記録の、名前と決まりを 1 か所に持つ。

* 語彙の定数（グラフ・名前空間・物の型・欄・値）
* ID の関数 — 同じ入力から同じ ID。部品を「長さ:値」の形で並べた UTF-8 の SHA-256 の先頭 32 桁
* 指紋の関数
* 状態の畳み方 :func:`fold` — 確かめの並びと提案・前提を受けて、確認済み・違う・有効・
  答える範囲・外側に置く物を返す純粋な関数

**ストアへの書き込みはここに無い**（記録を書くのは後の段）。語彙は足すだけで広げる
（欄や値を足しても、前の記録を書き換えない）。「決めておく名前」は、書くのが後の段の物。
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

# ---------------------------------------------------------------------------
# 語彙

_BASE: Final[str] = "https://kumagallium.github.io/asterism/"

#: 記録を置くグラフ（内側だけ。読み範囲の一覧に入れない）。
RECORDS_GRAPH: Final[str] = _BASE + "graph/records"
#: 語彙の名前空間（``rec:``）。
REC_NS: Final[str] = _BASE + "record/ontology#"
#: 物の IRI の土台。``<土台><種類>/<ID>``。
RESOURCE_BASE: Final[str] = _BASE + "record/resource/"

# 物の型（``rec:`` の名前）
CLASS_BATCH: Final[str] = "Batch"
CLASS_PROPOSAL: Final[str] = "Proposal"
CLASS_CONFIRMATION: Final[str] = "Confirmation"
CLASS_INQUIRY: Final[str] = "Inquiry"
CLASS_FACT: Final[str] = "Fact"
CLASS_AGENT: Final[str] = "Agent"
CLASSES: Final[tuple[str, ...]] = (
    CLASS_BATCH,
    CLASS_PROPOSAL,
    CLASS_CONFIRMATION,
    CLASS_INQUIRY,
    CLASS_FACT,
    CLASS_AGENT,
)

# 物の IRI の種類（``<RESOURCE_BASE><種類>/<ID>``）
RESOURCE_BATCH: Final[str] = "batch"
RESOURCE_PROPOSAL: Final[str] = "proposal"
RESOURCE_CONFIRMATION: Final[str] = "confirmation"
RESOURCE_INQUIRY: Final[str] = "inquiry"
RESOURCE_FACT: Final[str] = "fact"
RESOURCE_AGENT: Final[str] = "agent"
RESOURCE_KINDS: Final[tuple[str, ...]] = (
    RESOURCE_BATCH,
    RESOURCE_PROPOSAL,
    RESOURCE_CONFIRMATION,
    RESOURCE_INQUIRY,
    RESOURCE_FACT,
    RESOURCE_AGENT,
)

# 欄（``rec:`` の名前）。型ごとに、今決まっている欄と、決めておく名前（書くのは後の段）。
PROPS_BATCH: Final[tuple[str, ...]] = ("entry", "batchKey", "sender")
PROPS_BATCH_RESERVED: Final[tuple[str, ...]] = ("readWith",)  # P2
PROPS_PROPOSAL: Final[tuple[str, ...]] = (
    "says",
    "fact",
    "evidence",
    "evidenceText",
    "evidenceMixed",
    "by",
    "batch",
    "consequence",
    "replaces",
    "presupposes",
)
PROPS_CONFIRMATION: Final[tuple[str, ...]] = (
    "verb",
    "of",
    "aboutFact",
    "aboutBatch",
    "kind",
    "breakdown",
    "by",
    "confirmedAt",
    "placedAt",
    "fingerprint",
    "state",
    "outcome",
    "count",
)
PROPS_CONFIRMATION_RESERVED: Final[tuple[str, ...]] = (
    "rule",  # P2
    "ruleApprovedBy",  # P2
    "homeItem",  # P3
    "notChosen",  # P2
)
PROPS_INQUIRY: Final[tuple[str, ...]] = ("asked", "outcome", "by", "batch")  # 書くのは P4
PROPS_FACT: Final[tuple[str, ...]] = (
    "factKind",
    "factKey",
    "source",
    "relation",
    "target",
    "term",
    "dataset",
    "version",
    "question",
)
PROPS_AGENT: Final[tuple[str, ...]] = ("agentKind", "agentName", "selfReported")
#: 時刻の欄には W3C PROV の ``prov:startedAtTime``・``prov:generatedAtTime`` を使う。

# ``rec:entry`` の値（入口）
ENTRY_TABLE: Final[str] = "table"
ENTRY_KNOWLEDGE: Final[str] = "knowledge"
ENTRY_CHAT: Final[str] = "chat"
ENTRY_PAPER: Final[str] = "paper"
ENTRY_MANUAL_LINE: Final[str] = "manual-line"
ENTRY_CONSULT: Final[str] = "consult"
ENTRY_SUGGESTED_LINES: Final[str] = "suggested-lines"
ENTRY_PUBLISH_APPLY: Final[str] = "publish-apply"
ENTRY_WATCH: Final[str] = "watch"
ENTRY_OUTSIDE: Final[str] = "outside"
ENTRY_MIGRATION: Final[str] = "migration"
ENTRY_UNKNOWN: Final[str] = "unknown"
ENTRIES: Final[frozenset[str]] = frozenset(
    {
        ENTRY_TABLE,
        ENTRY_KNOWLEDGE,
        ENTRY_CHAT,
        ENTRY_PAPER,
        ENTRY_MANUAL_LINE,
        ENTRY_CONSULT,
        ENTRY_SUGGESTED_LINES,
        ENTRY_PUBLISH_APPLY,
        ENTRY_WATCH,
        ENTRY_OUTSIDE,
        ENTRY_MIGRATION,
        ENTRY_UNKNOWN,
    }
)

# ``rec:verb`` の値（言葉）
VERB_CONFIRM: Final[str] = "confirm"
VERB_UNCONFIRM: Final[str] = "unconfirm"
VERB_DENY: Final[str] = "deny"
VERB_RESTORE: Final[str] = "restore"
VERB_RETRACT: Final[str] = "retract"
VERB_REINSTATE: Final[str] = "reinstate"
VERB_WITHDRAW: Final[str] = "withdraw"
VERB_CHOOSE: Final[str] = "choose"  # 決めておく名前（P2・競合を選ぶ）
VERBS: Final[frozenset[str]] = frozenset(
    {
        VERB_CONFIRM,
        VERB_UNCONFIRM,
        VERB_DENY,
        VERB_RESTORE,
        VERB_RETRACT,
        VERB_REINSTATE,
        VERB_WITHDRAW,
    }
)
VERBS_RESERVED: Final[frozenset[str]] = frozenset({VERB_CHOOSE})
#: 相手が提案の言葉／事実の言葉／まとまりの言葉。
VERBS_ON_PROPOSAL: Final[frozenset[str]] = frozenset({VERB_CONFIRM, VERB_UNCONFIRM})
VERBS_ON_FACT: Final[frozenset[str]] = frozenset(
    {VERB_DENY, VERB_RESTORE, VERB_RETRACT, VERB_REINSTATE}
)
VERBS_ON_BATCH: Final[frozenset[str]] = frozenset({VERB_WITHDRAW})

# ``rec:kind`` の値（確かめの種類）
KIND_SEEN_BY_PERSON: Final[str] = "seen-by-person"
KIND_PASSED_BY_RULE: Final[str] = "passed-by-rule"  # P2 から
KIND_FROM_HOME: Final[str] = "from-home"  # P3 から
KIND_PRE_MODEL: Final[str] = "pre-model"
KIND_ADDED_BY_MACHINE: Final[str] = "added-by-machine"
KINDS: Final[frozenset[str]] = frozenset(
    {
        KIND_SEEN_BY_PERSON,
        KIND_PASSED_BY_RULE,
        KIND_FROM_HOME,
        KIND_PRE_MODEL,
        KIND_ADDED_BY_MACHINE,
    }
)

# ``rec:breakdown`` の値（種類が ``pre-model`` のときの内訳）
BREAKDOWNS: Final[frozenset[str]] = frozenset(
    {
        "person-confirmed",
        "prerequisite",
        "design-confirmed-rows",
        "no-person",
        "bundled-sample",
        "unknown",
    }
)

# ``rec:state``
STATE_PENDING: Final[str] = "pending"
STATE_SETTLED: Final[str] = "settled"
STATES: Final[frozenset[str]] = frozenset({STATE_PENDING, STATE_SETTLED})

# ``rec:factKind`` の値。後ろの 4 つは決めておく名前（書くのは後の段）。
FACT_LINE: Final[str] = "line"
FACT_TERM: Final[str] = "term"
FACT_DESIGN: Final[str] = "design"
FACT_QUESTION: Final[str] = "question"
FACT_KINDS: Final[frozenset[str]] = frozenset({FACT_LINE, FACT_TERM, FACT_DESIGN, FACT_QUESTION})
FACT_KINDS_RESERVED: Final[frozenset[str]] = frozenset(
    {"row", "no-relation", "catalog-item", "operation"}
)

# ``rec:says`` の値（提案が言う種類）
SAYS: Final[frozenset[str]] = frozenset(
    {
        "term",
        "relation",
        "same-as",
        "no-relation",
        "evidence-added",
        "design",
        "ingest-round",
        "question",
        "catalog-item",
        "operation",
        "ruling",
    }
)

# ``rec:agentKind`` の値（誰が）
AGENT_PERSON: Final[str] = "person"
AGENT_AI: Final[str] = "ai"
AGENT_MACHINE: Final[str] = "machine"
AGENT_HOME: Final[str] = "home"
AGENT_UNKNOWN: Final[str] = "unknown"
AGENT_KINDS: Final[frozenset[str]] = frozenset(
    {AGENT_PERSON, AGENT_AI, AGENT_MACHINE, AGENT_HOME, AGENT_UNKNOWN}
)


def rec(name: str) -> str:
    """``rec:`` の名前を IRI にする。"""
    return REC_NS + name


def resource_iri(kind: str, resource_id: str) -> str:
    """物の IRI。``kind`` は ``RESOURCE_KINDS`` のどれか。"""
    if kind not in RESOURCE_KINDS:
        raise ValueError(f"unknown resource kind: {kind}")
    return f"{RESOURCE_BASE}{kind}/{resource_id}"


# ---------------------------------------------------------------------------
# ID

#: 時刻が分からないときの値（ID にも欄にもこの文字列を使う）。
UNKNOWN_TIME: Final[str] = "unknown"


class RelationDirectionUnknown(ValueError):
    """向きが無い関係かどうかが分からない（関係の目録が読めなかった）。

    線の事実の ID は向きの無い関係で端点の順が変わるので、分からないまま作ると、その回だけ
    事実の ID が変わる。呼び手は記録を書かず、確認を失敗にする。
    """


def length_prefixed(parts: Sequence[str]) -> str:
    """部品を「長さ:値」の形で並べる。長さは UTF-8 のバイト数。区切り文字に頼らない。"""
    out: list[str] = []
    for part in parts:
        if not isinstance(part, str):
            raise TypeError(f"id part must be str, got {type(part).__name__}")
        out.append(f"{len(part.encode('utf-8'))}:{part}")
    return "".join(out)


def digest32(parts: Sequence[str]) -> str:
    """長さつきの連結の SHA-256 の先頭 32 桁（16 進）。"""
    return hashlib.sha256(length_prefixed(parts).encode("utf-8")).hexdigest()[:32]


def normalize_time(value: str | datetime | None) -> str:
    """時刻を UTC・``YYYY-MM-DDTHH:MM:SS.ffffffZ`` に正規化する。分からなければ ``unknown``。

    ``+00:00``・``Z``・マイクロ秒なしは同じ時刻として同じ文字列になる。
    時刻帯の無い値は UTC として読む。
    """
    if value is None:
        return UNKNOWN_TIME
    if isinstance(value, datetime):
        dt = value
    else:
        text = value.strip()
        if not text or text == UNKNOWN_TIME:
            return UNKNOWN_TIME
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return UNKNOWN_TIME
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def fact_key(kind: str, parts: Sequence[str]) -> str:
    """事実の鍵（種類＋部品の長さつきの連結）。``rec:factKey`` と指紋に使う。"""
    return length_prefixed([kind, *parts])


def fact_id(kind: str, parts: Sequence[str]) -> str:
    return digest32([kind, *parts])


def line_fact_parts(
    source: str, relation: str, target: str, *, directionless: bool | None
) -> list[str]:
    """線の鍵の部品。向きの無い関係は、端点を IRI の辞書順にする。

    ``directionless`` は呼び手が関係の目録から読んで渡す。``None``（読めなかった）は
    :class:`RelationDirectionUnknown`。
    """
    if directionless is None:
        raise RelationDirectionUnknown(relation)
    a, b = (source, target)
    if directionless and a > b:
        a, b = b, a
    return [a, b, relation]


def line_fact_id(source: str, relation: str, target: str, *, directionless: bool | None) -> str:
    parts = line_fact_parts(source, relation, target, directionless=directionless)
    return fact_id(FACT_LINE, parts)


def term_fact_id(term: str) -> str:
    return fact_id(FACT_TERM, [term])


def design_fact_id(dataset: str, version: str) -> str:
    return fact_id(FACT_DESIGN, [dataset, version])


def question_fact_id(question: str) -> str:
    return fact_id(FACT_QUESTION, [question])


def agent_id(kind: str, name: str, self_reported: bool) -> str:
    return digest32([kind, name, "true" if self_reported else "false"])


def batch_id(entry: str, batch_key: str) -> str:
    return digest32([entry, batch_key])


def proposal_id(says: str, fact: str, agent: str, batch: str) -> str:
    """提案の ID。言う種類・事実の ID・誰がの ID・まとまりの ID。"""
    return digest32([says, fact, agent, batch])


def confirmation_id(verb: str, target: str, confirmed_at: str | datetime | None) -> str:
    """確かめの ID。言葉・相手の事実（かまとまり）の ID・確かめた時刻。

    種類・誰が・提案は ID に入れない（生きた記録と移行が、同じ確かめに別の ID を作らないため）。
    """
    return digest32([verb, target, normalize_time(confirmed_at)])


def fingerprint(key: str, evidence_ids: Iterable[str], evidence_text: str) -> str:
    """指紋。事実の鍵＋根拠の ID（並べ替えて）＋根拠の文面の SHA-256（16 進 64 桁）。"""
    ids = sorted(evidence_ids)
    return hashlib.sha256(
        length_prefixed([key, str(len(ids)), *ids, evidence_text]).encode("utf-8")
    ).hexdigest()


# ---------------------------------------------------------------------------
# 状態の畳み方


@dataclass(frozen=True)
class ProposalRecord:
    """畳み方が読む提案の欄。``presupposes`` は前提にする**事実**の ID。"""

    id: str
    fact: str
    presupposes: tuple[str, ...] = ()


@dataclass(frozen=True)
class ConfirmationRecord:
    """畳み方が読む確かめの欄。

    ``target`` は、``confirm``／``unconfirm`` では提案の ID、``deny``／``restore``／
    ``retract``／``reinstate`` では事実の ID、``withdraw`` ではまとまりの ID。
    ``confirmed_at`` は確かめた時刻（記録を書いた時刻ではない）。
    """

    verb: str
    target: str
    confirmed_at: str
    state: str = STATE_SETTLED
    id: str = ""


@dataclass(frozen=True)
class Folded:
    """畳んだ結果（契約の 1〜6）。"""

    supporting: frozenset[str]  # 1 支えている提案の ID
    denied: frozenset[str]  # 2 「違う」の事実
    retracted: frozenset[str]  # 3 の裏（有効でない事実）
    confirmed: frozenset[str]  # 4 確認済みの事実
    answerable: frozenset[str]  # 5 答える範囲の事実（4 ＋ 確認済みの事実の前提）
    placed_outside: frozenset[str]  # 6 外側に置く事実（5 かつ有効）
    #: 「違う」と言われた事実を前提にする確認済みの事実。確かめ直しが要る（答える範囲から外す）。
    needs_recheck: frozenset[str] = frozenset()

    def is_valid(self, fact: str) -> bool:
        return fact not in self.retracted


# 同じ時刻のときは、外す側（取り消す・違う・取り下げる）を後に数える（確定の方向を保守側に倒す）
_NEGATIVE_VERBS: Final[frozenset[str]] = frozenset({VERB_UNCONFIRM, VERB_DENY, VERB_RETRACT})


def _order_key(c: ConfirmationRecord) -> tuple[int, str, int, str]:
    # 書式が混ざっていても同じ時刻は同じ文字列になるよう、比べる前に正規化する。
    # 時刻として読めない文字列は例外（``unknown`` と空は「分からない」）。
    unknown = c.confirmed_at == UNKNOWN_TIME or not c.confirmed_at
    at = UNKNOWN_TIME if unknown else normalize_time(c.confirmed_at)
    if not unknown and at == UNKNOWN_TIME:
        raise ValueError(f"confirmed_at is not a time: {c.confirmed_at!r}")
    unknown = at == UNKNOWN_TIME
    # 時刻が分からない確かめは、いちばん古い扱い（分かっている確かめに負ける）
    return (
        0 if unknown else 1,
        "" if unknown else at,
        1 if c.verb in _NEGATIVE_VERBS else 0,
        c.id,
    )


def _last_verb(
    confirmations: Iterable[ConfirmationRecord], verbs: frozenset[str]
) -> dict[str, str]:
    """相手ごとに、``verbs`` のうち確かめた時刻が最後の言葉。``settled`` の物だけを読む。"""
    last: dict[str, tuple[tuple[int, str, int, str], str]] = {}
    for c in confirmations:
        if c.state != STATE_SETTLED or c.verb not in verbs:
            continue
        key = _order_key(c)
        prev = last.get(c.target)
        if prev is None or key > prev[0]:
            last[c.target] = (key, c.verb)
    return {target: verb for target, (_, verb) in last.items()}


def fold(
    proposals: Iterable[ProposalRecord],
    confirmations: Iterable[ConfirmationRecord],
) -> Folded:
    """確かめの並びと提案から、事実の状態を畳む（契約 §2.3 の 1〜6）。

    1. 提案は「支えている」＝その提案への ``confirm``／``unconfirm`` のうち確かめた時刻が最後の物が
       ``confirm``（``settled`` の物だけを読む）
    2. 事実は「違う」＝その事実への ``deny``／``restore`` のうち最後が ``deny``
    3. 事実は「有効」＝その事実への ``retract``／``reinstate`` のうち最後が ``retract`` でない
    4. 事実は「確認済み」＝支えている提案が 1 つ以上あり、「違う」でない
    5. 答える範囲＝4 ＋ 確認済みの事実の前提になっている事実（用語・問い）。「違う」と言われた
       事実は入らない。「違う」事実を前提にする確認済みの事実は ``needs_recheck`` に入れて
       範囲から外す
    6. 外側に置く＝5 かつ有効
    """
    proposal_list = list(proposals)
    confirmation_list = list(confirmations)
    by_id = {p.id: p for p in proposal_list}

    on_proposal = _last_verb(confirmation_list, VERBS_ON_PROPOSAL)
    supporting = frozenset(
        pid for pid, verb in on_proposal.items() if verb == VERB_CONFIRM and pid in by_id
    )
    denied_last = _last_verb(confirmation_list, frozenset({VERB_DENY, VERB_RESTORE}))
    denied = frozenset(f for f, verb in denied_last.items() if verb == VERB_DENY)
    retract_last = _last_verb(confirmation_list, frozenset({VERB_RETRACT, VERB_REINSTATE}))
    retracted = frozenset(f for f, verb in retract_last.items() if verb == VERB_RETRACT)

    supported_facts = {by_id[pid].fact for pid in supporting}
    confirmed = frozenset(f for f in supported_facts if f not in denied)

    # 「違う」と言われた事実を前提にする確認済みの事実は、確かめ直しが要る（答える範囲から外す）。
    # 取り下げた（有効でない）事実を前提にする物の扱いは変えない。
    needs_recheck = frozenset(
        by_id[pid].fact
        for pid in supporting
        if by_id[pid].fact in confirmed and denied.intersection(by_id[pid].presupposes)
    )
    active = confirmed - needs_recheck
    presupposed: set[str] = set()
    for pid in supporting:
        p = by_id[pid]
        if p.fact in active:
            presupposed.update(p.presupposes)
    answerable = (active | frozenset(presupposed)) - denied
    placed_outside = frozenset(f for f in answerable if f not in retracted)
    return Folded(
        supporting=supporting,
        denied=denied,
        retracted=retracted,
        confirmed=confirmed,
        answerable=answerable,
        placed_outside=placed_outside,
        needs_recheck=needs_recheck,
    )
