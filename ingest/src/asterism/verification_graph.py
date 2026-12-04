# ruff: noqa: E501, RUF001
"""外側の確かめのグラフ ``…/graph/verification``（ADR ``proposal-confirmation-model.md`` §17・Step 6a）。

外側に在る物（線のノード・用語・版・関係の目録の項目・知識の束の写しの行）に、「いま効いている 1 つの
確かめ」の種類を添える小さいグラフ。内側の記録から写す役（:mod:`asterism.outer_mirror`）が作る
（内側には別に置かない）。語は ``vocab/verification#``。値の IRI ごとに ``rdfs:label``（ja・en）と
``rdfs:comment`` を同じグラフに置く（外から読める自己記述）。

写さない物: 記録の ID・まとまりの ID・話や手番の ID・提案した AI の名前・個人の名前・アカウント。
役（人か分からないか）だけを写す。確かめた時刻が分からない物は ``at`` を欄ごと置かない。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Final

from asterism import records as rec

BASE: Final[str] = "https://kumagallium.github.io/asterism/"
#: 外側の確かめのグラフ
GRAPH: Final[str] = BASE + "graph/verification"
#: 語の名前空間
NS: Final[str] = BASE + "vocab/verification#"

KIND: Final[str] = NS + "kind"
BASIS: Final[str] = NS + "basis"
ROLE: Final[str] = NS + "role"
AT: Final[str] = NS + "at"
VIA: Final[str] = NS + "via"
#: どの記録の時点で作ったか（このグラフ自身を主語にした 1 行。遅れを外から読めるように）
AS_OF: Final[str] = NS + "asOf"
RECORD_GENERATION: Final[str] = NS + "recordGeneration"
PROPERTIES: Final[tuple[str, ...]] = (KIND, BASIS, ROLE, AT, VIA, AS_OF, RECORD_GENERATION)

_RDFS = "http://www.w3.org/2000/01/rdf-schema#"
RDFS_LABEL: Final[str] = _RDFS + "label"
RDFS_COMMENT: Final[str] = _RDFS + "comment"
RDF_PROPERTY: Final[str] = "http://www.w3.org/1999/02/22-rdf-syntax-ns#Property"
RDF_TYPE: Final[str] = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
XSD_DATETIME: Final[str] = "http://www.w3.org/2001/XMLSchema#dateTime"

#: 知識の束の写しの行で、確認済みでない主語に添える内訳
UNREVIEWED_SOURCE: Final[str] = "unreviewedSource"

Row = tuple[str, str, str]

#: 値の名前 → (label ja, label en, comment ja, comment en)。比喩を使わない。
_TEXT: Final[dict[str, tuple[str, str, str, str]]] = {
    # 種類
    "seenByPerson": (
        "人が見て確かめた",
        "Confirmed by a person who saw it",
        "画面に出た中身と、人が確かめた中身が合っている。",
        "What the screen showed matches what the person confirmed.",
    ),
    "decidedByPerson": (
        "人が決めた",
        "Decided by a person",
        "人の操作はあったが、見た中身を確かめられない。内訳が理由を言う。",
        "A person acted, but what was shown cannot be checked. The basis gives the reason.",
    ),
    "passedByRule": (
        "決まりで通った",
        "Passed by a rule",
        "人が承認した決まりに合うので通った。",
        "It passed because it matched a rule that a person approved.",
    ),
    "fromHome": (
        "家から来た",
        "Came from home",
        "取り込み元（家）で確かめられた物を、そのまま受け取った。",
        "It was received as already confirmed at the source it was imported from (home).",
    ),
    "unverified": (
        "確かめなし",
        "Not verified",
        "人が確かめた記録が無い。内訳が、置かれた経緯を言う。",
        "There is no record of a person confirming it. The basis gives how it came to be here.",
    ),
    # 内訳
    "noFingerprint": (
        "見た中身の記録なし",
        "No record of the content shown",
        "人の操作はあったが、画面に出た中身を示す記録が無い。",
        "A person acted, but there is no record of the content that was shown.",
    ),
    "collapsed": (
        "折りたたまれていて見えていなかった",
        "Hidden in a collapsed part",
        "確定した行が、折りたたみの中で見えていなかった。",
        "The confirmed row was inside a collapsed part and was not visible.",
    ),
    "unnamed": (
        "名前が出ていなかった",
        "Not named on the screen",
        "確定した物の名前が、画面に出ていなかった。",
        "The name of the confirmed item was not shown on the screen.",
    ),
    "sweptByOtherTurn": (
        "ほかの返事の確定と一緒に決まった",
        "Decided together with another reply",
        "ほかの返事を確定した操作に含まれて、一緒に確定した。",
        "It was confirmed as part of an operation that confirmed another reply.",
    ),
    "noScreen": (
        "画面を通さず決まった",
        "Decided without a screen",
        "画面を通さず、API を直に呼んで決まった。",
        "It was decided by calling the API directly, not through a screen.",
    ),
    "preModel": (
        "確かめの記録ができる前から在った",
        "Existed before confirmations were recorded",
        "確かめの記録の仕組みを入れる前から在り、当時の痕跡から写した。",
        "It existed before confirmations were recorded, and was copied from traces of that time.",
    ),
    "asPrerequisite": (
        "前提として入った",
        "Entered as a prerequisite",
        "それ自身は確かめられず、確かめられた別の物の前提として入った。via がその物を指す。",
        "It was not confirmed itself; it entered as a prerequisite of another confirmed item. via points to that item.",
    ),
    "machineAdded": (
        "機械が足した",
        "Added by a machine",
        "確認の副作用などで、機械が足した。",
        "A machine added it, for example as a side effect of a confirmation.",
    ),
    "unreviewedSource": (
        "人の確認なしで入った",
        "Entered without a person's review",
        "人の確認を通らない取り込みで入った。",
        "It came in through an import that no person reviewed.",
    ),
    "builtIn": (
        "同梱",
        "Built in",
        "製品に最初から同梱されている。",
        "It is bundled with the product from the start.",
    ),
    "unknown": (
        "分からない",
        "Unknown",
        "分かっていない。",
        "It is not known.",
    ),
    # 役
    "person": (
        "人",
        "A person",
        "確かめたのは人である。人の名前は写さない。",
        "A person did the confirming. The person's name is not copied.",
    ),
}
#: 欄の label（ja・en）
_PROPERTY_TEXT: Final[dict[str, tuple[str, str, str, str]]] = {
    KIND: (
        "確かめの種類",
        "Kind of verification",
        "その物に今効いている確かめの種類。",
        "The kind of verification that currently holds for the item.",
    ),
    BASIS: (
        "確かめの内訳",
        "Basis of verification",
        "種類の理由・置かれた経緯。",
        "The reason for the kind, or how the item came to be here.",
    ),
    ROLE: (
        "確かめた者の役",
        "Role of the verifier",
        "確かめたのが人かどうか。名前は写さない。",
        "Whether a person did the verifying. Names are not copied.",
    ),
    AT: (
        "確かめた時刻",
        "Time of verification",
        "確かめた時刻。分からないときは無い。",
        "When it was verified. Absent when unknown.",
    ),
    VIA: (
        "前提を求めた物",
        "Item that required this prerequisite",
        "前提として入った物が、どの物の前提かを指す。",
        "For an item that entered as a prerequisite, the item that required it.",
    ),
    AS_OF: (
        "どの記録の時点か",
        "Records as of",
        "このグラフを、この時刻までの記録から作った。以後の確かめはまだ反映されていないことがある。",
        "This graph was built from the records up to this time. Later verifications may not be reflected yet.",
    ),
    RECORD_GENERATION: (
        "記録の世代",
        "Record generation",
        "このグラフを作った時点の記録の量（種類ごとの行の数）。",
        "The amount of records (rows per kind) when this graph was built.",
    ),
}

VALUE_NAMES: Final[tuple[str, ...]] = tuple(_TEXT)


def value_iri(name: str) -> str:
    """値の名前（camelCase）→ IRI。"""
    return NS + name


def value_label(name: str, lang: str = "ja") -> str:
    ja, en, _, _ = _TEXT[name]
    return ja if lang == "ja" else en


def _iri(v: str) -> str:
    return f"<{v}>"


def _lit(s: str, lang: str | None = None) -> str:
    esc = s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{esc}"@{lang}' if lang else f'"{esc}"'


def vocabulary_rows() -> list[Row]:
    """語の自己記述の行（値の IRI ごとの label ja・en と comment ja・en、欄の label）。"""
    rows: list[Row] = []
    for name, (lj, le, cj, ce) in _TEXT.items():
        s = _iri(value_iri(name))
        rows.append((s, _iri(RDFS_LABEL), _lit(lj, "ja")))
        rows.append((s, _iri(RDFS_LABEL), _lit(le, "en")))
        rows.append((s, _iri(RDFS_COMMENT), _lit(cj, "ja")))
        rows.append((s, _iri(RDFS_COMMENT), _lit(ce, "en")))
    for prop, (lj, le, cj, ce) in _PROPERTY_TEXT.items():
        s = _iri(prop)
        rows.append((s, _iri(RDF_TYPE), _iri(RDF_PROPERTY)))
        rows.append((s, _iri(RDFS_LABEL), _lit(lj, "ja")))
        rows.append((s, _iri(RDFS_LABEL), _lit(le, "en")))
        rows.append((s, _iri(RDFS_COMMENT), _lit(cj, "ja")))
        rows.append((s, _iri(RDFS_COMMENT), _lit(ce, "en")))
    return rows


def _datetime_lexical(at: str) -> str:
    """``YYYY-MM-DDTHH:MM:SS.ffffffZ`` を、ストアが持つ正準の書き方（小数の末尾の 0 を落とす）にする。
    書き方が違うと、外側へ写したあとの指紋が内側の行と合わない。"""
    head, dot, frac = at.removesuffix("Z").partition(".")
    frac = frac.rstrip("0")
    return f"{head}{dot if frac else ''}{frac}Z"


def rows_for(subject: str, v: rec.Verification, via_iri: str | None = None) -> list[Row]:
    """物 1 つの行。``via_iri`` は、前提としてだけ効いている物の、前提を求めた物の IRI。"""
    s = _iri(subject)
    rows: list[Row] = [(s, _iri(KIND), _iri(value_iri(v.kind)))]
    if v.basis:
        rows.append((s, _iri(BASIS), _iri(value_iri(v.basis))))
    if v.role:
        rows.append((s, _iri(ROLE), _iri(value_iri(v.role))))
    if v.at:
        rows.append((s, _iri(AT), f'"{_datetime_lexical(v.at)}"^^<{XSD_DATETIME}>'))
    if via_iri:
        rows.append((s, _iri(VIA), _iri(via_iri)))
    return rows


def unreviewed_rows(subject: str) -> list[Row]:
    """知識の束の写しの、確認済みでない行の主語に添える「確かめなし・人の確認なしで入った」。"""
    return rows_for(subject, rec.Verification(kind=rec.V_UNVERIFIED, basis=UNREVIEWED_SOURCE))


def build_rows(
    verifications: Mapping[str, rec.Verification],
    subject_of: Mapping[str, str],
    unreviewed_subjects: Iterable[str] = (),
    *,
    as_of: str | None = None,
    generation: str | None = None,
) -> list[Row]:
    """確かめのグラフの在るべき行（語の自己記述＋主語ごとの行）。

    ``subject_of`` は事実の ID → 外側に在る主語の IRI。外側に主語の無い事実は添えない。
    ``unreviewed_subjects`` は、知識の束の写しの確認済みでない行の主語。
    """
    rows = vocabulary_rows()
    # どの記録の時点で作ったか（このグラフ自身が主語。記録から決まる値なので、記録が同じなら同じ行）
    if as_of:
        rows.append((_iri(GRAPH), _iri(AS_OF), f'"{_datetime_lexical(as_of)}"^^<{XSD_DATETIME}>'))
    if generation:
        rows.append((_iri(GRAPH), _iri(RECORD_GENERATION), _lit(generation)))
    seen: set[str] = set()
    for fact_id, v in sorted(verifications.items()):
        subj = subject_of.get(fact_id)
        if subj is None:
            continue
        via_iri = next((subject_of[x] for x in v.via_facts if x in subject_of), None)
        rows.extend(rows_for(subj, v, via_iri))
        seen.add(subj)
    for subj in sorted(set(unreviewed_subjects)):
        if subj in seen:
            continue  # 記録から決まる物が先（束の行と IRI が重なるのは通常無い）
        rows.extend(unreviewed_rows(subj))
    return rows
