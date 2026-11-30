# ruff: noqa: E501, RUF001
# RUF001: 利用者に見せる日本語の文言（全角括弧）。
"""操作の目録 — 外の MCP を呼ぶ道を、行として書く（O0・ADR ``operation-catalog.md``）。

設計 = AI for Science 側 ``design.md`` §24.5。関係の目録（:mod:`asterism.relation_catalog`）と
同じ作り: コードの目録（ここ）→ ストアの正本（:mod:`asterism.operation_store`）→ 読む口
（``GET /api/operations``・MCP ``list_operations``）。

**行は説明用で、実行の根拠にしない。** 今の呼び口（api の ``mcp_client_routes``・
``source_push``・``knowledge_copy``）はこの目録を読まない。行が今のコードとずれたら、api の
同期テスト（``test_operation_catalog_sync.py``）が落ちる。

1 行の欄:

==================  ========================================================================
欄                  中身
==================  ========================================================================
``name``            行の名前（``source_list`` …）
``label``           表示名（ja・en）
``sentence``        人が読める 1 文（ja・en）。〈 〉は種類
``direction``       ``read``（読む）／``write``（書く）
``target_server``   相手のサーバを役で指す: ``source``（登録して有効にした取り込み元のどれか。
                    家も含む）／``home``（家だけ）
``target_role``     相手の道具を役で指す（設定 ``sourceProvider`` の欄名）
``input_kinds``     入力の種類（:data:`KINDS` の名前）
``output_kinds``    出力の種類（同上）
``args``            引数の写像: 相手の引数の名前 ← 種類。``required`` は Asterism が必ず渡すか
                    （相手にとって必須か、ではない）。``fixed`` は固定の値（JSON の書き方の
                    文字列。``"true"`` は真偽値の真）、``screen`` は画面の口（``/call``）から
                    渡せるか
``returns``         返りの写像: 返りの欄（``path``）→ 種類。``required`` は無いと失敗にする欄
``callers``         今の呼び手（複数ありうる）: ``screen``（画面の口 ``/call``）／``attach``（📎 の
                    取り込み）／``copy``（知識の束を写す口）／``import``（知識の束を入れる口）／
                    ``after_confirm``（✓ の後の送り）
``approval``        ``each_time``（人の操作を受けて呼ぶ。1 回の操作で複数件を呼ぶことがある）／
                    ``pass``（設定で通してあり、人の操作なしに機械が呼ぶ）
``undo``            ``not_needed``（読むだけ）／``none``（Asterism からは取り消せない）／``tool``
==================  ========================================================================

サーバ名・道具名（Graphium の ``list_media`` など）はここに書かない。設定が決める物で、
目録は役で指す（役 → 道具名は、取り込み元の目録が出す）。

葉のモジュール（ほかの ``asterism`` モジュールを import しない）。値は JSON の形の dict で持つ
（ストアへの写しの規則が、欄の型だけで決まるように）。
"""

from __future__ import annotations

import copy
from typing import Any

DIRECTIONS = ("read", "write")
TARGET_SERVERS = ("source", "home")
CALLERS = ("screen", "attach", "copy", "import", "after_confirm")
APPROVALS = ("each_time", "pass")
UNDOS = ("not_needed", "none", "tool")


def _kind(name: str, ja: str, en: str) -> dict[str, Any]:
    return {"name": name, "label": {"ja": ja, "en": en}, "builtin": True}


#: 入力・出力の種類（短い名前＋表示名）。オントロジーの IRI にはまだ結んでいない（ADR の穴）。
KINDS: tuple[dict[str, Any], ...] = (
    _kind("file_query", "ファイルの絞り込み", "File filter"),
    _kind("file_list", "ファイルの一覧", "File list"),
    _kind("file_ref", "ファイルの控え", "File reference"),
    _kind("file", "ファイル", "File"),
    _kind("knowledge_bundle", "知識の束", "Knowledge bundle"),
    _kind("table_original", "表の原本", "Original table file"),
    _kind("home_ref", "家での控え", "Reference in the home"),
)


def _arg(
    name: str,
    kind: str,
    ja: str,
    en: str,
    *,
    required: bool = False,
    fixed: str | None = None,
    screen: bool = False,
) -> dict[str, Any]:
    return {
        "name": name,
        "kind": kind,
        "required": required,
        "fixed": fixed,
        "screen": screen,
        "note": {"ja": ja, "en": en},
    }


def _ret(path: str, kind: str, ja: str, en: str, *, required: bool = False) -> dict[str, Any]:
    return {"path": path, "kind": kind, "required": required, "note": {"ja": ja, "en": en}}


OPERATIONS: tuple[dict[str, Any], ...] = (
    {
        "name": "source_list",
        "label": {"ja": "取り込み元のファイルを一覧する", "en": "List the files of a source"},
        "sentence": {
            "ja": "〈取り込み元〉から〈ファイルの一覧〉を読む",
            "en": "Read the <file list> of a <source>",
        },
        "direction": "read",
        "target_server": "source",
        "target_role": "list",
        "input_kinds": ["file_query"],
        "output_kinds": ["file_list"],
        "args": [
            _arg("exts", "file_query", "拡張子（ドット付き・小文字）の配列", "File extensions (dotted, lowercase)", screen=True),
            _arg("folder", "file_query", "フォルダで絞る", "Narrow to a folder", screen=True),
            _arg("limit", "file_query", "件数の上限", "Maximum number of rows", screen=True),
        ],
        "returns": [
            _ret("items[].id", "file_ref", "相手での id。無い行は飛ばす", "The id over there; rows without it are skipped", required=True),
            _ret("items[].name", "file_ref", "ファイル名。無い行は飛ばす", "File name; rows without it are skipped", required=True),
            _ret("items[].mimeType", "file_ref", "無ければ application/octet-stream", "Defaults to application/octet-stream"),
            _ret("items[].size", "file_ref", "バイト数", "Size in bytes"),
            _ret("items[].uploadedAt", "file_ref", "上げた時刻", "Upload time"),
            _ret("items[].folder", "file_ref", "フォルダ", "Folder"),
        ],
        "callers": ["screen"],
        "approval": "each_time",
        "undo": "not_needed",
        "builtin": True,
    },
    {
        "name": "source_get",
        "label": {"ja": "取り込み元のファイルを 1 件取る", "en": "Get one file from a source"},
        "sentence": {
            "ja": "〈取り込み元〉から〈ファイル〉を 1 件読む",
            "en": "Read one <file> from a <source>",
        },
        "direction": "read",
        "target_server": "source",
        "target_role": "get",
        "input_kinds": ["file_ref"],
        "output_kinds": ["file"],
        "args": [
            _arg("id", "file_ref", "一覧で得た id", "The id from the list", required=True, screen=True),
            _arg("inline", "file_ref", "本文を返事に入れる", "Return the bytes inline", fixed="true", screen=True),
        ],
        "returns": [
            _ret("id", "file", "相手での id", "The id over there", required=True),
            _ret("name", "file", "ファイル名", "File name", required=True),
            _ret("mimeType", "file", "無ければ application/octet-stream", "Defaults to application/octet-stream"),
            _ret("size", "file", "バイト数（上限 32 MiB）", "Size in bytes (32 MiB at most)"),
            _ret("bytes_base64", "file", "本文（base64）", "The bytes (base64)", required=True),
        ],
        "callers": ["screen", "attach"],
        "approval": "each_time",
        "undo": "not_needed",
        "builtin": True,
    },
    {
        "name": "source_knowledge",
        "label": {"ja": "取り込み元の知識の束を読む", "en": "Read the knowledge bundle of a source"},
        "sentence": {
            "ja": "〈取り込み元〉から〈知識の束〉を読む",
            "en": "Read the <knowledge bundle> of a <source>",
        },
        "direction": "read",
        "target_server": "source",
        "target_role": "knowledge",
        "input_kinds": [],
        "output_kinds": ["knowledge_bundle"],
        "args": [],
        "returns": [
            _ret("$", "knowledge_bundle", "返り全体が束（知見・トピック・資料・語の候補）", "The whole result is the bundle", required=True),
        ],
        "callers": ["copy", "import"],
        "approval": "each_time",
        "undo": "not_needed",
        "builtin": True,
    },
    {
        "name": "source_add",
        "label": {"ja": "表の原本を家へ送る", "en": "Send an original table file to the home"},
        "sentence": {
            "ja": "〈家〉に〈表の原本〉を足す",
            "en": "Add an <original table file> to the <home>",
        },
        "direction": "write",
        "target_server": "home",
        "target_role": "add",
        "input_kinds": ["table_original"],
        "output_kinds": ["home_ref"],
        "args": [
            _arg("bytes_base64", "table_original", "本文（base64）", "The bytes (base64)", required=True),
            _arg("name", "table_original", "ファイル名", "File name", required=True),
            _arg("mimeType", "table_original", "ファイル名から決める", "Guessed from the file name", required=True),
        ],
        "returns": [
            _ret("id", "home_ref", "家での id。データセットの出所に書き戻す", "The id in the home; written back to the dataset's origins", required=True),
            _ret("duplicate", "home_ref", "同じ中身が既に在った（合流）", "The same content already existed"),
        ],
        "callers": ["after_confirm"],
        "approval": "pass",
        "undo": "none",
        "builtin": True,
    },
)


def catalog_to_json() -> dict[str, Any]:
    """目録の JSON ``{"operations": [...], "kinds": [...]}``（種まきと読む口の正）。"""
    return {"operations": copy.deepcopy(list(OPERATIONS)), "kinds": copy.deepcopy(list(KINDS))}


def operation(name: str) -> dict[str, Any] | None:
    return next((copy.deepcopy(o) for o in OPERATIONS if o["name"] == name), None)


def roles() -> dict[str, str]:
    """役 → 行の名前。"""
    return {o["target_role"]: o["name"] for o in OPERATIONS}
