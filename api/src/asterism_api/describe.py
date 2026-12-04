"""IRI dereference — the "phase 2" of ADR instance-iri-base.md.

``GET /describe?iri=<IRI>`` answers "what does this install's PUBLISHED data
say about this identifier?" — content-negotiated: Turtle for machines,
a small self-contained HTML page for humans (object IRIs link back through
/describe, so published data is browsable).

The HTML view is a *shared surface* in the sense of ADR
kantan-mode-two-tier-ux.md §5: it is where someone who was handed a citation
lands. So it speaks the かんたん vocabulary (「項目」「出どころ」「ID」), never
predicate / graph / canonical, and it is Japanese-first (``?lang=`` and
``Accept-Language`` switch it). Technical detail is not deleted — it moves into
a ``<details>`` block, the escape hatch the ADR reserves for it.

Scope and exposure (the security judgement, mirrored in the ADR):

* Reads ONLY the canonical + ontology graphs — the same merged scope every
  typed tool and Ask answer reads. Drafts / control graphs are unreachable by
  construction (the graph list comes from the server, never the caller).
* Requires no token: one IRI in, its published description out is a bounded
  read of already-published data (same exposure class as the typed tools),
  strictly narrower than the raw-SPARQL escape — so it stays available even
  on deployments that withhold ``/api/sparql``. The whole-site cookie gate
  (Caddy) still fronts it on a private box.
"""

# This module is a Japanese-language page template: its copy uses full-width
# parentheses and slashes on purpose (ADR kantan-mode-two-tier-ux.md §5 spells
# the terms that way). RUF001 flags those as "ambiguous" ASCII look-alikes,
# which they are not here.
# ruff: noqa: E501, RUF001
from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from asterism import crosswalk, outer_errors, retired_ids, substrate, verification_graph

__all__ = [
    "ID_MOVED_PREDICATE",
    "INBOUND_LIMIT",
    "OUTBOUND_LIMIT",
    "fetch_description",
    "fetch_verification",
    "fetch_verification_turtle",
    "moved_turtle",
    "pick_language",
    "render_bad_request",
    "render_checking",
    "render_html",
    "render_moved",
    "render_not_found",
    "render_retired",
    "render_upstream_error",
    "retired_sentence",
    "retired_turtle",
    "shared_terms_label",
    "turtle_queries",
    "verification_sentence",
    "verification_sentence_html",
]

# Bounded by design: a huge entity (a curve with thousands of points pointing
# back at it) must not turn one dereference into a full-graph dump.
OUTBOUND_LIMIT = 500
INBOUND_LIMIT = 200
# Labels are fetched for the IRIs actually shown; the cap keeps the extra query
# bounded even when a page is at OUTBOUND_LIMIT.
LABEL_TERM_LIMIT = 400
_ABSOLUTE_IRI = re.compile(r"^https?://\S+$")

_LABEL_PREDICATES = (
    "http://www.w3.org/2000/01/rdf-schema#label",
    "http://www.w3.org/2004/02/skos/core#prefLabel",
    "https://schema.org/name",
    "http://schema.org/name",
)
_TYPE_PREDICATE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
# Re-exported from the substrate so the page and the ledger cannot drift apart.
ID_MOVED_PREDICATE = substrate.ID_MOVED_PREDICATE

# Predicates in these namespaces are *how the data was recorded*, not the values
# the reader came for (rdf:type, rdfs:label, prov:wasGeneratedBy … are attached
# to every entity by the pipeline). They sort first by IRI string, which used to
# push the user's own columns below the fold — so they move into a folded block.
_RECORD_NAMESPACES = (
    "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
    "http://www.w3.org/2000/01/rdf-schema#",
    "http://www.w3.org/2002/07/owl#",
    "http://www.w3.org/2004/02/skos/core#",
    "http://www.w3.org/ns/prov#",
    "http://www.w3.org/ns/dcat#",
    "http://purl.org/dc/terms/",
    "http://purl.org/dc/elements/1.1/",
    "http://xmlns.com/foaf/0.1/",
    substrate.ASTERISM_NS,
)

# Asterism mints entity/term IRIs under ``<base>/…/datasets/<slug>/``; that
# namespace is the strongest deterministic hint of "this install can answer for
# it" available without a second round-trip.
_DATASET_NS = re.compile(r"^(https?://.+?/datasets/[^/#?]+/)")


# ---------------------------------------------------------------------------
# Language (this page is Japanese-first; ?lang= / Accept-Language switch it)
# ---------------------------------------------------------------------------

LANGUAGES = ("ja", "en")

_TEXT: dict[str, dict[str, str]] = {
    "ja": {
        "brand": "Asterism",
        "home": "ホームへ",
        "view_dataset": "このデータセットを見る",
        "ask": "このデータに質問する",
        "browse": "このサイトのデータを見る",
        "id_label": "ID（ずっと変わらないウェブ上の住所）",
        "copy": "コピー",
        "copied": "コピーしました",
        "dataset_label": "データセット",
        "kind_label": "種類",
        "intro": "このページは、公開済みデータに記録されている内容です。",
        "statements": "この ID について分かっていること",
        "th_item": "項目",
        "th_value": "値",
        "th_source": "出どころ（データセット）",
        "records": "取り込みの記録（技術情報）",
        "inbound": "この ID を使っている（参照している）データ",
        "th_from": "参照元",
        "only_meta": "この ID について記録されているのは、名前と種類だけです。",
        "out_note": "数が多いので、はじめの {n} 件だけを表示しています。",
        "in_note": "参照しているデータのうち、はじめの {n} 件だけを表示しています。",
        "tech": "詳しい内容（技術情報）",
        "machine": "同じ内容を機械向けに取り出す:",
        "shared_terms": "用語",
        "nf_title": "見つからない ID",
        "nf_heading": "このリンクのデータは、まだ公開されていないようです",
        "nf_body": (
            "この ID は、このサイトの公開済みデータには入っていません。"
            "まだ公開されていないか、別の場所で作られたデータかもしれません。"
        ),
        "nf_hint": "このリンクを送ってくれた人が公開すると、ここに内容が表示されます。",
        "moved_banner": "この ID は引っ越しました。表示しているのは引き継ぎ先の内容です。",
        "moved_from": "たどってきた前の ID",
        "moved_title": "引っ越した ID",
        "moved_heading_one": "この ID は引っ越しました",
        "moved_heading_many": "この ID は、いくつかの ID に分かれました",
        "moved_body": (
            "データの数えかたが見直されたため、この ID の中身は次の ID に"
            "引き継がれています。リンクはそのまま使えます。"
        ),
        "moved_targets": "引き継ぎ先",
        "moved_truncated": "ほかにもあります（先頭の分だけ表示しています）。",
        "gone_heading": "この ID は引っ越しましたが、引き継ぎ先が公開されていません",
        "gone_body": (
            "引っ越し先の ID は、このサイトの公開済みデータにまだ入っていません。"
            "公開されると、ここから開けるようになります。"
        ),
        "bad_title": "開けないリンク",
        "bad_heading": "リンクが正しくないようです",
        "bad_body": (
            "貼り付けたリンクが途中で切れているか、余分な文字が混ざっているようです。"
            "送ってくれた人に、もう一度リンクを教えてもらってください。"
        ),
        "err_title": "いま開けません",
        "err_heading": "いま一時的に読み込めませんでした",
        "err_body": "少し待ってから、もう一度開いてください。",
        "np_title": "準備中です",
        "np_heading": "公開データの準備をしています",
        "np_body": (
            "公開済みデータを読める状態にしている最中です。"
            "少し待ってから、もう一度開いてください。"
        ),
        "nc_title": "公開データを読み出せません",
        "nc_heading": "公開データを読み出せません",
        "nc_body": outer_errors.CLOSED_BODY_JA,
    },
    "en": {
        "brand": "Asterism",
        "home": "Home",
        "view_dataset": "View this dataset",
        "ask": "Ask about this data",
        "browse": "Browse this site's data",
        "id_label": "ID (a permanent web address)",
        "copy": "Copy",
        "copied": "Copied",
        "dataset_label": "Dataset",
        "kind_label": "Type",
        "intro": "This page shows what the published data records about this ID.",
        "statements": "What is known about this ID",
        "th_item": "Item",
        "th_value": "Value",
        "th_source": "Source dataset",
        "records": "How this was recorded (technical)",
        "inbound": "Data that references this ID",
        "th_from": "Referenced from",
        "only_meta": "The only things recorded for this ID are its name and its type.",
        "out_note": "Showing the first {n} items only.",
        "in_note": "Showing the first {n} of the data that references this ID.",
        "tech": "More detail (technical)",
        "machine": "The same content for machines:",
        "shared_terms": "Shared terms",
        "nf_title": "ID not found",
        "nf_heading": "This link's data does not seem to be published yet",
        "nf_body": (
            "This ID is not part of the published data on this site. "
            "It may not be published yet, or it may come from somewhere else."
        ),
        "nf_hint": "Once the person who sent you this link publishes it, "
        "the content will appear here.",
        "moved_banner": "This ID has moved. You are seeing the content that took it over.",
        "moved_from": "The earlier ID you followed",
        "moved_title": "ID has moved",
        "moved_heading_one": "This ID has moved",
        "moved_heading_many": "This ID was split into several IDs",
        "moved_body": (
            "The way this data is counted was revised, so this ID's content was "
            "taken over by the IDs below. Your link keeps working."
        ),
        "moved_targets": "Now at",
        "moved_truncated": "There are more; only the first ones are shown.",
        "gone_heading": "This ID has moved, but its destination is not published",
        "gone_body": (
            "The ID it moved to is not part of the published data on this site yet. "
            "Once it is published, you will be able to open it from here."
        ),
        "bad_title": "Link cannot be opened",
        "bad_heading": "This link does not look right",
        "bad_body": (
            "The link looks cut off, or has extra characters in it. "
            "Ask the person who sent it for the link again."
        ),
        "err_title": "Cannot open right now",
        "err_heading": "This could not be loaded right now",
        "err_body": "Please wait a moment and open it again.",
        "np_title": "Getting ready",
        "np_heading": "The published data is being prepared",
        "np_body": (
            "The published data is being made readable. "
            "Please wait a moment and open it again."
        ),
        "nc_title": "Published data unavailable",
        "nc_heading": "The published data cannot be read",
        "nc_body": outer_errors.CLOSED_BODY_EN,
    },
}


#: 言語は、この表の**定数**だけを使う（要求の値をそのまま HTML・URL・辞書の鍵に入れない）
_LANG_CANON: dict[str, str] = {"ja": "ja", "en": "en"}


def canon_lang(lang: str | None) -> str:
    """知らない言語（要求の値）は ``ja``。返すのは定数だけ（``<html lang>`` や href に入る値）。"""
    return _LANG_CANON.get((lang or "").lower(), "ja")


def pick_language(explicit: str | None, accept_language: str | None) -> str:
    """``?lang=`` wins, then ``Accept-Language``, then Japanese (§1 of the UI
    guidelines: Japanese-first)."""
    if explicit and explicit.lower() in _LANG_CANON:
        return _LANG_CANON[explicit.lower()]
    for part in (accept_language or "").split(","):
        tag = part.split(";", 1)[0].strip().lower()
        if tag.startswith("en"):
            return "en"
        if tag.startswith("ja"):
            return "ja"
    return "ja"


def _t(lang: str) -> dict[str, str]:
    return _TEXT[canon_lang(lang)]


def shared_terms_label(lang: str) -> str:
    """Display name for an ontology graph — the app calls it 「用語」."""
    return _t(lang)["shared_terms"]


#: Turtle・SPARQL の ``<…>`` の中に使えない文字（``IRIREF`` の決まり）と制御文字・空白
_IRI_FORBIDDEN = re.compile(r'[\x00-\x20<>"{}|^`\\\x7f]')


def turtle_iri_ok(iri: str) -> bool:
    """``<iri>`` として Turtle・SPARQL に書いても、``<…>`` を抜けない IRI か。"""
    return _IRI_FORBIDDEN.search(iri) is None


def valid_iri(iri: str) -> bool:
    """Only absolute http(s) IRIs are dereferenceable here (matches what the
    pipeline mints; also keeps injection surface at zero — see ``_ref``)."""
    return bool(_ABSOLUTE_IRI.match(iri)) and turtle_iri_ok(iri)


def _ref(iri: str) -> str:
    """``<iri>`` for embedding in a query. ``valid_iri`` has already rejected
    angle brackets and whitespace, so the term cannot escape its brackets."""
    return f"<{iri}>"


def _named_clause(graphs: list[str]) -> str:
    return "\n".join(f"FROM NAMED <{g}>" for g in graphs)


#: 戸口越しのとき、``GRAPH ?g`` を「公開中の版・ontology」だけに絞る（戸口の名前つきの範囲は、
#: meta・moved・語彙・目録も含むので、今までの答え＝版と ontology だけ、に合わせる）
_SCOPED_FILTER = (
    f'FILTER(STRSTARTS(STR(?g), "{substrate.CANONICAL_GRAPH_BASE}") '
    f'|| STRSTARTS(STR(?g), "{substrate.ONTOLOGY_GRAPH_BASE}"))'
)


def _dataset(graphs: list[str] | None) -> tuple[str, str]:
    """``(FROM NAMED の並び, GRAPH ?g の絞り)``。``graphs`` が ``None`` は戸口越し
    （範囲は戸口が決める・問いに ``FROM`` は書けない）で、``GRAPH ?g`` を版・ontology に絞る。"""
    if graphs is None:
        return "", _SCOPED_FILTER + " "
    return _named_clause(graphs), ""


def description_queries(iri: str, graphs: list[str] | None) -> tuple[str, str]:
    """The two SELECTs backing the HTML view (outbound / inbound), each row
    carrying its source graph so provenance stays visible."""
    named, flt = _dataset(graphs)
    outbound = (
        f"SELECT ?p ?o ?g\n{named}\n"
        f"WHERE {{ GRAPH ?g {{ {_ref(iri)} ?p ?o }} {flt}}}\n"
        f"ORDER BY ?p ?o LIMIT {OUTBOUND_LIMIT + 1}"
    )
    inbound = (
        f"SELECT ?s ?p ?g\n{named}\n"
        f"WHERE {{ GRAPH ?g {{ ?s ?p {_ref(iri)} }} {flt}}}\n"
        f"ORDER BY ?s ?p LIMIT {INBOUND_LIMIT + 1}"
    )
    return outbound, inbound


def label_query(terms: list[str], graphs: list[str] | None) -> str:
    """One round-trip that pulls the human name of every IRI the page shows.

    The labels already exist in the merged scope (``ontology_projection`` writes
    ``rdfs:label`` for classes and properties), so showing them is deterministic
    — no model is asked to name anything.
    """
    named, flt = _dataset(graphs)
    values = " ".join(_ref(t) for t in terms)
    preds = " ".join(_ref(p) for p in _LABEL_PREDICATES)
    return (
        f"SELECT ?t ?l\n{named}\n"
        f"WHERE {{ VALUES ?t {{ {values} }}\n"
        f"VALUES ?lp {{ {preds} }}\n"
        f"GRAPH ?g {{ ?t ?lp ?l }}\n"
        f"{flt}"
        f"FILTER(isLiteral(?l)) }}\n"
        f"LIMIT {len(terms) * len(_LABEL_PREDICATES)}"
    )


def turtle_queries(iri: str, graphs: list[str] | None) -> tuple[str, str]:
    """The two CONSTRUCTs backing the machine (Turtle) view. Concatenating the
    two documents is valid Turtle (re-declared prefixes and duplicate triples
    are both legal)."""
    named, flt = _dataset(graphs)
    outbound = (
        f"CONSTRUCT {{ {_ref(iri)} ?p ?o }}\n{named}\n"
        f"WHERE {{ GRAPH ?g {{ {_ref(iri)} ?p ?o }} {flt}}} LIMIT {OUTBOUND_LIMIT}"
    )
    inbound = (
        f"CONSTRUCT {{ ?s ?p {_ref(iri)} }}\n{named}\n"
        f"WHERE {{ GRAPH ?g {{ ?s ?p {_ref(iri)} }} {flt}}} LIMIT {INBOUND_LIMIT}"
    )
    return outbound, inbound


def _rows(result: dict[str, Any]) -> list[dict[str, dict[str, str]]]:
    return list(result.get("results", {}).get("bindings", []))


def _label_terms(iri: str, outbound: list[dict], inbound: list[dict]) -> list[str]:
    """Every IRI whose human name the page would like to show, in display order
    (so the cap, when it bites, keeps the rows nearest the top)."""
    seen: dict[str, None] = {iri: None}
    for row in outbound:
        seen.setdefault(row["p"]["value"], None)
        if row["o"]["type"] == "uri":
            seen.setdefault(row["o"]["value"], None)
    for row in inbound:
        seen.setdefault(row["s"]["value"], None)
        seen.setdefault(row["p"]["value"], None)
    return list(seen)[:LABEL_TERM_LIMIT]


async def describe_graphs(client: Any) -> list[str]:
    """The graphs a description may cite: published canonical + ontology graphs. Through the
    door (``client.scoped``) the door decides the scope and this is just the names it shows."""
    return sorted(
        set(await substrate.canonical_graphs(client))
        | set(await substrate.ontology_graphs(client))
    )


# ---------------------------------------------------------------------------
# 確かめの種類（外側の確かめのグラフ。Step 6a）


_RDFS_LABEL = "http://www.w3.org/2000/01/rdf-schema#label"
_RDFS_COMMENT = "http://www.w3.org/2000/01/rdf-schema#comment"


def verification_query(iri: str) -> str:
    """引いた主語の、確かめのグラフの行（値の IRI には label を添える）。名前つきの範囲の中の 1 つのグラフだけ。"""
    g = _ref(verification_graph.GRAPH)
    return (
        f"SELECT ?p ?o ?l WHERE {{ GRAPH {g} {{ {_ref(iri)} ?p ?o . "
        f"OPTIONAL {{ ?o <{_RDFS_LABEL}> ?l }} }} }} LIMIT 50"
    )


def verification_turtle_query(iri: str) -> str:
    """Turtle に添える行。主語の行と、値の IRI の label・comment（語を外から読めるように）。"""
    g = _ref(verification_graph.GRAPH)
    return (
        f"CONSTRUCT {{ {_ref(iri)} ?p ?o . ?o <{_RDFS_LABEL}> ?l . ?o <{_RDFS_COMMENT}> ?c }} "
        f"WHERE {{ GRAPH {g} {{ {_ref(iri)} ?p ?o . "
        f"OPTIONAL {{ ?o <{_RDFS_LABEL}> ?l }} OPTIONAL {{ ?o <{_RDFS_COMMENT}> ?c }} }} }} LIMIT 50"
    )


async def fetch_verification(client: Any, iri: str) -> dict[str, Any] | None:
    """引いた主語に添えられた確かめ（種類・内訳・時刻と、値の label）。確かめのグラフに無ければ ``None``。

    返事を壊さない: 確かめのグラフが読めなくても（準備中・範囲に無い）、描き添えないだけにする。"""
    try:
        rows = _rows(await client.sparql_select(verification_query(iri)))
    except Exception:
        return None
    if not rows:
        return None
    out: dict[str, Any] = {"labels": {}}
    try:  # どの記録の時点で作ったか（遅れを外から読めるように。読めなくても文は出す）
        g = _ref(verification_graph.GRAPH)
        for r in _rows(
            await client.sparql_select(
                f"SELECT ?t WHERE {{ GRAPH {g} {{ {g} <{verification_graph.AS_OF}> ?t }} }} LIMIT 1"
            )
        ):
            out["as_of"] = r["t"]["value"]
    except Exception:
        pass
    for r in rows:
        p, o = r["p"]["value"], r["o"]
        key = p.removeprefix(verification_graph.NS)
        if p == _RDFS_LABEL or key == p:
            continue
        out[key] = o["value"].removeprefix(verification_graph.NS) if o["type"] == "uri" else o["value"]
        if o["type"] == "uri" and "l" in r:
            out["labels"].setdefault(out[key], []).append(
                {"value": r["l"]["value"], "lang": r["l"].get("xml:lang", "") or ""}
            )
    if "kind" not in out:
        return None
    via = out.pop("via", None)
    if via:
        link = await _via_names(client, via)
        if link:
            out["via_link"] = {"iri": via, "names": link}
    return out


async def _via_names(client: Any, via: str) -> dict[str, dict[str, list[dict[str, str]]]] | None:
    """前提を求めた物の名前の元（線なら線自身と両端の label。線でなければその物の label）。"""
    if not valid_iri(via):
        return None
    g_align = _ref(substrate.ALIGNMENT_GRAPH)
    try:
        ends = _rows(
            await client.sparql_select(
                f"SELECT ?s ?t WHERE {{ GRAPH {g_align} {{ OPTIONAL {{ {_ref(via)} <{_XW_SOURCE}> ?s }} "
                f"OPTIONAL {{ {_ref(via)} <{_XW_TARGET}> ?t }} }} }} LIMIT 1"
            )
        )
        terms = [via]
        e = ends[0] if ends else {}
        end_iris = [e[k]["value"] for k in ("s", "t") if k in e and e[k]["type"] == "uri"]
        end_iris = [x for x in end_iris if valid_iri(x)]
        terms += end_iris
        scoped = getattr(client, "scoped", False) is True
        graphs = None if scoped else [*await describe_graphs(client), substrate.ALIGNMENT_GRAPH]
        labels: dict[str, list[dict[str, str]]] = {}
        for row in _rows(await client.sparql_select(label_query(terms, graphs))):
            labels.setdefault(row["t"]["value"], []).append(
                {"value": row["l"]["value"], "lang": row["l"].get("xml:lang", "") or ""}
            )
    except Exception:
        return None
    return {"labels": labels, "ends": end_iris if len(end_iris) == 2 else []}  # type: ignore[dict-item]


async def fetch_verification_turtle(client: Any, iri: str) -> str:
    """Turtle に添える確かめのグラフの行。無ければ空。読めないときも空（返事を壊さない）。"""
    try:
        out = (await client.sparql_construct(verification_turtle_query(iri))).strip()
        # どの記録の時点で作ったか（グラフ自身の 1 行。遅れを機械にも読めるように）
        g = _ref(verification_graph.GRAPH)
        meta = (
            await client.sparql_construct(
                f"CONSTRUCT {{ {g} <{verification_graph.AS_OF}> ?t . "
                f"{g} <{verification_graph.RECORD_GENERATION}> ?n }} "
                f"WHERE {{ GRAPH {g} {{ {g} <{verification_graph.AS_OF}> ?t . "
                f"OPTIONAL {{ {g} <{verification_graph.RECORD_GENERATION}> ?n }} }} }}"
            )
        ).strip()
        return f"{out}\n{meta}" if out and meta else out
    except Exception:
        return ""


_XW_SOURCE = crosswalk.XW + "alignSource"
_XW_TARGET = crosswalk.XW + "alignTarget"


def _via_phrase(v: dict[str, Any], lang: str) -> tuple[str, str] | None:
    """前提を求めた物の（名前, リンク先の IRI）。名前が引けなければ ``None``（IRI・ハッシュは文に出さない）。

    線は表示名（label）があればそれ。無ければ両端の名前で「〈端〉と〈端〉の線」。線でない主語はその物の表示名。"""
    link = v.get("via_link")
    if not link:
        return None
    labels = link["names"]["labels"]
    iri = link["iri"]
    own = _pick_label(labels.get(iri), lang)
    if own:
        name = own
    else:
        ends = link["names"]["ends"]
        names = [_pick_label(labels.get(x), lang) for x in ends]
        if len(names) != 2 or not all(names):
            return None
        name = f"{names[0]} と {names[1]} の線" if lang == "ja" else f"line between {names[0]} and {names[1]}"
    return name, iri


def verification_sentence_html(v: dict[str, Any], lang: str = "ja") -> str:
    """``verification_sentence`` の HTML 版。前提を求めた物の名前を、その物の ``/describe`` へのリンクにする。"""
    phrase = _via_phrase(v, lang)
    if not phrase:
        return html.escape(verification_sentence(v, lang))
    name, via_iri = phrase
    href = html.escape(_urlquote(via_iri), quote=True)
    a = f'<a href="/describe?iri={href}&amp;lang={html.escape(canon_lang(lang), quote=True)}">{html.escape(name)}</a>'
    marker = "\x00"
    text = html.escape(verification_sentence(v, lang, _via_marker=marker))
    return text.replace(html.escape(marker), a)


def verification_sentence(v: dict[str, Any], lang: str = "ja", *, _via_marker: str | None = None) -> str:
    """確かめの 1 行の文（文は値の label を使う）。例「人が見て確かめた（2026-12-01）」「確かめなし（機械が足した）」。"""

    def label(name: str) -> str:
        entries = v.get("labels", {}).get(name)
        return (_pick_label(entries, lang) if entries else None) or verification_graph.value_label(
            name, lang
        )

    inner: list[str] = []
    if v.get("basis"):
        inner.append(label(v["basis"]))
    if v.get("at"):
        inner.append(v["at"][:10])
    if _via_marker is not None:
        phrase = _via_phrase(v, lang)
        if phrase:
            inner.append(f"{_via_marker}の前提として" if lang == "ja" else f"as a prerequisite of {_via_marker}")
    elif (phrase := _via_phrase(v, lang)) is not None:
        inner.append(f"{phrase[0]}の前提として" if lang == "ja" else f"as a prerequisite of {phrase[0]}")
    head = label(v["kind"])
    as_of = str(v.get("as_of") or "")[:16].replace("T", " ")
    if lang == "ja":
        text = f"{head}（{'・'.join(inner)}）" if inner else head
        return f"{text}／{as_of}（UTC）の時点の記録から" if as_of else text
    text = f"{head} ({', '.join(inner)})" if inner else head
    return f"{text} / from the records as of {as_of} (UTC)" if as_of else text


async def fetch_description(
    client: Any, iri: str
) -> dict[str, Any] | None:
    """Everything the HTML view needs, or None when the published scope holds
    nothing about the IRI (callers map that to 404)."""
    graphs = await describe_graphs(client)
    if not graphs:
        return None
    # 戸口越しのときは、範囲は戸口が決める（問いに FROM NAMED は書けない）
    q_graphs = None if getattr(client, "scoped", False) is True else graphs
    q_out, q_in = description_queries(iri, q_graphs)
    outbound = _rows(await client.sparql_select(q_out))
    inbound = _rows(await client.sparql_select(q_in))
    if not outbound and not inbound:
        return None

    out_truncated = len(outbound) > OUTBOUND_LIMIT
    in_truncated = len(inbound) > INBOUND_LIMIT
    outbound = outbound[:OUTBOUND_LIMIT]
    inbound = inbound[:INBOUND_LIMIT]

    label: str | None = None
    types: list[str] = []
    for row in outbound:
        p = row["p"]["value"]
        o = row["o"]
        if p == _TYPE_PREDICATE and o["type"] == "uri":
            types.append(o["value"])
        elif label is None and p in _LABEL_PREDICATES and o["type"] == "literal":
            label = o["value"]

    terms = _label_terms(iri, outbound, inbound)
    labels: dict[str, list[dict[str, str]]] = {}
    if terms:
        for row in _rows(await client.sparql_select(label_query(terms, q_graphs))):
            entry = {
                "value": row["l"]["value"],
                "lang": row["l"].get("xml:lang", "") or "",
            }
            labels.setdefault(row["t"]["value"], []).append(entry)

    return {
        "graphs": graphs,
        "outbound": outbound,
        "inbound": inbound,
        "out_truncated": out_truncated,
        "in_truncated": in_truncated,
        "label": label,
        "labels": labels,
        "types": types,
    }


# ---------------------------------------------------------------------------
# HTML rendering (self-contained, same visual family as the app)
# ---------------------------------------------------------------------------


def _local(iri: str) -> str:
    """Human-scannable tail of an IRI (after the last # or /)."""
    tail = iri.rsplit("#", 1)[-1].rsplit("/", 1)[-1]
    return tail or iri


def _urlquote(value: str) -> str:
    from urllib.parse import quote

    return quote(value, safe="")


def _pick_label(entries: list[dict[str, str]] | None, lang: str) -> str | None:
    """Prefer the page language, then an untagged literal, then anything."""
    if not entries:
        return None
    for want in (lang, ""):
        for entry in entries:
            if entry.get("lang", "") == want and entry.get("value"):
                return entry["value"]
    return entries[0].get("value") or None


def local_bases(iri: str, iri_base: str | None) -> tuple[str, ...]:
    """Namespaces this install plausibly holds statements about.

    Only IRIs under one of these become ``/describe`` links: an external
    vocabulary term (qudt, schema.org, w3.org …) has no statements in the
    published scope, so linking it would manufacture a dead end on the very
    page a citation lands on.
    """
    bases: list[str] = []
    if iri_base:
        bases.append(iri_base.rstrip("/") + "/")
    m = _DATASET_NS.match(iri)
    if m:
        bases.append(m.group(1))
    # The described entity's own namespace, for mints that do not follow the
    # ``/datasets/<slug>/`` layout (imported snapshots, bundled data).
    if "#" in iri:
        bases.append(iri.rsplit("#", 1)[0] + "#")
    else:
        head = iri.rsplit("/", 1)[0]
        if head:
            bases.append(head + "/")
    return tuple(dict.fromkeys(b for b in bases if b))


@dataclass
class _Ctx:
    """Everything the cell renderers need, resolved once per page."""

    lang: str
    labels: dict[str, list[dict[str, str]]] = field(default_factory=dict)
    bases: tuple[str, ...] = ()
    graph_info: dict[str, dict[str, str]] = field(default_factory=dict)


def _is_local(iri: str, bases: tuple[str, ...]) -> bool:
    return any(iri.startswith(b) for b in bases)


def _term_name(iri: str, ctx: _Ctx) -> str:
    """What an IRI is *called* on this page: its human name when the shared
    vocabulary has one, otherwise the readable tail in code style."""
    label = _pick_label(ctx.labels.get(iri), ctx.lang)
    return html.escape(label) if label else f"<code>{html.escape(_local(iri))}</code>"


def _iri_cell(iri: str, ctx: _Ctx, *, force_link: bool = False) -> str:
    """One IRI cell: its human name, linked only when this install can answer."""
    inner = _term_name(iri, ctx)
    title = html.escape(iri, quote=True)
    # リンクにするのは http／https の IRI だけ（``javascript:`` などは、リンクにせず文字として出す）
    if (force_link or _is_local(iri, ctx.bases)) and _ABSOLUTE_IRI.match(iri):
        href = html.escape(_urlquote(iri), quote=True)
        lang_q = html.escape(canon_lang(ctx.lang), quote=True)
        return f'<a href="/describe?iri={href}&amp;lang={lang_q}" title="{title}">{inner}</a>'
    return f'<span title="{title}">{inner}</span>'


def _item_cell(iri: str, ctx: _Ctx) -> str:
    """The 項目 column: a name, never a link.

    A term IRI *does* resolve here — the shared vocabulary is inside the read
    scope — but what it resolves to is a definition of the word, with none of
    the reader's own data on it. Pressing 「温度」 and landing on that is a dead
    end one level deeper, so only the 値 column (a real thing in the data) is
    followed. The full IRI stays available on hover.
    """
    return f'<span title="{html.escape(iri, quote=True)}">{_term_name(iri, ctx)}</span>'


def _term_cell(term: dict[str, str], ctx: _Ctx) -> str:
    if term["type"] == "uri":
        return _iri_cell(term["value"], ctx)
    text = html.escape(term["value"])
    # The RDF literal notation (^^double, @ja) is noise for a reader; keep it
    # available on hover instead of printing it beside every value.
    note = term.get("xml:lang") or (
        _local(term["datatype"]) if term.get("datatype") else ""
    )
    if note:
        return f'<span title="{html.escape(note, quote=True)}">{text}</span>'
    return text


def _source_cell(graph_iri: str, ctx: _Ctx) -> str:
    """The 出どころ column: a dataset name, never an internal graph id."""
    name = (ctx.graph_info.get(graph_iri) or {}).get("name") or ""
    return html.escape(name)


def _primary_dataset(data: dict[str, Any], ctx: _Ctx) -> dict[str, str]:
    """The dataset this entity mostly lives in (first resolvable source)."""
    for row in data["outbound"]:
        info = ctx.graph_info.get(row["g"]["value"])
        if info and info.get("dataset_id"):
            return info
    return {}


_COPY_SCRIPT = """
(function () {
  var copy = "__COPY__", copied = "__COPIED__";
  document.querySelectorAll("button[data-copy]").forEach(function (b) {
    b.addEventListener("click", function () {
      if (!navigator.clipboard || !navigator.clipboard.writeText) return;
      navigator.clipboard.writeText(b.getAttribute("data-copy") || "").then(
        function () {
          b.textContent = copied;
          setTimeout(function () { b.textContent = copy; }, 1500);
        },
        function () {}
      );
    });
  });
})();
"""

_PAGE_STYLE = """
  :root { --bg: #eef3ec; --surface: #ffffff; --surface-alt: #f4f8f1;
    --surface-sink: #eaf0e8; --fg: #16241a; --body: #33453a; --muted: #54695b;
    --faint: #869a8c; --border: #dde6da; --border-strong: #c7d4c4;
    --primary: #3f6f49; --primary-soft: #e6efe4; --radius: 12px; --radius-sm: 8px; }
  * { box-sizing: border-box; }
  body { font-family: system-ui, "Hanken Grotesk", "Zen Kaku Gothic New",
      "Noto Sans JP", -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica,
      Arial, sans-serif;
    background: var(--bg); color: var(--body); margin: 0; line-height: 1.65; }
  .page { max-width: 900px; margin: 0 auto; padding: 24px 20px 48px; }
  .topbar { display: flex; flex-wrap: wrap; gap: 12px; align-items: center;
    margin-bottom: 16px; font-size: 0.9rem; }
  .topbar a { color: var(--primary); text-decoration: none; font-weight: 600; }
  .topbar a:hover { text-decoration: underline; }
  .card { background: var(--surface); border: 1px solid var(--border);
    border-radius: var(--radius); padding: 20px; }
  h1 { color: var(--fg); font-size: 1.45rem; margin: 0 0 8px; line-height: 1.35; }
  h2 { color: var(--fg); font-size: 1.05rem; margin: 24px 0 8px; }
  p { margin: 8px 0; }
  code, pre { font-family: "IBM Plex Mono", "SF Mono", Menlo, Monaco, Consolas,
    monospace; background: var(--surface-alt); padding: 0.1em 0.35em;
    border-radius: 4px; font-size: 0.92em; }
  pre { padding: 12px 16px; overflow-x: auto; }
  a { color: var(--primary); }
  table { border-collapse: collapse; width: 100%; margin: 12px 0 20px;
    font-size: 0.94rem; }
  th, td { text-align: left; padding: 8px 12px; border-bottom: 1px solid var(--border);
    vertical-align: top; word-break: break-word; }
  th { background: var(--surface-sink); color: var(--muted); font-weight: 600;
    font-size: 0.82rem; }
  .muted { color: var(--muted); font-size: 0.9em; }
  .meta { color: var(--muted); font-size: 0.92rem; margin: 0 0 12px; }
  .moved { background: var(--surface-alt); border: 1px solid var(--border);
    border-left: 4px solid var(--primary); border-radius: var(--radius-sm);
    padding: 12px 16px; margin: 0 0 16px; font-size: 0.94rem; }
  .moved code { background: transparent; padding: 0; word-break: break-all; }
  .type-chip { display: inline-block; background: var(--primary-soft);
    border: 1px solid var(--primary); color: var(--fg); border-radius: 999px;
    padding: 2px 12px; font-size: 0.82rem; margin-right: 6px; }
  .iri-box { display: flex; flex-wrap: wrap; gap: 8px; align-items: center;
    justify-content: space-between; background: var(--surface-alt);
    border: 1px solid var(--border); border-left: 4px solid var(--primary);
    border-radius: var(--radius-sm); padding: 12px 16px; margin: 16px 0;
    word-break: break-all; }
  .iri-box code { background: transparent; padding: 0; }
  button.copy { font: inherit; font-size: 0.85rem; cursor: pointer;
    background: var(--surface); color: var(--primary); border: 1px solid var(--primary);
    border-radius: var(--radius-sm); padding: 4px 12px; white-space: nowrap; }
  .actions { display: flex; flex-wrap: wrap; gap: 12px; margin-top: 24px; }
  .actions a { display: inline-block; background: var(--primary); color: #fff;
    border-radius: var(--radius-sm); padding: 10px 18px; text-decoration: none;
    font-weight: 600; font-size: 0.95rem; }
  .actions a.secondary { background: var(--surface); color: var(--primary);
    border: 1px solid var(--primary); }
  details { margin-top: 20px; border-top: 1px solid var(--border); padding-top: 12px; }
  summary { cursor: pointer; color: var(--muted); font-size: 0.9rem; }
"""


def _shell(*, lang: str, title: str, body: str, script: str = "") -> str:
    tail = f"<script>{script}</script>" if script else ""
    lang_attr = html.escape(canon_lang(lang), quote=True)
    return f"""<!DOCTYPE html>
<html lang="{lang_attr}">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>{title}</title>
<style>{_PAGE_STYLE}</style>
</head>
<body>
<div class="page">
{body}
</div>
{tail}
</body>
</html>
"""


def _topbar(lang: str, dataset: dict[str, str] | None = None) -> str:
    """Never leave the reader without a way back into the app (ADR K11)."""
    t = _t(lang)
    links = [f'<a href="/">{html.escape(t["home"])}</a>']
    if dataset and dataset.get("dataset_id"):
        href = html.escape(_urlquote(dataset["dataset_id"]), quote=True)
        links.append(
            f'<a href="/#/datasets/{href}">{html.escape(t["view_dataset"])}</a>'
        )
    return f'<div class="topbar">{"".join(links)}</div>'


def _exits(lang: str, *, ask: bool = True) -> str:
    t = _t(lang)
    parts = [f'<a href="/#/datasets">{html.escape(t["browse"])}</a>']
    if ask:
        parts.append(f'<a class="secondary" href="/#/ask">{html.escape(t["ask"])}</a>')
    return f'<div class="actions">{"".join(parts)}</div>'


def _iri_box(iri: str, lang: str) -> str:
    t = _t(lang)
    return (
        '<div class="iri-box"><div><span class="muted">'
        f'{html.escape(t["id_label"])}</span><br /><code>{html.escape(iri)}</code>'
        '</div><button type="button" class="copy" '
        f'data-copy="{html.escape(iri, quote=True)}">{html.escape(t["copy"])}</button>'
        "</div>"
    )


def _copy_script(lang: str) -> str:
    t = _t(lang)
    return _COPY_SCRIPT.replace("__COPY__", t["copy"]).replace("__COPIED__", t["copied"])


def render_html(
    iri: str,
    data: dict[str, Any],
    *,
    lang: str = "ja",
    graph_info: dict[str, dict[str, str]] | None = None,
    iri_base: str | None = None,
    moved_from: str | None = None,
    verification: dict[str, Any] | None = None,
) -> str:
    """The human view: what is known about this ID, in the かんたん vocabulary.

    ``graph_info`` maps a source graph IRI to ``{"name", "dataset_id"}`` — the
    caller resolves it (this module stays free of registry dependencies).

    ``moved_from`` is the OLD id the reader actually clicked, when they got here
    by forwarding (ADR id-move-after-publish.md). It is stated, not hidden: the
    address in their citation and the address on this page differ, and a reader
    who cannot see that has been quietly redirected.
    """
    t = _t(lang)
    ctx = _Ctx(
        lang=lang,
        labels=data.get("labels") or {},
        bases=local_bases(iri, iri_base),
        graph_info=graph_info or {},
    )
    own_label = _pick_label(ctx.labels.get(iri), lang) or data["label"]
    type_names = [
        _pick_label(ctx.labels.get(term), lang) or _local(term)
        for term in data["types"]
    ]
    if own_label:
        title = own_label
    elif type_names:
        title = f"{type_names[0]} {_local(iri)}"
    else:
        title = _local(iri)

    dataset = _primary_dataset(data, ctx)
    meta_bits = []
    if dataset.get("name"):
        meta_bits.append(f'{t["dataset_label"]}: {dataset["name"]}')
    if type_names:
        meta_bits.append(f'{t["kind_label"]}: {"・".join(type_names)}')
    meta_line = (
        f'<p class="meta">{html.escape(" ／ ".join(meta_bits))}</p>'
        if meta_bits
        else ""
    )
    chips = "".join(
        f'<span class="type-chip" title="{html.escape(term, quote=True)}">'
        f"{html.escape(name)}</span>"
        for term, name in zip(data["types"], type_names, strict=True)
    )
    chips_html = f"<p>{chips}</p>" if chips else ""
    # 確かめの種類（外側の確かめのグラフに在るときだけ。1 行の文）
    if verification:
        chips_html += (
            f'<p class="meta verification">{verification_sentence_html(verification, lang)}</p>'
        )

    show_source = any(
        (ctx.graph_info.get(r["g"]["value"]) or {}).get("name")
        for r in list(data["outbound"]) + list(data["inbound"])
    )

    def _row(cells: list[str], graph_iri: str) -> str:
        body = "".join(f"<td>{c}</td>" for c in cells)
        if show_source:
            body += f"<td>{_source_cell(graph_iri, ctx)}</td>"
        return f"<tr>{body}</tr>"

    def _head(labels: list[str]) -> str:
        cols = list(labels) + ([t["th_source"]] if show_source else [])
        cells = "".join(f"<th>{html.escape(c)}</th>" for c in cols)
        return f"<thead><tr>{cells}</tr></thead>"

    def _already_above(row: dict[str, Any]) -> bool:
        """True when this row is *literally* the heading or a type chip already
        rendered above the table.

        Repeating them would spend the table's first (most-read) rows on
        information the reader just saw, in the technical notation this page
        exists to avoid. Only the exact terms shown above are dropped — an
        alternate name or an unrendered type still reaches the page, so nothing
        the data says disappears.
        """
        p, o = row["p"]["value"], row["o"]
        if p == _TYPE_PREDICATE and o["type"] == "uri":
            return o["value"] in set(data["types"])
        if p in _LABEL_PREDICATES and o["type"] == "literal":
            return o["value"] == own_label
        return False

    # Values the reader came for first; the pipeline's own bookkeeping folded away.
    value_rows: list[dict] = []
    record_rows: list[dict] = []
    for r in data["outbound"]:
        if _already_above(r):
            continue
        bucket = (
            record_rows
            if r["p"]["value"].startswith(_RECORD_NAMESPACES)
            else value_rows
        )
        bucket.append(r)
    if not value_rows:  # nothing but bookkeeping: better shown than an empty table
        value_rows, record_rows = record_rows, []

    def _out_table(rows: list[dict]) -> str:
        body = "".join(
            _row(
                [_item_cell(r["p"]["value"], ctx), _term_cell(r["o"], ctx)],
                r["g"]["value"],
            )
            for r in rows
        )
        return (
            f"<table>{_head([t['th_item'], t['th_value']])}"
            f"<tbody>{body}</tbody></table>"
        )

    out_note = (
        f'<p class="muted">{html.escape(t["out_note"].format(n=OUTBOUND_LIMIT))}</p>'
        if data["out_truncated"]
        else ""
    )
    in_note = (
        f'<p class="muted">{html.escape(t["in_note"].format(n=INBOUND_LIMIT))}</p>'
        if data["in_truncated"]
        else ""
    )
    # When the only outbound rows were the heading and the chips, say so in one
    # sentence rather than printing an empty table under a promising heading.
    if value_rows:
        values_section = (
            f"<h2>{html.escape(t['statements'])}</h2>{out_note}{_out_table(value_rows)}"
        )
    elif data["outbound"]:
        values_section = (
            f"<h2>{html.escape(t['statements'])}</h2>"
            f'<p class="muted">{html.escape(t["only_meta"])}</p>'
        )
    else:  # only referenced by others: the inbound section carries the page
        values_section = ""
    records_section = (
        f"<details><summary>{html.escape(t['records'])}</summary>"
        f"{_out_table(record_rows)}</details>"
        if record_rows
        else ""
    )
    in_body = "".join(
        # Inbound subjects provably have statements here, so they always link.
        _row(
            [
                _iri_cell(r["s"]["value"], ctx, force_link=True),
                _item_cell(r["p"]["value"], ctx),
            ],
            r["g"]["value"],
        )
        for r in data["inbound"]
    )
    inbound_section = (
        f"<h2>{html.escape(t['inbound'])}</h2>{in_note}"
        f"<table>{_head([t['th_from'], t['th_item']])}"
        f"<tbody>{in_body}</tbody></table>"
        if in_body
        else ""
    )
    tech = (
        f"<details><summary>{html.escape(t['tech'])}</summary>"
        f'<p class="muted">{html.escape(t["machine"])}</p>'
        '<pre><code>curl -H "Accept: text/turtle" &lt;this URL&gt;</code></pre>'
        "</details>"
    )
    moved_note = (
        f'<div class="moved">{html.escape(t["moved_banner"])}<br>'
        f'<span class="muted">{html.escape(t["moved_from"])}: </span>'
        f"<code>{html.escape(moved_from)}</code></div>"
        if moved_from
        else ""
    )
    body = (
        f"{_topbar(lang, dataset)}"
        f'<div class="card">'
        f"{moved_note}"
        f"<h1>{html.escape(title)}</h1>{meta_line}{chips_html}"
        f"{_iri_box(iri, lang)}"
        f'<p class="muted">{html.escape(t["intro"])}</p>'
        f"{values_section}"
        f"{records_section}{inbound_section}{tech}"
        f"</div>"
        f"{_exits(lang)}"
    )
    return _shell(
        lang=lang,
        title=f"{html.escape(title)} — {t['brand']}",
        body=body,
        script=_copy_script(lang),
    )


def _message_page(
    *, lang: str, page_title: str, heading: str, body_text: str, iri: str | None,
    hint: str = "",
) -> str:
    parts = [f"<h1>{html.escape(heading)}</h1>"]
    if iri:
        parts.append(_iri_box(iri, lang))
    if body_text:
        parts.append(f"<p>{html.escape(body_text)}</p>")
    if hint:
        parts.append(f'<p class="muted">{html.escape(hint)}</p>')
    body = (
        f"{_topbar(lang)}"
        f'<div class="card">{"".join(parts)}</div>'
        f"{_exits(lang)}"
    )
    return _shell(
        lang=lang,
        title=f"{html.escape(page_title)} — {_t(lang)['brand']}",
        body=body,
        script=_copy_script(lang) if iri else "",
    )


def render_not_found(
    iri: str, published_graphs: int = 0, *, lang: str = "ja"
) -> str:
    """404 body: says the one thing the reader needs (it is not published yet)
    and always offers a way onward. ``published_graphs`` is kept for callers but
    deliberately not printed — a graph count explains nothing to a reader."""
    t = _t(lang)
    return _message_page(
        lang=lang,
        page_title=t["nf_title"],
        heading=t["nf_heading"],
        body_text=t["nf_body"],
        iri=iri,
        hint=t["nf_hint"],
    )


def moved_turtle(iri: str, targets: list[str]) -> str:
    """The machine answer for an id that moved: one ``dcterms:isReplacedBy`` per
    destination that is actually published.

    Same resolution the HTML view shows — a client and a reader following the same
    stale citation must not be told two different stories. Dead intermediate hops
    of a v1→v2→v3 chain are not echoed: they name graphs that no longer exist, so
    forwarding a client to them would just move the dead end.
    """
    if not turtle_iri_ok(iri):
        raise ValueError("iri cannot be written as a Turtle IRI")
    # ``<…>`` を抜ける文字を含む IRI は書かない（Turtle の決まり）
    return "".join(
        f"<{iri}> <{ID_MOVED_PREDICATE}> <{target}> .\n"
        for target in targets
        if turtle_iri_ok(target)
    )


def render_moved(
    iri: str,
    targets: list[str],
    *,
    lang: str = "ja",
    truncated: bool = False,
) -> str:
    """The page an old id lands on when forwarding cannot end in ONE place.

    Two cases, both honest rather than a 404:

    * several destinations — re-counting rows split one record into many, so the
      reader is handed every id that took over instead of an arbitrary first one;
    * none published — the ledger knows where it went, but that destination is
      not (or not yet) published here.
    """
    t = _t(lang)
    if not targets:
        return _message_page(
            lang=lang,
            page_title=t["moved_title"],
            heading=t["gone_heading"],
            body_text=t["gone_body"],
            iri=iri,
        )
    heading = t["moved_heading_one"] if len(targets) == 1 else t["moved_heading_many"]
    items = "".join(
        f'<li><a href="/describe?iri={html.escape(_urlquote(target), quote=True)}'
        f'&amp;lang={html.escape(canon_lang(lang), quote=True)}">'
        f"<code>{html.escape(target)}</code></a></li>"
        for target in targets
    )
    parts = [
        f"<h1>{html.escape(heading)}</h1>",
        _iri_box(iri, lang),
        f"<p>{html.escape(t['moved_body'])}</p>",
        f"<h2>{html.escape(t['moved_targets'])}</h2>",
        f"<ul>{items}</ul>",
    ]
    if truncated:
        parts.append(f'<p class="muted">{html.escape(t["moved_truncated"])}</p>')
    body = (
        f"{_topbar(lang)}"
        f'<div class="card">{"".join(parts)}</div>'
        f"{_exits(lang)}"
    )
    return _shell(
        lang=lang,
        title=f"{html.escape(t['moved_title'])} — {t['brand']}",
        body=body,
        script=_copy_script(lang),
    )


def render_bad_request(iri: str | None, *, lang: str = "ja") -> str:
    """400 body for a browser: a broken/garbled citation URL is a normal event
    (copy-paste), so it gets a page rather than a raw JSON error."""
    t = _t(lang)
    return _message_page(
        lang=lang,
        page_title=t["bad_title"],
        heading=t["bad_heading"],
        body_text=t["bad_body"],
        iri=iri if iri and len(iri) <= 2048 else None,
    )


#: 待っても開かない状態の語（``/health`` の ``outer_store``）。この語のときは「準備中」とは言わない
CLOSED_STATES = outer_errors.CLOSED_STATES


def render_not_ready(*, lang: str = "ja", state: str | None = None) -> str:
    """503 body for a browser: the outer store is not ready (準備中). 待っても開かない状態
    （``CLOSED_STATES``）のときは、別の文（状態の語を小さく添える）。"""
    t = _t(lang)
    if state in CLOSED_STATES:
        return _message_page(
            lang=lang,
            page_title=t["nc_title"],
            heading=t["nc_heading"],
            body_text=f'{t["nc_body"]} {state}',
            iri=None,
        )
    return _message_page(
        lang=lang,
        page_title=t["np_title"],
        heading=t["np_heading"],
        body_text=t["np_body"],
        iri=None,
    )


def render_upstream_error(*, lang: str = "ja") -> str:
    """502 body for a browser: transient, so the advice is "try again"."""
    t = _t(lang)
    return _message_page(
        lang=lang,
        page_title=t["err_title"],
        heading=t["err_heading"],
        body_text=t["err_body"],
        iri=None,
    )


# ---------------------------------------------------------------------------
# 消えた ID（410）と、確かめ中（503）の文（P0 Step 5・契約 §6.6）。
#
# **この表の文が全部**（題・見出しも同じ文。本文の段落は出さない）。比喩と内部の名前
# （口・札・控え・door・ticket など）を、利用者に見える文に入れない。文の検査
# （``tests/test_describe_retired.py``）が、表の外の文が出ない事と、禁止の語が無い事を固定する。
# 〈日付〉は UTC で出し、「（UTC）」を添える。

#: ``{date}`` に、``YYYY-MM-DD`` を入れる
RETIRED_SENTENCES: dict[str, dict[tuple[str, str], str]] = {
    "ja": {
        (retired_ids.KIND_WITHDRAWN, retired_ids.ROLE_HELD): "この ID のデータは、{date}（UTC）に取り下げられました",
        (retired_ids.KIND_WITHDRAWN, retired_ids.ROLE_POINTED): "この ID を指していたデータは、{date}（UTC）に取り下げられました",
        (retired_ids.KIND_DELETED, retired_ids.ROLE_HELD): "この ID のデータは、{date}（UTC）に削除されました",
        (retired_ids.KIND_DELETED, retired_ids.ROLE_POINTED): "この ID を指していたデータは、{date}（UTC）に削除されました",
        (retired_ids.KIND_REPLACED, retired_ids.ROLE_HELD): "この ID のデータは、{date}（UTC）の更新で無くなりました",
        (retired_ids.KIND_REPLACED, retired_ids.ROLE_POINTED): "この ID を指していたデータは、{date}（UTC）の更新で無くなりました",
        (retired_ids.KIND_DETACHED, retired_ids.ROLE_HELD): "この ID の内容は、{date}（UTC）に取り外されました",
        (retired_ids.KIND_DETACHED, retired_ids.ROLE_POINTED): "この ID を指していた内容は、{date}（UTC）に取り外されました",
    },
    "en": {
        (retired_ids.KIND_WITHDRAWN, retired_ids.ROLE_HELD): "The data for this ID was withdrawn on {date} (UTC)",
        (retired_ids.KIND_WITHDRAWN, retired_ids.ROLE_POINTED): "The data that referred to this ID was withdrawn on {date} (UTC)",
        (retired_ids.KIND_DELETED, retired_ids.ROLE_HELD): "The data for this ID was deleted on {date} (UTC)",
        (retired_ids.KIND_DELETED, retired_ids.ROLE_POINTED): "The data that referred to this ID was deleted on {date} (UTC)",
        (retired_ids.KIND_REPLACED, retired_ids.ROLE_HELD): "The data for this ID was removed by an update on {date} (UTC)",
        (retired_ids.KIND_REPLACED, retired_ids.ROLE_POINTED): "The data that referred to this ID was removed by an update on {date} (UTC)",
        (retired_ids.KIND_DETACHED, retired_ids.ROLE_HELD): "The content of this ID was detached on {date} (UTC)",
        (retired_ids.KIND_DETACHED, retired_ids.ROLE_POINTED): "The content that referred to this ID was detached on {date} (UTC)",
    },
}

#: 確かめ中（503）の文。「準備中」（外側が閉じている）とは別の文
CHECKING_SENTENCES: dict[str, str] = {
    "ja": "この ID の状態を確かめている所です。少し待ってから、もう一度開いてください",
    "en": "We are checking the status of this ID. Please wait a moment and open it again",
}


def retired_date(at: str) -> str:
    """「いつ」（ISO 8601）を UTC の日付 ``YYYY-MM-DD`` にする。読めなければ ``ValueError``。"""
    dt = datetime.fromisoformat(at.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%d")


def retired_sentence(kind: str, role: str, at: str, lang: str = "ja") -> str:
    return RETIRED_SENTENCES[canon_lang(lang)][(kind, role)].format(date=retired_date(at))


def render_retired(iri: str, kind: str, role: str, at: str, *, lang: str = "ja") -> str:
    """410 の HTML。題・見出しは同じ文で、本文の段落は出さない。値・データセットの ID・名前は出さない。"""
    sentence = retired_sentence(kind, role, at, lang)
    return _message_page(
        lang=lang, page_title=sentence, heading=sentence, body_text="", iri=iri
    )


def render_checking(iri: str, *, lang: str = "ja") -> str:
    """503（この ID の状態を確かめている所）の HTML。"""
    sentence = CHECKING_SENTENCES[canon_lang(lang)]
    return _message_page(
        lang=lang, page_title=sentence, heading=sentence, body_text="", iri=iri
    )


def retired_turtle(iri: str, kind: str, role: str, at: str) -> str:
    """410 の Turtle（機械向け・契約 §7.5）: その ID を主語に、種類・区分・いつ の 3 文。
    値は決まった語の IRI と ``xsd:dateTime``。値・データセットの ID は出さない。"""
    if not turtle_iri_ok(iri):
        raise ValueError("iri cannot be written as a Turtle IRI")
    if kind not in retired_ids.KINDS or role not in retired_ids.ROLES:
        raise ValueError("unknown kind or role")
    dt = datetime.fromisoformat(at.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    stamp = dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    base = retired_ids.VOCAB_VALUE_BASE
    return (
        f"<{iri}> <{retired_ids.P_KIND}> <{base}{kind}> .\n"
        f"<{iri}> <{retired_ids.P_ROLE}> <{base}{role}> .\n"
        f'<{iri}> <{retired_ids.P_AT}> "{stamp}"^^<http://www.w3.org/2001/XMLSchema#dateTime> .\n'
    )
