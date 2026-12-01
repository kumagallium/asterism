"""📎 でデータ — 添えた表をかんたんの段に順に通し、返事 1 枚に畳む（ui-redesign PR 11c・§19.2）。

かんたんの検査と公開の経路は**そのまま**呼ぶだけ（``/api/staging``・``/api/inspect``・
``/api/design/column-meanings``・``/api/vocab/fit``・``/api/propose/skeleton/assemble``・
``/validate``・``/api/propose/continue``・``/api/materialize``・``/api/datasets/{id}/source``・
``/ingest``・``/refine``・``/promote`` …）。自分のルートを ``httpx.ASGITransport`` の scripted
client で叩くので、かんたんの段の論理は無改修のまま同じ結果になる。この走者は LLM を直接呼ばない
（AI に渡る値は、かんたんの既存の呼び出し〔列の意味・設計・直し〕が渡すものと同じだけ）。

* :func:`run_attach` — ① 受け取る → ② 読む → ③ 意味と結ぶ候補 → ④ ID → ⑤ 骨格 → ⑥ 設計 →
  ⑦ 取り込み。④ の ID 候補が 2 つ以上なら**そこで止め**、返事に小さな選択（``notes[].choice``）を
  残す。人が選ぶと :func:`run_attach` が ``resume`` つきで ④ から続く。終わったら話の手番を
  書き換えて保存する。
* :func:`confirm_attach` — ✓ ＝ 公開。結ぶと決めた列を ``upper.json`` に
  （``drafted_by: machine``）・``promote``・公開のあとの「名前が一致した関係」を機械の手番に・
  問いの提案。
* :func:`confirm_suggestion` / :func:`revert_suggestion` — 機械の手番の ✓
  （``/api/sky/suggestions/apply``）と戻す（``/dismiss``）。

手番の形（11a の拡張）: ``state`` に ``running``（走者が動いている間）・``attachment``
（``{dataset_id, staging_id, name, rows, kinds, id_column, meanings}``）・``reply.bindings``
（``[{column, label, term, term_label, relation, decided, subject}]``）。走者の再開用の控えは
``turn["attach_run"]``。
"""

# ruff: noqa: RUF001
from __future__ import annotations

import asyncio
import contextlib
import csv
import dataclasses
import io
import json
import logging
import mimetypes
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import httpx
from asterism import chat_sessions, documents, record_store, records, shared_vocab
from asterism.class_schema import class_labels
from asterism.mapping_ir_read import read_mapping_ir
from asterism.outer_mirror import OuterWithdrawError
from asterism.record_ticket import RecordTicket, carry_headers

from asterism_api import chat_paper, chat_turns, registry
from asterism_api.upper_routes import dump_upper, load_upper, merge_upper, resolve_property_ref

if TYPE_CHECKING:
    from fastapi import FastAPI

    from asterism_api.main import Settings

__all__ = [
    "DOCUMENT_EXTS",
    "TABLE_EXTS",
    "TEXT_TABLE_EXTS",
    "add_questions",
    "confirm_attach",
    "confirm_suggestion",
    "discard_dataset",
    "id_candidates",
    "interrupted_reply",
    "is_document_name",
    "is_table_name",
    "kind_of",
    "paper_tables",
    "proposed_datasets",
    "public_table",
    "revert_suggestion",
    "run_attach",
    "run_document_attach",
    "suggest_questions",
    "table_csv",
    "table_file_name",
]

logger = logging.getLogger(__name__)

#: 装置が出すテキストの表（区切り・文字コード・前置きの行は ``/api/inspect`` が見分ける。
#: ``asterism.dialect.LEGACY_SUFFIXES`` と同じ）。拡張子だけでは表かどうか分からないので、
#: 読んでみて列が 2 つ未満なら断る（:func:`refuse_text_that_is_not_a_table`）
TEXT_TABLE_EXTS = (".txt", ".dat", ".asc")
#: 添えられる表の拡張子
TABLE_EXTS = (".csv", ".tsv", ".xlsx", ".xls", ".json", *TEXT_TABLE_EXTS)
#: 添えられる論文（文書）の拡張子 — ``main._DOCUMENT_SOURCE_SUFFIXES`` と同じ（ずれたら落ちる）
DOCUMENT_EXTS = (".pdf", ".docx", ".xml")
_DOCO = "http://purl.org/spar/doco/"
_MAX_FIT_COLUMNS = 60
_MAX_MEANINGS_SHOWN = 8
_MAX_SHAPE_NOTES = 5
#: かんたんの設計で「文書まわりの罠」とされるもの（KantanWizard の DOC_ONLY_TRAPS と同じ）
_DOC_ONLY_TRAPS = frozenset({"T5", "T7", "T10"})
_LLM_HEADERS = ("x-api-key", "x-llm-provider", "x-llm-model", "x-llm-api-base", "x-llm-max-tokens")

# ---- 言葉 ------------------------------------------------------------------------------------

_T: dict[str, dict[str, str]] = {
    "ja": {
        "s1": "表を受け取っています",
        "s2": "表を読んでいます",
        "s3": "列の意味を読み取っています",
        "s4": "ID にする列を決めています",
        "s5": "データの形を組み立てています",
        "s6": "設計を作っています",
        "s7": "取り込んでいます",
        "fix": "設計を直しています",
        "intro": (
            "次の検証エラーを修正して §RML を作り直してください"
            "（許可された Tier 0 関数だけを使う・存在しない列を参照しない）:"
        ),
        "choice_id": "ID にする列",
        "read": "表「{name}」を読みました。ID にする列を選んでください。",
        "duplicate_source": (
            "「{name}」は既にデータセット「{dataset}」の取り込み元です（同じ中身）。"
        ),
        "reply": "表「{name}」を読みました（{rows} 行・1 行＝{kind}）。ID＝{id}。"
        "列の意味: {meanings}。「公開」を押すと公開します。",
        "reply_nomeaning": "表「{name}」を読みました（{rows} 行・1 行＝{kind}）。ID＝{id}。"
        "「公開」を押すと公開します。",
        "more": "ほか {n} 列",
        "sentence": "列「{column}」は「{term}」と同じもの",
        "row_kind": "{stem} の 1 行",
        "attach_failed": "表を読み取れませんでした。形式を確かめて、もう一度添えてください。",
        "interrupted": "読み取りが途中で止まりました。もう一度添えてください",
        "ai_failed": (
            "AI が列の意味／設計を作れませんでした。設定 › AI を確かめて、もう一度添えてください"
        ),
        "id_provisional": "{id}（機械の仮置き）",
        "id_provisional_note": (
            "ID は機械が仮に置きました。重なる行があれば別の列を ID にしてください"
        ),
        "leftover": "取り込んだデータを片づけられませんでした",
        "ingest_stop": "取り込みの途中で止まりました。表の中身を確かめて、もう一度添えてください。",
        "unsupported": (
            "この形式は添えられません（表は CSV・Excel・JSON・装置が出力したテキスト"
            "〔.txt / .dat / .asc〕、論文は PDF・Word・JATS XML）"
        ),
        "not_a_table": (
            "「{name}」は表として読めませんでした（列の区切りを見分けられません）。"
            "区切りがそろった表のテキストだけ添えられます。"
        ),
        "header_numeric": (
            "「{name}」の見出しの行が数値に見えます（{columns}）。1 行目がデータなら、"
            "見出しの行を足してから添え直してください。"
        ),
        "mixed": "表と論文は別々に添えてください",
        "pdf_unavailable": (
            "PDF を読み取る部品がまだ使えません。設定の「PDF の読み取り」で入れるか、"
            "準備が終わるのを待ってください（Word・JATS XML はそのまま添えられます）"
        ),
        "docx_unavailable": (
            "Word を読み取る部品（pandoc）がありません。PDF か JATS XML で添えてください"
        ),
        "pdf_unavailable_server": (
            "この環境では PDF を読み取れません（管理者に Docling の設定を頼んでください）"
        ),
        "paper_failed": "論文を読み取れませんでした。形式を確かめて、もう一度添えてください。",
        "document_empty": "論文から文を読み取れませんでした（画像だけの PDF などは読めません）",
        "s_read": "論文を節と文に分けています",
        "s_propose": "論文を読んで、用語・関係・問いを考えています",
        "tables_skipped": "取り込めない形の表を {n} 件除きました",
        "tables_capped": "表は先頭の {n} 件だけ出しています（ほか {m} 件は出していません）",
        "tables_truncated": "{rows} 行を超える表が {n} 件あります。先頭の {rows} 行だけを使います",
        "paper_reply": (
            "{name} を読み込みました。節 {sections}・文 {sentences}。"
            "承認すると知識グラフに置き、回答で文を引用できるようになります"
        ),
        "dup": "ID が重なっています（{n} 行が同じ ID になります）。",
        "missing": "ID の列「{c}」が表にありません。",
        "measure": "ID にした列は測定値のようです。",
        "id_auto": "自動",
        "others": "ほか",
        "sug_text": "名前が一致した関係が {n} 本あります",
        "sug_sentence": "「{s}」は「{t}」と同じもの",
        "sug_sub": "「{s}」は「{t}」に含まれるもの",
        "sug_gone": "すでに結ばれているか、結べなくなりました",
        "need_choice": "先に ID にする列を選んでください",
        "commit_error": "公開できませんでした。もう一度試してください。",
    },
    "en": {
        "s1": "Receiving the table",
        "s2": "Reading the table",
        "s3": "Reading what each column means",
        "s4": "Choosing the ID column",
        "s5": "Assembling the shape of the data",
        "s6": "Building the design",
        "s7": "Loading the data",
        "fix": "Fixing the design",
        "intro": (
            "Fix the following validation errors and rebuild §RML (use only the allowed "
            "Tier 0 functions; do not reference columns that don't exist):"
        ),
        "choice_id": "Column to use as ID",
        "read": 'Read the table "{name}". Please choose the column to use as ID.',
        "duplicate_source": (
            '"{name}" is already the source of the dataset "{dataset}" (same content).'
        ),
        "reply": 'Read the table "{name}" ({rows} rows, one row = {kind}). ID = {id}. '
        "Column meanings: {meanings}. Press Publish to publish.",
        "reply_nomeaning": 'Read the table "{name}" ({rows} rows, one row = {kind}). '
        "ID = {id}. Press Publish to publish.",
        "more": "and {n} more",
        "sentence": 'Column "{column}" is the same thing as "{term}"',
        "row_kind": "Row of {stem}",
        "attach_failed": "Could not read the table. Check its format and attach it again.",
        "interrupted": "Reading stopped partway. Please attach it again",
        "ai_failed": (
            "The AI could not build the column meanings / design. "
            "Check Settings > AI and attach it again"
        ),
        "id_provisional": "{id} (placed by the machine for now)",
        "id_provisional_note": (
            "The ID was placed by the machine for now. "
            "If rows overlap, choose another column as the ID"
        ),
        "leftover": "Could not clean up the data that was loaded",
        "ingest_stop": "Loading stopped partway. Check the table and attach it again.",
        "unsupported": (
            "This format can't be attached (tables: CSV, Excel, JSON, instrument text exports "
            "[.txt / .dat / .asc]; papers: PDF, Word, JATS XML)"
        ),
        "not_a_table": (
            "\"{name}\" could not be read as a table (no consistent column separator was "
            "found). Only text files that hold a table with aligned columns can be attached."
        ),
        "header_numeric": (
            "The header row of \"{name}\" looks numeric ({columns}). If the first row is "
            "data, add a header row and attach the file again."
        ),
        "mixed": "Please attach tables and papers separately",
        "pdf_unavailable": (
            "The PDF reader is not ready yet. Install it from Settings > PDF reading, "
            "or wait until it finishes setting up (Word and JATS XML can be attached as they are)"
        ),
        "docx_unavailable": (
            "The Word reader (pandoc) is not installed. Attach a PDF or JATS XML instead"
        ),
        "pdf_unavailable_server": (
            "PDFs can't be read in this environment (ask your administrator to set up Docling)"
        ),
        "paper_failed": "Could not read the paper. Check its format and attach it again.",
        "document_empty": (
            "No sentences could be read from the paper (image-only PDFs can't be read)"
        ),
        "s_read": "splitting the paper into sections and sentences",
        "s_propose": "reading the paper to propose terms, relations and questions",
        "tables_skipped": "Left out {n} table(s) that cannot be imported as data",
        "tables_capped": "Only the first {n} tables are offered ({m} more were left out)",
        "tables_truncated": (
            "{n} table(s) have more than {rows} rows; only the first {rows} rows are used"
        ),
        "paper_reply": (
            "Read {name}. {sections} sections, {sentences} sentences. "
            "Approve to place it in the knowledge graph so answers can quote its sentences"
        ),
        "dup": "IDs overlap ({n} rows share an ID).",
        "missing": 'The ID column "{c}" is not in the table.',
        "measure": "The ID column looks like a measured value.",
        "id_auto": "automatic",
        "others": "others",
        "sug_text": "{n} relation(s) matched by name",
        "sug_sentence": '"{s}" is the same thing as "{t}"',
        "sug_sub": '"{s}" is part of "{t}"',
        "sug_gone": "Already linked, or no longer possible to link",
        "need_choice": "Please choose the ID column first",
        "commit_error": "Could not publish. Please try again.",
    },
}


def _lg(lang: str | None) -> str:
    return "en" if (lang or "").lower().startswith("en") else "ja"


def text(lang: str, key: str, **kw: Any) -> str:
    return _T[_lg(lang)][key].format(**kw)


# ---- 表かどうか・名前 --------------------------------------------------------------------------


def is_table_name(name: str) -> bool:
    return name.lower().endswith(TABLE_EXTS)


def is_document_name(name: str) -> bool:
    return name.lower().endswith(DOCUMENT_EXTS)


def kind_of(names: list[str]) -> str | None:
    """添えた名前の種類。全部が表＝``"table"``・全部が論文＝``"document"``・混在や他＝``None``。"""
    if names and all(is_table_name(n) for n in names):
        return "table"
    if names and all(is_document_name(n) for n in names):
        return "document"
    return None


def _stem(name: str) -> str:
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    dot = base.rfind(".")
    return (base[:dot] if dot > 0 else base).strip() or "data"


# ---- ④ の ID の候補（judgments.ts の規則をサーバに写したもの） ---------------------------------


def is_measurement(examples: list[str]) -> bool:
    """測定値（小数を含む数値だけの列）— judgments.ts の ``isMeasurement`` と同じ。"""
    vals = [e for e in examples if e.strip() != ""]
    if not vals:
        return False

    def number(e: str) -> bool:
        try:
            float(e.strip() or "nan")
        except ValueError:
            return False
        return e.strip().lower() not in ("nan", "inf", "-inf", "+inf", "infinity", "-infinity")

    return all(number(e) for e in vals) and any(re.search(r"[.eE]", e) for e in vals)


def id_candidates(rows: list[dict], source: str) -> list[str]:
    """そのファイルで「番号」になれる列 — 取り込む前置き列（``origin == "preamble"``）で、
    測定値でない。judgments.ts の ``numberCandidates`` と同じ
    （チャットでは「取り込まない」列は無い）。"""
    return [
        r["column"]
        for r in rows
        if r["source"] == source and r["origin"] == "preamble" and not is_measurement(r["examples"])
    ]


def _json_header(res: httpx.Response, name: str) -> Any:
    raw = res.headers.get(name)
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except ValueError:
        return {}


def _preamble_value(pc: dict) -> str:
    """前置きの 1 行の値（KantanWizard の ``preambleValue``）。"""
    t = str(pc.get("text") or "")
    if not pc.get("named"):
        return t
    name = str(pc.get("name") or "")
    at = t.find(name)
    if at < 0:
        return t
    rest = re.sub(r"^\s*[:=]\s*", "", t[at + len(name) :]).strip()
    return rest or t


def column_rows(res: httpx.Response) -> list[dict]:
    """``/api/inspect`` の見出し（samples・preamble・dialects）から、判断に要る列の事実を組む。
    前置きの列は、読み方（dialect）が前置きを取り込むときだけ入る
    （KantanWizard の ``meaningRows``）。"""
    samples = _json_header(res, "X-Asterism-Samples")
    preamble = _json_header(res, "X-Asterism-Preamble")
    dialects = _json_header(res, "X-Asterism-Dialects")
    rows: list[dict] = []
    for source, cols in samples.items():
        dialect = dialects.get(source) or {}
        if (dialect.get("preamble") or "drop") != "drop":
            for pc in preamble.get(source) or []:
                rows.append(
                    {
                        "source": source,
                        "column": str(pc.get("name") or ""),
                        "origin": "preamble",
                        "examples": [_preamble_value(pc)],
                    }
                )
        for column, examples in (cols or {}).items():
            rows.append(
                {
                    "source": source,
                    "column": column,
                    "origin": "table",
                    "examples": [str(e) for e in examples],
                }
            )
    return rows


def is_text_table_name(name: str) -> bool:
    return name.lower().endswith(TEXT_TABLE_EXTS)


def _table_columns(rows: list[dict], source: str) -> list[str]:
    return [r["column"] for r in rows if r["source"] == source and r["origin"] == "table"]


def refuse_text_that_is_not_a_table(rows: list[dict], shown: dict[str, str]) -> None:
    """装置のテキスト（.txt・.dat・.asc）で、読んでみて列が 2 つ未満のものは断る。

    拡張子だけでは表かどうか分からない（メモや議事録も ``.txt``）。区切りを見分けられなかった
    テキストは 1 行＝1 列の「表」として読まれ、そのまま進むと文章の 1 行目が列名・ID になった
    データセットができる。ここで止めて、何が起きたかを言う。CSV・Excel の 1 列の表は今まで
    どおり通す（そちらは人が表として作った物）。"""
    for source, name in shown.items():
        if is_text_table_name(source) and len(_table_columns(rows, source)) < 2:
            raise AttachError("not_a_table", f"{source}: fewer than 2 columns", name=name)


#: 数値の書き方（符号・小数・指数）。``float()`` は ``nan``・``inf``・``1_000`` も
#: 数と読むので使わない
_NUMBER = re.compile(r"[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?")


def _is_number(s: str) -> bool:
    return _NUMBER.fullmatch(s.strip()) is not None


def numeric_headers(rows: list[dict], shown: dict[str, str]) -> list[tuple[str, list[str]]]:
    """装置のテキストで、見出しが全部数値に見える表（``[(人が付けた名前, 列名)]``）。

    見出しの無い測定ファイルは、1 行目のデータが見出しとして読まれる（1 行ぶんのデータが
    消え、列名が ``300.0`` のようになる）。機械には見出しかデータか決められないので、
    止めずに 1 行で知らせる（公開するのは人）。CSV・Excel には出さない（年を列名にした
    横持ちの表 ``2020,2021,2022`` は見出しが数値で正しい）。"""
    out: list[tuple[str, list[str]]] = []
    for source, name in shown.items():
        if not is_text_table_name(source):
            continue
        columns = _table_columns(rows, source)
        if columns and all(_is_number(c) for c in columns):
            out.append((name, columns))
    return out


def _header_notes(lang: str, rows: list[dict], shown: dict[str, str]) -> list[dict]:
    return [
        chat_turns.note(
            "shape",
            text(lang, "header_numeric", name=name, columns="・".join(columns[:5])),
        )
        for name, columns in numeric_headers(rows, shown)
    ]


# ---- scripted client ---------------------------------------------------------------------------


class AttachError(Exception):
    """走者が止まった理由（``kind``: ``failed`` | ``ingest_stop`` | ``ai_failed`` |
    ``not_a_table``）。``detail`` はログだけ。``name`` は ``not_a_table`` の文に出すファイル名。"""

    def __init__(self, kind: str, detail: str = "", *, name: str = "") -> None:
        super().__init__(detail or kind)
        self.kind = kind
        self.detail = detail
        self.name = name


class _Ctx:
    def __init__(
        self,
        app: FastAPI,
        cfg: Settings,
        http: httpx.AsyncClient,
        lang: str,
        emit: Callable[..., None],
    ) -> None:
        self.app, self.cfg, self.http, self.lang, self.emit = app, cfg, http, lang, emit

    def stage(self, n: int, key: str | None = None) -> None:
        self.emit(stage=n, message=text(self.lang, key or f"s{n}"))


def llm_headers_of(headers: Any) -> dict[str, str]:
    """要求の LLM ヘッダ（キー・プロバイダ・モデル・base・max_tokens）だけを写す。"""
    return {k: v for k, v in ((h, headers.get(h)) for h in _LLM_HEADERS) if v}


def make_http(
    app: FastAPI,
    token: str | None,
    llm_headers: dict[str, str],
    *,
    ticket: RecordTicket | None,
) -> httpx.AsyncClient:
    """自分のルートを叩く client。Host は loopback の名前にする（local.py の門を通る）。

    ``ticket`` は**必須**（キーワード）。開いている記録の札の ID を、プロセスの中だけの合言葉つきで
    運ぶ（ルートは新しい札を開かず、この札に乗る）。呼ぶ先のルートが記録の札を開かない
    （取り込み・設計の道具・却下など）ときだけ ``None`` を明示する。AST の検査で、札の引数の
    無い呼びを禁じている（``tests/test_make_http_carries_a_ticket.py``）。"""
    headers = dict(llm_headers)
    if token:
        headers["X-Asterism-Token"] = token
    if ticket is not None:
        headers.update(carry_headers(ticket))
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
        headers=headers,
        timeout=httpx.Timeout(600, connect=10),
    )


def _detail(res: httpx.Response) -> Any:
    try:
        return res.json().get("detail")
    except Exception:
        return res.text[:300]


async def _req(
    ctx: _Ctx,
    method: str,
    path: str,
    *,
    ok: tuple[int, ...] = (200, 201, 202),
    **kw: Any,
) -> httpx.Response:
    res = await ctx.http.request(method, path, **kw)
    if res.status_code not in ok:
        raise AttachError("failed", f"{method} {path} -> {res.status_code}: {_detail(res)}")
    return res


async def _job_result(ctx: _Ctx, job_id: str, *, ai: bool = False) -> Any:
    """``app.state.jobs`` のジョブの終わりを待って結果を返す（失敗は ``AttachError``）。
    ``ai=True`` は AI が作る段（列の意味・設計・直し）— 失敗は ``ai_failed`` と言い分ける。"""
    kind = "ai_failed" if ai else "failed"
    job = ctx.app.state.jobs.get(job_id)
    if job is None or job.task is None:
        raise AttachError(kind, f"unknown job {job_id}")
    await job.task
    if job.status != "done":
        raise AttachError(kind, f"job {job_id} {job.status}: {job.error}")
    return job.result


def _issues_of(res: httpx.Response) -> list[str] | None:
    d = _detail(res)
    if isinstance(d, dict) and isinstance(d.get("issues"), list) and d["issues"]:
        return [str(i) for i in d["issues"]]
    return None


# ---- 段 ----------------------------------------------------------------------------------------


async def _stage_place_and_read(
    ctx: _Ctx,
    files: list[tuple[str, bytes]],
    st: dict,
    homes: dict[str, dict] | None = None,
) -> None:
    """① 置く → ② 読む → ③ 意味と結ぶ候補。

    ``homes`` = ``{添えた名前: {server, id, name}}``（MCP の取り込み元から取った物。
    ADR source-switch-mcp-client.md §5）。staging が raw の bytes から sha256 を計算し
    ``origins`` に書く。同じ中身が既にどこかのデータセットの取り込み元なら ``duplicates``
    が返るので、``st`` に控えて最後の返事に 1 行足す（設計は続ける）。"""
    ctx.stage(1)
    upload = [
        ("files", (name, data, mimetypes.guess_type(name)[0] or "application/octet-stream"))
        for name, data in files
    ]
    data = {"source_homes": json.dumps(homes, ensure_ascii=False)} if homes else None
    res = await _req(ctx, "POST", "/api/staging", files=upload, data=data)
    st["staging_id"] = res.json()["staging_id"]
    st["sources"] = list(res.json().get("sources") or [])
    st["homes"] = homes or {}
    st["duplicates"] = [
        d for d in (res.json().get("duplicates") or []) if isinstance(d, dict)
    ]
    # 保存された名前（canonical）→ 人が付けた名前
    try:
        from asterism_api import staging

        sdir, _paths = staging.load(ctx.cfg.registry_root, st["staging_id"])
        meta = json.loads((sdir / "meta.json").read_text("utf-8"))
        placed = {str(k): str(v) for k, v in (meta.get("names") or {}).items()}
    except Exception:
        placed = {}
    only = files[0][0] if len(files) == 1 else None
    st["shown"] = {s: placed.get(s) or only or s for s in st["sources"]}

    ctx.stage(2)
    try:
        res = await _req(ctx, "POST", "/api/inspect", data={"staging_id": st["staging_id"]})
    except AttachError as exc:
        # 装置のテキストだけを添えていて「読めない」（422）と返ったときは、何が読めなかったかを
        # 名前で言う（文字コードも区切りも見分けられなかったテキスト）。422 以外（サーバの
        # 不具合など）と CSV・Excel は今までどおりの文
        unreadable = "-> 422:" in exc.detail
        if unreadable and st["sources"] and all(is_text_table_name(s) for s in st["sources"]):
            first = st["sources"][0]
            raise AttachError("not_a_table", exc.detail, name=st["shown"][first]) from exc
        raise
    st["rows"] = column_rows(res)
    refuse_text_that_is_not_a_table(st["rows"], st["shown"])
    st["header_notes"] = _header_notes(ctx.lang, st["rows"], st["shown"])

    ctx.stage(3)
    res = await _req(
        ctx,
        "POST",
        "/api/design/column-meanings",
        data={"staging_id": st["staging_id"], "domain": "", "language": _lg(ctx.lang)},
    )
    out = await _job_result(ctx, res.json()["job_id"], ai=True)
    st["meanings"] = [
        {k: m[k] for k in ("source", "column", "label", "unit") if m.get(k)}
        for m in (out.get("meanings") or [])
        if m.get("source") and m.get("column")
    ]
    st["bindings"] = await _find_bindings(ctx, st["meanings"])


async def _find_bindings(ctx: _Ctx, meanings: list[dict]) -> list[dict]:
    """列ごとに ``/api/vocab/fit``（完全一致だけ）。項目（property）に当たった列だけ、
    「結ぶ」を既定にして返す。"""
    out: list[dict] = []
    for m in meanings[:_MAX_FIT_COLUMNS]:
        label = str(m.get("label") or "").strip()
        if not label:
            continue
        try:
            res = await _req(
                ctx, "GET", "/api/vocab/fit", params={"label": label, "column": m["column"]}
            )
            candidates = res.json().get("candidates") or []
        except AttachError:
            continue  # 候補が読めない列は、結ぶ提案を出さないだけ
        hit = next((c for c in candidates if c.get("term_kind") == "property"), None)
        if hit is None:
            continue
        out.append(
            {
                "source": m["source"],
                "column": m["column"],
                "label": label,
                "term": hit["term"],
                "term_label": hit.get("label") or hit["term"],
                "relation": "eq",
                "decided": "bind",
            }
        )
    return out


def _numbers(st: dict) -> tuple[dict[str, str], list[str]]:
    """④ — 番号になる列（ファイルごと）。
    返り = ``(選んだ/ただ 1 つの番号, 選択が要るファイル)``。"""
    picks: dict[str, str] = dict(st.get("picks") or {})
    numbers: dict[str, str] = {}
    ask: list[str] = []
    for source in st["sources"]:
        cands = id_candidates(st["rows"], source)
        if picks.get(source) in cands:
            numbers[source] = picks[source]
        elif len(cands) == 1:
            numbers[source] = cands[0]
        elif len(cands) >= 2:
            ask.append(source)
    return numbers, ask


def _meaning_label(st: dict, source: str, column: str) -> str:
    for m in st["meanings"]:
        if m["source"] == source and m["column"] == column:
            return str(m.get("label") or "")
    return ""


def _shape_notes(annotations: dict, lang: str) -> list[dict]:
    """骨格の検査（``annotations``）の気になる点を、平易な文で（最大 5）。"""
    out: list[dict] = []
    for ann in (annotations.get("maps") or {}).values():
        if not isinstance(ann, dict):
            continue
        if ann.get("is_unique") is False:
            n = int(ann.get("colliding_rows") or 0)
            out.append(chat_turns.note("shape", text(lang, "dup", n=n)))
        for c in ann.get("missing_columns") or []:
            out.append(chat_turns.note("shape", text(lang, "missing", c=c)))
        if ann.get("key_measurement_caution"):
            out.append(chat_turns.note("shape", text(lang, "measure")))
    seen: set[str] = set()
    uniq = [n for n in out if not (n["text"] in seen or seen.add(n["text"]))]
    return uniq[:_MAX_SHAPE_NOTES]


async def _stage_skeleton_to_ingest(ctx: _Ctx, st: dict) -> list[dict]:
    """④ ID → ⑤ 骨格・検査・設計・保存・取り込み。返り = 形の気になる点（notes）。"""
    ctx.stage(4)
    numbers, _ask = _numbers(st)
    stem = st["name"]
    sid = st["staging_id"]
    linkable = [{"source": s, "column": c} for s, c in numbers.items()]
    labels = [
        {"source": s, "column": c, "label": lab}
        for s, c in numbers.items()
        if (lab := _meaning_label(st, s, c))
    ]
    row_labels = {
        s: text(ctx.lang, "row_kind", stem=_stem(st["shown"].get(s) or s)) for s in st["sources"]
    }
    ctx.stage(5)
    res = await _req(
        ctx,
        "POST",
        "/api/propose/skeleton/assemble",
        data={
            "staging_id": sid,
            "linkable": json.dumps(linkable, ensure_ascii=False),
            "card_keys": json.dumps(st.get("picks") or {}, ensure_ascii=False),
            "excluded": "[]",
            "dataset_name": stem,
            "labels": json.dumps(labels, ensure_ascii=False),
            "row_labels": json.dumps(row_labels, ensure_ascii=False),
            "subject_bases": "{}",
        },
    )
    assembled = res.json()
    skeleton = assembled["skeleton"]
    provisional = (assembled.get("metadata") or {}).get("provisional_card_keys") or {}
    st["id_column"] = _id_column(assembled, numbers, st)
    st["id_provisional"] = _provisional_ids(st["id_column"], provisional, numbers)
    res = await _req(
        ctx,
        "POST",
        "/api/propose/skeleton/validate",
        data={"staging_id": sid, "skeleton": json.dumps(skeleton, ensure_ascii=False)},
    )
    shape = _shape_notes(res.json().get("annotations") or {}, ctx.lang)
    if st["id_provisional"]:
        shape.append(chat_turns.note("shape", text(ctx.lang, "id_provisional_note")))

    ctx.stage(6)
    data = {
        "staging_id": sid,
        "skeleton": json.dumps(skeleton, ensure_ascii=False),
        "deterministic_rules": "1",
        "domain": "",
        "language": _lg(ctx.lang),
    }
    if st["meanings"]:
        data["column_meanings"] = json.dumps(st["meanings"], ensure_ascii=False)
    res = await _req(ctx, "POST", "/api/propose/continue", data=data)
    proposal_md = (await _job_result(ctx, res.json()["job_id"], ai=True))["proposal_md"]
    await _save_and_ingest(ctx, st, proposal_md)
    return shape


def _id_column(assembled: dict, numbers: dict[str, str], st: dict) -> str:
    """返事の「ID＝…」— 選んだ/ただ 1 つの番号の列、無ければ骨格の主語のキーの列。"""
    cols = [c for c in numbers.values() if c]
    if not cols:
        for m in (assembled.get("skeleton") or {}).get("maps") or []:
            tpl = str((m.get("subject") or {}).get("template") or "")
            cols += re.findall(r"\{([^{}]+)\}", tpl)
            break
    return "、".join(dict.fromkeys(cols)) or text(st["lang"], "id_auto")


def _provisional_ids(id_column: str, provisional: dict, numbers: dict[str, str]) -> bool:
    """返事の ID の列が、機械の仮置き（``provisional_card_keys``）に当たるか。
    人が選んだ・番号に決まった列（``numbers``）は仮置きでない。"""
    cols = {str(c) for c in provisional.values() if c}
    chosen = {c for c in numbers.values() if c}
    ids = [c for c in id_column.split("、") if c]
    return any(c in cols and c not in chosen for c in ids)


def _materialize_problems(res: dict) -> list[str]:
    """保存の結果が「止める」ものか（KantanWizard の ``hardStop`` と同じ）。
    止めるなら直す材料の行を返す。"""
    fails = [t for t in res.get("traps") or [] if t.get("status") == "fail"]
    hard = [t for t in fails if t.get("id") not in _DOC_ONLY_TRAPS]
    issues = [str(i) for i in res.get("validation_issues") or []]
    stop = (
        not res.get("complete", True)
        or bool(issues)
        or bool(hard)
        or (res.get("exit_code", 0) != 0 and not fails)
    )
    if not stop:
        return []
    lines = [] if res.get("complete", True) else ["incomplete design output (truncated)"]
    for t in fails:
        head = f"{t['id']} {t['name']}: {t['detail']}"
        fix = str(t.get("fix") or "")
        lines.append(f"{head}\n  ↳ " + fix.replace("\n", "\n    ") if fix else head)
    lines += [str(w) for w in res.get("warnings") or []]
    lines += issues
    return lines or ["design did not pass the checks"]


async def _materialize(ctx: _Ctx, st: dict, md: str) -> tuple[dict, list[str]]:
    body: dict[str, Any] = {
        "proposal_md": md,
        "dataset_name": st["name"],
        "staging_id": st["staging_id"],
        "handles": [],
    }
    if st.get("dataset_id"):
        body["dataset_id"] = st["dataset_id"]
    elif st["meanings"]:
        body["column_meanings"] = st["meanings"]
    res = (await _req(ctx, "POST", "/api/materialize", json=body)).json()
    if res.get("dataset", {}).get("id"):
        st["dataset_id"] = res["dataset"]["id"]
    return res, _materialize_problems(res)


async def _refine(ctx: _Ctx, st: dict, md: str, lines: list[str]) -> str:
    """設計を AI に直してもらう（かんたんの「AI に直してもらう」と同じ本文）。"""
    comment = text(ctx.lang, "intro") + "\n" + "\n".join(f"- {line}" for line in lines)
    body: dict[str, Any] = {
        "schema_md": md,
        "comments": [comment],
        "language": _lg(ctx.lang),
        "staging_id": st["staging_id"],
    }
    if st.get("dataset_id"):
        body["dataset_id"] = st["dataset_id"]
    res = await _req(ctx, "POST", "/api/refine", json=body)
    out = await _job_result(ctx, res.json()["job_id"], ai=True)
    if out.get("complete") is False:
        raise AttachError("ingest_stop", "refine truncated")
    return str(out.get("effective_schema_md") or out.get("refined_md") or md)


async def _save_and_ingest(ctx: _Ctx, st: dict, md: str) -> None:
    """⑤ 保存 → ⑦ 取り込み。取り込みの 422（設計の問題）は 1 回だけ直して取り込み直す。"""
    refined = False
    attached = False
    ctx.stage(6)
    while True:
        _res, problems = await _materialize(ctx, st, md)
        if problems:
            if refined:
                raise AttachError("ingest_stop", "; ".join(problems)[:300])
            ctx.stage(6, "fix")
            md, refined = await _refine(ctx, st, md, problems), True
            continue
        if not attached:
            await _req(
                ctx,
                "POST",
                f"/api/datasets/{st['dataset_id']}/source",
                data={"staging_id": st["staging_id"]},
            )
            attached = True
        ctx.stage(7)
        res = await ctx.http.post(f"/api/datasets/{st['dataset_id']}/ingest")
        if res.status_code == 422 and (issues := _issues_of(res)):
            if refined:
                raise AttachError("ingest_stop", "; ".join(issues)[:300])
            ctx.stage(6, "fix")
            md, refined = await _refine(ctx, st, md, issues), True
            continue
        if res.status_code != 202:
            raise AttachError("ingest_stop", f"ingest -> {res.status_code}: {_detail(res)}")
        try:
            await _job_result(ctx, res.json()["job_id"])
        except AttachError as exc:
            raise AttachError("ingest_stop", exc.detail) from exc
        return


def _authored_names(root: Any, dataset_id: str) -> dict[str, str]:
    """設計の IR が種類に付けた名前（``subject.label``）— main.py の ``_kind_labels`` と同じ。"""
    from asterism_step0.mapping_ir import BUILTIN_PREFIXES, parse_mapping_ir

    data = registry.load_dataset(root, dataset_id)
    yaml_text = ((data or {}).get("artifacts") or {}).get("mapping.yaml") or ""
    if not yaml_text.strip():
        return {}
    try:
        ir = parse_mapping_ir(yaml_text)
    except Exception:
        return {}
    prefixes = dict(BUILTIN_PREFIXES) | dict(ir.prefixes)

    def expand(term: str) -> str:
        prefix, sep, rest = term.partition(":")
        return prefixes[prefix] + rest if sep and prefix in prefixes else term

    out: dict[str, str] = {}
    for tm in ir.maps:
        label = (tm.subject.label or "").strip()
        if label:
            for c in tm.subject.classes:
                out.setdefault(expand(c), label)
    return out


async def _summary(ctx: _Ctx, st: dict) -> dict:
    """⑥ 数 — ``draft-stats`` から行数と種類（名前つき）。名前は設計の IR の名前が先、
    無ければ ``class_labels``。"""
    res = await _req(ctx, "GET", f"/api/datasets/{st['dataset_id']}/draft-stats")
    stats = res.json()
    rows = sum(int(v) for v in (stats.get("source_rows") or {}).values())
    iris = {str(c["iri"]) for c in stats.get("classes") or []}
    authored = _authored_names(ctx.cfg.registry_root, st["dataset_id"])
    names: dict[str, str] = {}
    rest = {i for i in iris if i not in authored}
    if rest:
        try:
            names = await class_labels(ctx.app.state.client, ctx.cfg.registry_root, rest)
        except Exception:
            logger.warning("attach: class labels unavailable", exc_info=True)
    kinds = [
        {
            "iri": c["iri"],
            "label": authored.get(c["iri"]) or names.get(c["iri"]) or c.get("curie") or c["iri"],
            "count": c["n"],
        }
        for c in stats.get("classes") or []
    ]
    return {"rows": rows, "kinds": kinds}


def _resolve_bindings(st: dict, root: Any) -> list[dict]:
    """設計のあと、結ぶ候補の列を ``property:<map>/<列>`` に引き直す（引けない列は出さない）。"""
    from asterism_api.consult_graph_routes import _property_subject

    data = registry.load_dataset(root, st["dataset_id"])
    try:
        view = read_mapping_ir(((data or {}).get("artifacts") or {}).get("mapping.yaml") or "")
    except ValueError:
        return []
    out: list[dict] = []
    for b in st["bindings"]:
        subject = _property_subject(view, b["column"])
        if subject:
            out.append({**b, "subject": subject})
    return out


# ---- 返事 --------------------------------------------------------------------------------------


def _bind_sentence(lang: str, b: dict) -> str:
    return text(lang, "sentence", column=b["column"], term=b["term_label"])


def _public_binding(b: dict) -> dict:
    keys = ("column", "label", "term", "term_label", "relation", "decided", "subject")
    return {k: b[k] for k in keys if k in b}


def _final_reply(ctx: _Ctx, st: dict, summary: dict, shape: list[dict]) -> tuple[dict, dict]:
    lang = ctx.lang
    biggest = max(summary["kinds"], key=lambda k: int(k["count"] or 0), default=None)
    kind = biggest["label"] if biggest else "—"
    meanings = [
        f"{m['label']}（{m['column']}）" for m in st["meanings"] if m.get("label")
    ]
    shown = meanings[:_MAX_MEANINGS_SHOWN]
    if len(meanings) > _MAX_MEANINGS_SHOWN:
        shown.append(text(lang, "more", n=len(meanings) - _MAX_MEANINGS_SHOWN))
    sep = ", " if _lg(lang) == "en" else "、"
    id_text = (
        text(lang, "id_provisional", id=st["id_column"])
        if st.get("id_provisional")
        else st["id_column"]
    )
    common = {"name": st["name"], "rows": summary["rows"], "kind": kind, "id": id_text}
    body = (
        text(lang, "reply", meanings=sep.join(shown), **common)
        if shown
        else text(lang, "reply_nomeaning", **common)
    )
    bindings = [_public_binding(b) for b in st["bindings_resolved"]]
    notes = [*_duplicate_notes(lang, st), *shape]
    reply = chat_turns._reply(
        body,
        sentences=[_bind_sentence(lang, b) for b in bindings],
        bindings=bindings,
        notes=notes,
    )
    attachment = {
        "kind": "table",
        "dataset_id": st["dataset_id"],
        "staging_id": st["staging_id"],
        "name": st["name"],
        "rows": summary["rows"],
        "kinds": summary["kinds"],
        "id_column": st["id_column"],
        "meanings": [m for m in st["meanings"] if m.get("label")],
    }
    return reply, attachment


def _duplicate_notes(lang: str, st: dict) -> list[dict]:
    """「この表は既にデータセット X の取り込み元です」— 中身（sha256）で合流した知らせ。
    データセットごとに 1 行。``dataset_id`` を注記に添え、画面がそこへの導線を出せるように
    （``choice`` は使わない: 画面は未回答の ``choice`` がある手番の「公開」を隠すため）。"""
    seen: set[str] = set()
    out: list[dict] = []
    for d in st.get("duplicates") or []:
        ds_id = str(d.get("dataset_id") or "")
        if not ds_id or ds_id in seen or ds_id == st.get("dataset_id"):
            continue
        seen.add(ds_id)
        shown = st.get("shown") or {}
        name = shown.get(d.get("name")) or d.get("name") or st.get("name") or ""
        note = chat_turns.note(
            "duplicate_source",
            text(lang, "duplicate_source", name=name, dataset=d.get("dataset_name") or ds_id),
        )
        note["dataset_id"] = ds_id
        out.append(note)
    return out


def _choice_reply(ctx: _Ctx, st: dict, ask: list[str]) -> dict:
    notes = []
    for source in ask:
        options = [
            {"value": c, "label": _meaning_label(st, source, c) or c}
            for c in id_candidates(st["rows"], source)
        ]
        notes.append(
            chat_turns.note(
                "choice_id",
                "",
                {
                    "label": text(ctx.lang, "choice_id"),
                    "source": source,
                    "options": options,
                    "default": options[0]["value"],
                },
            )
        )
    return chat_turns._reply(text(ctx.lang, "read", name=st["name"]), notes=notes)


# ---- 走者 --------------------------------------------------------------------------------------


async def run_attach(
    app: FastAPI,
    cfg: Settings,
    session_id: str,
    turn_id: str,
    files: list[tuple[str, bytes]] | None,
    *,
    lang: str,
    llm_headers: dict[str, str],
    token: str | None,
    emit: Callable[..., None],
    resume: dict | None = None,
    homes: dict[str, dict] | None = None,
    source_paper: dict | None = None,
) -> dict:
    """添えた表をかんたんの段に通し、手番を書き換えて保存する。
    返り = ``{"state": …}``（ジョブの結果）。

    ``resume = {"note_index", "value"}`` なら、控え（``turn["attach_run"]``）から ④ を続ける。

    ``source_paper``（13c）= 論文の表から来たときの出所 ``{dataset_id, table_id, label, caption}``。
    取り込んだデータセットの meta に ``source_paper`` として残し、手番の ``attachment`` にも持つ。
    """
    lang = _lg(lang)
    # 取り込み・設計の道具だけを呼ぶ（記録の札を開くルートは呼ばない）
    http = make_http(app, token, llm_headers, ticket=None)
    ctx = _Ctx(app, cfg, http, lang, emit)
    lock: asyncio.Lock = app.state.themes_lock
    root = cfg.registry_root
    st: dict = {}
    attachment: dict | None = None
    cancelled: BaseException | None = None
    try:
        async with lock:
            session = chat_sessions.load_session(root, session_id)
            turn = _find(session, turn_id)
            st = dict(turn.get("attach_run") or {})
            if resume is not None:
                choice = turn["reply"]["notes"][int(resume["note_index"])]["choice"]
                st.setdefault("picks", {})[choice["source"]] = str(resume["value"])
        if resume is None:
            assert files
            st = {
                "lang": lang,
                "name": _stem(files[0][0]) + (f" {text(lang, 'others')}" if len(files) > 1 else ""),
                "picks": {},
            }
            if source_paper:
                st["source_paper"] = source_paper  # ID の選択のあとの続きでも出所を失わない
            await _stage_place_and_read(ctx, files, st, homes)
        source_paper = source_paper or st.get("source_paper")
        _numbers_picked, ask = _numbers(st)
        if ask:
            reply, state = _choice_reply(ctx, st, ask), "proposed"
        else:
            shape = await _stage_skeleton_to_ingest(ctx, st)
            if source_paper and st.get("dataset_id"):
                registry.update_meta_atomic(root, st["dataset_id"], {"source_paper": source_paper})
            st["bindings_resolved"] = _resolve_bindings(st, root)
            summary = await _summary(ctx, st)
            shape = [*(st.pop("header_notes", None) or []), *shape][:_MAX_SHAPE_NOTES]
            reply, attachment = _final_reply(ctx, st, summary, shape)
            if source_paper:
                attachment["source_paper"] = source_paper
            state = "proposed"
            st.pop("rows", None)  # 例の値は、選び終わったあとは持たない
    except AttachError as exc:
        logger.warning("attach stopped (%s): %s", exc.kind, exc.detail)
        if exc.kind == "ai_failed":
            note = chat_turns.note("ai_failed", text(lang, "ai_failed"))
        elif exc.kind == "not_a_table":
            note = chat_turns.note("attach_failed", text(lang, "not_a_table", name=exc.name))
        else:
            stop = "ingest_stop" if exc.kind == "ingest_stop" else "attach_failed"
            note = chat_turns.note(stop, text(lang, stop))
        reply, state = chat_turns._reply("", notes=[note]), "none"
    except BaseException as exc:  # CancelledError も — 手番が running のまま固まらないように
        if isinstance(exc, Exception):
            logger.warning("attach failed", exc_info=True)
            key = "attach_failed"
        else:
            logger.warning("attach cancelled (%s)", type(exc).__name__)
            key = "interrupted"
            cancelled = exc
        reply = chat_turns._reply("", notes=[chat_turns.note(key, text(lang, key))])
        state = "none"
    finally:
        await http.aclose()
    if attachment is None and st.get("dataset_id"):  # 残さない手番の取り込み済みデータは片づける
        if not await discard_dataset(app, cfg, st["dataset_id"], token=token):
            reply["notes"].append(chat_turns.note("info", text(lang, "leftover")))
        st.pop("dataset_id", None)
    async with lock:
        session = chat_sessions.load_session(root, session_id)
        if session is None:  # 話が捨てられた
            if attachment is not None:
                await discard_dataset(app, cfg, attachment["dataset_id"], token=token)
            if cancelled is not None:
                raise cancelled
            return {"state": "none"}
        turn = _find(session, turn_id)
        turn["reply"] = reply
        turn["state"] = state
        if attachment is not None:
            turn["attachment"] = attachment
        turn["attach_run"] = st or turn.get("attach_run")
        turn.pop("job_id", None)
        chat_sessions.save_session(root, session)
    if cancelled is not None:
        raise cancelled
    return {"state": state}


async def _paper_counts(ctx: _Ctx, dataset_id: str) -> dict[str, int]:
    """論文の節・段落・文の数 — ``draft-stats``（未公開の版 graph を数える既存の口）の
    ``doco:Section`` / ``doco:Paragraph`` / ``doco:Sentence``。"""
    res = await _req(ctx, "GET", f"/api/datasets/{dataset_id}/draft-stats")
    by_iri = {str(c.get("iri")): int(c.get("n") or 0) for c in res.json().get("classes") or []}
    return {
        "sections": by_iri.get(_DOCO + "Section", 0),
        "paragraphs": by_iri.get(_DOCO + "Paragraph", 0),
        "sentences": by_iri.get(_DOCO + "Sentence", 0),
    }


def paper_tables(root: Any, dataset_id: str) -> dict:
    """論文のデータセットの取り込み元から表を読む（13c・決定論）。
    ``.xml``（JATS・Word は変換済み）はそのまま、``.pdf`` は取り込みのときに控えた
    ``<name>.pdf.jats`` から。返り = ``{"tables": [取り込める表（行つき）], "skipped", "capped",
    "truncated"}``。表のセルは返事に載せず、取り込むときにここから引く（控えは取り込み元そのもの）。"""
    kept: list[dict] = []
    skipped = capped = 0
    for k, path in enumerate(registry.list_source_files(root, dataset_id), start=1):
        suffix = path.suffix.lower()
        if suffix == ".pdf":
            path = path.with_name(path.name + ".jats")
        elif suffix != ".xml":
            continue
        try:
            found = documents.tables_of_jats(path.read_bytes())
        except OSError:
            continue
        got = documents.importable_tables(found)
        skipped += got["skipped"]
        capped += got["capped"]
        for t in got["tables"]:
            # 文書が 2 つ以上のとき、表の id が重ならないように 2 つ目からは印を足す
            kept.append({**t, "id": t["id"] if k == 1 else f"{t['id']}@{k}"})
    if len(kept) > documents.MAX_TABLES:
        capped += len(kept) - documents.MAX_TABLES
        kept = kept[: documents.MAX_TABLES]
    return {
        "tables": kept,
        "skipped": skipped,
        "capped": capped,
        "truncated": sum(1 for t in kept if t.get("truncated")),
    }


def public_table(t: dict) -> dict:
    """返事に載せる表の形（行の中身は入れない）。"""
    return {
        "id": t["id"],
        "label": t.get("label") or "",
        "caption": t.get("caption") or "",
        "n_rows": len(t["rows"]),
        "n_cols": len(t["header"]),
        "header": list(t["header"]),
    }


def _table_notes(lang: str, found: dict) -> list[dict]:
    notes: list[dict] = []
    if found["skipped"]:
        notes.append(chat_turns.note("info", text(lang, "tables_skipped", n=found["skipped"])))
    if found["capped"]:
        notes.append(
            chat_turns.note(
                "info", text(lang, "tables_capped", n=documents.MAX_TABLES, m=found["capped"])
            )
        )
    if found["truncated"]:
        notes.append(
            chat_turns.note(
                "info",
                text(lang, "tables_truncated", n=found["truncated"], rows=documents.MAX_TABLE_ROWS),
            )
        )
    return notes


def table_csv(table: dict) -> bytes:
    """表 → CSV（UTF-8・見出し 1 行）。表のセルの文字列はここで CSV になるだけ。"""
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(table["header"])
    w.writerows(table["rows"])
    return buf.getvalue().encode("utf-8")


def table_file_name(paper_name: str, table: dict) -> str:
    """``<論文名>_<label か tblN>.csv`` — ファイル名に使えない字は ``_`` に。"""
    tag = (table.get("label") or "").strip() or str(table["id"])
    paper = paper_name.encode("utf-8")[:120].decode("utf-8", "ignore")  # 長い論文名は切る
    safe = re.sub(r"[\\/:*?\"<>|\s@]+", "_", f"{paper}_{tag}").strip("_.") or "table"
    return f"{safe}.csv"


async def run_document_attach(
    app: FastAPI,
    cfg: Settings,
    session_id: str,
    turn_id: str,
    files: list[tuple[str, bytes]] | None,
    *,
    lang: str,
    llm_headers: dict[str, str],
    token: str | None,
    emit: Callable[..., None],
    resume: dict | None = None,
    homes: dict[str, dict] | None = None,
    llm: Any = None,
    on_usage: Callable[[], None] | None = None,
) -> dict:
    """添えた論文（PDF・Word・JATS XML）を文書の取り込みに通し、手番を書き換えて保存する。
    ``/api/documents`` → ``/ingest`` を呼ぶだけ（エンジンは変えない）。
    ``resume``・``homes`` は :func:`run_attach` と引数をそろえるためで、論文では使わない。

    ``llm``（12b）= 設定済みの AI。あれば取り込みのあとに用語・関係・問いを根拠の文つきで提案し
    （:mod:`asterism_api.chat_paper`）、話の下書きに当てる。無い・失敗したら論文だけ（12a のまま）。
    ``on_usage`` = AI を呼んだあとの使用量の記録。"""
    lang = _lg(lang)
    # 取り込み・設計の道具だけを呼ぶ（記録の札を開くルートは呼ばない）
    http = make_http(app, token, llm_headers, ticket=None)
    ctx = _Ctx(app, cfg, http, lang, emit)
    lock: asyncio.Lock = app.state.themes_lock
    root = cfg.registry_root
    st: dict = {"lang": lang}
    attachment: dict | None = None
    cancelled: BaseException | None = None
    proposal: dict | None = None
    try:
        assert files
        st["name"] = _stem(files[0][0]) + (f" {text(lang, 'others')}" if len(files) > 1 else "")
        ctx.stage(1, "s_read")
        upload = [
            ("files", (name, data, mimetypes.guess_type(name)[0] or "application/octet-stream"))
            for name, data in files
        ]
        res = await _req(ctx, "POST", "/api/documents", files=upload, data={"name": st["name"]})
        st["dataset_id"] = res.json()["dataset_id"]
        ctx.stage(2, "s_read")  # PDF は Docling が遅い — 段の言葉は同じ
        res = await ctx.http.post(f"/api/datasets/{st['dataset_id']}/ingest")
        if res.status_code != 202:
            raise AttachError("failed", f"ingest -> {res.status_code}: {_detail(res)}")
        await _job_result(ctx, res.json()["job_id"])
        counts = await _paper_counts(ctx, st["dataset_id"])
        if counts["sentences"] <= 0:
            reply = chat_turns._reply(
                "", notes=[chat_turns.note("document_empty", text(lang, "document_empty"))]
            )
            state = "none"  # 承認は出さない（データセットは下で片づける）
        else:
            body = text(
                lang,
                "paper_reply",
                name=st["name"],
                sections=counts["sections"],
                sentences=counts["sentences"],
            )
            reply = chat_turns._reply(body)
            attachment = {
                "kind": "document",
                "dataset_id": st["dataset_id"],
                "name": st["name"],
                **counts,
            }
            state = "proposed"
            try:  # 13c: 表を見つける（決定論・読めなくても論文は添える）
                found = paper_tables(root, st["dataset_id"])
                if found["tables"]:
                    reply["tables"] = [public_table(t) for t in found["tables"]]
                reply["notes"].extend(_table_notes(lang, found))
            except Exception:
                logger.warning("paper attach: could not read tables", exc_info=True)
            if llm is not None:  # 提案の段（AI が設定されているときだけ）
                ctx.stage(3, "s_propose")
                proposal = await chat_paper.make_proposal(
                    app, cfg, session_id, st["dataset_id"], llm=llm, on_usage=on_usage, lang=lang
                )
                if not proposal.get("ok"):
                    reply["notes"].append(
                        chat_turns.note("info", chat_paper.text(lang, "propose_failed"))
                    )
                    proposal = None
    except AttachError as exc:
        logger.warning("paper attach stopped (%s): %s", exc.kind, exc.detail)
        reply = chat_turns._reply(
            "", notes=[chat_turns.note("attach_failed", text(lang, "paper_failed"))]
        )
        state = "none"
    except BaseException as exc:  # CancelledError も — 手番が running のまま固まらないように
        if isinstance(exc, Exception):
            logger.warning("paper attach failed", exc_info=True)
            key = "paper_failed"
        else:
            logger.warning("paper attach cancelled (%s)", type(exc).__name__)
            key = "interrupted"
            cancelled = exc
        reply = chat_turns._reply("", notes=[chat_turns.note("attach_failed", text(lang, key))])
        state = "none"
    finally:
        await http.aclose()
    if attachment is None and st.get("dataset_id"):  # 残さない手番の取り込み済みデータは片づける
        if not await discard_dataset(app, cfg, st["dataset_id"], token=token):
            reply["notes"].append(chat_turns.note("info", text(lang, "leftover")))
        st.pop("dataset_id", None)
    async with lock:
        session = chat_sessions.load_session(root, session_id)
        if session is None:  # 話が捨てられた
            if attachment is not None:
                await discard_dataset(app, cfg, attachment["dataset_id"], token=token)
            if cancelled is not None:
                raise cancelled
            return {"state": "none"}
        turn = _find(session, turn_id)
        turn["reply"] = reply
        turn["state"] = state
        if attachment is not None:
            turn["attachment"] = attachment
        turn["attach_run"] = st
        turn.pop("job_id", None)
        if proposal is not None:  # 提案を話の下書きに当てる（読み直した話に・失敗は論文だけ）
            try:
                await chat_paper.apply_proposal(
                    session, turn, proposal, client=app.state.client, root=root,
                    existing=await shared_vocab._read_terms(app.state.client),
                    dismissed=shared_vocab.load_dismissed(root),
                    at=datetime.now(UTC).isoformat(), lang=lang, label=str(st.get("name") or ""),
                )  # fmt: skip
            except OuterWithdrawError:
                raise  # 外側から外せなかった: 握らず上げる（503）
            except Exception:
                logger.warning("paper propose: could not apply", exc_info=True)
                turn["reply"]["notes"] = [
                    *(turn["reply"].get("notes") or []),
                    chat_turns.note("info", chat_paper.text(lang, "propose_failed")),
                ]
        chat_sessions.save_session(root, session)
    if cancelled is not None:
        raise cancelled
    return {"state": state}


async def discard_dataset(
    app: FastAPI, cfg: Settings, dataset_id: str, *, token: str | None
) -> bool:
    """取り込み済みで未公開のデータセットを消す（``DELETE /api/datasets/{id}``）。
    公開済みは触らない。消せたら ``True``。"""
    data = registry.load_dataset(cfg.registry_root, dataset_id)
    if data is None:
        return True
    if (data.get("meta") or {}).get("promoted"):
        return True
    client = getattr(app.state, "client", None)
    # 内部の呼びは機械の札を開いて運ぶ（運ばないと、人の札が開く）
    ctx = (
        record_store.machine_ticket(client, records.ENTRY_CHAT)
        if client is not None
        else contextlib.nullcontext(None)
    )
    try:
        async with ctx as ticket:
            http = make_http(app, token, {}, ticket=ticket)
            try:
                res = await http.delete(f"/api/datasets/{dataset_id}")
                return res.status_code in (200, 202, 204, 404)
            finally:
                await http.aclose()
    except Exception:
        logger.warning("attach: discard failed", exc_info=True)
        return False


def interrupted_reply(lang: str) -> dict:
    """止まったまま残った手番（再起動・取り消し）の返事。"""
    return chat_turns._reply(
        "", notes=[chat_turns.note("attach_failed", text(lang, "interrupted"))]
    )


def _find(session: dict | None, turn_id: str) -> dict:
    for t in (session or {}).get("turns") or []:
        if t.get("id") == turn_id:
            return t
    raise AttachError("failed", "turn gone")


# ---- ✓ ＝ 公開 ---------------------------------------------------------------------------------


async def confirm_attach(
    app: FastAPI,
    cfg: Settings,
    session: dict,
    turn: dict,
    *,
    lang: str,
    decisions: dict[str, str] | None,
    llm_headers: dict[str, str],
    token: str | None,
    at: str,
    ticket: RecordTicket,
) -> tuple[dict, dict | None, dict | None]:
    """✓ — 結ぶ列を ``upper.json`` に・``promote``・機械の手番。呼び手が ``themes_lock`` を持つ
    （問いの提案は AI の往復が長いのでここに含めない — :func:`suggest_questions`）。
    返り = ``(手番, commit | None, followup | None)``。
    失敗は手番の ``commit_error``（``commit=None``）。"""
    lang = _lg(lang)
    att = turn.get("attachment") or {}
    dataset_id = att.get("dataset_id")
    if not dataset_id:
        raise chat_turns.TurnRefused(409, text(lang, "need_choice"))
    reply = turn["reply"]
    notes = [n for n in reply.get("notes") or [] if n.get("kind") != "commit_error"]
    reply["notes"] = notes
    for b in reply.get("bindings") or []:
        d = (decisions or {}).get(b["column"])
        if d in ("bind", "skip"):
            b["decided"] = d
    is_paper = att.get("kind") == "document"
    # ①: 公開が書く版（と、表の結ぶ列の線）の確かめ。公開の内部の呼びは札を運ぶだけで宣言しない
    # （「運ばれた札には宣言しない」の決まりは公開のルートの側。札の持ち主＝この ✓ が宣言する）
    written = await _declare_publish(
        app, cfg, ticket, att, reply, decisions, at=at, is_paper=is_paper
    )
    http = make_http(app, token, llm_headers, ticket=ticket)
    ctx = _Ctx(app, cfg, http, lang, lambda **_: None)
    try:
        if not is_paper:  # 論文は結ぶ列も公開する名前も無い — promote だけ
            _write_upper(cfg, dataset_id, reply.get("bindings") or [], turn["batch"], at)
            res = await http.post(f"/api/datasets/{dataset_id}/publish-names")
            if res.status_code not in (200, 409):  # 409 = まだ公開した名前が無い（初めての公開）
                raise AttachError("failed", f"publish-names -> {res.status_code}: {_detail(res)}")
        await _req(ctx, "POST", f"/api/datasets/{dataset_id}/promote")
        data = registry.load_dataset(cfg.registry_root, dataset_id) or {}
        commit = {
            "dataset_id": dataset_id,
            "published_at": (data.get("meta") or {}).get("promoted_at") or at,
        }
        followup = None if is_paper else await _followup(ctx, session, turn, dataset_id, at)
    except Exception as exc:
        logger.warning("attach publish failed: %s", exc, exc_info=True)
        await http.aclose()
        # 公開できなかった: ①で書いた確かめは要らない（札が閉じるときに確定させない）
        if not ticket.leave_pending:  # 旗は書けて meta.json だけ落ちたときは、書きかけのまま残す
            with contextlib.suppress(Exception):
                await record_store.discard_written(app.state.client, ticket, written)
        reply["notes"] = [*notes, chat_turns.note("commit_error", text(lang, "commit_error"))]
        return turn, None, None
    await http.aclose()
    turn["state"] = "confirmed"
    turn["before"] = None
    turn["commit"] = commit
    return turn, commit, followup


async def _declare_publish(
    app: FastAPI,
    cfg: Settings,
    ticket: RecordTicket,
    att: dict,
    reply: dict,
    decisions: dict[str, str] | None,
    *,
    at: str,
    is_paper: bool,
) -> list[str]:
    """✓ の中の公開の確かめを①で書く（札の持ち主＝この ✓ が宣言する）。返り = 書いた確かめの IRI。

    * 版（表・論文の公開）: 「人が決めた」＋指紋なし（設計を出して指紋を運ぶ形は P1）
    * 結ぶ列の線（表だけ）: 要求の ``bindings``（画面が出した列ごとの「結ぶ／結ばない」）に
      載っていて「結ぶ」の列は「人が見て確かめた」。載っていない結ぶ列（機械の既定のまま）は確かめを作らない
      （公開の副作用の当てはめ＝``machine-added``）。人が選んだか既定のままかは区別できない
      （画面は全部の列を送る）ので、要求に載った列は見て確かめた扱い

    書けなければ :class:`RecordWriteFailed`（何も書かずに失敗）。人の札でなければ何もしない。"""
    from asterism import crosswalk_runtime
    from asterism import record_ticket as rt

    from asterism_api import record_tickets

    if not ticket.is_person:
        return []
    dataset_id = str(att.get("dataset_id") or "")
    data = registry.load_dataset(cfg.registry_root, dataset_id)
    if data is None:
        return []
    meta = data.get("meta") or {}
    client = app.state.client
    before = len(ticket.written_confirmations)
    try:
        ticket.declare(
            await record_tickets.design_decision(
                client,
                records.VERB_CONFIRM,
                dataset_id,
                meta,
                at,
                single_user=cfg.single_user,
                version=meta.get("graph_iri"),
                basis=records.BASIS_NO_FINGERPRINT,
            )
        )
        if not is_paper:
            seen_cols = {c for c, d in (decisions or {}).items() if d == "bind"}
            done: set[str] = set()
            for b in reply.get("bindings") or []:
                if b.get("column") not in seen_cols or not b.get("subject") or not b.get("term"):
                    continue
                iri = _predicate_iri(data, str(b["subject"]))
                if not iri:
                    continue
                s_, t_ = crosswalk_runtime.canonical_ends("equivalentProperty", iri, b["term"])
                fact = rt.line_fact(s_, "equivalentProperty", t_)
                if fact.id in done:
                    continue
                done.add(fact.id)
                ticket.declare(
                    rt.Declaration(
                        verb=records.VERB_CONFIRM,
                        fact=fact,
                        at=at,
                        says="relation",
                        proposer=(records.AGENT_MACHINE, "name-match"),
                        kind=records.KIND_SEEN_BY_PERSON,
                        intent=rt.INTENT_WRITE,
                    )
                )
        await record_store.begin(client, ticket)
    except Exception as exc:
        logger.warning("chat attach: could not write the record", exc_info=True)
        raise chat_turns.RecordWriteFailed(str(exc)) from exc
    return ticket.written_confirmations[before:]


def _predicate_iri(data: dict, ref: str) -> str | None:
    try:
        view = read_mapping_ir(((data.get("artifacts") or {}).get("mapping.yaml")) or "")
    except ValueError:
        return None
    return resolve_property_ref(view, ref)


def _write_upper(cfg: Settings, dataset_id: str, bindings: list[dict], batch: str, at: str) -> None:
    data = registry.load_dataset(cfg.registry_root, dataset_id)
    if data is None:
        raise AttachError("failed", "dataset gone")
    existing = load_upper(data.get("artifacts") or {})
    dismissed = shared_vocab.load_dismissed(cfg.registry_root)
    have = {(e["subject"], e["term"], e["relation"]) for e in existing}
    incoming: list[dict] = []
    for b in bindings:
        if b.get("decided") == "skip" and b.get("subject"):
            # 結ばないと決めた列は、公開のあとの「結べそうな関係」にも出さない（候補の主語は
            # 述語の IRI なので、その形でも外す）
            subjects = [b["subject"]]
            iri = _predicate_iri(data, b["subject"])
            if iri:
                subjects.append(iri)
            for subject in subjects:
                for relation in (None, "equivalentProperty"):
                    with contextlib.suppress(ValueError):
                        shared_vocab.dismiss_fit(
                            cfg.registry_root, subject, b["term"], at=at, relation=relation
                        )
            continue
        if b.get("decided") != "bind" or not b.get("subject"):
            continue
        key = (b["subject"], b["term"], "equivalentProperty")
        if key in have or shared_vocab.is_dismissed(dismissed, b["subject"], b["term"]):
            continue
        have.add(key)
        incoming.append(
            {
                "subject": b["subject"],
                "term": b["term"],
                "relation": "equivalentProperty",
                "drafted_by": "machine",
                "batch": batch[:100],
                "reason": "名前の完全一致",
            }
        )
    if incoming:
        merged = merge_upper(existing, [*existing, *incoming])
        registry.write_artifact(cfg.registry_root, dataset_id, "upper.json", dump_upper(merged))


async def _followup(ctx: _Ctx, session: dict, turn: dict, dataset_id: str, at: str) -> dict | None:
    """公開のあと、このデータセットで機械が数えた「結べそうな関係」があれば機械の手番にする。"""
    try:
        res = await _req(ctx, "GET", "/api/sky/suggestions")
    except AttachError:
        return None
    mine = [s for s in res.json().get("suggestions") or [] if s.get("dataset_id") == dataset_id]
    if not mine:
        return None
    lang = ctx.lang
    sentences = []
    for s in mine:
        key = "sug_sentence" if str(s["relation"]).startswith("equivalent") else "sug_sub"
        sentences.append(text(lang, key, s=s["subject_label"], t=s["term_label"]))
    reply = chat_turns._reply(text(lang, "sug_text", n=len(mine)), sentences=sentences)
    reply["suggestions"] = [
        {"subject": s["subject"], "term": s["term"], "relation": s["relation"]} for s in mine
    ]
    return chat_turns._append_turn(
        session, at=at, user=None, reply=reply, state="proposed", before=None, by="machine"
    )


async def suggest_questions(
    app: FastAPI,
    cfg: Settings,
    dataset_id: str,
    *,
    lang: str,
    llm_headers: dict[str, str],
    token: str | None,
    screen: str = "dataset",
) -> list[dict]:
    """10a — 公開のあとの問いの提案（AI の失敗・未設定は空）。**ロックの外**で呼ぶ。
    ``screen``: 表は ``"dataset"``・論文は ``"paper"``（10b）。"""
    lang = _lg(lang)
    http = make_http(app, token, llm_headers, ticket=None)  # 問いの提案（札を開かない）
    try:
        res = await http.post(
            "/api/consult/suggest-questions",
            json={"screen": screen, "context": {"dataset_id": dataset_id}, "lang": lang},
        )
        if res.status_code != 200:
            return []
        rows = res.json().get("suggestions") or []
        return [s for s in rows if isinstance(s, dict) and s.get("question")]
    except Exception:
        logger.warning("attach: question suggestions failed", exc_info=True)
        return []
    finally:
        await http.aclose()


def add_questions(turn: dict, questions: list[dict]) -> None:
    """手番の返事に問いの提案を書き足す（呼び手が ``themes_lock`` を持つ）。"""
    reply = turn["reply"]
    reply["questions"] = [*(reply.get("questions") or []), *(q["question"] for q in questions)]
    reply["question_suggestions"] = questions


async def confirm_suggestion(
    app: FastAPI,
    cfg: Settings,
    turn: dict,
    *,
    lang: str,
    token: str | None,
    ticket: RecordTicket,
) -> dict | None:
    """機械の手番の ✓ — ``/api/sky/suggestions/apply``。結べたら ``confirmed``、
    結べなければ一言を残して閉じる。"""
    lang = _lg(lang)
    items = turn["reply"]["suggestions"]
    # 札の持ち主（この ✓）が確かめを宣言する（運ばれた札の側の apply ルートは宣言を重ねない）。
    # 先頭 6 件＝見て確かめた／残り＝折りたたみの中（決めた・collapsed）。提案の誰が＝機械
    written = await _declare_suggestions(app, ticket, items)
    http = make_http(app, token, {}, ticket=ticket)
    try:
        res = await http.post(
            "/api/sky/suggestions/apply",
            json={"items": items, "batch": turn["batch"][:100]},
        )
    except BaseException:
        await _drop_suggestions(app, ticket, written)
        raise
    finally:
        await http.aclose()
    if res.status_code != 200:
        await _drop_suggestions(app, ticket, written)
        raise chat_turns.TurnRefused(502, text(lang, "commit_error"))
    body = res.json()
    applied = int(body.get("applied") or 0)
    # 候補に無くて落とされた線・断られた線の確かめは取りやめる
    gone = {int(d["index"]) for d in body.get("dropped") or [] if "index" in d}
    # 同じ線を指す項目が複数あるときは、1 つでも結べていれば確かめを残す
    kept = {fid for fid, ixs in _indexes_of(items).items() if any(i not in gone for i in ixs)}
    await _drop_suggestions(app, ticket, [iri for iri, fid in written.items() if fid not in kept])
    if applied:
        turn["state"] = "confirmed"
        turn["commit"] = {"applied": applied}
        return turn["commit"]
    turn["state"] = "none"
    turn["reply"]["notes"] = [chat_turns.note("info", text(lang, "sug_gone"))]
    return None


def _suggestion_fact_id(item: dict) -> str:
    from asterism import crosswalk_runtime
    from asterism import record_ticket as rt

    s_, t_ = crosswalk_runtime.canonical_ends(item["relation"], item["subject"], item["term"])
    return rt.line_fact(s_, item["relation"], t_).id


def _indexes_of(items: list[dict]) -> dict[str, list[int]]:
    out: dict[str, list[int]] = {}
    for i, it in enumerate(items):
        out.setdefault(_suggestion_fact_id(it), []).append(i)
    return out


async def _declare_suggestions(
    app: FastAPI, ticket: RecordTicket, items: list[dict]
) -> dict[str, str]:
    """結べそうな線の確定の確かめを①で書く。返り = ``{確かめの IRI: 線の事実の ID}``。
    書けなければ :class:`RecordWriteFailed`（何も書かずに失敗）。"""
    from asterism import record_ticket as rt

    from asterism_api import record_tickets
    from asterism_api.sky_suggestions_routes import line_declaration

    if not ticket.is_person or not items:
        return {}
    at = datetime.now(UTC).isoformat()
    decls = []
    first: set[str] = set()
    for i, it in enumerate(items):
        d = line_declaration(it["subject"], it["term"], it["relation"], i, at)
        assert d.fact is not None
        if d.fact.id in first:
            continue
        first.add(d.fact.id)
        decls.append(dataclasses.replace(d, intent=rt.INTENT_PLACE))
    try:
        iris = await record_tickets.decide(app.state.client, ticket, *decls, owner=True)
    except Exception as exc:
        logger.warning("chat suggestion: could not write the record", exc_info=True)
        raise chat_turns.RecordWriteFailed(str(exc)) from exc
    fids = [d.fact.id for d in decls if d.fact is not None]
    return dict(zip(iris, fids, strict=False))


async def _drop_suggestions(app: FastAPI, ticket: RecordTicket, iris: Any) -> None:
    """結べなかった線の確かめを取りやめる（失敗は札を書きかけで残し、片づけがストアの姿で決める）。"""
    from asterism_api import record_tickets

    await record_tickets.drop(app.state.client, ticket, list(iris))


async def revert_suggestion(app: FastAPI, turn: dict, *, token: str | None) -> bool:
    """機械の手番の戻す — 外して次から出さない（``/api/sky/suggestions/dismiss``）。
    返り = 成否。失敗（通信・``status`` が 4xx/5xx）なら手番は戻さない（もう一度押せる）。"""
    http = make_http(app, token, {}, ticket=None)  # 却下（札を開かない）
    try:
        resp = await http.post(
            "/api/sky/suggestions/dismiss", json={"items": turn["reply"]["suggestions"]}
        )
        ok = resp.status_code < 400
    except Exception:
        logger.warning("chat revert: dismiss request failed", exc_info=True)
        ok = False
    finally:
        await http.aclose()
    if not ok:
        return False
    turn["state"] = "reverted"
    turn["before"] = None
    return True


# ---- 図の薄い星座（GET /api/sky の proposed_datasets） -----------------------------------------


def proposed_datasets(root: Any) -> list[dict]:
    """話に添えた表のうち、取り込み済みで未公開のもの ``[{id, label, session_id, kinds}]``。
    手番の控え（``attachment``）だけを読む — ストアは読まない（``kinds`` は控えたもの）。
    戻した・公開した手番は出さない。"""
    out: list[dict] = []
    seen: set[str] = set()
    for head in chat_sessions.list_sessions(root):
        session = chat_sessions.load_session(root, head["id"])
        for turn in (session or {}).get("turns") or []:
            att = turn.get("attachment") or {}
            dataset_id = att.get("dataset_id")
            if turn.get("state") != "proposed" or not dataset_id or dataset_id in seen:
                continue
            data = registry.load_dataset(root, dataset_id)
            if data is None or (data.get("meta") or {}).get("promoted"):
                continue
            seen.add(dataset_id)
            out.append(
                {
                    "id": dataset_id,
                    "label": att.get("name") or dataset_id,
                    "session_id": head["id"],
                    "kinds": att.get("kinds") or [],
                }
            )
    return out
