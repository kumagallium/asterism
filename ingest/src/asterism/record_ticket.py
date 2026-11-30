"""記録の札 — 確定の置き場へ書く低い関数が、必須の引数で受け取る物。

ADR ``docs/architecture/proposal-confirmation-model.md`` §「記録の札」。札は 1 回の呼び
（1 つの HTTP の要求・1 回の同期・1 回の起動時の処理）に 1 つ。札の役目は 3 つ。

1. **人の確かめを運ぶ**（人の操作の札だけ）。宣言（:meth:`RecordTicket.declare`）と、
   何を新しく書く・外すつもりかの控え（:meth:`RecordTicket.intend`）
2. **誰が置いた・外したかを覚える**: 低い関数は、置いた・外した事実と理由を札に知らせる
   （:meth:`note_placed`・:meth:`note_removed`。メモリの中だけでストアへは書かない）
3. **触った種類を覚える**（:meth:`touch`。置かれているかの写しの範囲）

札を開く・閉じるのは :mod:`asterism.record_store`（``person_ticket``・``machine_ticket``）。
ここは、札の形と、低い関数が呼ぶ口だけを持つ（ストアにも触らない）。
"""

from __future__ import annotations

import contextlib
import secrets
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Final

from asterism import outer_marks
from asterism import records as rec

#: 札の種類。人の操作の札だけが確かめを運ぶ。
TICKET_PERSON: Final[str] = "person"
TICKET_MACHINE: Final[str] = "machine"

#: 触った種類（置かれているかの写しの範囲）。契約の 4 種類。
KIND_LINES: Final[str] = "lines"  # 線のグラフ
KIND_TERMS: Final[str] = "terms"  # 共通の語彙
KIND_VERSIONS: Final[str] = "versions"  # 旗のグラフ（データセットの鍵だけ）
KIND_CATALOG: Final[str] = "catalog"  # 関係の目録
STORE_KINDS: Final[tuple[str, ...]] = (KIND_LINES, KIND_TERMS, KIND_VERSIONS, KIND_CATALOG)

#: 事実の種類 → 触った種類
_KIND_OF_FACT: Final[dict[str, str]] = {
    rec.FACT_LINE: KIND_LINES,
    rec.FACT_TERM: KIND_TERMS,
    rec.FACT_DESIGN: KIND_VERSIONS,
    rec.FACT_CATALOG_ITEM: KIND_CATALOG,
}

#: 入口の名前のうち、アプリの外から低い関数を呼ぶ物（``scripts/`` など）。
ENTRY_SCRIPT: Final[str] = "script"
#: 機械の処理の入口。
ENTRY_STARTUP: Final[str] = "startup"
ENTRY_SEED: Final[str] = "seed"
ENTRY_KNOWLEDGE_SYNC: Final[str] = "knowledge-sync"
ENTRY_HUB_REBUILD: Final[str] = "hub-rebuild"
ENTRY_TEST: Final[str] = "test"

#: 内部の呼びが札を運ぶ HTTP ヘッダの名前。値は ``<合言葉>.<札の ID>``。
TICKET_HEADER: Final[str] = "X-Asterism-Record-Ticket"


class TicketClosed(RuntimeError):
    """合言葉の合う札が、もう閉じている（登録に無い）。閉じた札には乗れない（新しい札も開かない）。"""


class TicketRequired(TypeError):
    """記録の札が渡されなかった（低い関数は何も書かずに失敗する）。"""


@dataclass(frozen=True)
class FactRef:
    """事実の指し方（種類と鍵の部品）。ID は :mod:`asterism.records` の関数で決まる。"""

    kind: str
    parts: tuple[str, ...]
    label: str = ""
    bridge: bool = False

    @property
    def id(self) -> str:
        return rec.fact_id(self.kind, list(self.parts))

    @property
    def key(self) -> str:
        return rec.fact_key(self.kind, list(self.parts))

    @property
    def store_kind(self) -> str | None:
        """置かれているかの写しで見る種類。台帳の組・問いは写さない（``None``）。"""
        return _KIND_OF_FACT.get(self.kind)


def line_fact(
    source: str, relation: str, target: str, *, directionless: bool = False, label: str = ""
) -> FactRef:
    """線の事実。端点は呼び手が並べ済み（``canonical_ends`` の後）なら ``directionless=False``。"""
    parts = rec.line_fact_parts(source, relation, target, directionless=directionless)
    return FactRef(rec.FACT_LINE, tuple(parts), label)


def term_fact(term_iri: str, label: str = "") -> FactRef:
    return FactRef(rec.FACT_TERM, (term_iri,), label)


def design_fact(dataset_id: str, version_graph: str, label: str = "") -> FactRef:
    return FactRef(rec.FACT_DESIGN, (dataset_id, version_graph), label)


def catalog_fact(relation_iri: str, label: str = "") -> FactRef:
    return FactRef(rec.FACT_CATALOG_ITEM, (relation_iri,), label)


def question_fact(question: str, label: str = "") -> FactRef:
    return FactRef(rec.FACT_QUESTION, (question,), label)


def ledger_pair_fact(source: str, pair_key: str, relation: str, label: str = "") -> FactRef:
    return FactRef(rec.FACT_LEDGER_PAIR, (source, pair_key, relation), label, bridge=True)


@dataclass(frozen=True)
class Declaration:
    """①で宣言する確かめ（人の操作の札だけ）。

    ``on`` は相手: ``proposal``（提案の言葉＝``confirm``・``unconfirm``）／``fact``（事実の言葉）／
    ``batch``（まとまりの言葉＝``withdraw``）。``at`` は確かめた時刻（人の操作の正と同じ値）。
    """

    verb: str
    fact: FactRef | None
    at: str
    on: str = "proposal"
    says: str = ""
    kind: str = rec.KIND_SEEN_BY_PERSON
    #: ``decided-by-person`` のときの内訳（``rec:basis``・必須）。それ以外では空。
    basis: str = ""
    #: 片づけが使う控え（``INTENT_*``）。確かめに ``rec:intent`` で残す。
    intent: str = ""
    era: str = ""
    evidence: tuple[str, ...] = ()
    evidence_text: str = ""
    presupposes: tuple[FactRef, ...] = ()
    replaces: tuple[FactRef, ...] = ()
    detail: str = ""
    outcome: str = ""
    proposer: tuple[str, str] = (rec.AGENT_UNKNOWN, "unknown")  # 提案した誰が（種類・名前）
    count: int | None = None
    #: 既にある提案（前の手番のまとまりの物など）を相手にするとき、その提案の ID。
    proposal_id: str = ""
    #: ``withdraw`` の相手のまとまり（入口・鍵）。空ならこの札のまとまり。
    batch_entry: str = ""
    batch_key: str = ""


#: 何を新しく書く・外すつもりかの控えの値。
INTENT_WRITE: Final[str] = "write"  # 新しく置く線・用語
INTENT_EVIDENCE: Final[str] = "evidence"  # 今は線に無い根拠を足す
INTENT_REMOVE: Final[str] = "remove"  # 線を外す
INTENT_MOVE: Final[str] = "move"  # 来歴を引き継ぎ先のまとまりへ移す
INTENT_PLACE: Final[str] = "place"  # 線を置くつもり（片づけは事実ごとに決める）
INTENT_NOTHING: Final[str] = "nothing"  # 何も足さない・何も外さない


@dataclass(frozen=True)
class Intent:
    fact: FactRef
    action: str


@dataclass
class _Note:
    fact: FactRef
    reason: str = ""
    origin: str = ""


@dataclass
class RecordTicket:
    """記録の札。1 回の呼びに 1 つ。"""

    kind: str
    entry: str
    batch_key: str | None = None
    #: 確かめる人（人の操作の札だけ）。``(種類, 名前)`` 例 ``("person", "local-user")``。
    confirmer: tuple[str, str] | None = None
    #: 札の中で機械が置く物の既定の ``rec:origin``（機械の札）。
    default_origin: str = ""
    sender: tuple[str, str] = (rec.AGENT_UNKNOWN, "unknown")
    round_kind: str = ""
    count: int | None = None
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    declarations: list[Declaration] = field(default_factory=list)
    intents: list[Intent] = field(default_factory=list)
    placed: dict[str, _Note] = field(default_factory=dict)
    removed: dict[str, _Note] = field(default_factory=dict)
    refused: dict[str, _Note] = field(default_factory=dict)
    resolutions: list[tuple[FactRef, FactRef]] = field(default_factory=list)
    touched: set[str] = field(default_factory=set)
    #: 外側へ写す物で、置かれているかの写しの 4 種類に入らない物（``outer_marks.MIRROR_KINDS``）。
    mirror_touched: set[str] = field(default_factory=set)
    #: 真なら、閉じるときに確かめを書きかけ（``pending``）のまま残す（②の一部だけが書けたとき）。
    leave_pending: bool = False
    closed: bool = False
    #: 真なら、この札は取りやめ（``abort``）で閉じた。宣言していた事実の ``rec:origin`` は
    #: ``declared`` でなく ``aborted``（確かめは取りやめたが、物は置かれた）。
    aborted: bool = False
    #: ①で書いた物（取りやめ・確定が使う）。確かめの IRI と、この札が作った提案の IRI。
    written_confirmations: list[str] = field(default_factory=list)
    #: ①で書き終えた宣言の数（``begin`` を札ごとに複数回呼べるようにする）。
    begun: int = 0
    written_proposals: list[str] = field(default_factory=list)
    opened_at: str = ""
    _origin_stack: list[str] = field(default_factory=list)
    #: 宣言した事実のほかに、この札が置いた物のうち ``declared`` と数える事実の ID
    #: （例: 押した組の結び先の線）。
    declared_ids: set[str] = field(default_factory=set)
    #: 真なら、この札は人が押した入口がそのルートで自分で開いた物（内部の呼びが運んだ札ではない）。
    #: ルートが「画面なし・指紋なし」の確かめを自分で宣言してよい。
    auto_decide: bool = False

    # ---- 人の確かめ（①で書く。この PR の前半では呼び手は宣言しない） -------------------

    @property
    def is_person(self) -> bool:
        return self.kind == TICKET_PERSON

    def declare(self, declaration: Declaration) -> None:
        """①で書く確かめを宣言する。機械の札では使えない（確かめを持たない）。"""
        if not self.is_person:
            raise ValueError("a machine ticket cannot carry a confirmation")
        if declaration.kind == rec.KIND_DECIDED_BY_PERSON and declaration.basis not in rec.BASES:
            raise ValueError("decided-by-person needs a basis")
        if declaration.kind != rec.KIND_DECIDED_BY_PERSON and declaration.basis:
            raise ValueError("only decided-by-person carries a basis")
        self.declarations.append(declaration)

    def mark_declared(self, fact_id: str) -> None:
        """この札が置いた事実を ``declared`` と数える（宣言した組の結び先の線など）。"""
        self.declared_ids.add(fact_id)

    def intend(self, fact: FactRef, action: str) -> None:
        """何を新しく書く・外すつもりかの控え（片づけが、書けたかを見分けるのに使う）。"""
        self.intents.append(Intent(fact, action))

    # ---- 低い関数から知らされる事 -------------------------------------------------------

    @contextlib.contextmanager
    def origin_as(self, origin: str) -> Iterator[None]:
        """この中で置かれる物の ``rec:origin`` を決める（機械の処理が置く物に付ける）。"""
        if origin not in rec.ORIGINS:
            raise ValueError(f"unknown origin: {origin}")
        self._origin_stack.append(origin)
        try:
            yield
        finally:
            self._origin_stack.pop()

    def _current_origin(self) -> str:
        return self._origin_stack[-1] if self._origin_stack else ""

    def touch(self, store_kind: str) -> None:
        """触った種類を覚える。置かれているかの写しの 4 種類と、外側へ写す物の種類
        （ontology・meta・引っ越し・ハブ・操作の目録・取り込み元の目録）。"""
        if store_kind in outer_marks.MIRROR_KINDS:
            self.mirror_touched.add(store_kind)
            return
        if store_kind not in STORE_KINDS:
            raise ValueError(f"unknown store kind: {store_kind}")
        self.touched.add(store_kind)

    def note_placed(self, fact: FactRef, reason: str = "") -> None:
        """低い関数が「置いた」と知らせる。"""
        sk = fact.store_kind
        if sk:
            self.touched.add(sk)
        self.removed.pop(fact.id, None)
        self.placed[fact.id] = _Note(fact, reason or "", self._current_origin())

    def note_removed(self, fact: FactRef, reason: str = "") -> None:
        """低い関数が「外した」と知らせる。"""
        sk = fact.store_kind
        if sk:
            self.touched.add(sk)
        self.placed.pop(fact.id, None)
        self.removed[fact.id] = _Note(fact, reason or "")

    def note_refused(self, fact: FactRef, reason: str) -> None:
        """置けないと断った（台帳の組の事実）。``refused`` の置いた記録になる。"""
        self.refused[fact.id] = _Note(fact, reason or "")

    def note_resolution(self, pair: FactRef, line: FactRef) -> None:
        """台帳の組の結び先の線が決まった（結び ``rec:Resolution`` の元）。"""
        self.resolutions.append((pair, line))

    # ---- 写しが読む -----------------------------------------------------------------------

    def origin_for(self, fact_id: str) -> str:
        """この札が置いた事実の ``rec:origin``。宣言があれば ``declared``（札が取りやめで閉じる
        ときは ``aborted``＝確かめは取りやめたが、物は置かれた）。"""
        if fact_id in self.declared_ids or any(
            d.fact is not None and d.fact.id == fact_id for d in self.declarations
        ):
            return rec.ORIGIN_ABORTED if self.aborted else rec.ORIGIN_DECLARED
        note = self.placed.get(fact_id)
        if note is not None and note.origin:
            return note.origin
        if self.default_origin:
            return self.default_origin
        if self.is_person:
            # 人の操作の札が置いたが、その札は確かめを宣言していない
            return rec.ORIGIN_UNDECLARED
        return rec.ORIGIN_OBSERVED

    def placed_note(self, fact_id: str) -> _Note | None:
        return self.placed.get(fact_id)

    def removed_note(self, fact_id: str) -> _Note | None:
        return self.removed.get(fact_id)

    def by_label(self) -> str:
        """置いた記録の ``rec:by``（どの札の、どの入口か）。"""
        return f"{self.kind}:{self.entry}:{self.id}"


def require_ticket(ticket: object, fn: str = "") -> RecordTicket:
    """低い関数の最初に呼ぶ。札が無い（``None``・別の型）なら、何も書かずに失敗する。"""
    if not isinstance(ticket, RecordTicket):
        where = f"{fn}: " if fn else ""
        raise TicketRequired(f"{where}記録の札 (RecordTicket) が要ります")
    return ticket


# ---------------------------------------------------------------------------
# 内部の呼びが札を運ぶ仕組み（プロセスの中だけの合言葉）

_PROCESS_SECRET: Final[str] = secrets.token_hex(16)
_OPEN_TICKETS: dict[str, RecordTicket] = {}


def register_open(ticket: RecordTicket) -> None:
    _OPEN_TICKETS[ticket.id] = ticket


def unregister(ticket: RecordTicket) -> None:
    _OPEN_TICKETS.pop(ticket.id, None)


def carry_headers(ticket: RecordTicket) -> dict[str, str]:
    """内部の呼び（自分のルートを叩く）が付けるヘッダ。合言葉は起動ごとの乱数。"""
    return {TICKET_HEADER: f"{_PROCESS_SECRET}.{ticket.id}"}


def open_tickets() -> list[RecordTicket]:
    """開いている札（写しが、自分の札に知らせの無い差の持ち主を探すのに読む）。"""
    return [t for t in _OPEN_TICKETS.values() if not t.closed]


def parse_header(value: str | None) -> tuple[bool, RecordTicket | None]:
    """ヘッダの値を読む。``(合言葉が合ったか, 開いている札)``。

    非 ASCII・壊れた値でも例外を出さない（合わない物として扱う）。合言葉が合っても、札が閉じて
    いる・登録に無ければ札は ``None``（呼び手は合言葉が合ったことを見て、新しい札を開かない）。
    """
    if not value or "." not in value:
        return False, None
    try:
        secret, _, tid = value.partition(".")
        if not secrets.compare_digest(secret.encode("utf-8"), _PROCESS_SECRET.encode("utf-8")):
            return False, None
    except Exception:
        return False, None
    t = _OPEN_TICKETS.get(tid)
    return True, (t if t is not None and not t.closed else None)


def adopt_from_header(value: str | None) -> RecordTicket | None:
    """ヘッダの値から、開いている札を取る。合言葉が合わない・札が閉じていれば ``None``。

    外から来た要求は合言葉を知らないので、ここを通らない（機械の公開に人の確かめが付かない）。
    """
    return parse_header(value)[1]
