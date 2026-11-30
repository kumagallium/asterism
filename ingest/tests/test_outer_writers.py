# ruff: noqa: E501, RUF001
"""外側へ書く物・外側へ写すグラフへ書く物の取り込みの検査。

* 外側へ書けるのは、写す役（``outer_mirror``）と、理由つきの許可リストに載せた物だけ
* 外側へ写すグラフへ書く関数は、印の関数（``outer_marks``）を通る。通らない物は理由つきの許可リスト

どちらも、ソースを AST で走査する。わざと足して落ちることを、作ったソース片で確かめる。
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCAN_DIRS = ("ingest/src", "api/src", "mcp/src", "scripts", "step0")

# ---------------------------------------------------------------------------
# A. 外側へ書く口を使えるモジュール

#: 外側へ書く口（``OuterStoreWriter``・``OuterIO``）に触れてよいモジュール。理由つき。
OUTER_WRITE_ALLOWED: dict[str, str] = {
    "ingest/src/asterism/store_copy.py": "外側へ書くクライアントの定義",
    "ingest/src/asterism/outer_mirror.py": "写す役（外側へ書く唯一の役）",
    "api/src/asterism_api/main.py": "起動で外側のクライアントを作り、写す役へ渡す（自分では書かない）",
    "api/src/asterism_api/outer_cli.py": "道具 asterism-outer（check・sync・rebuild）。写す役 OuterMirror を作って渡すだけで、自分では書かない",
    "ingest/src/asterism/store_role.py": "印の確かめ（外側の印を書く）。取り違えの検査の部品",
    "ingest/src/asterism/store_outer.py": "docstring の言及だけ",
    "ingest/src/asterism/store_inner.py": "docstring の言及だけ",
    "mcp/src/asterism_mcp/agent_cli.py": "持ち帰りの束の手元のストアの読み込み（``load_facts``）。束は外側のストアとして扱う（契約 §8.6 D5）",
}
_OUTER_NAMES = re.compile(r"\b(OuterStoreWriter|OuterIO)\b")


def find_outer_write_users(files: dict[str, str]) -> list[str]:
    return sorted(
        p for p, text in files.items() if _OUTER_NAMES.search(text) and p not in OUTER_WRITE_ALLOWED
    )


def _read_sources() -> dict[str, str]:
    out: dict[str, str] = {}
    for d in SCAN_DIRS:
        base = ROOT / d
        if not base.exists():
            continue
        for f in base.rglob("*.py"):
            if ".venv" in f.parts or "node_modules" in f.parts:
                continue
            out[str(f.relative_to(ROOT))] = f.read_text(errors="ignore")
    return out


def test_only_the_mirror_writes_to_the_outer_store() -> None:
    assert find_outer_write_users(_read_sources()) == []


def test_a_new_outer_writer_user_is_caught() -> None:
    files = {"ingest/src/asterism/sneaky.py": "from asterism.store_copy import OuterStoreWriter\n"}
    assert find_outer_write_users(files) == ["ingest/src/asterism/sneaky.py"]


# ---------------------------------------------------------------------------
# B. 外側へ写すグラフへ書く関数は、印の関数を通る

_WRITE_CALLS = {
    "sparql_update",
    "post_turtle",
    "post_turtle_bytes",
    "drop_graph",
    "chunked_drop_graph",
}
_MIRRORED = re.compile(
    r"SHARED_VOCAB_GRAPH|RELATION_CATALOG_GRAPH|OPERATION_CATALOG_GRAPH|SOURCE_CATALOG_GRAPH"
    r"|ALIGNMENT_GRAPH|CONTROL_GRAPH_IRI|ontology_graph_iri|meta_graph_iri|moved_graph_iri"
    r"|crosswalk_graph_iri|versioned_graph_iri|canonical_graph_iri|CATALOG_GRAPH|target_graph"
)
_MARK_FUNCS = ("outer_marks", "mark_writing", "mark_settled", "write_update")

#: 印の関数を通らない書き手（``パス::関数名``）と、通らなくてよい理由。
UNMARKED_ALLOWED: dict[str, str] = {
    "ingest/src/asterism/substrate.py::_set_control_literal": "旗の行。写す役が毎回、内側の旗を読み直して比べる（印に依らない）。札が触った種類を覚え、札を閉じるときに合わせる",
    "ingest/src/asterism/substrate.py::_set_control_iri": "同上（旗の行）",
    "ingest/src/asterism/substrate.py::_clear_control_predicate": "同上（旗の行）",
    "ingest/src/asterism/substrate.py::mark_pending_drop": "掃除待ちの行。外側へ持ち込まない行",
    "ingest/src/asterism/substrate.py::retract_canonical": "旗の行。取り下げは外側が先（``withdraw_dataset``）で、札が版を触った事を覚える",
    "ingest/src/asterism/substrate.py::tombstone_deleted": "同上（墓標の旗）",
    "api/src/asterism_api/demo_sample.py::_swap_data": "新しい版（公開の前）への書き込み。公開（旗）で外側へ写す",
    "api/src/asterism_api/exchange.py::import_snapshot": "新しい版（公開の前）への書き込み。公開（旗）で外側へ写す",
    "scripts/validate_memory_bounded_promote.py::main": "開発の検証スクリプト。使い捨ての内側のストアへ書き、外側を持たない",
    "scripts/verify_document_ontology_mvp.py::main": "開発の検証スクリプト。使い捨ての内側のストアへ書き、外側を持たない",
}
_SKIP_FILES = (
    "outer_mirror.py",  # 外側へ書く役（上の A で別に守る）
    "store_inner.py",
    "store_copy.py",
    "store_role.py",
    "oxigraph_client.py",
)


def _functions(tree: ast.AST) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    return [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)]


def find_unmarked_writers(path: str, text: str) -> list[str]:
    """``path::関数名`` のうち、外側へ写すグラフへ書くのに印の関数を通らない物。"""
    if any(path.endswith(s) for s in _SKIP_FILES) or "/records" in path or "record_" in path:
        return []
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    lines = text.splitlines()
    out: list[str] = []
    for fn in _functions(tree):
        own = [
            c
            for c in ast.walk(fn)
            if isinstance(c, ast.Call)
            and (getattr(c.func, "attr", None) or getattr(c.func, "id", None)) in _WRITE_CALLS
        ]
        if not own:
            continue
        # 入れ子の関数の中の呼びは、その関数の物
        nested = [n for n in _functions(fn) if n is not fn]
        own = [c for c in own if not any(c in list(ast.walk(n)) for n in nested)]
        if not own:
            continue
        body = "\n".join(lines[fn.lineno - 1 : fn.end_lineno])
        if not _MIRRORED.search(body):
            continue
        if any(m in body for m in _MARK_FUNCS):
            continue
        out.append(f"{path}::{fn.name}")
    return out


def test_every_writer_of_mirrored_graphs_goes_through_the_marks() -> None:
    found: list[str] = []
    for path, text in _read_sources().items():
        found += find_unmarked_writers(path, text)
    unknown = sorted(f for f in found if f not in UNMARKED_ALLOWED)
    assert unknown == [], (
        f"印の関数を通らない書き手（理由つきで許可リストへ、または印を通す）: {unknown}"
    )


def test_allowlist_has_no_stale_entries() -> None:
    found: set[str] = set()
    for path, text in _read_sources().items():
        found.update(find_unmarked_writers(path, text))
    stale = sorted(k for k in UNMARKED_ALLOWED if k not in found)
    assert stale == [], f"もう要らない許可: {stale}"


def test_a_new_unmarked_writer_is_caught() -> None:
    src = (
        "async def sneaky(client):\n"
        "    await client.sparql_update(f'INSERT DATA {{ GRAPH <{SHARED_VOCAB_GRAPH}> {{ <a> <b> <c> }} }}')\n"
    )
    assert find_unmarked_writers("ingest/src/asterism/sneaky.py", src) == [
        "ingest/src/asterism/sneaky.py::sneaky"
    ]
    ok = (
        "async def fine(client):\n"
        "    await outer_marks.write_update(client, 'x', [SHARED_VOCAB_GRAPH])\n"
        "    await client.sparql_update('x')  # SHARED_VOCAB_GRAPH\n"
    )
    assert find_unmarked_writers("ingest/src/asterism/fine.py", ok) == []
