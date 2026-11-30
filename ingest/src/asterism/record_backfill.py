"""型の前からある物に、当時の痕跡から記録を付ける（P0 Step 3）。

契約 ``prP0-step3-contract.md`` §0〜§9。最初の写し（T0）が「置かれた・``pre-model``」だけを
置いた物について、**当時の痕跡から言える事だけ**を記録に足す。

* 人が決めた（人の操作の正に痕跡が在る）→ 提案と確かめ（``decided-by-person``・``rec:basis
  "pre-model"``・``rec:era "pre-model"``・``settled``）
* 誰も決めていない・分からない → 確かめは作らない。**出どころの見立て**（``rec:OriginReading``）を
  1 件足す（置いた記録の ``pre-model`` は書き換えない）
* 「人が見て確かめた」は 1 件も付けない。推測で埋めない。今の正（ストアの線・用語・版・目録・台帳・
  話のファイル・``meta.json``）には何も書かない。書くのは記録のグラフだけ

分け方は :func:`classify` の 1 つだけ（下見・実行・検査 X5 が同じ関数を使う）。ファイルを読む所は
呼び手（api）が :data:`InputsReader` で渡す（ingest は api を知らない）。

何度走らせても同じ: 記録の ID は当時の欄から決まり、書いた時刻・まとまりの始まりは T0 に固定する。
小分けの更新ごとに、置かれているかの写しと同じ錠を取り、既に在る記録は ID で飛ばす。
"""

from __future__ import annotations

import asyncio
import re
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from asterism import record_store as rs
from asterism import record_ticket as rt
from asterism import records as rec
from asterism import relation_catalog
from asterism.crosswalk import XW
from asterism.dataset_summary import DEMO_DATASET_ID

# ---------------------------------------------------------------------------
# 内訳（返す物の列）

BUCKET_DECIDED: Final[str] = "decided"  # 人が決めた
BUCKET_DENIED: Final[str] = "denied"  # 人が「違う」と決めた（台帳）
BUCKET_MACHINE: Final[str] = rec.ORIGIN_MACHINE_ADDED  # 機械が足した
BUCKET_BUILT_IN: Final[str] = rec.ORIGIN_BUILT_IN  # 同梱
BUCKET_UNREVIEWED: Final[str] = rec.ORIGIN_UNREVIEWED_SOURCE  # 人の確認なしで入った
BUCKET_COVERED: Final[str] = "covered-by-pair"  # 台帳の組の確かめが覆う線（組が数える）
UNKNOWN_PREFIX: Final[str] = "unknown:"  # 分からない（理由ごと）

#: 理由の符号（契約 §3・§9）
R_GROUNDING: Final[str] = "grounding-line"
R_UPPER: Final[str] = "upper-applied"
R_KT: Final[str] = "kt-term"
R_BUILTIN_CATALOG: Final[str] = "builtin-catalog"
R_KNOWLEDGE_COPY: Final[str] = "knowledge-copy"
R_SAMPLE: Final[str] = "sample"
R_NO_META: Final[str] = "no-meta"
R_REPUBLISHED: Final[str] = "republished-or-resynced"
R_LEDGER_GONE: Final[str] = "ledger-gone"
R_CHAT_GONE: Final[str] = "chat-gone"
R_OTHER_BATCH: Final[str] = "other-batch"
R_NO_TIME: Final[str] = "no-time"
R_UNMAPPED: Final[str] = "unmapped-row"
R_NO_BATCH: Final[str] = "no-batch"
R_THEME_EXTENDED: Final[str] = "theme-extended"
R_AFTER_T0: Final[str] = "after-t0"
R_DATASET_GONE: Final[str] = "dataset-gone"
#: まとまりが無く、データセットの語を端点に持つ線（人がつながりを作った線でも、人だと言えない）
R_DATASET_NO_BATCH: Final[str] = "dataset-line-no-batch"
#: 相談の図（``chat-<ID>``）の線で、データセットの語を端点に持つ物（当てはめの控えと合わない）
R_DATASET_CONSULT: Final[str] = "dataset-line-consult"

#: まとめて確定したか・1 本ずつか（``rec:detail``）
DETAIL_ONE_BY_ONE: Final[str] = "one-by-one"
DETAIL_WHOLE_REPLY: Final[str] = "whole-reply"
DETAIL_SWEPT: Final[str] = "swept"
DETAIL_SAME_REQUEST: Final[str] = "same-request"

_CHUNK: Final[int] = 150  # 1 回の更新に入れる確かめの宣言の数
_KT_RE = re.compile(r"^kt_[0-9a-f]{12}$")
_CHAT_BATCH_RE = re.compile(r"^(c[a-z0-9]{8,12}):(t\d+)$")
_THEME_BATCH_RE = re.compile(r"^[^@\s]+@\d{4}-\d{2}-\d{2}")
_PAPER_SENTENCE = "/papers/resource/"
#: データセットの ontology の語（``<base>/datasets/<名前>/ontology#<語>``。base は設定で変わる）
_DATASET_WORD_RE = re.compile(r"/datasets/[^/#]+/ontology#")
_PROV: Final[str] = "http://www.w3.org/ns/prov#"
_XSD: Final[str] = "http://www.w3.org/2001/XMLSchema#"


class NotReady(RuntimeError):
    """最初の写し（T0）がまだ済んでいない。"""


class WrongRegistry(RuntimeError):
    """registry の場所が違うようです（ストアに ``pre-model`` の版が在るのに、読めたデータセットが
    0）。何も書かない。メッセージに場所の名前は入れない。"""


class ConfirmerMismatch(RuntimeError):
    """最初に実行したときと違う確かめる人（``local-user``／``key-holder``）での実行は断る。"""


# ---------------------------------------------------------------------------
# 入力（呼び手が読んで渡す）


@dataclass
class BackfillInputs:
    """人の操作の正（registry のファイル）を、**厳密に**読んだ物。

    読めない物は飛ばして件数・名前を持つ（壊れたファイルを空として扱わない）。
    """

    ledgers: list[dict[str, Any]] = field(default_factory=list)  # 取り込み元ごとの台帳
    unreadable_ledgers: int = 0
    chats: list[dict[str, Any]] = field(default_factory=list)  # 話のファイル
    unreadable_chats: int = 0
    unreadable_chat_ids: frozenset[str] = frozenset()  # 読めない話の id（ファイル名）
    themes: list[dict[str, Any]] = field(default_factory=list)  # ``themes.json`` のテーマ
    themes_readable: bool = True
    #: データセットの ID → ``meta.json``。ファイルが無ければ ``None``（削除したデータセット等）
    metas: dict[str, dict[str, Any] | None] = field(default_factory=dict)
    unreadable_metas: frozenset[str] = frozenset()
    #: registry の根そのものが読めない（権限が無いなど）。「場所が違う」ではなく「読めない」
    unreadable_root: bool = False
    #: ``upper.json`` が在って読めたデータセット（空のファイルも「項目なし」で読めた物）
    upper_datasets: frozenset[str] = frozenset()
    unreadable_uppers: frozenset[str] = (
        frozenset()
    )  # 読めない ``upper.json``（当てはめの見分けが欠ける）
    #: データセットの ID → ``upper.json`` の項目
    uppers: dict[str, list[dict[str, Any]]] = field(default_factory=dict)


InputsReader = Callable[[], Awaitable[BackfillInputs]]


# ---------------------------------------------------------------------------
# ストアの読み（今の正）


@dataclass(frozen=True)
class LineRow:
    fact: rt.FactRef
    source: str
    target: str
    relation: str
    by: str | None
    batch: str | None
    reason: str
    at: str | None  # 正規化済み・無ければ None
    evidence: tuple[str, ...]


@dataclass(frozen=True)
class TermRow:
    fact: rt.FactRef
    iri: str
    labels: frozenset[str]
    drafted_by: str | None
    confirmed_at: str | None
    generated_at: str | None


@dataclass(frozen=True)
class VersionRow:
    fact: rt.FactRef
    dataset_id: str
    live_graph: str


@dataclass(frozen=True)
class CatalogRow:
    fact: rt.FactRef
    iri: str
    builtin: bool
    added_by: str | None
    generated_at: str | None
    retired_at: str | None


@dataclass
class StoreView:
    lines: dict[str, LineRow] = field(default_factory=dict)
    terms: dict[str, TermRow] = field(default_factory=dict)
    versions: dict[str, VersionRow] = field(default_factory=dict)
    catalog: dict[str, CatalogRow] = field(default_factory=dict)
    vocab_terms: frozenset[str] = frozenset()  # 共通の語彙の用語の IRI（全部）
    label_to_terms: dict[str, set[str]] = field(default_factory=dict)
    #: データセットの ontology の語（線の端点）→ その語を持つ ontology のグラフのデータセットの ID。
    #: データセットを削除すると ontology のグラフが無くなり、語は空の集合になる
    dataset_words: dict[str, frozenset[str]] = field(default_factory=dict)


def _time_or_none(value: str) -> str | None:
    if not value:
        return None
    t = rec.normalize_time(value)
    return None if t == rec.UNKNOWN_TIME else t


def _tail(iri: str) -> str:
    return iri.rsplit("#", 1)[-1].rsplit("/", 1)[-1]


async def _read_dataset_words(client: Any, view: StoreView) -> None:
    """線の端点のうち、データセットの ontology の語の形の物が、今どのデータセットの ontology の
    グラフに居るか（居なければ、そのデータセットは削除済み）。"""
    from asterism import substrate

    unsafe = '<>"{}|\\^` \n\r\t'
    words = sorted(
        {
            x
            for ln in view.lines.values()
            for x in (ln.source, ln.target)
            if _DATASET_WORD_RE.search(x) and not any(c in x for c in unsafe)
        }
    )
    found: dict[str, set[str]] = {w: set() for w in words}
    base = substrate.ONTOLOGY_GRAPH_BASE
    for i in range(0, len(words), 150):
        values = " ".join(f"<{w}>" for w in words[i : i + 150])
        rows = await rs._rows(
            client,
            f"SELECT DISTINCT ?s ?g WHERE {{ GRAPH ?g {{ ?s ?p ?o }} VALUES ?s {{ {values} }} "
            f'FILTER(STRSTARTS(STR(?g), "{base}")) }}',
        )
        for b in rows:
            found[rs._v(b, "s")].add(rs._v(b, "g")[len(base) :])
    view.dataset_words = {w: frozenset(d) for w, d in found.items()}


async def read_store_view(client: Any) -> StoreView:
    """今の正（4 種類）を、記録を付けるのに要る欄つきで読む（読むだけ）。"""
    from asterism import relation_store, shared_vocab
    from asterism.crosswalk_runtime import ALIGNMENT_GRAPH

    view = StoreView()
    # 線
    rows = await rs._rows(
        client,
        f"SELECT ?n ?s ?t ?r ?db ?b ?re ?at WHERE {{ GRAPH <{ALIGNMENT_GRAPH}> {{ "
        f"?n a <{XW}Alignment> ; <{XW}alignSource> ?s ; <{XW}alignTarget> ?t ; "
        f"<{XW}alignRelation> ?r . OPTIONAL {{ ?n <{XW}draftedBy> ?db }} "
        f"OPTIONAL {{ ?n <{XW}batch> ?b }} OPTIONAL {{ ?n <{XW}reason> ?re }} "
        f"OPTIONAL {{ ?n <{_PROV}endedAtTime> ?at }} }} }}",
    )
    ev_rows = await rs._rows(
        client,
        f"SELECT ?n ?e WHERE {{ GRAPH <{ALIGNMENT_GRAPH}> {{ ?n a <{XW}Alignment> ; "
        f"<{_PROV}wasDerivedFrom> ?e }} }}",
    )
    evidence: dict[str, list[str]] = defaultdict(list)
    for b in ev_rows:
        evidence[rs._v(b, "n")].append(rs._v(b, "e"))
    for b in rows:
        s, t, r = rs._v(b, "s"), rs._v(b, "t"), rs._v(b, "r")
        if not (s and t and r):
            continue
        fact = rt.line_fact(s, r, t)
        view.lines[fact.id] = LineRow(
            fact=fact,
            source=s,
            target=t,
            relation=r,
            by=rs._v(b, "db") or None,
            batch=rs._v(b, "b") or None,
            reason=rs._v(b, "re"),
            at=_time_or_none(rs._v(b, "at")),
            evidence=tuple(sorted(evidence.get(rs._v(b, "n"), []))),
        )
    await _read_dataset_words(client, view)
    # 用語
    rows = await rs._rows(
        client,
        f"SELECT ?s ?l ?db ?ca ?ga WHERE {{ GRAPH <{shared_vocab.SHARED_VOCAB_GRAPH}> {{ "
        f"?s a ?ty . VALUES ?ty {{ <http://www.w3.org/2000/01/rdf-schema#Class> "
        f"<http://www.w3.org/1999/02/22-rdf-syntax-ns#Property> }} "
        f"OPTIONAL {{ ?s <http://www.w3.org/2000/01/rdf-schema#label> ?l }} "
        f"OPTIONAL {{ ?s <{XW}draftedBy> ?db }} OPTIONAL {{ ?s <{XW}confirmedAt> ?ca }} "
        f"OPTIONAL {{ ?s <{_PROV}generatedAtTime> ?ga }} }} }}",
    )
    acc: dict[str, dict[str, Any]] = {}
    for b in rows:
        iri = rs._v(b, "s")
        d = acc.setdefault(iri, {"labels": set(), "db": None, "ca": None, "ga": None})
        if rs._v(b, "l"):
            d["labels"].add(rs._v(b, "l"))
        for k, name in (("db", "db"), ("ca", "ca"), ("ga", "ga")):
            if rs._v(b, name):
                d[k] = rs._v(b, name)
    label_to_terms: dict[str, set[str]] = defaultdict(set)
    for iri, d in sorted(acc.items()):
        fact = rt.term_fact(iri)
        view.terms[fact.id] = TermRow(
            fact=fact,
            iri=iri,
            labels=frozenset(d["labels"]),
            drafted_by=d["db"],
            confirmed_at=_time_or_none(d["ca"] or ""),
            generated_at=_time_or_none(d["ga"] or ""),
        )
        for lab in d["labels"]:
            label_to_terms[lab].add(iri)
    view.vocab_terms = frozenset(acc)
    view.label_to_terms = dict(label_to_terms)
    # 版
    for fid, f in (await rs.read_store_facts(client, rt.KIND_VERSIONS)).items():
        did, lg = f.parts
        view.versions[fid] = VersionRow(fact=f, dataset_id=did, live_graph=lg)
    # 目録の項目
    rows = await rs._rows(
        client,
        f"SELECT ?s ?bi ?ab ?ga ?ra WHERE {{ GRAPH <{relation_store.CATALOG_GRAPH}> {{ "
        f"?s a <{relation_store.RELATION_ENTRY}> . OPTIONAL {{ ?s <{XW}builtin> ?bi }} "
        f"OPTIONAL {{ ?s <{XW}addedBy> ?ab }} OPTIONAL {{ ?s <{_PROV}generatedAtTime> ?ga }} "
        f"OPTIONAL {{ ?s <{XW}retiredAt> ?ra }} }} }}",
    )
    for b in rows:
        iri = rs._v(b, "s")
        if not iri:
            continue
        fact = rt.catalog_fact(iri)
        view.catalog[fact.id] = CatalogRow(
            fact=fact,
            iri=iri,
            builtin=rs._v(b, "bi") == "true",
            added_by=rs._v(b, "ab") or None,
            generated_at=_time_or_none(rs._v(b, "ga")),
            retired_at=_time_or_none(rs._v(b, "ra")),
        )
    return view


# ---------------------------------------------------------------------------
# 分けた結果


@dataclass(frozen=True)
class Add:
    """足す提案と確かめ 1 件（``confirm``）か、確かめだけ（``deny``・``retire``）。"""

    fact: rt.FactRef
    verb: str
    at: str  # 確かめた時刻（正規化済み・T0 より前）
    entry: str
    batch_key: str
    says: str = "relation"
    proposer: tuple[str, str] = (rec.AGENT_UNKNOWN, "unknown")
    detail: str = ""
    replaces: tuple[rt.FactRef, ...] = ()
    resolution_line: rt.FactRef | None = None  # 台帳の組の結び先の線

    def identity(self) -> tuple[Any, ...]:
        return (
            self.fact.id,
            self.verb,
            self.at,
            self.says,
            self.entry,
            self.batch_key,
            self.proposer,
        )

    def proposal_id(self) -> str:
        agent = rec.agent_id(self.proposer[0], self.proposer[1], False)
        return rec.proposal_id(
            self.says, self.fact.id, agent, rec.batch_id(self.entry, self.batch_key)
        )

    def confirmation_id(self) -> str:
        target = self.proposal_id() if self.verb == rec.VERB_CONFIRM else self.fact.id
        return rec.confirmation_id(self.verb, target, self.at)


@dataclass(frozen=True)
class Reading:
    fact: rt.FactRef
    origin: str
    reason: str


@dataclass
class Plan:
    """:func:`classify` の結果。足す記録と、種類 × 内訳の件数。"""

    t0: str
    adds: list[Add] = field(default_factory=list)
    readings: list[Reading] = field(default_factory=list)
    counts: Counter[tuple[str, str]] = field(default_factory=Counter)
    examples: dict[tuple[str, str], list[str]] = field(default_factory=lambda: defaultdict(list))
    #: 読めない入力のせいで、今回は決めずに飛ばした事実の数（済んだ印を付けない理由）
    pending: int = 0
    unreadable: dict[str, int] = field(default_factory=dict)
    #: 確かめる人（最初に実行したときの人。ID に入るので、あとから変えない）
    confirmer: tuple[str, str] = (rec.AGENT_PERSON, "local-user")

    def count(self, kind: str, bucket: str, fact: rt.FactRef | None = None) -> None:
        self.counts[(kind, bucket)] += 1
        if fact is not None and len(self.examples[(kind, bucket)]) < 3:
            self.examples[(kind, bucket)].append(
                rs.display_name({"kind": fact.kind, "parts": list(fact.parts)})
            )

    def summary(self) -> dict[str, dict[str, int]]:
        out: dict[str, dict[str, int]] = {}
        for (kind, bucket), n in sorted(self.counts.items()):
            out.setdefault(kind, {})[bucket] = n
        return out

    def examples_out(self) -> dict[str, dict[str, list[str]]]:
        out: dict[str, dict[str, list[str]]] = {}
        for (kind, bucket), ex in sorted(self.examples.items()):
            out.setdefault(kind, {})[bucket] = list(ex)
        return out


def _proposer_for(by: str | None, confirmer: tuple[str, str]) -> tuple[str, str]:
    if by == "human":
        return confirmer
    if by == "ai":
        return (rec.AGENT_AI, "unknown-model")
    if by == "machine":
        return (rec.AGENT_MACHINE, "unknown")
    return (rec.AGENT_UNKNOWN, "unknown")


# ---------------------------------------------------------------------------
# 話のファイルの読み（B2〜B4）


def _rel_names(line_relation: str) -> set[str]:
    return {line_relation, relation_catalog.pred_to_rel().get(line_relation, "")} - {""}


def _same_triple(a: tuple[str, str, str], b: tuple[str, str, str]) -> bool:
    """(端点 1, 端点 2, 関係)。端点の向きは問わない（向きが無い関係で入れ替わる）。"""
    return a[2] == b[2] and (a[:2] == b[:2] or (a[0], a[1]) == (b[1], b[0]))


@dataclass
class _Turn:
    sid: str
    data: dict[str, Any]

    @property
    def batch(self) -> str:
        return str(self.data.get("batch") or "")

    @property
    def state(self) -> str:
        return str(self.data.get("state") or "")

    @property
    def reply(self) -> dict[str, Any]:
        r = self.data.get("reply")
        return r if isinstance(r, dict) else {}

    @property
    def commit(self) -> dict[str, Any]:
        c = self.data.get("commit")
        return c if isinstance(c, dict) else {}

    @property
    def attachment(self) -> dict[str, Any]:
        a = self.data.get("attachment")
        return a if isinstance(a, dict) else {}


class _ChatIndex:
    """話のファイルの索引。まとまりの文字列（``<話>:<手番>``）から手番を引く。"""

    def __init__(self, chats: Iterable[dict[str, Any]]) -> None:
        self.sessions: dict[str, list[_Turn]] = {}
        self.by_batch: dict[str, _Turn] = {}
        for sess in chats:
            sid = str(sess.get("id") or "")
            turns = [_Turn(sid, t) for t in sess.get("turns") or [] if isinstance(t, dict)]
            self.sessions[sid] = turns
            for t in turns:
                if t.batch:
                    self.by_batch.setdefault(t.batch, t)

    def turn_rows(self, turn: _Turn) -> list[dict[str, Any]]:
        if turn.state == "reverted":
            return []
        return [c for c in turn.data.get("confirmed") or [] if isinstance(c, dict)]

    # ---- 版（B4）
    def attached_versions(self, dataset_id: str) -> list[tuple[_Turn, str | None]]:
        """この版を添えた手番の ✓（取り消されていない）。``(手番, ✓ で公開した時刻)``。"""
        out: list[tuple[_Turn, str | None]] = []
        for turns in self.sessions.values():
            for t in turns:
                if t.state != "confirmed":
                    continue
                if dataset_id in (t.attachment.get("dataset_id"), t.commit.get("dataset_id")):
                    out.append((t, _time_or_none(str(t.commit.get("published_at") or ""))))
        return out

    # ---- 操作の再生（規則 6）
    def concept_keys(self, sid: str) -> dict[str, str]:
        keys: dict[str, str] = {}
        for t in self.sessions.get(sid, []):
            for op in t.reply.get("ops") or []:
                if isinstance(op, dict) and op.get("op") == "add_concept" and op.get("key"):
                    keys[str(op["key"])] = str(op.get("label_ja") or "")
        return keys

    def relation_ops(self, sid: str) -> list[tuple[_Turn, dict[str, Any]]]:
        out: list[tuple[_Turn, dict[str, Any]]] = []
        for t in self.sessions.get(sid, []):
            for op in t.reply.get("ops") or []:
                if isinstance(op, dict) and op.get("op") == "add_relation":
                    out.append((t, op))
        return out


# ---------------------------------------------------------------------------
# 分け方


@dataclass
class _Ctx:
    t0: str
    confirmer: tuple[str, str]
    store: StoreView
    inputs: BackfillInputs
    chat: _ChatIndex
    live_facts: frozenset[str]
    plan: Plan
    pair_lines: set[str]  # 台帳の確認済みの組が結ぶ線（線の事実の ID）
    #: 台帳の確認が T0 以降の組が結ぶ線（確かめは生きた記録が持つ）
    late_pair_lines: set[str]
    #: 確かめの記録が 1 件でも在る事実（見立ては作らない）
    confirmed_facts: frozenset[str]
    #: (関係, 当てはめの時刻) → [(語, drafted_by, データセットの ID)]
    upper_index: dict[tuple[str, str], list[tuple[str, str, str]]]
    #: (端点の集合, 関係) → 線の行
    line_index: dict[tuple[frozenset[str], str], list[LineRow]]
    themes_by_at: dict[str, list[dict[str, Any]]]

    def before_t0(self, at: str | None) -> bool:
        return at is not None and at < self.t0


def classify(
    t0: str,
    store: StoreView,
    inputs: BackfillInputs,
    *,
    pre_model: Mapping[str, str],
    live_facts: Iterable[str] = (),
    confirmed_facts: Iterable[str] = (),
    confirmer: tuple[str, str] = (rec.AGENT_PERSON, "local-user"),
) -> Plan:
    """事実ごとに「足す記録」か「見立て」と理由を決める。**下見・実行・検査が同じ関数を使う**。

    ``pre_model`` は、最初の写しが ``pre-model`` として置いた事実（ID → 種類）。``live_facts`` は、
    型のあとの生きた確かめが既に付いている事実（足さない）。``confirmed_facts`` は、確かめの記録が
    1 件でも在る事実（**見立ては、確かめの記録が 1 件も無い事実にだけ作る**）。読むだけ・書かない。
    """
    t0n = rec.normalize_time(t0)
    plan = Plan(t0=t0n)
    plan.unreadable = {
        "ledgers": inputs.unreadable_ledgers,
        "chats": inputs.unreadable_chats,
        "metas": len(inputs.unreadable_metas) + len(inputs.unreadable_uppers),
        "themes": 0 if inputs.themes_readable else 1,
    }
    themes_by_at: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for th in inputs.themes:
        at = _time_or_none(str(th.get("created_at") or ""))
        if at:
            themes_by_at[at].append(th)
    upper_index: dict[tuple[str, str], list[tuple[str, str, str]]] = defaultdict(list)
    for ds, items in inputs.uppers.items():
        for it in items:
            at = _time_or_none(str(it.get("applied_at") or ""))
            if at:
                upper_index[(str(it.get("relation") or ""), at)].append(
                    (str(it.get("term") or ""), str(it.get("drafted_by") or ""), ds)
                )
    line_index: dict[tuple[frozenset[str], str], list[LineRow]] = defaultdict(list)
    for ln in store.lines.values():
        line_index[(frozenset((ln.source, ln.target)), ln.relation)].append(ln)
    ctx = _Ctx(
        t0=t0n,
        confirmer=confirmer,
        store=store,
        inputs=inputs,
        chat=_ChatIndex(inputs.chats),
        live_facts=frozenset(live_facts),
        plan=plan,
        pair_lines=set(),
        late_pair_lines=set(),
        confirmed_facts=frozenset(confirmed_facts) | frozenset(live_facts),
        upper_index=upper_index,
        line_index=line_index,
        themes_by_at=themes_by_at,
    )
    _classify_ledgers(ctx)
    _classify_lines(ctx, pre_model)
    _classify_terms(ctx, pre_model)
    _classify_versions(ctx, pre_model)
    _classify_catalog(ctx, pre_model)
    # 同じ記録を 2 度足さない（順を決めて返す）
    uniq: dict[tuple[Any, ...], Add] = {}
    for a in plan.adds:
        uniq.setdefault(a.identity(), a)
    # 根拠の追加は、同じ事実・同じ時刻・同じ入口とまとまりに「置いた」確かめが既に在るなら足さない
    # （同じ ✓ の同じ中身。引き継いだ線・同じ手番が根拠も足した線）
    same = {
        (a.fact.id, a.at, a.entry, a.batch_key)
        for a in uniq.values()
        if a.says != "evidence-added" and a.verb == rec.VERB_CONFIRM
    }
    uniq = {
        k: a
        for k, a in uniq.items()
        if not (a.says == "evidence-added" and (a.fact.id, a.at, a.entry, a.batch_key) in same)
    }
    plan.adds = sorted(
        uniq.values(), key=lambda a: (a.entry, a.batch_key, a.fact.id, a.verb, a.at, a.says)
    )
    plan.readings = sorted(plan.readings, key=lambda r: r.fact.id)
    return plan


def _reading(ctx: _Ctx, kind: str, fact: rt.FactRef, origin: str, reason: str, bucket: str) -> None:
    """見立てを足す（件数も）。**確かめの記録が 1 件でも在る事実には作らない・数えない**。"""
    if fact.id in ctx.confirmed_facts:
        return
    ctx.plan.readings.append(Reading(fact, origin, reason))
    ctx.plan.count(kind, bucket, fact)


def _unknown(ctx: _Ctx, kind: str, fact: rt.FactRef, reason: str) -> None:
    _reading(ctx, kind, fact, rec.ORIGIN_UNKNOWN, reason, UNKNOWN_PREFIX + reason)


def _machine(ctx: _Ctx, kind: str, fact: rt.FactRef, reason: str) -> None:
    _reading(ctx, kind, fact, rec.ORIGIN_MACHINE_ADDED, reason, BUCKET_MACHINE)


def _pending(ctx: _Ctx) -> None:
    ctx.plan.pending += 1


def _after_t0(ctx: _Ctx, kind: str, fact: rt.FactRef) -> None:
    """時刻が T0 より後の物。型のあとの生きた確かめが付いていれば足さない（生きた記録が持つ）。
    付いていなければ、見立て ``unknown``（理由 ``after-t0``）。"""
    if fact.id not in ctx.live_facts:
        _unknown(ctx, kind, fact, R_AFTER_T0)


# ---- 台帳（B1）---------------------------------------------------------------------------


def _classify_ledgers(ctx: _Ctx) -> None:
    kind = rec.FACT_LEDGER_PAIR
    for led in ctx.inputs.ledgers:
        source = str(led.get("source") or "")
        pairs = led.get("pairs") or {}
        same_at: Counter[str] = Counter()
        for e in pairs.values():
            c = (e or {}).get("confirmed")
            if isinstance(c, dict):
                at = _time_or_none(str(c.get("at") or ""))
                if at:
                    same_at[at] += 1
        for pk, e in sorted(pairs.items()):
            if not isinstance(e, dict):
                continue
            c = e.get("confirmed")
            if isinstance(c, dict):
                _ledger_confirmed(ctx, kind, source, pk, e, c, same_at)
            for r in e.get("rejected") or []:
                if not isinstance(r, dict) or not r.get("rel"):
                    continue
                at = _time_or_none(str(r.get("at") or ""))
                fact = rt.ledger_pair_fact(source, pk, str(r["rel"]))
                if at is not None and at >= ctx.t0:
                    continue  # T0 のあとの「違う」は生きた記録が持つ
                if at is None:
                    ctx.plan.count(kind, UNKNOWN_PREFIX + R_NO_TIME)
                    continue
                assert at is not None
                ctx.plan.adds.append(Add(fact, rec.VERB_DENY, at, rec.ENTRY_KNOWLEDGE, source))
                ctx.plan.count(kind, BUCKET_DENIED, fact)


def _ledger_confirmed(
    ctx: _Ctx,
    kind: str,
    source: str,
    pk: str,
    e: dict[str, Any],
    c: dict[str, Any],
    same_at: Counter[str],
) -> None:
    rel = str(c.get("rel") or "")
    at = _time_or_none(str(c.get("at") or ""))
    if not rel or at is None:
        ctx.plan.count(kind, UNKNOWN_PREFIX + R_NO_TIME)
        return
    st0 = e.get("store")
    if at >= ctx.t0:
        # T0 のあとの確認は、生きた記録が持つ。結び先の線は ``after-t0``（``ledger-gone`` ではない）
        if isinstance(st0, dict) and st0.get("ok") and st0.get("line"):
            parts = str(st0["line"]).split("|")
            if len(parts) == 3 and all(parts):
                ctx.late_pair_lines.add(rt.line_fact(parts[0], parts[1], parts[2]).id)
        return
    fact = rt.ledger_pair_fact(source, pk, rel)
    by = e.get("by")
    if by == "user":
        proposer = ctx.confirmer
    elif by == "origin":
        proposer = (rec.AGENT_HOME, source)
    else:
        proposer = (rec.AGENT_AI, str(e.get("model") or "unknown-model"))
    line: rt.FactRef | None = None
    st = e.get("store")
    if isinstance(st, dict) and st.get("ok") and st.get("line"):
        parts = str(st["line"]).split("|")
        if len(parts) == 3 and all(parts):
            line = rt.line_fact(parts[0], parts[1], parts[2])
            ctx.pair_lines.add(line.id)
    ctx.plan.adds.append(
        Add(
            fact,
            rec.VERB_CONFIRM,
            at,
            rec.ENTRY_KNOWLEDGE,
            source,
            says="relation",
            proposer=proposer,
            detail=DETAIL_SAME_REQUEST if same_at[at] >= 2 else "",
            resolution_line=line,
        )
    )
    ctx.plan.count(kind, BUCKET_DECIDED, fact)


# ---- 線（B2・B3・B8）----------------------------------------------------------------------


@dataclass
class _Decision:
    verb: str  # "decide" | "machine" | "unknown" | "pending"
    reason: str = ""
    entry: str = rec.ENTRY_CHAT
    batch_key: str = ""
    proposer: tuple[str, str] = (rec.AGENT_UNKNOWN, "unknown")
    detail: str = ""
    at: str | None = None


def _classify_lines(ctx: _Ctx, pre_model: Mapping[str, str]) -> None:
    kind = rec.FACT_LINE
    store = ctx.store
    fids = sorted(f for f, k in pre_model.items() if k == rec.FACT_LINE and f in store.lines)
    supported: set[str] = set()
    for sid in sorted(ctx.chat.sessions):
        _supported_adds(ctx, sid, supported)
    for fid in fids:
        row = store.lines[fid]
        d = _classify_line(ctx, row)
        if d.verb == "pending":
            _pending(ctx)
        elif d.verb == "decide":
            at = d.at or row.at
            if not ctx.before_t0(at):
                _unknown(ctx, kind, row.fact, R_NO_TIME)
                continue
            assert at is not None
            ctx.plan.adds.append(
                Add(
                    row.fact,
                    rec.VERB_CONFIRM,
                    at,
                    d.entry,
                    d.batch_key or "pre-model",
                    says="relation",
                    proposer=d.proposer,
                    detail=d.detail,
                )
            )
            ctx.plan.count(kind, BUCKET_DECIDED, row.fact)
        elif fid in supported:
            ctx.plan.count(kind, BUCKET_DECIDED, row.fact)  # 根拠の追加の確かめが付く
        elif d.verb == "covered":
            ctx.plan.count(kind, BUCKET_COVERED, row.fact)
        elif d.verb == "after_t0":
            _after_t0(ctx, kind, row.fact)
        elif d.verb == "machine":
            _machine(ctx, kind, row.fact, d.reason)
        else:
            _unknown(ctx, kind, row.fact, d.reason)


def _alive_datasets(ctx: _Ctx, row: LineRow) -> tuple[list[str], set[str]]:
    """線の端点のうち、データセットの ontology の語（の形）の物と、その語が今居るデータセット
    （``meta.json`` が読めて在る物だけ。削除したデータセットは居ない）。"""
    words = [x for x in (row.source, row.target) if _DATASET_WORD_RE.search(x)]
    alive: set[str] = set()
    for x in words:
        alive |= {
            d
            for d in ctx.store.dataset_words.get(x, frozenset())
            if ctx.inputs.metas.get(d) is not None or d in ctx.inputs.unreadable_metas
        }
    return words, alive


def _upper_hit(ctx: _Ctx, row: LineRow, alive: set[str]) -> tuple[str, str] | None:
    """公開の副作用の当てはめ（そのデータセットの ``upper.json`` の ``applied_at`` が線の時刻と
    同じ）か。データセットの語を端点に持たない線は当てはめではない。"""
    if row.at is None or not alive:
        return None
    for term, drafted_by, ds in ctx.upper_index.get((row.relation, row.at), ()):
        if ds in alive and term in (row.source, row.target):
            return term, drafted_by
    return None


def _upper_reason(hit: tuple[str, str]) -> str:
    return f"{R_UPPER}:{hit[1]}" if hit[1] else R_UPPER


def _classify_line(ctx: _Ctx, row: LineRow) -> _Decision:
    batch = row.batch or ""
    m = _CHAT_BATCH_RE.match(batch)
    if batch.startswith("knowledge:"):
        if row.fact.id in ctx.pair_lines:
            return _Decision("covered")
        if row.fact.id in ctx.late_pair_lines:
            return _Decision("after_t0")
        if ctx.inputs.unreadable_ledgers:
            return _Decision("pending")
        return _Decision("unknown", R_LEDGER_GONE)
    if row.at is not None and row.at >= ctx.t0:
        return _Decision("after_t0")
    # データセットの ontology の語を端点に持つ線は、そのデータセットが今在るときだけ決める
    # （削除したデータセットの語の線は、どの道でも人にしない）
    words, alive = _alive_datasets(ctx, row)
    if words:
        if ctx.inputs.unreadable_root or any(d in ctx.inputs.unreadable_metas for d in alive):
            return _Decision("pending")
        if not alive:
            return _Decision("unknown", R_DATASET_GONE)
        if ctx.inputs.unreadable_uppers:
            return _Decision("pending")  # 当てはめの見分けが読めない
    # 話の手番のまとまり（``<話>:<手番>``）は、話の ✓ の道だけが書く
    if m:
        return _classify_chat_line(ctx, row, m.group(1), alive)
    # 公開の副作用の当てはめ（線の時刻が、端点のデータセットの ``upper.json`` の ``applied_at`` と
    # 同じ）の判定は、まとまりの形の判定（結べそうな線・相談の図・テーマ・そのほか）より先
    hit = _upper_hit(ctx, row, alive)
    if hit is not None:
        return _Decision("machine", _upper_reason(hit))
    if batch.startswith("suggest-"):
        return _Decision(
            "decide",
            entry=rec.ENTRY_SUGGESTED_LINES,
            batch_key=batch,
            proposer=(rec.AGENT_MACHINE, "suggested-lines"),
        )
    if batch.startswith("chat-"):
        # 相談の図で人が決めたと言えるのは、ホームの道（両端とも共通の語彙の用語）の線だけ。
        # データセットの語を端点に持つ線は、データセットの側の相談（``upper.json`` の項目）と
        # 区別が付かないので人にしない
        if words:
            return _Decision("unknown", R_DATASET_CONSULT)
        return _Decision(
            "decide",
            entry=rec.ENTRY_CONSULT,
            batch_key=batch,
            proposer=_proposer_for(row.by, ctx.confirmer),
        )
    # テーマの直の確定（線の時刻がテーマの確定の時刻と同じで、三つ組がそのテーマの関係に載る）
    if row.at is not None:
        if not ctx.inputs.themes_readable:
            return _Decision("pending")
        for th in ctx.themes_by_at.get(row.at, []):
            if _theme_has(th, row):
                return _theme_decision(ctx, row, batch)
    if batch and _THEME_BATCH_RE.match(batch):
        return _Decision("unknown", R_THEME_EXTENDED)
    if not batch:
        if row.by != "human":
            return _Decision("unknown", R_NO_BATCH)
        # 人だと言える根拠が在るときだけ人: 両端とも共通の語彙の用語（ホームの道で人がつながりを
        # 作った）。データセットの語を端点に持つ線は、当てはめの控えが読めても「合わないから人」
        # とは言えない（``PUT .../upper`` の置き換えで項目が消えた当てはめの線と区別が付かない）
        if row.source in ctx.store.vocab_terms and row.target in ctx.store.vocab_terms:
            return _Decision(
                "decide",
                entry=rec.ENTRY_MANUAL_LINE,
                batch_key="pre-model",
                proposer=ctx.confirmer,
            )
        if words:
            return _Decision("unknown", R_DATASET_NO_BATCH)
        return _Decision("unknown", R_UNMAPPED)
    return _Decision("unknown", R_OTHER_BATCH)


def _theme_has(theme: dict[str, Any], row: LineRow) -> bool:
    want = (row.source, row.target, row.relation)
    for r in theme.get("relations") or []:
        if not isinstance(r, dict):
            continue
        got = (str(r.get("from") or ""), str(r.get("to") or ""), str(r.get("relation") or ""))
        if _same_triple(want, got):
            return True
    return False


def _theme_decision(ctx: _Ctx, row: LineRow, batch: str) -> _Decision:
    if row.reason:
        return _Decision(
            "decide",
            entry=rec.ENTRY_CHAT,
            batch_key=batch or "pre-model",
            proposer=_proposer_for(row.by, ctx.confirmer),
        )
    outside = row.source not in ctx.store.vocab_terms or row.target not in ctx.store.vocab_terms
    if not row.evidence and outside:
        return _Decision("machine", R_GROUNDING)
    return _Decision("unknown", R_UNMAPPED)


def _classify_chat_line(ctx: _Ctx, row: LineRow, sid: str, alive: set[str]) -> _Decision:
    chat = ctx.chat
    batch = row.batch or ""
    if sid in ctx.inputs.unreadable_chat_ids:
        return _Decision("pending")
    turn = chat.by_batch.get(batch)
    if turn is None:
        # 話のファイル・手番が無い。この形のまとまりを書くのは話の ✓ の道だけで、接地の線は理由が
        # 無く端点が標準の語・結ぶ列と結べそうな線は誰が＝機械。なので欄から言える物は人が決めた
        inside_both = row.source in ctx.store.vocab_terms and row.target in ctx.store.vocab_terms
        if row.by in ("ai", "human") and (row.reason or inside_both):
            if row.at is None:
                return _Decision("unknown", R_NO_TIME)
            return _Decision(
                "decide",
                entry=rec.ENTRY_CHAT,
                batch_key=batch,
                proposer=_proposer_for(row.by, ctx.confirmer),
            )
        return _Decision("unknown", R_CHAT_GONE)
    at = row.at
    if at is None:
        return _Decision("unknown", R_NO_TIME)
    # 返事の ✓ の控え（1 行・返事全体）のどれが、この線の時刻と合うか
    detail = ""
    covered = False
    for c in chat.turn_rows(turn):
        if (
            str(c.get("batch") or turn.batch) == batch
            and _time_or_none(str(c.get("at") or "")) == at
        ):
            detail, covered = DETAIL_ONE_BY_ONE, True
    commit = turn.commit
    if turn.state == "confirmed" and commit and (str(commit.get("batch") or turn.batch) == batch):
        cat = _time_or_none(str(commit.get("at") or ""))
        if cat is None:
            covered = True  # 返事全体の ✓ に時刻が無い（表・結べそうな線の手番）。線の時刻を使う
        elif cat == at and not covered:
            detail, covered = DETAIL_WHOLE_REPLY, True
    if not covered:
        return _Decision("unknown", R_UNMAPPED)
    entry = rec.ENTRY_PAPER if turn.attachment.get("kind") == "paper" else rec.ENTRY_CHAT
    proposer = _proposer_for(row.by, ctx.confirmer)

    def decided(**kw: Any) -> _Decision:
        base = {"entry": entry, "batch_key": batch, "proposer": proposer, "detail": detail}
        return _Decision("decide", **{**base, **kw})

    # 1 結べそうな線の手番の控え
    for s in turn.reply.get("suggestions") or []:
        if isinstance(s, dict) and _same_triple(
            (row.source, row.target, row.relation),
            (str(s.get("subject") or ""), str(s.get("term") or ""), str(s.get("relation") or "")),
        ):
            return _Decision(
                "decide",
                entry=rec.ENTRY_SUGGESTED_LINES,
                batch_key=batch,
                proposer=(rec.AGENT_MACHINE, "suggested-lines"),
            )
    # 2 誰が＝機械で、表の添付の手番の「結ぶ列」に対応する
    if row.by == "machine":
        if _binding_hit(turn, row):
            return decided(proposer=(rec.AGENT_MACHINE, "bindings"), entry=rec.ENTRY_TABLE)
        return _Decision("machine", _upper_reason(_upper_hit(ctx, row, alive) or ("", "")))
    # 3 根拠が論文の文
    if any(_PAPER_SENTENCE in e for e in row.evidence):
        return decided(entry=rec.ENTRY_PAPER)
    # 4 理由がある
    if row.reason:
        return decided()
    # 5 両端とも共通の語彙の用語
    inside = row.source in ctx.store.vocab_terms and row.target in ctx.store.vocab_terms
    if inside:
        return decided()
    # 6 端点が共通の語彙の外（標準の語）。操作を再生して、線を言う操作が在るか見る
    return _replay(ctx, row, turn, decided)


def _binding_hit(turn: _Turn, row: LineRow) -> bool:
    binds: list[dict[str, Any]] = [
        b for b in turn.reply.get("bindings") or [] if isinstance(b, dict)
    ]
    run = turn.data.get("attach_run")
    if isinstance(run, dict):
        binds += [b for b in run.get("bindings_resolved") or [] if isinstance(b, dict)]
    for b in binds:
        if b.get("decided") not in (None, "bind"):
            continue
        if str(b.get("term") or "") not in (row.source, row.target):
            continue
        rel = str(b.get("relation") or "")
        if rel and rel not in _rel_names(row.relation):
            continue
        return True
    return False


def _replay(ctx: _Ctx, row: LineRow, turn: _Turn, decided: Callable[..., _Decision]) -> _Decision:
    store = ctx.store
    inside = [x for x in (row.source, row.target) if x in store.vocab_terms]
    outside = [x for x in (row.source, row.target) if x not in store.vocab_terms]
    if len(inside) != 1 or len(outside) != 1:
        return _Decision("unknown", R_UNMAPPED)
    term, other = inside[0], outside[0]
    keys = ctx.chat.concept_keys(turn.sid)
    # 鍵 → 表示名 → 用語。表示名が重なる（用語が 2 つ以上）・用語に対応する鍵が無いなら決まらない
    mapped = [k for k, lab in keys.items() if store.label_to_terms.get(lab) == {term}]
    if len(mapped) != 1 or any(
        len(store.label_to_terms.get(lab, ())) > 1 for k, lab in keys.items() if k in mapped
    ):
        return _Decision("unknown", R_UNMAPPED)
    key = mapped[0]
    names = _rel_names(row.relation)
    tail = re.split(r"[#/:]", other)[-1].lower()
    for t, op in ctx.chat.relation_ops(turn.sid):
        ends = (str(op.get("from") or ""), str(op.get("to") or ""))
        if key not in ends or str(op.get("rel") or "") not in names:
            continue
        far = ends[1] if ends[0] == key else ends[0]
        if re.split(r"[#/:]", far)[-1].lower() == tail:
            d = decided()
            if t.batch != turn.batch:
                d.detail = DETAIL_SWEPT
            return d
    return _Decision("machine", R_GROUNDING)


def _supported_adds(ctx: _Ctx, sid: str, out: set[str]) -> None:
    """根拠だけ足した線（``commit.supported``）の「根拠の追加」の提案と確かめ。"""
    for turn in ctx.chat.sessions.get(sid, []):
        commit = turn.commit
        if turn.state != "confirmed" or not commit:
            continue
        at = _time_or_none(str(commit.get("at") or ""))
        if not ctx.before_t0(at):
            continue
        assert at is not None
        batch = str(commit.get("batch") or turn.batch)
        for s in commit.get("supported") or []:
            if not isinstance(s, dict):
                continue
            want = (
                str(s.get("source") or ""),
                str(s.get("target") or ""),
                str(s.get("relation") or ""),
            )
            for row in ctx.line_index.get((frozenset(want[:2]), want[2]), ()):
                ctx.plan.adds.append(
                    Add(
                        row.fact,
                        rec.VERB_CONFIRM,
                        at,
                        rec.ENTRY_PAPER,
                        batch,
                        says="evidence-added",
                        proposer=_proposer_for(
                            {"ai": "ai", "human": "human"}.get(str(s.get("drafted_by"))),
                            ctx.confirmer,
                        ),
                        detail=DETAIL_WHOLE_REPLY,
                    )
                )
                out.add(row.fact.id)


# ---- 用語（B6）・目録（B7）・版（B4・B5）---------------------------------------------------


def _classify_terms(ctx: _Ctx, pre_model: Mapping[str, str]) -> None:
    kind = rec.FACT_TERM
    for fid in sorted(f for f, k in pre_model.items() if k == kind and f in ctx.store.terms):
        row = ctx.store.terms[fid]
        if _KT_RE.match(_tail(row.iri)):
            _machine(ctx, kind, row.fact, R_KT)
            continue
        if row.drafted_by == "ai" and row.confirmed_at:
            at, proposer = row.confirmed_at, (rec.AGENT_AI, "unknown-model")
        else:
            at, proposer = row.generated_at, ctx.confirmer
        if at is None:
            _unknown(ctx, kind, row.fact, R_NO_TIME)
        elif at >= ctx.t0:
            _after_t0(ctx, kind, row.fact)
        else:
            ctx.plan.adds.append(
                Add(
                    row.fact,
                    rec.VERB_CONFIRM,
                    at,
                    rec.ENTRY_VOCAB,
                    "pre-model",
                    says="term",
                    proposer=proposer,
                )
            )
            ctx.plan.count(kind, BUCKET_DECIDED, row.fact)


def _classify_catalog(ctx: _Ctx, pre_model: Mapping[str, str]) -> None:
    kind = rec.FACT_CATALOG_ITEM
    for fid in sorted(f for f, k in pre_model.items() if k == kind and f in ctx.store.catalog):
        row = ctx.store.catalog[fid]
        if row.builtin:
            _reading(ctx, kind, row.fact, rec.ORIGIN_BUILT_IN, R_BUILTIN_CATALOG, BUCKET_BUILT_IN)
            continue
        if row.added_by != "human":
            _unknown(ctx, kind, row.fact, R_UNMAPPED)
            continue
        at = row.generated_at
        if at is None:
            _unknown(ctx, kind, row.fact, R_NO_TIME)
        elif at >= ctx.t0:
            _after_t0(ctx, kind, row.fact)
        else:
            ctx.plan.adds.append(
                Add(
                    row.fact,
                    rec.VERB_CONFIRM,
                    at,
                    rec.ENTRY_RELATION_CATALOG,
                    "pre-model",
                    says="catalog-item",
                    proposer=ctx.confirmer,
                )
            )
            ctx.plan.count(kind, BUCKET_DECIDED, row.fact)
            if row.retired_at is not None and row.retired_at < ctx.t0:
                ctx.plan.adds.append(
                    Add(
                        row.fact,
                        rec.VERB_RETIRE,
                        row.retired_at,
                        rec.ENTRY_RELATION_CATALOG,
                        "pre-model",
                    )
                )


def _classify_versions(ctx: _Ctx, pre_model: Mapping[str, str]) -> None:
    kind = rec.FACT_DESIGN
    for fid in sorted(f for f, k in pre_model.items() if k == kind and f in ctx.store.versions):
        row = ctx.store.versions[fid]
        did = row.dataset_id
        if did in ctx.inputs.unreadable_metas or ctx.inputs.unreadable_root:
            _pending(ctx)
            continue
        meta = ctx.inputs.metas.get(did)
        if did == DEMO_DATASET_ID:
            # 同梱の見本のデータセットの ID（コードが知っている固定の ID）。印が無くても同梱
            _reading(ctx, kind, row.fact, rec.ORIGIN_BUILT_IN, R_SAMPLE, BUCKET_BUILT_IN)
            continue
        if meta is None:
            _unknown(ctx, kind, row.fact, R_NO_META)
            continue
        if meta.get("knowledge_source"):
            _reading(
                ctx,
                kind,
                row.fact,
                rec.ORIGIN_UNREVIEWED_SOURCE,
                R_KNOWLEDGE_COPY,
                BUCKET_UNREVIEWED,
            )
            continue
        if meta.get("sample"):
            _reading(ctx, kind, row.fact, rec.ORIGIN_BUILT_IN, R_SAMPLE, BUCKET_BUILT_IN)
            continue
        versions = [v for v in meta.get("versions") or [] if isinstance(v, dict)]
        current = meta.get("version")
        by_n = {v.get("version"): _time_or_none(str(v.get("promoted_at") or "")) for v in versions}
        decided_at: str | None = None
        # B4: 話に添えた表・論文の ✓ が公開した版が、今置かれている版であるとき
        for _turn, published in ctx.chat.attached_versions(did):
            if published is None:
                if len(versions) == 1 and by_n.get(current):
                    decided_at = by_n[current]
            elif by_n.get(current) == published:
                decided_at = published
        if decided_at is None and current == 1 and len(versions) <= 1:
            decided_at = by_n.get(1) or _time_or_none(str(meta.get("promoted_at") or ""))
            if decided_at is None:
                _unknown(ctx, kind, row.fact, R_NO_TIME)
                continue
        if decided_at is None:
            _unknown(ctx, kind, row.fact, R_REPUBLISHED)
            continue
        if decided_at >= ctx.t0:
            _after_t0(ctx, kind, row.fact)
            continue
        replaces: tuple[rt.FactRef, ...] = ()
        if isinstance(current, int) and current >= 2 and row.live_graph.endswith(f"/v{current}"):
            prev = row.live_graph[: -len(f"/v{current}")] + f"/v{current - 1}"
            replaces = (rt.design_fact(did, prev),)
        ctx.plan.adds.append(
            Add(
                row.fact,
                rec.VERB_CONFIRM,
                decided_at,
                rec.ENTRY_TABLE,
                f"pre-model:{did}",
                says="design",
                replaces=replaces,
            )
        )
        ctx.plan.count(kind, BUCKET_DECIDED, row.fact)


# ---------------------------------------------------------------------------
# 書く


async def _existing_ids(client: Any, class_name: str) -> set[str]:
    rows = await rs._rows(
        client,
        f"SELECT ?x WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ ?x a <{rec.rec(class_name)}> }} }}",
    )
    return {rs._v(b, "x").rsplit("/", 1)[-1] for b in rows}


async def pre_model_facts(client: Any) -> dict[str, str]:
    """最新の置いた記録が「置かれた」で、出どころが ``pre-model`` の事実（ID → 種類）。"""
    _, _, placements, _ = await rs.load_for_fold(client)
    last: dict[str, tuple[Any, rec.PlacementRecord]] = {}
    for p in placements:
        key = (rec.normalize_time(p.at), 0 if p.outcome == rec.PLACED else 1, p.id)
        cur = last.get(p.fact)
        if cur is None or key > cur[0]:
            last[p.fact] = (key, p)
    index = await rs._fact_index(client)
    return {
        fid: index[fid]["kind"]
        for fid, (_, p) in last.items()
        if p.outcome == rec.PLACED and p.origin == rec.ORIGIN_PRE_MODEL and fid in index
    }


async def live_confirmed_facts(client: Any) -> set[str]:
    """型のあとの生きた確かめ（``rec:era`` が無い確かめ）が既に付いている事実。"""
    R = rec.rec
    rows = await rs._rows(
        client,
        f"SELECT DISTINCT ?f WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ "
        f"?c a <{R(rec.CLASS_CONFIRMATION)}> . FILTER NOT EXISTS {{ ?c <{R('era')}> ?e }} "
        f"{{ ?c <{R('of')}> ?p . ?p <{R('fact')}> ?f }} UNION {{ ?c <{R('aboutFact')}> ?f }} }} }}",
    )
    return {rs._v(b, "f").rsplit("/", 1)[-1] for b in rows}


async def confirmed_facts_any(client: Any) -> set[str]:
    """確かめの記録が 1 件でも在る事実（どの時期・どの状態でも）。見立ては、これに無い事実にだけ。
    台帳の組の確かめが結びで覆う線の事実も入れる（確かめが効いている線に見立てを付けない）。
    """
    R = rec.rec
    rows = await rs._rows(
        client,
        f"SELECT DISTINCT ?f WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ "
        f"?c a <{R(rec.CLASS_CONFIRMATION)}> . "
        f"{{ ?c <{R('of')}> ?p . ?p <{R('fact')}> ?f }} UNION {{ ?c <{R('aboutFact')}> ?f }} }} }}",
    )
    out = {rs._v(b, "f").rsplit("/", 1)[-1] for b in rows}
    # 結び（組 → 線）の組に確かめの記録が在るなら、その線も確かめが覆う
    covered = await rs._rows(
        client,
        f"SELECT DISTINCT ?f WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ "
        f"?r a <{R(rec.CLASS_RESOLUTION)}> ; <{R('pair')}> ?pair ; <{R('line')}> ?f . "
        f"?c a <{R(rec.CLASS_CONFIRMATION)}> . "
        f"{{ ?c <{R('of')}> ?p . ?p <{R('fact')}> ?pair }} UNION {{ ?c <{R('aboutFact')}> ?pair }} "
        f"}} }}",
    )
    return out | {rs._v(b, "f").rsplit("/", 1)[-1] for b in covered}


async def make_plan(
    client: Any,
    reader: InputsReader,
    *,
    confirmer: tuple[str, str] = (rec.AGENT_PERSON, "local-user"),
) -> Plan:
    """今の正と記録を読んで :func:`classify` を走らせる（読むだけ）。確かめる人は、最初に実行した
    ときの人が控えてあればそれ（ID に入るので、あとから変えない）。分け方は別スレッドで走らせる
    （イベントループを塞がない）。"""
    t0 = await rs.first_copy_done_at(client)
    if t0 is None:
        raise NotReady("the first copy (T0) is not done yet")
    confirmer = (await rs.backfill_confirmer(client)) or confirmer
    inputs = await reader()
    store = await read_store_view(client)
    pre = await pre_model_facts(client)
    if (
        any(k == rec.FACT_DESIGN for k in pre.values())
        and not inputs.metas
        and not inputs.unreadable_metas
    ):
        raise WrongRegistry("no dataset could be read from the registry")
    plan = await asyncio.to_thread(
        classify,
        t0,
        store,
        inputs,
        pre_model=pre,
        live_facts=await live_confirmed_facts(client),
        confirmed_facts=await confirmed_facts_any(client),
        confirmer=confirmer,
    )
    plan.confirmer = confirmer
    return plan


async def _reading_state(client: Any) -> dict[str, list[tuple[str, str, str]]]:
    """今ある見立て: 事実の ID → ``[(見立ての ID, 出どころ, 理由)]``。"""
    R = rec.rec
    rows = await rs._rows(
        client,
        f"SELECT ?r ?f ?o ?re WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ "
        f"?r a <{R(rec.CLASS_ORIGIN_READING)}> ; <{R('fact')}> ?f ; <{R('origin')}> ?o . "
        f"OPTIONAL {{ ?r <{R('reason')}> ?re }} }} }}",
    )
    out: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    for b in rows:
        out[rs._v(b, "f").rsplit("/", 1)[-1]].append(
            (rs._v(b, "r").rsplit("/", 1)[-1], rs._v(b, "o"), rs._v(b, "re"))
        )
    return out


async def reading_diff(client: Any, plan: Plan) -> tuple[list[Reading], list[str], list[str]]:
    """見立ては読み直せる。``(書く見立て, 消して足し直す見立ての ID, 消すだけの見立ての ID)``。

    今の分け方と違う見立て（出どころか理由が違う）は消して足し直す。**その事実に確かめの記録が
    1 件でも在る**（今回足す物を含む）事実の見立ては消す。確かめ・置いた記録は足すだけ。"""
    existing = await _reading_state(client)
    have_add = {a.fact.id for a in plan.adds}
    desired = {r.fact.id: r for r in plan.readings if r.fact.id not in have_add}
    confirmed = await confirmed_facts_any(client)
    to_write: list[Reading] = []
    replaced: list[str] = []
    stale: list[str] = []
    for fid, r in sorted(desired.items()):
        ex = existing.get(fid, [])
        if len(ex) == 1 and ex[0][1:] == (r.origin, r.reason):
            continue
        to_write.append(r)
        replaced += [n for n, _, _ in ex]
    for fid, ex in sorted(existing.items()):
        if fid not in desired and (fid in have_add or fid in confirmed):
            stale += [n for n, _, _ in ex]
    return to_write, replaced, stale


async def pending_adds(client: Any, plan: Plan) -> tuple[list[Add], list[Reading]]:
    """計画のうち、記録にまだ無い物（確かめは ID で・見立ては今の分け方と同じかで見る）。"""
    have_c = await _existing_ids(client, rec.CLASS_CONFIRMATION)
    adds = [a for a in plan.adds if a.confirmation_id() not in have_c]
    to_write, _, _ = await reading_diff(client, plan)
    return adds, to_write


async def pending_work(client: Any, plan: Plan) -> int:
    """下見が「足す・直す」と言う記録の数（検査 X5 の (c)）。"""
    adds, to_write = await pending_adds(client, plan)
    # 確かめの記録が在る事実に残っている見立ては、食い違いに数えない（効かないだけで、次に走らせた
    # ときに消える。Step 3 のあとに人が型の前の事実へ確かめを書くのは普通の操作）
    return len(adds) + len(to_write)


def _delete_readings(ids: list[str]) -> str:
    values = " ".join(f"<{rs._iri(rec.RESOURCE_READING, i)}>" for i in ids)
    return (
        f"DELETE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ ?r ?p ?o }} }} "
        f"WHERE {{ GRAPH <{rec.RECORDS_GRAPH}> {{ ?r ?p ?o }} VALUES ?r {{ {values} }} }}"
    )


async def ensure_confirmer(client: Any, confirmer: tuple[str, str]) -> None:
    """最初に実行したときの確かめる人を、済んだ印と同じ所に控える。違う人での実行は断る
    （確かめる人は記録の ID に入るので、CLI と API で別の記録にならないように）。"""
    async with rs._lock():
        stored = await rs.backfill_confirmer(client)
        if stored is None:
            await client.sparql_update(
                f"INSERT DATA {{ GRAPH <{rec.RECORDS_GRAPH}> {{ <{rs.BACKFILL_NODE}> "
                f"<{rs.BACKFILL_CONFIRMER_PROP}> {rs._lit(':'.join(confirmer))} }} }}"
            )
        elif stored != confirmer:
            raise ConfirmerMismatch("the confirmer differs from the first run")


def _reading_triples(r: Reading, t0: str) -> str:
    iri = rs._check_iri(rs._iri(rec.RESOURCE_READING, rec.reading_id(r.fact.id)))
    return (
        rs._fact_triples(r.fact)
        + f" <{iri}> <{rs._RDF_TYPE}> <{rec.rec(rec.CLASS_ORIGIN_READING)}> ; "
        f"<{rec.rec('fact')}> <{rs._iri(rec.RESOURCE_FACT, r.fact.id)}> ; "
        f"<{rec.rec('origin')}> {rs._lit(r.origin)} ; <{rec.rec('reason')}> {rs._lit(r.reason)} ; "
        f"<{_PROV}atTime> {rs._time_lit(t0)} ."
    )


def _resolution_triples(pair: rt.FactRef, line: rt.FactRef, t0: str) -> str:
    rid = rec.resolution_id(pair.id, line.id, t0)
    return (
        rs._fact_triples(line) + f" <{rs._iri(rec.RESOURCE_RESOLUTION, rid)}> <{rs._RDF_TYPE}> "
        f"<{rec.rec(rec.CLASS_RESOLUTION)}> ; "
        f"<{rec.rec('pair')}> <{rs._iri(rec.RESOURCE_FACT, pair.id)}> ; "
        f"<{rec.rec('line')}> <{rs._iri(rec.RESOURCE_FACT, line.id)}> ; "
        f"<{_PROV}atTime> {rs._time_lit(t0)} ."
    )


def _declaration(a: Add) -> rt.Declaration:
    common: dict[str, Any] = {
        "verb": a.verb,
        "fact": a.fact,
        "at": a.at,
        "kind": rec.KIND_DECIDED_BY_PERSON,
        "basis": rec.BASIS_PRE_MODEL,
        "era": rec.ERA_PRE_MODEL,
    }
    if a.verb == rec.VERB_CONFIRM:
        return rt.Declaration(
            **common,
            on="proposal",
            says=a.says,
            proposer=a.proposer,
            detail=a.detail,
            replaces=a.replaces,
        )
    return rt.Declaration(**common, on="fact")


async def write(
    client: Any,
    plan: Plan,
    *,
    confirmer: tuple[str, str] | None = None,
    chunk: int = _CHUNK,
) -> dict[str, int]:
    """計画を書く。**小分けの更新**（途中で止めても、走らせ直すと続きから）。更新ごとに、置かれて
    いるかの写しと同じ錠を取り、錠の中で既に在る記録を ID で見て飛ばす。書いた時刻・まとまりの
    始まりは T0 に固定する（``now`` を入れない）。"""
    t0 = plan.t0
    confirmer = confirmer or plan.confirmer
    await ensure_confirmer(client, confirmer)
    written = {"confirmations": 0, "readings": 0, "deleted_readings": 0, "updates": 0}
    groups: dict[tuple[str, str], list[Add]] = defaultdict(list)
    for a in plan.adds:
        groups[(a.entry, a.batch_key)].append(a)
    for (entry, bkey), items in sorted(groups.items()):
        for i in range(0, len(items), chunk):
            part = items[i : i + chunk]
            async with rs._lock():
                have = await _existing_ids(client, rec.CLASS_CONFIRMATION)
                todo = [a for a in part if a.confirmation_id() not in have]
                if not todo:
                    continue
                ticket = rt.RecordTicket(
                    kind=rt.TICKET_PERSON,
                    entry=entry,
                    batch_key=bkey,
                    confirmer=confirmer,
                    sender=(rec.AGENT_UNKNOWN, "unknown"),
                    opened_at=t0,
                )
                for a in todo:
                    ticket.declare(_declaration(a))
                body, confirmations, _ = rs._confirmation_triples(
                    ticket, t0, 0, state=rec.STATE_SETTLED
                )
                extra = " ".join(
                    _resolution_triples(a.fact, a.resolution_line, t0)
                    for a in todo
                    if a.resolution_line is not None
                )
                await client.sparql_update(
                    f"INSERT DATA {{ GRAPH <{rec.RECORDS_GRAPH}> {{ {body} {extra} }} }}"
                )
                written["confirmations"] += len(confirmations)
                written["updates"] += 1
    async with rs._lock():
        to_write, _, stale = await reading_diff(client, plan)
    if stale:
        async with rs._lock():
            await client.sparql_update(_delete_readings(stale))
            written["deleted_readings"] += len(stale)
            written["updates"] += 1
    for i in range(0, len(to_write), chunk * 4):
        part_r = to_write[i : i + chunk * 4]
        async with rs._lock():
            ids = {rec.reading_id(r.fact.id) for r in part_r}
            body = " ".join(_reading_triples(r, t0) for r in part_r)
            # 同じ更新の中で、消して足し直す（同じ ID の見立てが 2 つの値を持たない）
            drop = _delete_readings(sorted(ids))
            await client.sparql_update(
                f"{drop} ;\nINSERT DATA {{ GRAPH <{rec.RECORDS_GRAPH}> {{ {body} }} }}"
            )
            written["readings"] += len(part_r)
            written["updates"] += 1
    return written


async def mark_done(client: Any, t0: str) -> None:
    """済んだ印（``rec:backfillDoneAt``・値は T0）。読めない入力が 0 のときだけ呼ぶ。"""
    async with rs._lock():
        await client.sparql_update(
            f"INSERT DATA {{ GRAPH <{rec.RECORDS_GRAPH}> {{ "
            f"<{rs.BACKFILL_NODE}> <{rs.BACKFILL_PROP}> {rs._time_lit(t0)} }} }}"
        )


def report(
    plan: Plan,
    *,
    applied: bool,
    done: bool,
    to_add: tuple[int, int],
    written: dict[str, int] | None = None,
) -> dict[str, Any]:
    """返す物（下見も実行も同じ形）。"""
    return {
        "applied": applied,
        "done": done,
        "t0": plan.t0,
        "summary": plan.summary(),
        "examples": plan.examples_out(),
        "unreadable": dict(plan.unreadable),
        "pending": plan.pending,
        "to_add": {"confirmations": to_add[0], "readings": to_add[1]},
        "written": written,
        "confirmer": plan.confirmer[1],
    }


async def run(
    client: Any,
    reader: InputsReader,
    *,
    apply: bool = False,
    confirmer: tuple[str, str] = (rec.AGENT_PERSON, "local-user"),
) -> dict[str, Any]:
    """下見（既定）か実行。下見は何も書かない。実行は、読めない入力が 0 で飛ばした事実も 0 の
    ときだけ済んだ印を付ける。印が在っても、もう一度走らせられる（既に在る記録は ID で飛ばす）。"""
    stored = await rs.backfill_confirmer(client)
    if apply and stored is not None and stored != confirmer:
        raise ConfirmerMismatch("the confirmer differs from the first run")
    plan = await make_plan(client, reader, confirmer=confirmer)
    written: dict[str, int] | None = None
    if apply:
        written = await write(client, plan)
    clean = not any(plan.unreadable.values()) and plan.pending == 0
    if apply and clean:
        await mark_done(client, plan.t0)
    done = (await rs.backfill_done_at(client)) is not None
    todo_a, todo_r = await pending_adds(client, plan)
    return report(
        plan,
        applied=apply,
        done=done,
        to_add=(len(todo_a), len(todo_r)),
        written=written,
    )


__all__ = [
    "Add",
    "BackfillInputs",
    "ConfirmerMismatch",
    "InputsReader",
    "NotReady",
    "Plan",
    "Reading",
    "StoreView",
    "WrongRegistry",
    "classify",
    "make_plan",
    "mark_done",
    "pending_adds",
    "pending_work",
    "read_store_view",
    "report",
    "run",
    "write",
]
