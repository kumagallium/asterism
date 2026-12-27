"""demo-agent for the ARiSE grounded-answer demo.

Consuming layer, deliberately OUTSIDE asterism core: the runtime answer
generation must not live in the Claude-free core API (see
docs/architecture/ontology-mapping-boundary-and-provenance.md §1/§5).

Two modes:

- **mock** (default): returns fixtures so the UI can build against the
  contract with zero backend deps.
- **real**: set ``CSV2RDF_OXIGRAPH_URL`` to query a live Oxigraph through the
  datasets' DECLARED query tools (each dataset's ``query_tools.yaml``, run by
  the schema-agnostic engine ``asterism.query_tools``) and compose a grounded
  answer *deterministically* — no LLM, fully reproducible, which is exactly
  the sovereignty/reproducibility story the demo wants. No dataset is special:
  starrydata's tools are content like everyone else's (#20 P4).

Contract (also in ../handoff_to_claude_code_arise_demo.md §3):
    POST /demo/ask        {question, history?[]} -> {answer, citations[], notes[]}
                          (history = earlier {role, content} turns of the chat
                           this question continues — ADR ask-chat-threads.md)
    GET  /demo/provenance -> {iri, chain[]}

Run (mock):  uvicorn app:app --port 8090 --reload
Run (real):  CSV2RDF_OXIGRAPH_URL=http://localhost:7878 uvicorn app:app --port 8090
             (the dev compose publishes the inner store on 7878 only when started with
             ``-f compose.yaml -f compose.inner-port.yaml``)
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re

import httpx
from asterism import loopback_auth
from asterism.exposure import raw_sparql_enabled
from fastapi import FastAPI, Header, HTTPException, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

# デスクトップの子として起こされたとき（asterism-local）だけ、親が 2 つの合言葉を環境で渡す。
# どちらも、ほかの物が読む前・孫のプロセスを起こす前に取り出して、環境から消す。
#   - つなぐ先（内側のストア）の合言葉 → loopback_auth の表へ（OxigraphClient が付ける）
#   - この口に掛ける合言葉 → 下で RequireBearer に渡す
# サーバの形（compose）・単体で起こす形では、どちらも無い＝今までどおり。
loopback_auth.adopt_env()
_DOOR_TOKEN = loopback_auth.take_door_token()

_OXIGRAPH_URL = os.environ.get("CSV2RDF_OXIGRAPH_URL")
_REAL = bool(_OXIGRAPH_URL)
_RES = "https://kumagallium.github.io/asterism/starrydata/resource/"

# Exposure profile (ADR store-mcp-split): when False, the raw read-only SPARQL
# escape is withheld — the Ask LLM is given ONLY the typed tools, and the
# /demo/sparql passthrough is disabled. Typed tools stay available. Default open.
_EXPOSE_RAW_SPARQL = raw_sparql_enabled()

# #18 LLM NL->SPARQL escape config. Model is overridable for cost tuning; the
# escape only fires when the deterministic typed path finds nothing (see ask()).
_ASK_MODEL = os.environ.get("ASTERISM_ASK_MODEL", "claude-sonnet-4-6")
# Default model when the request selects an OpenAI / OpenAI-compatible provider
# but pins no model id (the UI normally sends the active model's id via header).
_OPENAI_ASK_MODEL = os.environ.get("ASTERISM_OPENAI_ASK_MODEL", "gpt-4o")
_OPENAI_PROVIDERS = frozenset(
    {"openai", "openai-compatible", "openai_compatible", "sakura", "gemini", "google"}
)
# Gemini は Google の OpenAI 互換エンドポイント固定（利用者指定の base は使わない。
# asterism_step0.llm.GEMINI_OPENAI_BASE と同じ値 — Docker 版は step0 を持たないので複製）。
_GEMINI_PROVIDERS = frozenset({"gemini", "google"})
_GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta/openai/"
_GEMINI_ASK_MODEL = os.environ.get("ASTERISM_GEMINI_ASK_MODEL", "gemini-2.5-flash")
# GitHub Copilot サブスク（公式 SDK）。キー無し・単一ユーザー（デスクトップ）専用。
_COPILOT_PROVIDERS = frozenset({"copilot-subscription", "copilot"})
_COPILOT_ASK_MODEL = os.environ.get("ASTERISM_COPILOT_ASK_MODEL", "auto")
# Copilot の 1 回の Ask が待つ上限秒（ツール往復を含む）。
_COPILOT_TIMEOUT_S = 300.0


def _single_user() -> bool:
    return (os.environ.get("ASTERISM_SINGLE_USER") or "").strip().lower() in ("1", "true", "yes")
# 打ち切りまでのツール往復数。5 では足りない実例が出た（ZT 最大値のような集計は
# スキーマ内省 → 述語特定 → 集計 → 結合で 4〜6 クエリかかり、弱いモデルほど
# やり直しも挟む — 利用者報告 2026-09-02）。最終ステップは submit_answer を強制。
_ASK_MAX_STEPS = 7

# 空返答（ツール呼び出しも本文も無い）への促し。弱いモデルはツール呼び出しの
# 構文を落とすことがあり、そこで打ち切ると「答えられませんでした」だけが残る。
_NUDGE_PROMPT = "返答が空でした。ツールを使って調べを進めるか、submit_answer で答えを提出してください。"

# 打ち切り時の最後の一手: ツール無しで「ここまでで言えること」を書かせる。
# データの裏付けが無い部分の明言義務は system プロンプト側の規律がそのまま効く。
_LAST_RESORT_PROMPT = (
    "調査はここまでです。これまでのツール結果から言えることを答えてください。"
    "データの裏付けが足りない部分は、その旨をはっきり書いたうえで、一般知識で補ってください。"
)

# Ask token usage goes to the api's ledger through the api's /demo relay: this agent only
# puts the usage on its own reply as a header (USAGE_HEADER); the relay (which sits in the
# api, behind the key) reads it, records it, and drops it before the reply reaches the
# screen. This agent holds NO api key and calls NO api route (P0 Step 4c).
USAGE_HEADER = "X-Asterism-Usage"


def _server_llm(provider: str | None) -> tuple[str | None, str | None]:
    """Operator fallback ``(api_key, api_base)`` for Ask, or ``(None, None)``.

    Mirrors ``asterism_api.server_keys``: the UI/file store the api writes (the
    registry, mounted read-only here) first, then ``ASTERISM_LLM_KEY_<PROVIDER>``.
    For an openai-compatible shared key the stored ``api_base`` is pinned. Unset
    by default → ``(None, None)`` → the free typed showcase stays the no-key path."""
    p = (provider or "anthropic").strip().lower()
    root = os.environ.get("CSV2RDF_REGISTRY_ROOT")
    if root:
        try:
            with open(os.path.join(root, "_llm", "server_keys.json"), encoding="utf-8") as fh:
                data = json.load(fh)
            entry = data.get(p) if isinstance(data, dict) else None
            if isinstance(entry, dict) and str(entry.get("api_key") or "").strip():
                return entry["api_key"].strip(), (str(entry.get("api_base") or "").strip() or None)
        except (OSError, ValueError):
            pass
    env = (os.environ.get(f"ASTERISM_LLM_KEY_{p.replace('-', '_').upper()}") or "").strip()
    return (env or None), None

app = FastAPI(title=f"asterism demo-agent ({'real' if _REAL else 'mock'})")

# CORS: only the configured UI origin(s) may read our responses cross-origin. A
# wildcard would let ANY web page the operator visits drive /demo/ask|/demo/sparql
# against the live store and read the result (drive-by exfiltration of unpublished
# data). Override with ASTERISM_DEMO_CORS_ORIGINS (comma-separated); defaults to
# the local Vite dev origins. allow_credentials stays off (no cookies cross-origin).
_CORS_ORIGINS = [
    o.strip()
    for o in os.environ.get(
        "ASTERISM_DEMO_CORS_ORIGINS",
        "http://localhost:5173,http://127.0.0.1:5173",
    ).split(",")
    if o.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_CORS_ORIGINS,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)
# いちばん外側（最後に足した物が最初に要求を受ける）。デスクトップでは、この口は loopback の
# 空きポートで、届いてよいのは api の中継だけ。合言葉の無い要求は、CORS の下調べも /health も
# 含めて、アプリへ渡さずに断る（合言葉を知っているのは、この子を起こした api だけ）。
if _DOOR_TOKEN is not None:
    app.add_middleware(loopback_auth.RequireBearer, token=_DOOR_TOKEN)


class HistoryTurn(BaseModel):
    """One earlier turn of the chat this question continues (``role`` = user |
    assistant, ``content`` = the question text / the answer text)."""

    role: str
    content: str


class AskRequest(BaseModel):
    question: str
    # Chat (ADR ask-chat-threads.md): the EARLIER turns of the conversation this
    # question belongs to, oldest first. The client holds the thread (the agent
    # stays stateless — the registry is mounted read-only here); the turns are
    # replayed as the LLM's message prefix so a follow-up ("and for Seebeck?",
    # "those samples") resolves. Only the LLM routing path uses it; the no-key
    # typed showcase is one-shot by nature. Empty = a single question (v1 contract).
    history: list[HistoryTurn] = []


class SparqlRequest(BaseModel):
    query: str
    max_rows: int = 200


# ---------------------------------------------------------------------------
# mock fixtures (used when CSV2RDF_OXIGRAPH_URL is unset)
# ---------------------------------------------------------------------------

_ASK_FIXTURE = {
    "answer": (
        "記録上の最大 ZT は SnSe の約 2.6（curve 1-2-3 / paper 1）。"
        "なお 3.5 を超える極端値が 7 件あるが、軸ラベル誤り等のデジタル化誤差の"
        "可能性が高いため除外している。"
    ),
    "citations": [
        {
            "iri": f"{_RES}curve/1-2-3",
            "kind": "curve",
            "label": "Fig.3 ZT vs T",
            "fields": {"propertyY": "ZT", "yMax": 2.6},
        },
        {
            "iri": f"{_RES}sample/1-2",
            "kind": "sample",
            "label": "SnSe",
            "fields": {"composition": "SnSe"},
        },
    ],
    "notes": ["物理的にあり得ない ZT（>3.5）を 7 件除外した（デジタル化誤差の可能性）"],
}

_PROV_FIXTURE = {
    f"{_RES}curve/1-2-3": [
        {
            "step": "curve",
            "iri": f"{_RES}curve/1-2-3",
            "label": "Fig.3 ZT vs T",
            "detail": "ZT; yMax=2.6",
        },
        {
            "step": "sample",
            "iri": f"{_RES}sample/1-2",
            "label": "SnSe",
            "detail": "composition=SnSe",
        },
        {
            "step": "paper",
            "iri": f"{_RES}paper/1",
            "label": "SnSe paper",
            "detail": "id=10.1/xyz",
        },
        {
            "step": "digitization",
            "iri": f"{_RES}digitization/xyz",
            "label": "DigitizationActivity",
            "detail": "WebPlotDigitizer; atTime=2020-01-01",
        },
        {
            "step": "ingestion",
            "iri": f"{_RES}ingestion/abc",
            "label": "IngestionActivity",
            "detail": "atTime=2026-05-01",
        },
    ]
}


# ---------------------------------------------------------------------------
# real mode: one lazily-built Oxigraph client + deterministic answer composer
# ---------------------------------------------------------------------------

_state: dict = {}


def _client():
    c = _state.get("client")
    if c is None:
        from asterism.oxigraph_client import OxigraphClient, OxigraphConfig

        c = OxigraphClient(OxigraphConfig(base_url=_OXIGRAPH_URL))
        _state["client"] = c
    return c


# A crude formula-ish token grabber for composition questions (e.g. "Bi2Te3").
_FORMULA_RE = re.compile(r"[A-Z][A-Za-z0-9().]{1,}")

# Questions that reach BEYOND the demo-scoped typed tools (which only rank a single
# property or search by composition): crystal structure (a second, Materials-Project
# dataset) or a correlation between two things. These are exactly the cross-dataset
# questions the LLM escape exists for — it can join datasets (e.g. starrydata
# compositionString == Materials Project formula) and write the SPARQL. So even when
# a typed keyword like "ZT" is also present, defer to the escape rather than dump a
# single-property ranking that ignores half the question.
_BEYOND_TYPED = re.compile(
    r"結晶構造|結晶系|空間群|格子|crystal|structure|lattice|space\s*group|"
    r"相関|correlat|横断|cross[- ]?dataset|どんな.{0,16}どんな|どの.{0,16}どの",
    re.IGNORECASE,
)


def _route(question: str) -> tuple[str, str | None, float | None]:
    """Pick a tool + args from the question. Deterministic, demo-scoped."""
    q = question.lower()
    if "zt" in q or "figure of merit" in q or "性能指数" in q:
        return ("rank", "ZT", 3.5)
    if "seebeck" in q or "ゼーベック" in q or "熱起電力" in q or "thermopower" in q:
        return ("rank", "Seebeck coefficient", None)
    m = _FORMULA_RE.search(question)
    return ("search", m.group(0) if m else None, None)


def _compose_rank(rank: dict) -> dict:
    py = rank.get("property_y")
    results = rank.get("results", [])
    excluded = rank.get("excluded_implausible", 0)
    mp = rank.get("max_plausible")
    if not results:
        return {
            "answer": f"{py} の該当データが見つかりませんでした。",
            "citations": [],
            "notes": [],
        }
    top = results[0]
    comp = top.get("composition") or "(組成不明)"
    ans = f"記録上の最大 {py} は {comp} の約 {top.get('value')}"
    if top.get("title"):
        ans += f"（{top['title']}）"
    ans += "。"
    notes: list[str] = []
    if excluded:
        ans += (
            f" なお {mp} を超える極端値が {excluded} 件あるが、"
            "デジタル化誤差の可能性として除外している。"
        )
        notes.append(f"物理的にあり得ない {py}（>{mp}）を {excluded} 件除外した")
    citations: list[dict] = []
    if top.get("curve_iri"):
        citations.append(
            {
                "iri": top["curve_iri"],
                "kind": "curve",
                "label": top.get("title") or comp,
                "fields": {
                    "propertyY": py,
                    "yMax": top.get("value"),
                    "composition": top.get("composition"),
                },
            }
        )
    if top.get("sample_iri"):
        citations.append(
            {
                "iri": top["sample_iri"],
                "kind": "sample",
                "label": comp,
                "fields": {"composition": top.get("composition")},
            }
        )
    return {"answer": ans, "citations": citations, "notes": notes}


def _compose_search(comp: str | None, res: dict) -> dict:
    results = res.get("results", [])
    if not results:
        return {
            "answer": f"組成 '{comp}' に一致するサンプルは見つかりませんでした。",
            "citations": [],
            "notes": [],
        }
    n = res.get("count", len(results))
    head = results[0]
    ans = (
        f"組成 '{comp}' に一致するサンプルが {n} 件見つかりました"
        f"（例: {head.get('composition')}）。"
    )
    citations = [
        {
            "iri": r["sample_iri"],
            "kind": "sample",
            "label": r.get("composition") or "sample",
            "fields": {"composition": r.get("composition"), "paper": r.get("title")},
        }
        for r in results[:5]
        if r.get("sample_iri")
    ]
    return {"answer": ans, "citations": citations, "notes": []}


# ---------------------------------------------------------------------------
# #18 / P4-2b LLM tool-use agent (consuming layer only — core stays Claude-free)
# ---------------------------------------------------------------------------
# With a user-brought key, an LLM does the routing instead of a brittle keyword
# matcher: it introspects the live vocabulary via schema_summary and PICKS the
# right read-only tool per question — the DETERMINISTIC declared tools of every
# dataset (cited, human-vetted content — no dataset is special) when a
# question fits one, or raw read-only SPARQL (run_sparql) for anything else
# (cross-dataset joins, correlations, custom shapes). It composes a grounded answer
# with citations from the actual results. Still an escape per the product direction
# (the no-key path is the deterministic typed showcase), and still read-only — the
# LLM can never mutate the store.

_RUN_SPARQL_TOOL = {
    "name": "run_sparql",
    "description": (
        "Run a READ-ONLY SPARQL SELECT/ASK against the store and get back "
        "{columns, rows, count, truncated} (or {error}). Use the EXACT class/"
        "predicate IRIs from the schema in the system prompt, wrapped in <>. "
        "Update-form queries are rejected."
    ),
    "input_schema": {
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"],
    },
}

# A vetted tool names its own evidence: any result field holding a subject IRI
# (``subject_iri``, ``min_subject_iri``, ``max_subject_iri``, …) is a record the
# answer stands on. Deterministic, order-preserving, deduped.
_CITE_ROWS_MAX = 3  # a result this small IS the evidence; bigger is a listing
_CITE_IRIS_MAX = 8


def _collect_tool_citations(into: list[dict], items: list) -> None:
    """Append ``{"iri": …}`` for every subject IRI in a small tool result."""
    if not items or len(items) > _CITE_ROWS_MAX:
        return
    seen = {c["iri"] for c in into}
    for row in items:
        if not isinstance(row, dict):
            continue
        # The ROW's own key order, not alphabetical: the tool's result mapping
        # fixes it (so it is deterministic), and it reads the way the tool means
        # it — a range cites its minimum before its maximum, where sorting the
        # keys would put `max_…` first.
        for key in row:
            if key != "subject_iri" and not key.endswith("_subject_iri"):
                continue
            iri = row.get(key)
            if not isinstance(iri, str) or not iri.startswith(("http://", "https://")):
                continue
            if iri in seen or len(into) >= _CITE_IRIS_MAX:
                continue
            seen.add(iri)
            into.append({"iri": iri})


def _collect_knowledge_citations(into: list[dict], items: list) -> None:
    """知識の問い（``answer_knowledge_question``）の項目の根拠の文 IRI を出典に足す。
    他の道具と違い、件数に関わらず足す（根拠の文は項目が持つ・上限は ``_CITE_IRIS_MAX``・
    重複なし・項目の順）。文字列（引用）はここでは付けない — 後段が文 IRI からストアで引く。"""
    seen = {c["iri"] for c in into}
    for row in items or []:
        if not isinstance(row, dict):
            continue
        for ev in row.get("evidence") or []:
            iri = ev.get("iri") if isinstance(ev, dict) else None
            if not isinstance(iri, str) or not iri.startswith(("http://", "https://")):
                continue
            if iri in seen or len(into) >= _CITE_IRIS_MAX:
                continue
            seen.add(iri)
            into.append({"iri": iri})


def _knowledge_tool_def(reg_root: str | None) -> dict | None:
    """registry の ``themes.json`` に知識の問い（``kq_…``）があれば、その名前を並べた道具の定義。"""
    if not reg_root:
        return None
    from asterism.themes import load_themes_file

    names: list[str] = []
    with contextlib.suppress(Exception):
        for theme in (load_themes_file(reg_root) or {}).get("themes") or []:
            for name, sel in (theme.get("selections") or {}).items():
                if isinstance(sel, dict) and sel.get("mode") == "knowledge":
                    names.append(f"{name} ({sel.get('title') or name})")
    if not names:
        return None
    return {
        "name": "answer_knowledge_question",
        "description": (
            "[verified] Answer a KNOWLEDGE question from the relations a person confirmed "
            "(what lowers / raises / affects a term, its parts, its kinds; which methods make / "
            "measure it, what it makes / measures, what turns into it / what it turns into, "
            "what competes with it, its properties / which materials have a property, which "
            "properties are not yet recorded for it). Each item may carry the paper sentences "
            "it was read from (evidence). Rows of the new types carry `sentence`, the relation "
            "in words: use it as is and do not assemble the direction yourself. "
            "Takes only the question's name. "
            "Available: " + "; ".join(names[:20])
        ),
        "input_schema": {
            "type": "object",
            "properties": {"tool_name": {"type": "string"}},
            "required": ["tool_name"],
        },
    }


#: 道具の説明に並べる台帳の問いの最大件数（利用者の文に語が出る問いを先に・残りは件数の多い順）。
_LEDGER_QUESTIONS_MAX = 40
_CJK = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")


def _ledger_lang(question: str) -> str:
    """問いの文に日本語の文字があれば ``ja``・無ければ ``en``（答えの文の言い方だけ）。"""
    return "ja" if _CJK.search(question or "") else "en"


def _ledger_entries(reg_root: str | None, question: str) -> list[dict]:
    """registry の台帳と写しを読んで、答えられる問いを機械で並べる（AI は使わない）。
    返りは ``[{source, ledger, copy, questions}]``（問いが 1 つも無い取り込み元は入れない）。"""
    if not reg_root:
        return []
    from asterism import ledger_answer

    lang = _ledger_lang(question)
    out: list[dict] = []
    found: list = []
    with contextlib.suppress(Exception):
        found = ledger_answer.find_ledgers(reg_root)
    for source, ledger, copy in found:
        # 1 つの取り込み元が壊れていても、ほかの取り込み元の問いは出す
        with contextlib.suppress(Exception):
            qs = ledger_answer.ledger_questions(ledger, copy, lang=lang)
            if qs:
                out.append({"source": source, "ledger": ledger, "copy": copy, "questions": qs})
    return out


def _ledger_choices(
    entries: list[dict], question: str, limit: int = _LEDGER_QUESTIONS_MAX
) -> list[tuple[str, dict, dict]]:
    """道具の説明に並べる問い ``[(AI に見せる名前, 取り込み元の entry, 問い)]``。

    利用者の文に語の名前（別名を含む）が出る問いを先に、残りは件数の多い順で、合わせて最大
    ``limit`` 件。取り込み元が複数なら名前に取り込み元の印（``s1``・``s2``…）を機械が付けて
    一意にする（``lq_s2_<op>_…``）。"""
    said = (question or "").casefold()
    multi = len(entries) > 1
    rows: list[tuple[bool, int, int, str, dict, dict]] = []
    for idx, e in enumerate(entries, 1):
        names: dict[str, list[str]] = {}
        for t in e["copy"].terms:
            if "id" in t:
                names[str(t["id"])] = [
                    str(n).casefold()
                    for n in [t.get("name"), *(t.get("aliases") or [])]
                    if isinstance(n, str) and len(n.strip()) >= 2
                ]
        for q in e["questions"]:
            hit = any(n in said for n in names.get(str(q["term"]["id"]), ()))
            shown = f"lq_s{idx}_" + q["name"][3:] if multi else q["name"]
            rows.append((not hit, -int(q["count"]), idx, shown, e, q))
    rows.sort(key=lambda r: r[:4])
    return [(r[3], r[4], r[5]) for r in rows[: max(0, limit)]]


def _ledger_tool_def(choices: list[tuple[str, dict, dict]]) -> dict | None:
    """台帳の問いの名前を並べた道具の定義。問いが 1 つも無ければ ``None``。"""
    if not choices:
        return None
    multi = len({id(e) for _, e, _ in choices}) > 1
    lines = []
    for shown, e, q in choices:
        where = f" [{e['source']}]" if multi else ""
        lines.append(f"{shown} ({q['text']}, {q['count']}){where}")
    return {
        "name": "answer_ledger_question",
        "description": (
            "[not all confirmed] Answer a KNOWLEDGE question from the relations recorded in the "
            "knowledge ledger, INCLUDING relations no person has confirmed yet (each item says "
            "`confirmed` true or false). Same kinds of questions as answer_knowledge_question "
            "(what lowers / raises / affects a term, its parts and kinds, which methods make / "
            "measure it, its properties, which properties are not yet recorded for it). Prefer "
            "answer_knowledge_question when it lists the question; use this one when it does not. "
            "Takes only the question's name from the list: never write a value, IRI, type or "
            "term yourself. Rows carry `sentence`, the relation in words: use it as is. If an "
            "item is not confirmed, say so in the answer. "
            "Available: " + "; ".join(lines)
        ),
        "input_schema": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
    }


_JSON_FENCE = re.compile(r"^```(?:json)?\s*(.+?)\s*```$", re.DOTALL)


def _answer_payload(text: str) -> dict | None:
    """The `submit_answer` payload a model wrote as TEXT, or None.

    Only a JSON object carrying a STRING ``answer`` counts — an ordinary answer
    that merely happens to start with a brace is left alone. Citations that come
    along are kept (they are the model's, same as via the tool call); anything
    else in the object is ignored.
    """
    if not text:
        return None
    body = text
    fenced = _JSON_FENCE.match(body)
    if fenced:
        body = fenced.group(1).strip()
    if not body.startswith("{"):
        return None
    try:
        data = json.loads(body)
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("answer"), str):
        return None
    out: dict = {"answer": data["answer"]}
    if isinstance(data.get("citations"), list):
        out["citations"] = [c for c in data["citations"] if isinstance(c, dict) and c.get("iri")]
    if isinstance(data.get("notes"), list):
        out["notes"] = [n for n in data["notes"] if isinstance(n, str)]
    return out


_SUBMIT_ANSWER_TOOL = {
    "name": "submit_answer",
    "description": (
        "Submit the final grounded answer once you have the data you need. "
        "Cite the IRIs that actually appear in your query results — never "
        "invent values or IRIs."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "answer": {
                "type": "string",
                "description": "Concise answer in Japanese, grounded in the rows.",
            },
            "citations": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "iri": {"type": "string"},
                        "kind": {"type": "string"},
                        "label": {"type": "string"},
                    },
                    "required": ["iri"],
                },
            },
            "notes": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["answer"],
    },
}

_ASK_SYSTEM = """\
You answer questions over an RDF graph that may span MULTIPLE datasets. You have
deterministic typed tools AND raw read-only SPARQL — YOU choose which fits the
question. Make NO assumptions about the vocabulary beyond the schema below — it
lists the classes, predicates, and per-class predicate shapes that ACTUALLY exist
in the store, with usage counts.

Choosing a tool:
- Every dataset publishes its own VERIFIED typed tools, named
  `<dataset>__<tool>` and described as [verified · dataset:...]. PREFER a
  verified tool whenever the question fits its description — they are
  deterministic, human-vetted, and return citable IRIs. No dataset is special;
  read the tool descriptions to see what each one answers.
- Data-quality honesty: if a verified ranking tool takes a plausibility-cap
  parameter (e.g. max_plausible), consider calling it once WITHOUT the cap too,
  and mention any physically-implausible outliers you excluded.
- If a tool result carries `warnings`, the data itself is suspect for that
  question (e.g. numbers stored as text under ORDER BY). Do NOT present the
  value as settled: state the caveat in the answer, and prefer re-running with
  the suggested cast (xsd:double(?var)) when the warning names one.
- ANYTHING ELSE — cross-dataset joins, correlations between two things, custom
  shapes, or a question no verified tool covers — write SPARQL and run_sparql.

Cross-dataset joins (IMPORTANT): datasets can relate by shared literal VALUES, not
only by predicates. For example a starrydata `compositionString` may EQUAL a
Materials Project `formula`. To answer a question that spans datasets, JOIN on the
shared value, e.g.
  ?samp <…/compositionString> ?c . ?mat <…/formula> ?c . ?mat <…/hasCrystalStructure> ?cs .
Use the EXACT class/predicate IRIs from the schema, in <>.
Upper words (rdfs/owl): to ask by a SHARED/upper class or property, use a property path —
(rdfs:subClassOf|owl:equivalentClass|^owl:equivalentClass)* for classes and
(rdfs:subPropertyOf|owl:equivalentProperty|^owl:equivalentProperty)* for properties (there
is NO reasoner, so the path is the only way to reach the narrower words).

Conversation: this may be a multi-turn chat. Any earlier turns precede the current
question; a follow-up may refer back to them ("those samples", "the same paper",
"and for Seebeck?"). Resolve such references from the earlier turns, but ALWAYS
re-derive the facts by calling tools in THIS turn — never repeat numbers or IRIs
from memory, and never cite an IRI that did not appear in this turn's results.

Rules:
- Use ONLY IRIs that appear in the schema. SELECT enough to cite (the subject IRI).
  Add LIMIT (<=50).
- If a query errors or returns nothing, read it and try a DIFFERENT query (try a
  few times — e.g. relax a join, check the actual predicate). Do not give up after
  one failure.
- Call submit_answer with a concise Japanese answer + citations whose IRIs
  literally appear in your results. NEVER fabricate values or IRIs, and NEVER
  submit a placeholder like "ダミー" — if the data genuinely cannot answer (e.g. the
  two datasets share no join key), say so HONESTLY and explain what is missing.

General-knowledge fallback: if the question has nothing to do with the published
data, OR you tried the relevant verified tools / SPARQL in good faith and genuinely
found no matching data, you may answer from your own general knowledge instead of
retrying tools forever. When you do this, the answer text itself MUST say plainly
that it is a general answer with no backing from the published data (e.g. "これは
公開データからの裏付けがない一般的な回答です"), and submit_answer's citations
must be empty. This does not relax the NEVER-fabricate rule above — never dress up
a guess as a grounded, cited fact. The reverse failure is just as real: avoiding an
answer or reaching for this fallback when the data ACTUALLY has what's needed is a
failure too — keep trying different queries while a real path to grounded facts
remains, and use this fallback only once that path is genuinely exhausted, or the
question was never about the published data to begin with.

Schema (classes / predicates / per-class shapes with counts):
%s
"""


def _anthropic_client(api_key: str):
    """Build an Anthropic client. Overridable via ``_state['anthropic_factory']``
    so tests can inject a fake without a network call or a real key."""
    factory = _state.get("anthropic_factory")
    if factory is not None:
        return factory(api_key)
    import anthropic

    return anthropic.Anthropic(api_key=api_key)


def _openai_client(api_key: str, base_url: str | None):
    """Build an OpenAI (Chat Completions) client for any OpenAI-compatible endpoint
    — ``base_url`` selects it (Sakura AI Engine / Groq / Ollama / vLLM). Overridable
    via ``_state['openai_factory']`` so tests inject a fake without a network call."""
    factory = _state.get("openai_factory")
    if factory is not None:
        return factory(api_key, base_url)
    from openai import OpenAI

    if base_url == _GEMINI_BASE and not (api_key or "").strip():
        # SDK が環境変数 OPENAI_API_KEY を拾って Google に送るのを防ぐ。
        raise HTTPException(400, "Gemini needs an API key — set one in Settings")
    return OpenAI(api_key=api_key, base_url=base_url or None)


def _to_openai_tools(tools: list[dict]) -> list[dict]:
    """Convert our Anthropic-shaped tool defs to OpenAI function-calling shape."""
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t["input_schema"],
            },
        }
        for t in tools
    ]


def _parse_json_args(raw: str | None) -> dict:
    """Parse an OpenAI tool-call ``arguments`` JSON string, tolerating junk."""
    if not raw:
        return {}
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def _add_anthropic_usage(acc: dict, u: object) -> None:
    if u is None:
        return
    acc["input_tokens"] += getattr(u, "input_tokens", 0) or 0
    acc["output_tokens"] += getattr(u, "output_tokens", 0) or 0
    acc["cache_read_tokens"] += getattr(u, "cache_read_input_tokens", 0) or 0
    acc["cache_write_tokens"] += getattr(u, "cache_creation_input_tokens", 0) or 0


def _add_openai_usage(acc: dict, u: object) -> None:
    if u is None:
        return
    acc["input_tokens"] += getattr(u, "prompt_tokens", 0) or 0
    acc["output_tokens"] += getattr(u, "completion_tokens", 0) or 0


def _set_usage_header(response: Response, provider: str, model: str, usage: dict) -> None:
    """Put the Ask call's token usage on the reply as a header (see USAGE_HEADER).

    Nothing is sent anywhere from here. No usage (all zero) -> no header."""
    if sum(int(usage.get(k, 0) or 0) for k in usage) <= 0:
        return
    event = {"provider": provider, "model_id": model, **usage}
    response.headers[USAGE_HEADER] = json.dumps(event, ensure_ascii=True, separators=(",", ":"))


# Chat history bounds. The thread lives in the client; we replay only a recent
# window so a long chat cannot blow the context (or the bill) — older turns fall
# off, and one over-long turn (a big GFM table) is clipped, not dropped.
_HISTORY_MAX_TURNS = 12  # most recent turns kept (= 6 question/answer exchanges)
_HISTORY_MAX_CHARS = 4000  # per turn


def _prior_messages(history: list | None) -> list[dict]:
    """Earlier chat turns → the ``messages`` prefix the LLM sees before the
    current question (both providers take the same {role, content} shape).

    Defensive by design — the turns come from the browser's local store:
    unknown roles and empty turns are dropped, over-long turns are clipped,
    same-role runs are coalesced (an errored answer leaves two user turns in a
    row), only the most recent window is kept, and the result is normalised to
    start with a user turn and end with an assistant turn — the current
    question is appended as the next user turn by the caller, so a dangling
    trailing user turn (an earlier question that never got its answer) is
    dropped rather than merged into the new question."""
    out: list[dict] = []
    for turn in history or ():
        role = str(getattr(turn, "role", "") or "").strip().lower()
        text = str(getattr(turn, "content", "") or "").strip()
        if role not in ("user", "assistant") or not text:
            continue
        if len(text) > _HISTORY_MAX_CHARS:
            text = text[:_HISTORY_MAX_CHARS].rstrip() + " …"
        if out and out[-1]["role"] == role:
            out[-1]["content"] += "\n\n" + text
        else:
            out.append({"role": role, "content": text})
    out = out[-_HISTORY_MAX_TURNS:]
    while out and out[0]["role"] != "user":
        out.pop(0)
    if out and out[-1]["role"] == "user":
        out.pop()
    return out


def _render_schema(schema: dict) -> str:
    """Compact text rendering of schema_summary for the system prompt."""
    lines: list[str] = ["Classes:"]
    for c in schema.get("classes", []):
        lines.append(f"  <{c['iri']}>  (instances: {c['count']})")
    lines.append("Per-class predicates (shape):")
    for s in schema.get("class_shapes", []):
        preds = ", ".join(f"<{p['iri']}>" for p in s.get("predicates", []))
        lines.append(f"  <{s['class']}>: {preds}")
    lines.extend(_render_shared_terms(schema))
    return "\n".join(lines)


def _render_shared_terms(schema: dict) -> list[str]:
    """schema_summary の shared_terms / lines をプロンプト用の行にする（無ければ []）。

    純関数。共有のことば（上位語）と、それを答えるデータセット側の語・標準・CQ ツール、
    およびデータセット同士の対応線を描く。
    """
    out: list[str] = []
    terms = schema.get("shared_terms") or []
    if terms:
        out.append("Shared terms (upper words; ask by these, reach the narrower ones via the path):")
        for t in terms:
            head = f"  <{t['iri']}> \"{t.get('label', '')}\" ({t.get('kind', 'class')})"
            if t.get("comment"):
                head += f" — {t['comment']}"
            out.append(head)
            for n in t.get("narrower") or []:
                ds = n.get("dataset_id")
                where = f"dataset {ds}" if ds else "perspective"
                out.append(f"    narrower: <{n['iri']}> \"{n.get('label', '')}\" ({where})")
            if t.get("standards"):
                out.append("    standards: " + ", ".join(f"<{i}>" for i in t["standards"]))
            if t.get("cqs"):
                out.append("    tools: " + ", ".join(t["cqs"]))
    links = schema.get("lines") or []
    if links:
        out.append("Alignment lines between dataset words:")
        for ln in links:
            out.append(f"  <{ln['source']}> {ln['relation']} <{ln['target']}>")
    return out


def _blocks_to_dicts(content: list) -> list[dict]:
    """Reconstruct assistant content blocks as plain dicts to send back."""
    out: list[dict] = []
    for b in content:
        if getattr(b, "type", None) == "text":
            out.append({"type": "text", "text": b.text})
        elif getattr(b, "type", None) == "tool_use":
            out.append(
                {"type": "tool_use", "id": b.id, "name": b.name, "input": b.input}
            )
    return out


def _param_json_schema(p) -> dict:
    """Map a declared ToolParam to an Anthropic tool input_schema property."""
    if p.type == "number":
        base: dict = {"type": "number"}
    elif p.type == "integer":
        base = {"type": "integer"}
    elif p.type == "enum":
        base = {"type": "string", "enum": list(p.enum or ())}
    else:  # string, iri
        base = {"type": "string"}
    if p.description:
        base["description"] = p.description
    return base


def _content_tool_defs() -> tuple[list[dict], dict]:
    """Anthropic tool defs for EVERY dataset's declared query tools — no dataset
    is special (starrydata's tools are content in datasets/starrydata/ like
    everyone else's; the last hardcoded per-vocabulary tools left this file
    with the ask-generic-tools change).

    Returns ``(defs, registry)`` with ``registry[name] = (dataset, QueryTool)``.
    The engine knows no vocabulary; tools come from each dataset's
    ``query_tools.yaml`` (#112/#113), so a newly onboarded dataset (e.g. Materials
    Project) becomes a VERIFIED Ask tool for free — no per-dataset code here.
    """
    from asterism.query_tools import bundled_tools_enabled, load_all_query_tools

    defs: list[dict] = []
    registry: dict[str, tuple] = {}
    # Tools come from the workbench registry (registry/<id>/query_tools.yaml) —
    # what the user's catalog actually shows. The repo-bundled example datasets
    # (datasets/<name>/) are dev/demo content and join only when opted in via
    # ASTERISM_BUNDLED_TOOLS=1: Ask must never list tools for datasets that
    # exist nowhere in the UI.
    sources: dict[str, list] = dict(load_all_query_tools()) if bundled_tools_enabled() else {}
    reg_root = os.environ.get("CSV2RDF_REGISTRY_ROOT")
    if reg_root:
        with contextlib.suppress(Exception):
            sources.update(load_all_query_tools(reg_root))
    for dataset, qts in sources.items():
        for qt in qts:
            name = f"{dataset}__{qt.name}"
            defs.append(
                {
                    "name": name,
                    "description": f"[verified · dataset:{dataset}] {qt.description or qt.title}",
                    "input_schema": {
                        "type": "object",
                        "properties": {p.name: _param_json_schema(p) for p in qt.params},
                        "required": [p.name for p in qt.params if p.required],
                    },
                }
            )
            registry[name] = (dataset, qt)
    return defs, registry


async def _llm_answer_via(
    question: str,
    api_key: str,
    *,
    provider: str,
    model: str | None,
    api_base: str | None,
    history: list | None = None,
) -> tuple[dict, dict]:
    """Schema-grounded LLM agent: it PICKS among the deterministic VERIFIED tools
    (every dataset's declared query tools — starrydata's property_ranking and
    Materials Project's structure_by_composition alike, all content) and raw
    read-only SPARQL (run_sparql, the unverified escape), grounding the answer in
    real results (P4-2b — the LLM does the routing).

    Works across providers: Anthropic uses its tool-use loop; OpenAI / any
    OpenAI-compatible endpoint (Sakura AI Engine etc.) uses the function-calling
    loop. The tool DEFINITIONS and EXECUTION are shared — only the wire format
    differs. Returns ``(answer, usage)`` where answer is the
    ``{answer, citations, notes, sparql, verified_tools, unverified_sparql}``
    contract and usage is the accumulated token counts (for the ledger). All store
    access is read-only, so the LLM cannot mutate the store.
    """
    from asterism.answer_tools import schema_summary, sparql_query
    from asterism.query_tools import run_query_tool

    client = _client()
    schema = await schema_summary(
        client, max_classes=40, max_predicates=80, predicates_per_class=15
    )
    system = _ASK_SYSTEM % _render_schema(schema)
    # EVERY dataset's declared query_tools.yaml routes as a VERIFIED tool —
    # starrydata included (its tools are content in datasets/starrydata/, not
    # engine code). New datasets appear here for free; none is privileged.
    content_defs, content_registry = _content_tool_defs()
    # Exposure profile: when raw SPARQL is withheld, give the LLM ONLY the typed
    # tools (the declared content) and tell it so — it must answer from them or
    # honestly decline, never attempt run_sparql (which it does not have).
    tools = [*content_defs]
    reg_root = os.environ.get("CSV2RDF_REGISTRY_ROOT")
    knowledge_def = _knowledge_tool_def(reg_root)
    if knowledge_def is not None:
        tools.append(knowledge_def)
    # 台帳の問い（未確認の関係も使う・印は機械が付ける）。問いの名前だけを AI に選ばせる
    ledger_entries = await asyncio.to_thread(_ledger_entries, reg_root, question)
    ledger_choices = _ledger_choices(ledger_entries, question)
    ledger_def = _ledger_tool_def(ledger_choices)
    if ledger_def is not None:
        tools.append(ledger_def)
    ledger_pick = {shown: (e, q) for shown, e, q in ledger_choices}
    ledger_used: dict[str, dict] = {}  # 使った台帳の答え（finalize が機械で集める）
    if _EXPOSE_RAW_SPARQL:
        tools.append(_RUN_SPARQL_TOOL)
    else:
        system += (
            "\n\nNOTE: raw SPARQL is DISABLED in this deployment. Use ONLY the "
            "typed tools above. If no typed tool can answer the question, say so "
            "honestly via submit_answer — do not attempt arbitrary SPARQL."
        )
    tools.append(_SUBMIT_ANSWER_TOOL)

    used_sparql: list[str] = []
    verified_used: list[dict] = []  # provenance: vetted tools the answer used
    state = {"unverified": False}  # whether the unverified SPARQL escape was used
    # Deterministic caveats the tools raised about their OWN results (an untyped
    # number under ORDER BY, …). Carried to the answer regardless of whether the
    # model chose to mention them — the last line of defence is not the model.
    data_warnings: list[dict] = []
    # The records a VETTED tool actually returned, as citations — collected here
    # rather than left to the model. `submit_answer` takes citations from the
    # model, so an aggregate answer ("the 2θ range is 20.0°–80.0°") arrived with
    # none, and the reader had no way to see WHICH records produced the number
    # (live 2026-08-20). A tool that returns the min-holding and max-holding
    # record has named its own evidence; whether it reaches the reader must not
    # depend on what the model chose to mention — the same rule the data
    # warnings above already follow.
    #
    # Only from a result small enough to BE the evidence (a handful of rows), so
    # nothing is silently truncated: a listing tool's rows stay the model's call.
    tool_citations: list[dict] = []
    usage: dict = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
    }

    # Provider-agnostic tool execution: the loops differ only in wire format; this
    # runs the actual (read-only) tool by name and returns the JSON-able result.
    async def execute_tool(name: str, inp: dict) -> dict:
        try:
            if name == "run_sparql":
                state["unverified"] = True  # the unverified escape was used
                q = inp.get("query", "")
                result = await sparql_query(q, client, max_rows=50)
                # Disclose the query that ACTUALLY ran: sparql_query rewrites a
                # plain SELECT to read the cross-dataset canonical FROM-merge (#20),
                # so the user sees the real, reproducible query string.
                used_sparql.append(result.get("effective_query") or q)
                for warning in result.get("warnings") or []:
                    if warning not in data_warnings:
                        data_warnings.append(warning)
                return result
            if name == "answer_knowledge_question" and reg_root:
                from asterism.answer_tools import answer_knowledge_question

                out = await answer_knowledge_question(
                    str(inp.get("tool_name") or ""), client, registry_root=reg_root
                )
                if out.get("found"):
                    verified_used.append(
                        {"dataset": "knowledge", "name": out["tool_name"], "title": out["question"]}
                    )
                    _collect_knowledge_citations(tool_citations, out.get("items") or [])
                    # 他の道具と同じく LLM に返す件数は 50 件まで（打ち切ったら truncated。count は全件）
                    items = out.get("items") or []
                    out = {**out, "items": items[:50], "truncated": len(items) > 50}
                return out
            if name == "answer_ledger_question" and ledger_pick:
                from asterism import ledger_answer

                shown = str(inp.get("name") or "")
                if shown not in ledger_pick:
                    return {"error": f"unknown question name {shown!r}"}
                entry, q = ledger_pick[shown]
                if shown not in ledger_used:
                    ledger_used[shown] = ledger_answer.answer(
                        entry["ledger"], entry["copy"], q, lang=_ledger_lang(question)
                    )
                got = ledger_used[shown]
                items = got["items"]
                return {
                    "found": got["found"],
                    "question": got["question"],
                    "count": got["count"],
                    "unconfirmed_count": sum(1 for i in items if not i["confirmed"]),
                    # LLM に返す項目は 50 件まで・文と印だけ（鍵・根拠は機械が答えに付ける）
                    "items": [
                        {
                            "label": i["label"],
                            "sentence": i["sentence"],
                            "confirmed": i["confirmed"],
                            "tentative": i["tentative"],
                            "context": i["context"],
                        }
                        for i in items[:50]
                    ],
                    "truncated": len(items) > 50,
                }
            if name in content_registry:
                # A declared (verified) query tool from another dataset, e.g.
                # Materials Project's thermoelectric_structure — run the fixed
                # template through the canonical FROM-merge (cross-dataset).
                dataset, qt = content_registry[name]
                out = await run_query_tool(client, qt, dict(inp), max_rows=50)
                if out.get("sparql"):
                    used_sparql.append(out["sparql"])
                verified_used.append({"dataset": dataset, "name": qt.name, "title": qt.title})
                _collect_tool_citations(tool_citations, out.get("items") or [])
                return {
                    "count": out["count"],
                    "items": out["items"],
                    "truncated": out["truncated"],
                }
            return {"error": f"unknown tool {name!r}"}
        except Exception as exc:  # never let a bad tool call kill the loop
            if name == "run_sparql":
                used_sparql.append(inp.get("query", ""))
            return {"error": str(exc)}

    def finalize(data: dict, *, answered: bool = True) -> dict:
        # Queries are disclosed via the dedicated ``sparql`` field (UI panel).
        #
        # ``answered`` separates "here is the answer" from "this turn produced
        # no answer" (the model ran out of attempts, or replied without using a
        # single tool). Both used to come back as an ordinary answer card, so a
        # person who waited a minute got a flat sentence with no reason and no
        # next step — and no [もう一度] button, because that only appears when
        # the turn has no result at all. A flag lets the UI say "答えられません
        # でした" and offer the way forward.
        cited = list(data.get("citations") or [])
        seen = {str(c.get("iri") or "") for c in cited if isinstance(c, dict)}
        for extra in tool_citations:
            if extra["iri"] not in seen:
                seen.add(extra["iri"])
                cited.append(extra)
        out = {
            "answer": data.get("answer", ""),
            "citations": cited,
            "notes": list(data.get("notes") or []),
            "sparql": used_sparql,
            "verified_tools": verified_used,
            "unverified_sparql": state["unverified"],
            "warnings": data_warnings,
            "answered": answered,
        }
        # 使った台帳の答えを機械が集める（AI の文には頼らない・``verified_used`` と同じ作法）。
        # 道具を呼ばなかったときは欄ごと付けない（印も付かない）。
        if ledger_used:
            from asterism import ledger_answer

            block = ledger_answer.reply_block(list(ledger_used.values()))
            if block is not None:
                out["ledger"] = block
        return out

    # What the reader sees when the turn produced nothing. Says what happened
    # from THEIR side and what to try — never "試行回数の上限" (our bookkeeping).
    no_answer = "うまく答えられませんでした。聞き方を変えると答えられることがあります。"

    def finalize_text(text: str) -> dict:
        clean = (text or "").strip()
        # A model that could not (or would not) call `submit_answer` often writes
        # the tool's payload as ordinary text instead — the whole JSON object,
        # sometimes in a ``` fence. Printing that verbatim shows the reader
        # `{ "answer": "…", "citations": [] }` where a sentence belongs (live
        # 2026-08-20, an OpenAI-compatible model). If the text IS that payload,
        # read it as one; otherwise it is the answer, exactly as before.
        payload = _answer_payload(clean)
        if payload is not None:
            return finalize(payload)
        return finalize({"answer": clean or no_answer}, answered=bool(clean))

    # Chat: the earlier turns of this thread go in front of the question (same
    # {role, content} shape for both providers). Tool calls/results of EARLIER
    # turns are not replayed — only what the user saw — so the model must
    # re-derive facts with tools in this turn (the system prompt says so).
    prior = _prior_messages(history)

    if provider in _COPILOT_PROVIDERS:
        answer = await _copilot_agent_loop(
            model or _COPILOT_ASK_MODEL,
            system,
            tools,
            question,
            execute_tool,
            usage,
            finalize,
            finalize_text,
            prior=prior,
        )
    elif provider in _OPENAI_PROVIDERS:
        answer = await _openai_agent_loop(
            _openai_client(api_key, _GEMINI_BASE if provider in _GEMINI_PROVIDERS else api_base),
            model or _OPENAI_ASK_MODEL,
            system,
            _to_openai_tools(tools),
            question,
            execute_tool,
            usage,
            finalize,
            finalize_text,
            prior=prior,
        )
    else:
        answer = await _anthropic_agent_loop(
            _anthropic_client(api_key),
            model or _ASK_MODEL,
            system,
            tools,
            question,
            execute_tool,
            usage,
            finalize,
            finalize_text,
            prior=prior,
        )
    return answer, usage


async def _anthropic_agent_loop(
    anthropic,
    model,
    system,
    tools,
    question,
    execute_tool,
    usage,
    finalize,
    finalize_text,
    prior=(),
):
    messages: list[dict] = [*prior, {"role": "user", "content": question}]
    for step in range(_ASK_MAX_STEPS):
        force_final = step == _ASK_MAX_STEPS - 1  # never loop forever
        kwargs = {
            "model": model,
            "max_tokens": 2000,
            "system": system,
            "tools": tools,
            "messages": messages,
        }
        if force_final:
            kwargs["tool_choice"] = {"type": "tool", "name": "submit_answer"}
        resp = await asyncio.to_thread(anthropic.messages.create, **kwargs)
        _add_anthropic_usage(usage, getattr(resp, "usage", None))

        tool_uses = [b for b in resp.content if getattr(b, "type", None) == "tool_use"]
        submit = next((b for b in tool_uses if b.name == "submit_answer"), None)
        if submit is not None:
            return finalize(submit.input or {})
        if not tool_uses:
            text = " ".join(b.text for b in resp.content if getattr(b, "type", None) == "text")
            if text.strip():
                return finalize_text(text)
            # 空返答は打ち切りにしない — 促して続きを回す（連続 user メッセージは合法）。
            messages.append({"role": "user", "content": _NUDGE_PROMPT})
            continue

        messages.append({"role": "assistant", "content": _blocks_to_dicts(resp.content)})
        tool_results: list[dict] = []
        for tu in tool_uses:
            result = await execute_tool(tu.name, tu.input or {})
            tool_results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": tu.id,
                    "content": json.dumps(result, ensure_ascii=False),
                }
            )
        messages.append({"role": "user", "content": tool_results})

    # 打ち切り: 「答えられませんでした」で終わらせる前に、ツール無しの最終呼び出しで
    # ここまでの調査から言えること＋一般知識の最善解を書かせる（裏付けの無い部分の
    # 明言義務は system プロンプトの規律のまま。利用者要望 2026-09-02「分かりません
    # ではなく、データから頑張り、無ければ LLM の知識で」）。それでも空なら従来の文言。
    try:
        resp = await asyncio.to_thread(
            anthropic.messages.create,
            model=model,
            max_tokens=2000,
            system=system,
            tools=tools,
            tool_choice={"type": "none"},
            messages=[*messages, {"role": "user", "content": _LAST_RESORT_PROMPT}],
        )
        _add_anthropic_usage(usage, getattr(resp, "usage", None))
        text = " ".join(b.text for b in resp.content if getattr(b, "type", None) == "text")
        return finalize_text(text)
    except Exception:
        return finalize_text("")


async def _openai_agent_loop(
    openai,
    model,
    system,
    oai_tools,
    question,
    execute_tool,
    usage,
    finalize,
    finalize_text,
    prior=(),
):
    messages: list[dict] = [
        {"role": "system", "content": system},
        *prior,
        {"role": "user", "content": question},
    ]
    for step in range(_ASK_MAX_STEPS):
        force_final = step == _ASK_MAX_STEPS - 1  # never loop forever
        kwargs: dict = {
            "model": model,
            "max_tokens": 2000,
            "messages": messages,
            "tools": oai_tools,
            "tool_choice": (
                {"type": "function", "function": {"name": "submit_answer"}}
                if force_final
                else "auto"
            ),
        }
        resp = await asyncio.to_thread(openai.chat.completions.create, **kwargs)
        _add_openai_usage(usage, getattr(resp, "usage", None))

        msg = resp.choices[0].message
        tool_calls = list(getattr(msg, "tool_calls", None) or [])
        submit = next((tc for tc in tool_calls if tc.function.name == "submit_answer"), None)
        if submit is not None:
            return finalize(_parse_json_args(submit.function.arguments))
        if not tool_calls:
            if (msg.content or "").strip():
                return finalize_text(msg.content or "")
            # 空返答は打ち切りにしない — 促して続きを回す（弱いモデルはツール
            # 呼び出しの構文を落とすことがある。利用者報告 2026-09-02）。
            messages.append({"role": "user", "content": _NUDGE_PROMPT})
            continue

        messages.append(
            {
                "role": "assistant",
                "content": msg.content or "",
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.function.name,
                            "arguments": tc.function.arguments,
                        },
                    }
                    for tc in tool_calls
                ],
            }
        )
        for tc in tool_calls:
            result = await execute_tool(tc.function.name, _parse_json_args(tc.function.arguments))
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": json.dumps(result, ensure_ascii=False),
                }
            )

    # 打ち切り: Anthropic 側と同じ最後の一手 — ツール無しで「ここまでで言えること」
    # を書かせる（裏付けの無い部分は明言・一般知識で補完）。それでも空なら従来の文言。
    try:
        resp = await asyncio.to_thread(
            openai.chat.completions.create,
            model=model,
            max_tokens=2000,
            messages=[*messages, {"role": "user", "content": _LAST_RESORT_PROMPT}],
            tools=oai_tools,
            tool_choice="none",
        )
        _add_openai_usage(usage, getattr(resp, "usage", None))
        return finalize_text(resp.choices[0].message.content or "")
    except Exception:
        return finalize_text("")


def _copilot_session_factory():
    """起動・ログイン確認済みの CopilotClient を返す async コンテキスト。
    テストは ``_state['copilot_factory']`` で偽物に差し替える。"""
    factory = _state.get("copilot_factory")
    if factory is not None:
        return factory()
    from asterism_step0.copilot_support import copilot_client

    return copilot_client()


async def _copilot_agent_loop(
    model,
    system,
    tools,
    question,
    execute_tool,
    usage,
    finalize,
    finalize_text,
    prior=(),
):
    """GitHub Copilot（公式 SDK）版の Ask ループ。入出力は他のループと同じ。

    ツールは SDK の ``Tool``（handler 付き）として既存の ``execute_tool`` に流す。
    ``available_tools`` は**自前ツール名だけ**（Copilot 内蔵のシェル・ファイル操作は
    使わせない）。権限要求は全拒否。submit_answer の呼び出しは終端ツールとして扱う。
    """
    from asterism_step0 import copilot_support as cs
    from copilot import Tool, ToolResult

    submitted: dict = {}
    steps = {"n": 0}

    def make_handler(name: str):
        async def handler(invocation):
            args = invocation.arguments if isinstance(invocation.arguments, dict) else {}
            if name == "submit_answer":
                submitted.update(args)
                return ToolResult(text_result_for_llm="受け付けました。")
            steps["n"] += 1
            if steps["n"] >= _ASK_MAX_STEPS:
                return ToolResult(text_result_for_llm=json.dumps(
                    {"error": "調査の上限に達しました。submit_answer で答えを提出してください。"},
                    ensure_ascii=False,
                ))
            result = await execute_tool(name, args)
            return ToolResult(text_result_for_llm=json.dumps(result, ensure_ascii=False))

        return handler

    sdk_tools = [
        Tool(
            name=t["name"],
            description=t.get("description", ""),
            parameters=t["input_schema"],
            handler=make_handler(t["name"]),
            skip_permission=True,
            is_terminal=t["name"] == "submit_answer",
        )
        for t in tools
    ]
    # 過去のターンは本文に書き写す（SDK のセッションは 1 往復ごとに作り直す）。
    transcript = "".join(
        f"[{m.get('role', 'user')}] {m.get('content', '')}\n" for m in prior
    )
    prompt = (
        f"これまでの会話:\n{transcript}\n質問:\n{question}" if transcript else question
    )

    text = ""
    try:
        async with _copilot_session_factory() as client:
            session = await client.create_session(
                model=model,
                tools=sdk_tools,
                available_tools=[t["name"] for t in tools],
                system_message={"mode": "replace", "content": system},
                on_permission_request=cs.deny_all,
            )
            collector = cs.UsageCollector()
            session.on(collector)
            try:
                reply = await session.send_and_wait(prompt, timeout=_COPILOT_TIMEOUT_S)
            finally:
                with contextlib.suppress(Exception):
                    await session.disconnect()
            usage["input_tokens"] += collector.total.input_tokens
            usage["output_tokens"] += collector.total.output_tokens
            usage["cache_read_tokens"] += collector.total.cache_read_tokens
            usage["cache_write_tokens"] += collector.total.cache_write_tokens
            if collector.model:
                usage["_model"] = collector.model  # 台帳には実モデル名を残す（auto 対策）
            text = getattr(getattr(reply, "data", None), "content", None) or ""
    except Exception as exc:
        # CLI 不在・未ログインは利用者が直せるので、そのまま伝える（HTTP 400 にはせず
        # 回答カードで「答えられません」にしない）。
        code = getattr(exc, "code", None)
        if code in ("copilot_cli_missing", "copilot_not_signed_in"):
            raise HTTPException(400, {"code": code, "message": str(exc)}) from exc
        raise
    if submitted:
        return finalize(submitted)
    return finalize_text(text)


# ---------------------------------------------------------------------------
# endpoints
# ---------------------------------------------------------------------------


async def _run_declared_tool(dataset: str, tool_name: str, args: dict) -> dict | None:
    """Run one of ``dataset``'s DECLARED query tools through the engine.

    Same loader + FROM-merge execution the LLM routing and the MCP surface use
    (bundled examples only when opted in, then the workbench registry) — the
    demo path holds no vocabulary of its own. Returns ``run_query_tool``'s
    shape, or None when the dataset declares no such tool (the caller falls
    through gracefully).
    """
    from asterism.query_tools import bundled_tools_enabled, load_query_tools, run_query_tool

    tools = {t.name: t for t in load_query_tools(dataset)} if bundled_tools_enabled() else {}
    reg_root = os.environ.get("CSV2RDF_REGISTRY_ROOT")
    if tool_name not in tools and reg_root:
        with contextlib.suppress(Exception):
            tools.update({t.name: t for t in load_query_tools(dataset, reg_root)})
    qt = tools.get(tool_name)
    if qt is None:
        return None
    return await run_query_tool(_client(), qt, args, max_rows=50)


async def _typed_answer(question: str) -> dict:
    """The deterministic no-key showcase path (no LLM). Returns NO citations when
    the question does not fit the demo's example tools — that is the signal for
    ``ask`` to fall through to the LLM escape.

    The router below is a deliberately crude keyword matcher for the DEMO's
    example chips (a thermoelectrics subset); the tools it invokes are the
    dataset's DECLARED query tools, not engine code — the engine stays
    vocabulary-free. Crucially, the typed path only "answers" when the router
    extracted a concrete argument (a property to rank, or a composition to
    search); with nothing concrete we return empty and let the escape (or the
    no-key hint) handle it, so this path never fabricates an "all samples" list.
    """
    # Cross-dataset / crystal-structure / correlation questions are beyond the typed
    # tools (single-property ranking, composition search). Defer to the LLM escape —
    # which can join across datasets — instead of short-circuiting on a "ZT" keyword.
    if _BEYOND_TYPED.search(question):
        return {"answer": "", "citations": [], "notes": []}

    kind, arg, mp = _route(question)
    if kind == "rank" and arg:
        rank = await _run_declared_tool(
            "starrydata",
            "property_ranking",
            {"property_y": arg, "top_n": 10, "max_plausible": mp}
            if mp is not None
            else {"property_y": arg, "top_n": 10},
        )
        if rank is None:
            return {"answer": "", "citations": [], "notes": []}
        # Data-quality honesty: the declared tool filters implausible values but
        # (being one SELECT) cannot count what it dropped — run once WITHOUT the
        # cap and count the outliers ourselves (deterministic, same engine).
        excluded = 0
        if mp is not None:
            unfiltered = await _run_declared_tool(
                "starrydata", "property_ranking", {"property_y": arg, "top_n": 100}
            )
            if unfiltered:
                excluded = sum(
                    1
                    for i in unfiltered.get("items", [])
                    if isinstance(i.get("value"), (int, float)) and i["value"] > mp
                )
        out = _compose_rank(
            {
                "property_y": arg,
                "results": rank.get("items", []),
                "excluded_implausible": excluded,
                "max_plausible": mp,
            }
        )
        if out.get("citations"):
            out["verified_tools"] = [
                {"dataset": "starrydata", "name": "property_ranking", "title": "property_ranking"}
            ]
        return out
    if kind == "search" and arg:
        res = await _run_declared_tool("starrydata", "sample_search", {"composition": arg})
        if res is None:
            return {"answer": "", "citations": [], "notes": []}
        out = _compose_search(arg, {"results": res.get("items", []), "count": res.get("count")})
        if out.get("citations"):
            out["verified_tools"] = [
                {"dataset": "starrydata", "name": "sample_search", "title": "sample_search"}
            ]
        return out
    # Nothing concrete to query on — a generic / cross-dataset question the
    # demo-scoped typed tools cannot answer. Empty -> fall through to the LLM escape.
    return {"answer": "", "citations": [], "notes": []}


@app.post("/demo/ask")
async def ask(
    req: AskRequest,
    response: Response,
    x_api_key: str | None = Header(default=None),
    x_llm_provider: str | None = Header(default=None),
    x_llm_model: str | None = Header(default=None),
    x_llm_api_base: str | None = Header(default=None),
) -> dict:
    if not _REAL:
        # MOCK: same grounded fixture regardless of question.
        return _ASK_FIXTURE

    # P4-2b: with a key, the LLM does the routing — it PICKS among the deterministic
    # typed tools (each dataset's declared query tools, which it can call for a clean
    # fit) and raw SPARQL (cross-dataset / anything else). This replaces the brittle
    # keyword router for exploration: a "ZT by crystal structure" question is no
    # longer short-circuited to a single-property ranking. The provider/model come
    # from the active model selected in Settings (absent → Anthropic default).
    provider = (x_llm_provider or "anthropic").strip().lower() or "anthropic"
    # No browser key → fall back to the operator's server-side key (opt-in). This
    # is what lets a login-gated instance answer general questions without each
    # user pasting a key. For an openai-compatible shared key its stored base is
    # pinned (don't send the shared key to a per-request endpoint).
    key = x_api_key
    api_base = x_llm_api_base
    is_copilot = provider in _COPILOT_PROVIDERS
    if is_copilot and not _single_user():
        raise HTTPException(
            400,
            {
                "code": "copilot_unavailable",
                "message": "GitHub Copilot サブスクはデスクトップ版（単一ユーザー）でのみ使えます。",
            },
        )
    if not key and not is_copilot:
        key, pinned = _server_llm(provider)
        if pinned:
            api_base = pinned
    if key or is_copilot:
        if is_copilot:
            default_model = _COPILOT_ASK_MODEL
        elif provider in _GEMINI_PROVIDERS:
            default_model = _GEMINI_ASK_MODEL
        elif provider in _OPENAI_PROVIDERS:
            default_model = _OPENAI_ASK_MODEL
        else:
            default_model = _ASK_MODEL
        model = x_llm_model or default_model
        answer, usage = await _llm_answer_via(
            req.question,
            key or "",
            provider=provider,
            model=model,
            api_base=api_base,
            history=req.history,
        )
        used_model = usage.pop("_model", None)
        _set_usage_header(
            response, provider, used_model if isinstance(used_model, str) else model, usage
        )
        return answer

    # No key: the free, deterministic typed showcase (the example chips). A question
    # the typed tools cannot answer gets an honest hint that the general path needs
    # a key (we never fabricate a generic "all samples" answer — see _typed_answer).
    typed = await _typed_answer(req.question)
    if typed.get("citations"):
        return typed
    hint = (
        "型付きツールで該当が見つかりませんでした。一般的な質問・横断的な質問には "
        "API キーが必要です（スキーマを内省して型付きツール/SPARQL を選びます）。"
    )
    typed.setdefault("notes", []).append(hint)
    # _typed_answer's empty-fallback leaves ``answer`` == "" — an empty card with
    # only a note below it reads as broken. Put the same hint in the answer body too.
    if not (typed.get("answer") or "").strip():
        typed["answer"] = hint
    return typed


@app.get("/demo/provenance")
async def provenance(iri: str) -> dict:
    if not _REAL:
        chain = _PROV_FIXTURE.get(iri) or _PROV_FIXTURE[f"{_RES}curve/1-2-3"]
        return {"iri": iri, "chain": chain}
    from asterism.answer_tools import provenance_of

    return await provenance_of(iri, _client())


# ---------------------------------------------------------------------------
# #18 generic Ask layer — schema-agnostic foundation (LLM-free)
# ---------------------------------------------------------------------------
# /demo/ask above routes deterministically into the starrydata-shaped tools, so
# it cannot answer over a user-designed schema. The two endpoints below expose
# the schema-AGNOSTIC core tools (asterism.answer_tools.schema_summary /
# sparql_query) straight through — no LLM, no starrydata assumptions. They are
# the foundation the NL->SPARQL escape will sit on next: a future /demo/ask can
# call schema_summary to learn the vocabulary, have an LLM draft a SELECT, then
# run it via the same sparql_query path — without changing this contract.

_SCHEMA_FIXTURE = {
    "graph": None,
    "classes": [
        {"iri": f"{_RES.rsplit('/resource/', 1)[0]}/Curve", "count": 3},
        {"iri": f"{_RES.rsplit('/resource/', 1)[0]}/Sample", "count": 2},
    ],
    "predicates": [
        {"iri": "https://kumagallium.github.io/asterism/starrydata/propertyY", "count": 3},
        {"iri": "https://kumagallium.github.io/asterism/starrydata/yMax", "count": 3},
    ],
    "class_shapes": [],
}


@app.get("/demo/schema")
async def schema(graph: str | None = None) -> dict:
    """Schema-agnostic vocabulary introspection (classes/predicates/shapes)."""
    if not _REAL:
        return _SCHEMA_FIXTURE
    if graph is not None and not _EXPOSE_RAW_SPARQL:
        # Introspecting an ARBITRARY named graph (e.g. an unreviewed draft) is part
        # of the raw escape — in the typed-only profile only the canonical summary
        # (graph=None) is exposed, so a draft's vocabulary cannot be probed.
        raise HTTPException(
            403,
            "この配備では特定グラフのスキーマ参照は無効です（型付きツールのみ公開）。"
            "ASTERISM_EXPOSE_RAW_SPARQL=1 で有効化できます。",
        )
    from asterism.answer_tools import schema_summary

    return await schema_summary(_client(), graph=graph)


@app.post("/demo/sparql")
async def sparql(req: SparqlRequest) -> dict:
    """Read-only SPARQL SELECT/ASK passthrough (schema-agnostic escape hatch)."""
    if not _EXPOSE_RAW_SPARQL:
        raise HTTPException(
            403,
            "この配備では生 SPARQL は無効です（型付きツールのみ公開）。"
            "ASTERISM_EXPOSE_RAW_SPARQL=1 で有効化できます。",
        )
    if not _REAL:
        return {"columns": [], "rows": [], "count": 0, "truncated": False, "mode": "mock"}
    from asterism.answer_tools import SparqlNotReadOnlyError, sparql_query

    try:
        return await sparql_query(req.query, _client(), max_rows=req.max_rows)
    except (ValueError, SparqlNotReadOnlyError) as exc:
        return {"error": str(exc), "columns": [], "rows": [], "count": 0}


@app.get("/health")
async def health() -> dict:
    return {"status": "ok", "mode": "real" if _REAL else "mock"}
