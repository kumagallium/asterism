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

#: 書き込みの呼び（流し込みの関数も数える）
_WRITE_CALLS = {
    "sparql_update",
    "post_turtle",
    "post_turtle_bytes",
    "drop_graph",
    "chunked_drop_graph",
    "stream_nt_file_to_oxigraph",
}
#: 外側へ写すグラフを指す名前（AST の名前・属性で見る。コメントや文字列の中身では見ない）
_MIRRORED_NAMES = {
    "SHARED_VOCAB_GRAPH",
    "RELATION_CATALOG_GRAPH",
    "OPERATION_CATALOG_GRAPH",
    "SOURCE_CATALOG_GRAPH",
    "ALIGNMENT_GRAPH",
    "CONTROL_GRAPH_IRI",
    "ontology_graph_iri",
    "meta_graph_iri",
    "moved_graph_iri",
    "crosswalk_graph_iri",
    "versioned_graph_iri",
    "canonical_graph_iri",
    "CATALOG_GRAPH",
    "target_graph",
    "live_graph",
    "ONTOLOGY_GRAPH_BASE",
    "META_GRAPH_BASE",
    "MOVED_GRAPH_BASE",
    "RETIRED_RUN_BASE",
    "new_run_graph",
}
#: 文字列リテラルのグラフ名（これを含む文字列を書き込みの関数が持てば、外側へ写すグラフとみなす）
_MIRRORED_LITERALS = (
    "/graph/ontology/",
    "/graph/meta/",
    "/graph/moved/",
    "/graph/retired-run/",
    "/graph/vocab/",
    "crosswalk/alignment",
)
#: 書き込みを挟む印の ``with``（``async with outer_marks.writing(...)`` など）
_MARK_WITHS = {"marking", "writing", "appending"}

#: 印の関数を通らない書き手（``パス::関数名``）と、通らなくてよい理由。
UNMARKED_ALLOWED: dict[str, str] = {
    "ingest/src/asterism/crosswalk_runtime.py::build_hub": "内側のハブの書き込み。ハブは外側へ写さず、外側で作り直す（札が MIRROR_HUB を触り、札を閉じるとき外側のハブを作り直す）。外側の口（OuterIO）が受けるときは印を置かない",
    "ingest/src/asterism/crosswalk_runtime.py::_inner": "``remove_hub`` の内側のハブの取り壊し（外側のハブは ``detaching`` の中で先に外し、あとで after_write で合わせる）",
    "ingest/src/asterism/substrate.py::mark_graph_promoted": "旗の行（1 回の更新）。写す役が毎回、内側の旗を読み直して比べる。札が版を触った事を覚える",
    "ingest/src/asterism/watcher.py::process_csv": "既定のグラフへの書き込み（target が None の枝）は外側へ写さない。名前つきの枝は writing の中",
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


def _call_name(c: ast.Call) -> str | None:
    f = c.func
    return f.attr if isinstance(f, ast.Attribute) else (f.id if isinstance(f, ast.Name) else None)


def _parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    out: dict[ast.AST, ast.AST] = {}
    for node in ast.walk(tree):
        for ch in ast.iter_child_nodes(node):
            out[ch] = node
    return out


def _names_in(node: ast.AST, aliases: dict[str, str] | None = None) -> set[str]:
    """AST の名前・属性・文字列リテラルから、外側へ写すグラフを指す名前を集める。
    別名 import（``import X as Y``）は元の名前へ戻す。"""
    out: set[str] = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Name):
            out.add((aliases or {}).get(n.id, n.id))
        elif isinstance(n, ast.Attribute):
            out.add(n.attr)
        elif (
            isinstance(n, ast.Constant)
            and isinstance(n.value, str)
            and any(lit in n.value for lit in _MIRRORED_LITERALS)
        ):
            out.add("ontology_graph_iri")  # 文字列で直に書いたグラフ名も外側へ写す物
    return out


def _import_aliases(tree: ast.AST) -> dict[str, str]:
    out: dict[str, str] = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom | ast.Import):
            for a in n.names:
                if a.asname:
                    out[a.asname] = a.name.split(".")[-1]
    return out


def find_unmarked_writers(path: str, text: str) -> list[str]:
    """``path::関数名`` のうち、外側へ写すグラフへ書く呼びが、印の ``with`` の中に無い物。

    書き込みの呼び 1 つずつを見る（関数の単位ではない）。呼びが ``marking``／``writing``／
    ``appending`` の ``with`` の中に在れば通る（``write_update`` は呼び自体が印つき）。"""
    if any(path.endswith(s) for s in _SKIP_FILES) or "/records" in path or "record_" in path:
        return []
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    parents = _parents(tree)
    aliases = _import_aliases(tree)
    out: list[str] = []
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        if not (_names_in(fn, aliases) & _MIRRORED_NAMES):
            continue
        for c in ast.walk(fn):
            if not (isinstance(c, ast.Call) and _call_name(c) in _WRITE_CALLS):
                continue
            # この呼びの持ち主の関数が fn か（入れ子の関数の呼びはその関数の物）
            owner: ast.AST | None = parents.get(c)
            while owner is not None and not isinstance(
                owner, ast.FunctionDef | ast.AsyncFunctionDef
            ):
                owner = parents.get(owner)
            if owner is not fn:
                continue
            marked = False
            anc: ast.AST | None = parents.get(c)
            while anc is not None and anc is not fn:
                if isinstance(anc, ast.With | ast.AsyncWith):
                    for item in anc.items:
                        e = item.context_expr
                        if isinstance(e, ast.Call) and _call_name(e) in _MARK_WITHS:
                            marked = True
                anc = parents.get(anc)
            if not marked:
                out.append(f"{path}::{fn.name}")
                break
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
        "    async with outer_marks.writing(client, SHARED_VOCAB_GRAPH):\n"
        "        await client.sparql_update('x')\n"
    )
    assert find_unmarked_writers("ingest/src/asterism/fine.py", ok) == []
    # (a) 流し込みの関数も書き込み (b) コメントの言葉では印を通った事にならない
    # (c) 関数の中に印の with が在っても、その外の書き込みは通らない
    stream = (
        "async def s(client, nt):\n"
        "    await substrate.stream_nt_file_to_oxigraph(nt, client, moved_graph_iri('a'))\n"
    )
    assert find_unmarked_writers("ingest/src/asterism/s.py", stream) == [
        "ingest/src/asterism/s.py::s"
    ]
    comment = (
        "async def c(client):\n"
        "    # outer_marks.writing(client) を通す\n"
        "    await client.sparql_update('x', SHARED_VOCAB_GRAPH)\n"
    )
    assert find_unmarked_writers("ingest/src/asterism/c.py", comment) == [
        "ingest/src/asterism/c.py::c"
    ]
    partial = (
        "async def p(client):\n"
        "    async with outer_marks.writing(client, SHARED_VOCAB_GRAPH):\n"
        "        await client.sparql_update('inside')\n"
        "    await client.sparql_update('outside')\n"
    )
    assert find_unmarked_writers("ingest/src/asterism/p.py", partial) == [
        "ingest/src/asterism/p.py::p"
    ]
    # 別名 import・定数名・文字列リテラルのグラフ名も外側へ写すグラフとみなす
    alias = (
        "from asterism.substrate import SHARED_VOCAB_GRAPH as SV\n"
        "async def a(client):\n"
        "    await client.sparql_update(f'INSERT DATA {{ GRAPH <{SV}> {{ <a> <b> <c> }} }}')\n"
    )
    assert find_unmarked_writers("ingest/src/asterism/a.py", alias) == [
        "ingest/src/asterism/a.py::a"
    ]
    base = (
        "async def b(client):\n"
        "    await client.sparql_update(f'DROP GRAPH <{ONTOLOGY_GRAPH_BASE}x>')\n"
    )
    assert find_unmarked_writers("ingest/src/asterism/b.py", base) == [
        "ingest/src/asterism/b.py::b"
    ]
    lit = (
        "async def l(client):\n"
        "    await client.sparql_update('DROP GRAPH <https://x/graph/meta/ds>')\n"
    )
    assert find_unmarked_writers("ingest/src/asterism/l.py", lit) == ["ingest/src/asterism/l.py::l"]


# ---------------------------------------------------------------------------
# C. 消えた ID の控え: 回のグラフ・内側だけの索引のグラフへ書く関数（契約 §7.2）
#    回のグラフは上の B（``RETIRED_RUN_BASE``・``new_run_graph``・``/graph/retired-run/``）が見る。
#    索引のグラフは外側へ写さないので印は要らないが、書くのは ``retired_ids.py`` だけ。
#    写す役（``outer_mirror.py``）は、内側へ書く口を持たない（書き手は api が注入する）。

_INDEX_NAMES = {"INDEX_GRAPH"}
_INDEX_LITERALS = ("retired-index",)
RETIRED_WRITER_FILES = ("ingest/src/asterism/retired_ids.py",)


def find_index_writers(path: str, text: str) -> list[str]:
    """索引のグラフを指して書き込みの呼びを持つ関数（``パス::関数名``）。"""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    aliases = _import_aliases(tree)
    out: list[str] = []
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        names = _names_in(fn, aliases)
        has_lit = any(
            isinstance(n, ast.Constant) and isinstance(n.value, str) and any(lit in n.value for lit in _INDEX_LITERALS)
            for n in ast.walk(fn)
        )
        if not (names & _INDEX_NAMES or has_lit):
            continue
        if any(isinstance(c, ast.Call) and _call_name(c) in _WRITE_CALLS for c in ast.walk(fn)):
            out.append(f"{path}::{fn.name}")
    return out


def test_the_retired_index_graph_is_written_only_by_retired_ids() -> None:
    found: list[str] = []
    for path, text in _read_sources().items():
        if path.endswith("/test_outer_writers.py"):
            continue
        found += find_index_writers(path, text)
    stray = sorted(f for f in found if not f.startswith(RETIRED_WRITER_FILES))
    assert stray == [], f"索引のグラフへ書く関数は retired_ids.py に置く: {stray}"
    assert found, "索引の書き手が見つからない（検査が空振りしている）"


def test_a_new_index_writer_is_caught() -> None:
    src = (
        "async def sneaky(client):\n"
        "    await client.sparql_update(f'INSERT DATA {{ GRAPH <{retired_ids.INDEX_GRAPH}> {{ <a> <b> <c> }} }}')\n"
    )
    assert find_index_writers("ingest/src/asterism/sneaky.py", src) == [
        "ingest/src/asterism/sneaky.py::sneaky"
    ]
    lit = (
        "async def lit(client):\n"
        "    await client.sparql_update('DROP GRAPH <https://x/graph/retired-index>')\n"
    )
    assert find_index_writers("ingest/src/asterism/lit.py", lit) == ["ingest/src/asterism/lit.py::lit"]
    read_only = (
        "async def r(client):\n"
        "    return await client.sparql_select(f'SELECT * WHERE {{ GRAPH <{INDEX_GRAPH}> {{ ?s ?p ?o }} }}')\n"
    )
    assert find_index_writers("ingest/src/asterism/r.py", read_only) == []


def test_the_mirror_has_no_inner_write_door() -> None:
    """写す役は、内側へ書く口を持たない（回の内側への書き込みは、api が注入する書き手を通る）。"""
    text = (ROOT / "ingest/src/asterism/outer_mirror.py").read_text(encoding="utf-8")
    tree = ast.parse(text)
    bad: list[str] = []
    for c in ast.walk(tree):
        if (
            isinstance(c, ast.Call)
            and isinstance(c.func, ast.Attribute)
            and c.func.attr in _WRITE_CALLS
            and isinstance(c.func.value, ast.Attribute)
            and c.func.value.attr == "inner"
        ):
            bad.append(f"line {c.lineno}")
    assert bad == [], f"写す役が内側へ書いている: {bad}"
