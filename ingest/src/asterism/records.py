"""記録の形（事実・提案・確かめ）の語彙・ID・状態の畳み方。

ADR ``docs/architecture/proposal-confirmation-model.md`` §5。内側のストアのグラフ
:data:`RECORDS_GRAPH` に置く記録の、名前と決まりを 1 か所に持つ。

* 語彙の定数（グラフ・名前空間・物の型・欄・値）
* ID の関数 — 同じ入力から同じ ID。部品を「長さ:値」の形で並べた UTF-8 の SHA-256 の先頭 32 桁
* 指紋の関数
* 状態の畳み方 :func:`fold` — **2 つの軸を別々に**返す純粋な関数。
  「確かめが効いている」（人の判断。提案・確かめから）と、「置かれている」（ストアの姿。
  置いた記録から）。掛け合わせの 4 つ（契約 §0）も返すが、片方からもう片方は決めない

**ストアへの書き込みはここに無い**（記録を書くのは後の段）。語彙は足すだけで広げる
（欄や値を足しても、前の記録を書き換えない）。「決めておく名前」は、書くのが後の段の物。
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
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
CLASS_PLACEMENT: Final[str] = "Placement"  # 置いた記録（その事実が確定の置き場に今あるか）
CLASS_RESOLUTION: Final[str] = "Resolution"  # 結び（台帳の組 → 線の事実）
CLASS_ORIGIN_READING: Final[str] = "OriginReading"  # 出どころの見立て（型の前からある物・Step 3）
CLASSES: Final[tuple[str, ...]] = (
    CLASS_BATCH,
    CLASS_PROPOSAL,
    CLASS_CONFIRMATION,
    CLASS_INQUIRY,
    CLASS_FACT,
    CLASS_AGENT,
    CLASS_PLACEMENT,
    CLASS_RESOLUTION,
    CLASS_ORIGIN_READING,
)

# 物の IRI の種類（``<RESOURCE_BASE><種類>/<ID>``）
RESOURCE_BATCH: Final[str] = "batch"
RESOURCE_PROPOSAL: Final[str] = "proposal"
RESOURCE_CONFIRMATION: Final[str] = "confirmation"
RESOURCE_INQUIRY: Final[str] = "inquiry"
RESOURCE_FACT: Final[str] = "fact"
RESOURCE_AGENT: Final[str] = "agent"
RESOURCE_PLACEMENT: Final[str] = "placement"
RESOURCE_RESOLUTION: Final[str] = "resolution"
RESOURCE_READING: Final[str] = "reading"
RESOURCE_KINDS: Final[tuple[str, ...]] = (
    RESOURCE_BATCH,
    RESOURCE_PROPOSAL,
    RESOURCE_CONFIRMATION,
    RESOURCE_INQUIRY,
    RESOURCE_FACT,
    RESOURCE_AGENT,
    RESOURCE_PLACEMENT,
    RESOURCE_RESOLUTION,
    RESOURCE_READING,
)

# 欄（``rec:`` の名前）。型ごとに、今決まっている欄と、決めておく名前（書くのは後の段）。
PROPS_BATCH: Final[tuple[str, ...]] = ("entry", "batchKey", "sender", "roundKind", "count")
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
    "detail",
)
PROPS_CONFIRMATION: Final[tuple[str, ...]] = (
    "verb",
    "of",
    "aboutFact",
    "aboutBatch",
    "kind",
    "era",
    "by",
    "confirmedAt",
    "fingerprint",
    "state",
    "outcome",
    "count",
    "basis",
    "intent",
    "inBatch",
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
    "pairKey",
    "catalogItem",
    "bridge",
)
#: 置いた記録（``rec:Placement``）の欄。時刻は ``prov:atTime``。
PROPS_PLACEMENT: Final[tuple[str, ...]] = ("fact", "outcome", "by", "reason", "origin")
#: 結び（``rec:Resolution``）の欄。時刻は ``prov:atTime``。
PROPS_RESOLUTION: Final[tuple[str, ...]] = ("pair", "line")
#: 出どころの見立て（``rec:OriginReading``）の欄。時刻は ``prov:atTime``（T0 に固定）。
PROPS_READING: Final[tuple[str, ...]] = ("fact", "origin", "reason")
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
ENTRY_VOCAB: Final[str] = "vocab"  # 用語を人が作る・消す・役割の札
ENTRY_RELATION_CATALOG: Final[str] = "relation-catalog"  # 関係の目録を人が足す・直す・やめる・消す
# 機械の処理の入口（札に書く名前）
ENTRY_STARTUP: Final[str] = "startup"
ENTRY_SEED: Final[str] = "seed"
ENTRY_SCRIPT: Final[str] = "script"
ENTRY_HUB_REBUILD: Final[str] = "hub-rebuild"
#: 確かめを宣言する入口（①で書く）。起動時の片づけに、この全部の決まりが登録されていなければならない
#: （決まりの無い入口の ``pending`` が残らない）。入口を足すときはここと片づけの登録を揃える。
DECLARING_ENTRIES: Final[frozenset[str]] = frozenset(
    {
        "knowledge",
        "chat",
        "paper",
        "relation-catalog",
        "table",
        "manual-line",
        "vocab",
        "suggested-lines",
        "consult",
    }
)
ENTRIES: Final[frozenset[str]] = frozenset(
    {
        ENTRY_VOCAB,
        ENTRY_RELATION_CATALOG,
        ENTRY_STARTUP,
        ENTRY_SEED,
        ENTRY_SCRIPT,
        ENTRY_HUB_REBUILD,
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
VERB_RETIRE: Final[str] = "retire"  # 関係の目録の項目を使うのをやめた（既にある線は読める）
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
        VERB_RETIRE,
    }
)
VERBS_RESERVED: Final[frozenset[str]] = frozenset({VERB_CHOOSE})
#: 相手が提案の言葉／事実の言葉／まとまりの言葉。``unconfirm`` は提案にも事実にも向く
#: （事実に向くときは ``rec:aboutFact``。``ConfirmationRecord.on_fact``）。
VERBS_ON_PROPOSAL: Final[frozenset[str]] = frozenset({VERB_CONFIRM, VERB_UNCONFIRM})
VERBS_ON_FACT: Final[frozenset[str]] = frozenset(
    {VERB_DENY, VERB_RESTORE, VERB_RETRACT, VERB_REINSTATE, VERB_RETIRE, VERB_UNCONFIRM}
)
VERBS_ON_BATCH: Final[frozenset[str]] = frozenset({VERB_WITHDRAW})

# ``rec:kind`` の値（確かめの種類）
KIND_SEEN_BY_PERSON: Final[str] = "seen-by-person"
KIND_PASSED_BY_RULE: Final[str] = "passed-by-rule"  # P2 から
KIND_FROM_HOME: Final[str] = "from-home"  # P3 から
#: 人の操作はあったが、見た中身を確かめられない（内訳 ``rec:basis`` が必須）。畳み方では
#: ``seen-by-person`` と同じに効く（種類は畳み方を変えない。引く口が種類と内訳を返す）。
KIND_DECIDED_BY_PERSON: Final[str] = "decided-by-person"
KINDS: Final[frozenset[str]] = frozenset(
    {KIND_SEEN_BY_PERSON, KIND_PASSED_BY_RULE, KIND_FROM_HOME, KIND_DECIDED_BY_PERSON}
)

# ``rec:basis`` の値（``decided-by-person`` のときだけ・必須）。表示の文言は持たない（値だけ）。
BASIS_NO_FINGERPRINT: Final[str] = "no-fingerprint"  # 指紋なし
BASIS_COLLAPSED: Final[str] = "collapsed"  # 折りたたみで見えていない
BASIS_UNNAMED: Final[str] = "unnamed"  # 名前が出ていない
BASIS_SWEPT_BY_OTHER_TURN: Final[str] = "swept-by-other-turn"  # 別の手番の ✓ で一緒に確定
BASIS_NO_SCREEN: Final[str] = "no-screen"  # 画面なし（API を直に）
BASIS_PRE_MODEL: Final[str] = "pre-model"  # 型の前
BASES: Final[frozenset[str]] = frozenset(
    {
        BASIS_NO_FINGERPRINT,
        BASIS_COLLAPSED,
        BASIS_UNNAMED,
        BASIS_SWEPT_BY_OTHER_TURN,
        BASIS_NO_SCREEN,
        BASIS_PRE_MODEL,
    }
)

# ``rec:era`` の値（時期の印）。種類とは別の欄。
ERA_PRE_MODEL: Final[str] = "pre-model"  # 型の前。当時の記録から写した
ERAS: Final[frozenset[str]] = frozenset({ERA_PRE_MODEL})

# ``rec:outcome`` の値（置いた記録）
PLACED: Final[str] = "placed"
REMOVED: Final[str] = "removed"
REFUSED: Final[str] = "refused"
PLACEMENT_OUTCOMES: Final[frozenset[str]] = frozenset({PLACED, REMOVED, REFUSED})

# ``rec:origin`` の値（置いた記録。確かめが無いときの内訳の元）
ORIGIN_DECLARED: Final[str] = "declared"
ORIGIN_MACHINE_ADDED: Final[str] = "machine-added"
ORIGIN_BUILT_IN: Final[str] = "built-in"
ORIGIN_UNREVIEWED_SOURCE: Final[str] = "unreviewed-source"
ORIGIN_PRE_MODEL: Final[str] = "pre-model"
ORIGIN_OBSERVED: Final[str] = "observed"  # どの札が置いたか分からない差
#: 人の操作の札が置いたが、その札は確かめを宣言していない
ORIGIN_UNDECLARED: Final[str] = "undeclared"
#: 人の操作が途中で失敗し、確かめは取りやめたが、物は置かれた（②の途中まで書かれた物）
ORIGIN_ABORTED: Final[str] = "aborted"
#: 検査 X4 が数える内訳＝人の操作の札が置いたのに、確かめの宣言が（残って）いない
ORIGINS_WITHOUT_DECLARATION: Final[frozenset[str]] = frozenset(
    {ORIGIN_UNDECLARED, ORIGIN_ABORTED}
)
ORIGINS: Final[frozenset[str]] = frozenset(
    {
        ORIGIN_DECLARED,
        ORIGIN_MACHINE_ADDED,
        ORIGIN_BUILT_IN,
        ORIGIN_UNREVIEWED_SOURCE,
        ORIGIN_PRE_MODEL,
        ORIGIN_OBSERVED,
        ORIGIN_UNDECLARED,
        ORIGIN_ABORTED,
    }
)

ORIGIN_UNKNOWN: Final[str] = "unknown"
#: 見立て（``rec:OriginReading``）の ``rec:origin`` の値。人の確かめが付かなかった理由の読み。
READING_ORIGINS: Final[frozenset[str]] = frozenset(
    {ORIGIN_MACHINE_ADDED, ORIGIN_BUILT_IN, ORIGIN_UNREVIEWED_SOURCE, ORIGIN_UNKNOWN}
)

# ``rec:roundKind`` の値（まとまりの回の種類）
ROUND_FIRST: Final[str] = "first"
ROUND_APPEND: Final[str] = "append"
ROUND_RESYNC: Final[str] = "resync"
ROUND_KINDS: Final[frozenset[str]] = frozenset({ROUND_FIRST, ROUND_APPEND, ROUND_RESYNC})

# ``rec:state``
STATE_PENDING: Final[str] = "pending"
STATE_SETTLED: Final[str] = "settled"
STATES: Final[frozenset[str]] = frozenset({STATE_PENDING, STATE_SETTLED})

# ``rec:factKind`` の値。``FACT_KINDS_RESERVED`` は決めておく名前（書くのは後の段）。
FACT_LINE: Final[str] = "line"
FACT_TERM: Final[str] = "term"
FACT_DESIGN: Final[str] = "design"
FACT_QUESTION: Final[str] = "question"
#: 台帳の組（知識の事実）。**線の事実が決まるまでの橋**（``rec:bridge true``）。消す手順は ADR。
FACT_LEDGER_PAIR: Final[str] = "ledger-pair"
FACT_CATALOG_ITEM: Final[str] = "catalog-item"  # 関係の目録の項目
FACT_KINDS: Final[frozenset[str]] = frozenset(
    {FACT_LINE, FACT_TERM, FACT_DESIGN, FACT_QUESTION, FACT_LEDGER_PAIR, FACT_CATALOG_ITEM}
)
#: 置かれているかの軸に載らない種類（ストアに「置く」物でない）
UNPLACEABLE_FACT_KINDS: Final[frozenset[str]] = frozenset({FACT_QUESTION})
FACT_KINDS_RESERVED: Final[frozenset[str]] = frozenset({"row", "no-relation", "operation"})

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


def ledger_pair_fact_id(source: str, pair_key: str, relation: str) -> str:
    """台帳の組の事実の ID。取り込み元・組の鍵・関係（線の IRI が決まる前でも決まる）。"""
    return fact_id(FACT_LEDGER_PAIR, [source, pair_key, relation])


def catalog_item_fact_id(relation_iri: str) -> str:
    """関係の目録の項目の事実の ID。関係の IRI。"""
    return fact_id(FACT_CATALOG_ITEM, [relation_iri])


def agent_id(kind: str, name: str, self_reported: bool) -> str:
    return digest32([kind, name, "true" if self_reported else "false"])


def batch_id(entry: str, batch_key: str) -> str:
    return digest32([entry, batch_key])


def proposal_id(says: str, fact: str, agent: str, batch: str) -> str:
    """提案の ID。言う種類・事実の ID・誰がの ID・まとまりの ID。"""
    return digest32([says, fact, agent, batch])


def confirmation_id(verb: str, target: str, confirmed_at: str | datetime | None) -> str:
    """確かめの ID。言葉・相手の ID・確かめた時刻。

    相手の ID は、提案があれば提案の ID、無ければ事実（かまとまり）の ID。
    種類・誰が・時期の印は ID に入れない（生きた記録と移行が、同じ確かめに別の ID を作らないため）。
    """
    return digest32([verb, target, normalize_time(confirmed_at)])


def placement_id(fact: str, outcome: str, at: str | datetime | None) -> str:
    """置いた記録の ID。事実の ID・結果・写した時刻。"""
    return digest32([fact, outcome, normalize_time(at)])


def resolution_id(pair: str, line: str, at: str | datetime | None) -> str:
    """結びの ID。組の事実の ID・線の事実の ID・時刻。"""
    return digest32([pair, line, normalize_time(at)])


def reading_id(fact: str) -> str:
    """出どころの見立ての ID。事実の ID と「pre-model の見立て」から決まる（1 つの事実に 1 件）。"""
    return digest32(["origin-reading", fact, ERA_PRE_MODEL])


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
    """畳み方が読む提案の欄。

    ``presupposes`` は前提にする**事実**の ID。``replaces`` は、この提案が置き換える事実
    （新しい版の公開が前の版の事実を持つ）。``fact_kind`` は事実の種類（台帳の組かの判定に使う）。
    """

    id: str
    fact: str
    presupposes: tuple[str, ...] = ()
    replaces: tuple[str, ...] = ()
    fact_kind: str = ""


@dataclass(frozen=True)
class ConfirmationRecord:
    """畳み方が読む確かめの欄。

    ``target`` は、``confirm``／``unconfirm``（提案向き）では提案の ID、``deny``／``restore``／
    ``retract``／``reinstate``／``retire``／``unconfirm``（``on_fact``）では事実の ID、
    ``withdraw`` ではまとまりの ID。``confirmed_at`` は確かめた時刻（記録を書いた時刻ではない）。
    """

    verb: str
    target: str
    confirmed_at: str
    state: str = STATE_SETTLED
    id: str = ""
    #: ``unconfirm`` の相手が事実のとき真（``rec:aboutFact``）。
    on_fact: bool = False
    #: 足すだけの欄（外側へ添える確かめの種類のため。畳み方は読まない）。種類 ``rec:kind``・内訳
    #: ``rec:basis``・時期の印 ``rec:era``・誰がの種類（``rec:by`` の ``rec:agentKind``）。
    #: 読めなければ空。
    kind: str = ""
    basis: str = ""
    era: str = ""
    by_kind: str = ""


@dataclass(frozen=True)
class PlacementRecord:
    """畳み方が読む置いた記録。``at`` は写した時刻。"""

    fact: str
    outcome: str
    at: str
    id: str = ""
    origin: str = ""
    by: str = ""
    reason: str = ""


@dataclass(frozen=True)
class ResolutionRecord:
    """結び（台帳の組の事実 → 線の事実）。最新が今の結び先。"""

    pair: str
    line: str
    at: str
    id: str = ""


@dataclass(frozen=True)
class ReadingRecord:
    """畳み方が読む見立て。その事実の確かめが効いていれば読まない（確かめが勝つ）。"""

    fact: str
    origin: str
    reason: str = ""


@dataclass(frozen=True)
class Folded:
    """畳んだ結果。**2 つの軸は別々**（契約 §0）。

    確かめの軸（人の判断）: ``supporting``・``denied``・``retracted``・``replaced``・
    ``retired``・``confirmed``・``needs_recheck``・``checked``。
    置かれているかの軸（ストアの姿）: ``placed``・``placed_origin``。
    掛け合わせ: ``checked_and_placed``・``checked_not_placed``・``placed_not_checked``。
    """

    supporting: frozenset[str]  # 1 支えている提案の ID
    denied: frozenset[str]  # 2 「違う」の事実
    retracted: frozenset[str]  # 3 の裏（取り下げた事実）
    replaced: frozenset[str]  # 確認済みの新しい版に置き換えられた事実
    retired: frozenset[str]  # 使うのをやめた目録の項目（確認済み・置かれているは変わらない）
    confirmed: frozenset[str]  # 4 自分への確かめが効いている事実
    #: 「違う」と言われた事実を前提にする確認済みの事実。確かめ直しが要る（checked から外す）。
    needs_recheck: frozenset[str]
    #: **確かめが効いている**事実。confirmed に、確認済みの事実の前提を足し、取り下げた・
    #: 置き換えられた・確かめ直しが要る物を除いた物。
    checked: frozenset[str]
    #: checked のうち、自分の確かめでなく前提としてだけ入っている物（用語・問い）。
    premise_only: frozenset[str]
    #: checked のうち、自分の（台帳の組でない）提案の確かめで効いている物。台帳の組の結び先の線が
    #: 組を通してだけ確認済みか、別の入口の確かめも持つかの見分け（R1 が二重に数えないため）。
    own_checked: frozenset[str]
    placed: frozenset[str]  # **置かれている**事実（その事実の最新の置いた記録が「置かれた」）
    placed_origin: Mapping[str, str]  # placed の事実 → 最新の「置かれた」の rec:origin
    checked_and_placed: frozenset[str]  # 確認済みで置かれている
    #: 確かめはあるのに置かれていない（戻す候補）。台帳の組とその結び先の線を両方含む
    #: （数えるときは ``bridges`` で組を分ける）。
    checked_not_placed: frozenset[str]
    #: 確認済みだが、置かれているかの軸に載らない種類（問い）の事実。戻す候補ではない。
    checked_unplaceable: frozenset[str]
    #: 置かれているが確かめが無い（origin つき）。台帳の組は含めない（結び先の線が数える）。
    placed_not_checked: Mapping[str, str]
    bridges: frozenset[str]  # 台帳の組の事実（橋）
    #: 支えている提案の ID → その提案が効かせている事実（提案の事実と、台帳の組なら結び先の線）。
    #: 足すだけの欄（「どの確かめで効いているか」を引く :func:`effective_verifications` が読む）。
    targets_of: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    @property
    def answerable(self) -> frozenset[str]:
        """答える範囲。P0 では置かれている物（今の動きのまま）。"""
        return self.placed

    def is_valid(self, fact: str) -> bool:
        return fact not in self.retracted


# 同じ時刻のときは、外す側（取り消す・違う・取り下げる）を後に数える（確定の方向を保守側に倒す）
_NEGATIVE_VERBS: Final[frozenset[str]] = frozenset({VERB_UNCONFIRM, VERB_DENY, VERB_RETRACT})

_OrderKey = tuple[int, str, int, str]


def _time_key(value: str) -> tuple[int, str]:
    # 書式が混ざっていても同じ時刻は同じ文字列になるよう、比べる前に正規化する。
    # 時刻として読めない文字列は例外（``unknown`` と空は「分からない」）。
    unknown = value == UNKNOWN_TIME or not value
    at = UNKNOWN_TIME if unknown else normalize_time(value)
    if not unknown and at == UNKNOWN_TIME:
        raise ValueError(f"time is not a time: {value!r}")
    # 時刻が分からない物は、いちばん古い扱い（分かっている物に負ける）
    return (0, "") if at == UNKNOWN_TIME else (1, at)


def _order_key(c: ConfirmationRecord) -> _OrderKey:
    k, at = _time_key(c.confirmed_at)
    return (k, at, 1 if c.verb in _NEGATIVE_VERBS else 0, c.id)


def _last_verb(
    confirmations: Iterable[ConfirmationRecord], verbs: frozenset[str]
) -> dict[str, tuple[_OrderKey, str]]:
    """相手ごとに、``verbs`` のうち確かめた時刻が最後の物（順の鍵と言葉）。``settled`` だけ読む。"""
    last: dict[str, tuple[_OrderKey, str]] = {}
    for c in confirmations:
        if c.state != STATE_SETTLED or c.verb not in verbs:
            continue
        key = _order_key(c)
        prev = last.get(c.target)
        if prev is None or key > prev[0]:
            last[c.target] = (key, c.verb)
    return last


def _placement_key(p: PlacementRecord) -> _OrderKey:
    k, at = _time_key(p.at)
    return (k, at, 0 if p.outcome == PLACED else 1, p.id)


def fold(
    proposals: Iterable[ProposalRecord],
    confirmations: Iterable[ConfirmationRecord],
    placements: Iterable[PlacementRecord] = (),
    resolutions: Iterable[ResolutionRecord] = (),
    readings: Iterable[ReadingRecord] = (),
) -> Folded:
    """記録の並びから、2 つの軸を別々に畳む（契約 §0・§6）。

    **確かめが効いている**（提案・確かめ・結びから。置いた記録を読まない）

    1. 提案は「支えている」＝その提案への ``confirm``／``unconfirm`` のうち最後が ``confirm``
       （``settled`` の物だけ）。ただし台帳の組でない提案は、その事実への ``unconfirm`` が
       ``confirm`` より後（同じ時刻なら外す側が勝つ）なら終わっている
    2. 事実は「違う」＝その事実への ``deny``／``restore`` のうち最後が ``deny``。組への「違う」は
       組にだけ効く（組は結び先の線を支えなくなる。線はほかの提案が支えていれば確認済みのまま）
    3. 事実は「取り下げた」＝``retract``／``reinstate`` のうち最後が ``retract``。確認済みの
       新しい版の提案が ``replaces`` に持つ事実は「置き換えられた」。目録の項目は ``retire`` で
       「使うのをやめた」（確認済みは変わらない）
    4. 事実は「確認済み」＝支えている提案が 1 つ以上あり、「違う」でない。台帳の組の提案は、
       組と、最新の結び先の線を支える
    5. 前提: 確認済みの事実の前提になっている事実（用語・問い）も確かめが効く。「違う」事実は
       入らない。「違う」事実を前提にする確認済みの事実は ``needs_recheck``（外す）
    6. ``checked`` ＝ (確認済みで確かめ直し不要の物 ＋ 前提) − 違う − 取り下げた − 置き換えられた

    **置かれている**（置いた記録だけから）: その事実の最新の置いた記録が ``placed``。台帳の組は、
    最新の結び先の線が置かれていれば置かれている（結びが無い組は置かれていない）。

    **見立て**（``readings``）: 最新の置いた記録が ``pre-model`` の事実のうち、確かめが効いていない
    物の出どころは、見立ての値で読む。確かめが効いていれば見立ては読まない（確かめが勝つ）。
    確かめの記録が 1 件でも在る事実（今は取り消されていても）は、見立てを読まない（出どころは
    置いた記録のまま。人の操作が置き直した物は ``declared``）。

    **掛け合わせ**: 片方からもう片方は決めない。4 つの組を返す。
    """
    proposal_list = list(proposals)
    confirmation_list = list(confirmations)
    placement_list = list(placements)
    resolution_list = list(resolutions)
    by_id = {p.id: p for p in proposal_list}

    # 台帳の組（橋）と、最新の結び先
    latest_resolution: dict[str, tuple[tuple[int, str, str], str]] = {}
    for rs in resolution_list:
        k, at = _time_key(rs.at)
        key = (k, at, rs.id)
        prev = latest_resolution.get(rs.pair)
        if prev is None or key > prev[0]:
            latest_resolution[rs.pair] = (key, rs.line)
    line_of_pair = {pair: line for pair, (_, line) in latest_resolution.items()}
    bridges = frozenset(
        {p.fact for p in proposal_list if p.fact_kind == FACT_LEDGER_PAIR} | set(line_of_pair)
    )

    # 提案向きの confirm/unconfirm と、事実向きの unconfirm
    on_proposal = _last_verb(
        (c for c in confirmation_list if not (c.verb == VERB_UNCONFIRM and c.on_fact)),
        VERBS_ON_PROPOSAL,
    )
    on_fact_unconfirm = _last_verb(
        (c for c in confirmation_list if c.verb == VERB_UNCONFIRM and c.on_fact),
        frozenset({VERB_UNCONFIRM}),
    )
    denied_last = _last_verb(confirmation_list, frozenset({VERB_DENY, VERB_RESTORE}))
    denied = frozenset(f for f, (_, verb) in denied_last.items() if verb == VERB_DENY)
    retract_last = _last_verb(confirmation_list, frozenset({VERB_RETRACT, VERB_REINSTATE}))
    retracted = frozenset(f for f, (_, verb) in retract_last.items() if verb == VERB_RETRACT)
    retired = frozenset(
        c.target for c in confirmation_list if c.state == STATE_SETTLED and c.verb == VERB_RETIRE
    )

    supporting_set: set[str] = set()
    for pid, (key, verb) in on_proposal.items():
        p = by_id.get(pid)
        if verb != VERB_CONFIRM or p is None:
            continue
        if p.fact not in bridges:
            ended = on_fact_unconfirm.get(p.fact)
            if ended is not None and ended[0] > key:
                continue
        supporting_set.add(pid)
    supporting = frozenset(supporting_set)

    def targets(p: ProposalRecord) -> list[str]:
        # 組への「違う」は組にだけ効く。違う組は結び先の線を支えない（組自身も確認済みでない）
        if p.fact in denied:
            return []
        out = [p.fact]
        if p.fact in bridges and p.fact in line_of_pair:
            out.append(line_of_pair[p.fact])
        return out

    supported_facts: set[str] = set()
    for pid in supporting:
        supported_facts.update(targets(by_id[pid]))
    confirmed = frozenset(f for f in supported_facts if f not in denied)

    # 「違う」と言われた事実を前提にする確認済みの事実は、確かめ直しが要る。
    # 取り下げた（有効でない）事実を前提にする物の扱いは変えない。
    recheck: set[str] = set()
    for pid in supporting:
        p = by_id[pid]
        if denied.intersection(p.presupposes):
            recheck.update(t for t in targets(p) if t in confirmed)
    needs_recheck = frozenset(recheck)
    active = confirmed - needs_recheck

    presupposed: set[str] = set()
    replaced: set[str] = set()
    for pid in supporting:
        p = by_id[pid]
        if any(t in active for t in targets(p)):
            presupposed.update(p.presupposes)
            replaced.update(p.replaces)
    replaced_set = frozenset(replaced)
    premise = frozenset(presupposed) - denied
    checked = frozenset(((active | premise) - retracted) - replaced_set)
    premise_only = frozenset(f for f in checked if f not in active)
    own_checked = frozenset(
        by_id[pid].fact
        for pid in supporting
        if by_id[pid].fact not in bridges and by_id[pid].fact in checked
    )

    # ----- 置かれているか -----
    last_placement: dict[str, tuple[_OrderKey, PlacementRecord]] = {}
    for pl in placement_list:
        key = _placement_key(pl)
        prev = last_placement.get(pl.fact)
        if prev is None or key > prev[0]:
            last_placement[pl.fact] = (key, pl)
    placed_own = {f for f, (_, pl) in last_placement.items() if pl.outcome == PLACED}
    placed_set: set[str] = {f for f in placed_own if f not in bridges}
    placed_origin: dict[str, str] = {
        f: last_placement[f][1].origin for f in placed_set
    }
    for pair in bridges:
        line = line_of_pair.get(pair)
        if line is not None and line in placed_own:
            placed_set.add(pair)
            placed_origin[pair] = last_placement[line][1].origin
    placed = frozenset(placed_set)
    reading_of = {r.fact: r.origin for r in readings}
    # 確かめの記録が 1 件でも在る事実（今は取り消されていても）。台帳の組の確かめが結びで覆う線も
    fact_verbs = {VERB_DENY, VERB_RESTORE, VERB_RETRACT, VERB_REINSTATE, VERB_RETIRE}
    confirmed_any: set[str] = {
        c.target for c in confirmation_list if c.on_fact or c.verb in fact_verbs
    }
    confirmed_any.update(
        by_id[c.target].fact
        for c in confirmation_list
        if not (c.on_fact or c.verb in fact_verbs) and c.target in by_id
    )
    confirmed_any.update(line_of_pair[x] for x in confirmed_any & set(line_of_pair))
    for f in list(placed_origin):
        if placed_origin[f] != ORIGIN_PRE_MODEL or f in checked:
            continue
        # 確かめの記録が在る事実の見立ては読まない（置いた記録の出どころのまま。人の操作が置き直して
        # いれば ``declared``＝確かめを取り消したが、物は置かれている）
        if f in reading_of and f not in confirmed_any:
            placed_origin[f] = reading_of[f]

    both = checked & placed
    # 置かれているかの軸に載らない種類（問い）は、置かれていなくても「戻す候補」にしない。
    # 種類は提案の fact_kind から取る（提案が無く種類が分からない物は今までどおり入れる）。
    unplaceable = frozenset(
        p.fact for p in proposal_list if p.fact_kind in UNPLACEABLE_FACT_KINDS
    )
    checked_unplaceable = (checked - placed) & unplaceable
    checked_not_placed = (checked - placed) - unplaceable
    placed_not_checked = {
        f: placed_origin[f] for f in placed if f not in checked and f not in bridges
    }
    return Folded(
        supporting=supporting,
        denied=denied,
        retracted=retracted,
        replaced=replaced_set,
        retired=retired,
        confirmed=confirmed,
        needs_recheck=needs_recheck,
        checked=checked,
        premise_only=premise_only,
        own_checked=own_checked,
        placed=placed,
        placed_origin=placed_origin,
        checked_and_placed=both,
        checked_not_placed=checked_not_placed,
        checked_unplaceable=checked_unplaceable,
        placed_not_checked=placed_not_checked,
        bridges=bridges,
        targets_of={pid: tuple(targets(by_id[pid])) for pid in sorted(supporting)},
    )


# ---------------------------------------------------------------------------
# 物ごとの「いま効いている 1 つ」の確かめ（外側へ添える種類。Step 6a）

#: 外へ出す種類の値（camelCase）。記録の ``rec:kind`` の値との対応。``unverified`` は確かめなし。
VERIFICATION_KIND_OF: Final[Mapping[str, str]] = {
    KIND_SEEN_BY_PERSON: "seenByPerson",
    KIND_DECIDED_BY_PERSON: "decidedByPerson",
    KIND_PASSED_BY_RULE: "passedByRule",
    KIND_FROM_HOME: "fromHome",
}
V_UNVERIFIED: Final[str] = "unverified"
#: 外へ出す内訳の値。記録の ``rec:basis`` の値との対応。
#: 前提としてだけ効く物の内訳は ``asPrerequisite``。
VERIFICATION_BASIS_OF: Final[Mapping[str, str]] = {
    BASIS_NO_FINGERPRINT: "noFingerprint",
    BASIS_COLLAPSED: "collapsed",
    BASIS_UNNAMED: "unnamed",
    BASIS_SWEPT_BY_OTHER_TURN: "sweptByOtherTurn",
    BASIS_NO_SCREEN: "noScreen",
    BASIS_PRE_MODEL: "preModel",
}
V_AS_PREREQUISITE: Final[str] = "asPrerequisite"
#: 確かめなしの内訳。置いた記録の ``rec:origin``（見立てが在れば見立て）から 4 つへ。
#: ほかは ``unknown``。
VERIFICATION_ORIGIN_OF: Final[Mapping[str, str]] = {
    ORIGIN_MACHINE_ADDED: "machineAdded",
    ORIGIN_UNREVIEWED_SOURCE: "unreviewedSource",
    ORIGIN_BUILT_IN: "builtIn",
}
V_UNKNOWN: Final[str] = "unknown"
V_ROLE_PERSON: Final[str] = "person"
VERIFICATION_KIND_VALUES: Final[tuple[str, ...]] = (
    "seenByPerson",
    "decidedByPerson",
    "passedByRule",
    "fromHome",
    V_UNVERIFIED,
)
VERIFICATION_BASIS_VALUES: Final[tuple[str, ...]] = (
    "noFingerprint",
    "collapsed",
    "unnamed",
    "sweptByOtherTurn",
    "noScreen",
    "preModel",
    V_AS_PREREQUISITE,
    "machineAdded",
    "unreviewedSource",
    "builtIn",
    V_UNKNOWN,
)
VERIFICATION_ROLE_VALUES: Final[tuple[str, ...]] = (V_ROLE_PERSON, V_UNKNOWN)


@dataclass(frozen=True)
class Verification:
    """物 1 つに添える、いま効いている 1 つの確かめ。値は外へ出す短い名前（camelCase）。

    ``at`` は確かめた時刻（正規化済み）。分からなければ ``None``（欄ごと無し）。
    ``role`` は確かめなしでは ``None``。``via_facts`` は、前提としてだけ効いている物
    （内訳 ``asPrerequisite``）の、その前提を求めた事実の ID（外側に在る物を決められるよう、
    候補を並べる）。
    AI の名前・人の名前は持たない。
    """

    kind: str
    basis: str | None = None
    role: str | None = None
    at: str | None = None
    via_facts: tuple[str, ...] = ()


def _verification_of(c: ConfirmationRecord) -> Verification:
    at = normalize_time(c.confirmed_at)
    role = V_ROLE_PERSON if c.by_kind == AGENT_PERSON else V_UNKNOWN
    if c.era == ERA_PRE_MODEL:
        # 型の前の物は、種類の欄が何であっても「人が決めた＋型の前」（人が見たと読めない）
        kind, basis = "decidedByPerson", "preModel"
    else:
        kind = VERIFICATION_KIND_OF.get(c.kind, "decidedByPerson")
        basis = None
        if kind == "decidedByPerson":
            basis = VERIFICATION_BASIS_OF.get(c.basis, V_UNKNOWN)
    return Verification(
        kind=kind, basis=basis, role=role, at=None if at == UNKNOWN_TIME else at
    )


def effective_verifications(
    proposals: Iterable[ProposalRecord],
    confirmations: Iterable[ConfirmationRecord],
    placements: Iterable[PlacementRecord] = (),
    resolutions: Iterable[ResolutionRecord] = (),
    readings: Iterable[ReadingRecord] = (),
    *,
    folded: Folded | None = None,
) -> dict[str, Verification]:
    """事実の ID → 「いま効いている 1 つ」の確かめ（純粋な関数）。

    確かめが効いている物と、置かれているが効いていない物だけを返す（どちらでもない物は含めない）。

    * 自分の確かめで効いている: 支えている提案への確かめのうち、確かめた時刻が最後の物（同じ時刻は
      ``_order_key`` の順）。種類・内訳・時刻。時期の印が ``pre-model`` なら「人が決めた＋型の前」
    * 前提としてだけ効いている（``premise_only``）: 「人が決めた＋``asPrerequisite``」・時刻なし。
      ``via_facts`` は、その前提を求めた事実（前提にしている確認済みの事実のうち、効いている確かめが
      最後の物）。``role`` はその確かめの誰が
    * 効いていないが置かれている・取り消した: ``unverified``。内訳は置いた記録の出どころ
      （見立てが在れば見立て）を 4 つへ
    * 時刻が分からない確かめ: ``at`` を ``None`` にする（写した時刻を代わりに入れない）
    """
    proposal_list = list(proposals)
    confirmation_list = list(confirmations)
    fd = folded or fold(proposal_list, confirmation_list, placements, resolutions, readings)
    by_id = {p.id: p for p in proposal_list}
    # 支えている提案ごとの、最後の確かめ（その提案が今支えているのは、この確かめ）
    last: dict[str, ConfirmationRecord] = {}
    for c in confirmation_list:
        if (
            c.state != STATE_SETTLED
            or c.verb != VERB_CONFIRM
            or c.on_fact
            or c.target not in fd.targets_of
        ):
            continue
        prev = last.get(c.target)
        if prev is None or _order_key(c) > _order_key(prev):
            last[c.target] = c

    def latest(pids: Iterable[str]) -> str | None:
        best: tuple[_OrderKey, str] | None = None
        for pid in pids:
            c = last.get(pid)
            if c is None:
                continue
            key = _order_key(c)
            if best is None or key > best[0]:
                best = (key, pid)
        return None if best is None else best[1]

    # 事実 → 効かせている提案、前提の事実 → それを前提にして効いている提案（1 回の走査で引く表）。
    # ``via`` の候補は、自分の確かめが効いている物（``own``＝取り下げた・置き換えられた・
    # 確かめ直しが要る物を含まない）だけ。そういう物しか無い前提は ``via`` を持たない。
    own = fd.checked - fd.premise_only
    active = fd.confirmed - fd.needs_recheck
    by_fact: dict[str, list[str]] = {}
    by_premise: dict[str, list[str]] = {}
    by_premise_own: dict[str, list[str]] = {}
    for pid, tg in fd.targets_of.items():
        for t in tg:
            by_fact.setdefault(t, []).append(pid)
        if any(t in active for t in tg):
            for pre in by_id[pid].presupposes:
                by_premise.setdefault(pre, []).append(pid)
                if any(t in own for t in tg):
                    by_premise_own.setdefault(pre, []).append(pid)

    out: dict[str, Verification] = {}
    for f in own:
        pid = latest(by_fact.get(f, ()))
        if pid is not None:
            out[f] = _verification_of(last[pid])
    for f in fd.premise_only:
        pid = latest(by_premise_own.get(f, ())) or latest(by_premise.get(f, ()))
        if pid is None:
            continue
        base = _verification_of(last[pid])
        out[f] = Verification(
            kind="decidedByPerson",
            basis=V_AS_PREREQUISITE,
            role=base.role,
            at=None,
            via_facts=tuple(t for t in fd.targets_of[pid] if t in own),
        )
    for f, origin in fd.placed_not_checked.items():
        out[f] = Verification(
            kind=V_UNVERIFIED, basis=VERIFICATION_ORIGIN_OF.get(origin, V_UNKNOWN)
        )
    return out
