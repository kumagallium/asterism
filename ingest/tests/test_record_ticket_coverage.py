"""確定の置き場へ書く関数は、記録の札を引数に持つ（製品のコードを AST で走査して固定する）。

手で並べた一覧は、新しい書き手が増えても気づけない。ここでは、製品のコードの全関数を見て、
4 つの置き場のグラフの定数（``ALIGNMENT_GRAPH``・``SHARED_VOCAB_GRAPH``・``CATALOG_GRAPH``・
``CONTROL_GRAPH_IRI``）を参照し、``sparql_update`` を呼ぶ関数は ``ticket`` を引数に持つことを求める。
持たない物は、理由つきの許可リストに載せる（載せ忘れ・載せたまま不要になった物も落ちる）。
"""

# ruff: noqa: RUF001, E501
from __future__ import annotations

import ast
from pathlib import Path

STORE_GRAPH_NAMES = frozenset(
    {"ALIGNMENT_GRAPH", "SHARED_VOCAB_GRAPH", "CATALOG_GRAPH", "CONTROL_GRAPH_IRI"}
)
PRODUCT_DIRS = ("ingest/src", "api/src", "mcp/src", "step0/src", "demo-agent", "scripts")

#: 札を持たない書き手の許可リスト。キーは ``(ファイル, 関数名)``、値は理由。
ALLOWED_WITHOUT_TICKET: dict[tuple[str, str], str] = {
    (
        "ingest/src/asterism/relation_store.py",
        "_write",
    ): "札を持つ関係の書き手（add・update・retire）の内側の部品。外からは呼ばない",
    (
        "ingest/src/asterism/relation_store.py",
        "_delete_relation_locked",
    ): "札を持つ ``delete_relation`` の内側の部品（錠の中）。外からは呼ばない",
    (
        "ingest/src/asterism/operation_store.py",
        "seed_builtin",
    ): "``CATALOG_GRAPH`` は操作の目録（関係の目録ではない）。置かれているかの置き場でない",
    (
        "ingest/src/asterism/source_store.py",
        "replace",
    ): "``CATALOG_GRAPH`` は取り込み元の目録（関係の目録ではない）。置かれているかの置き場でない",
    (
        "ingest/src/asterism/substrate.py",
        "_set_control_iri",
    ): "札を持つ低い関数の内側の部品。外からは呼ばない",
    (
        "ingest/src/asterism/substrate.py",
        "_clear_control_predicate",
    ): "札を持つ低い関数の内側の部品。外からは呼ばない",
    (
        "ingest/src/asterism/substrate.py",
        "mark_pending_drop",
    ): "掃除の待ち行列の印（版の事実ではない。置かれているかは変わらない）",
    (
        "ingest/src/asterism/crosswalk_runtime.py",
        "remove_hub",
    ): "ハブのグラフと旗の取り壊し。ハブは線でも版でもなく、置かれているかの写しに載らない",
    (
        "ingest/src/asterism/crosswalk_runtime.py",
        "_inner",
    ): "``remove_hub`` の内側の取り壊し（同上）",
    (
        "ingest/src/asterism/outer_mirror.py",
        "_flip_control",
    ): "外側の旗の切り替え。外側へ書くのは写す役だけ。内側の物は何も書かない（置かれているかの写しに載らない）",
    (
        "ingest/src/asterism/outer_mirror.py",
        "_drop_unwanted_hubs",
    ): "外側のハブの取り壊し（外側だけの派生）。置かれているかの写しに載らない",
    (
        "ingest/src/asterism/outer_mirror.py",
        "withdraw_dataset",
    ): "外側の旗を外す（外す向きの先行）。内側の旗は札を持つ低い関数が変える",
    (
        "ingest/src/asterism/outer_mirror.py",
        "_retire_begin",
    ): "取り下げ・削除の外側の旗を外す（①〜④。消えた ID の控えを添える）。外側へ書くのは写す役だけ。内側の旗は札を持つ低い関数が変える",
}


def _writers(source: str) -> list[tuple[str, bool]]:
    """``(関数名, ticket を引数に持つか)``。置き場の定数を参照し ``sparql_update`` を呼ぶ関数。"""
    out: list[tuple[str, bool]] = []
    for fn in ast.walk(ast.parse(source)):
        if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        refs_store = False
        updates = False
        for n in ast.walk(fn):
            if (isinstance(n, ast.Name) and n.id in STORE_GRAPH_NAMES) or (
                isinstance(n, ast.Attribute) and n.attr in STORE_GRAPH_NAMES
            ):
                refs_store = True
            elif (
                isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute)
                and n.func.attr in ("sparql_update", "write_update")  # 印の関数経由も書き込み
            ):
                updates = True
        if refs_store and updates:
            args = {a.arg for a in [*fn.args.args, *fn.args.kwonlyargs, *fn.args.posonlyargs]}
            out.append((fn.name, "ticket" in args))
    return out


def _scan(root: Path) -> list[tuple[str, str, bool]]:
    found: list[tuple[str, str, bool]] = []
    for base in PRODUCT_DIRS:
        d = root / base
        if not d.exists():
            continue
        for path in sorted(d.rglob("*.py")):
            rel = str(path.relative_to(root))
            for name, has_ticket in _writers(path.read_text(encoding="utf-8")):
                found.append((rel, name, has_ticket))
    return found


def test_every_writer_to_a_store_graph_takes_a_ticket_or_is_allowed_with_a_reason() -> None:
    root = Path(__file__).resolve().parents[2]
    found = _scan(root)
    assert found, "走査が何も見つけていない（走査の条件が壊れている）"
    missing = [(f, n) for f, n, ok in found if not ok and (f, n) not in ALLOWED_WITHOUT_TICKET]
    assert missing == [], f"札を引数に持たない書き手（許可リストにも無い）: {missing}"
    no_ticket = {(f, n) for f, n, ok in found if not ok}
    stale = sorted(set(ALLOWED_WITHOUT_TICKET) - no_ticket)
    assert stale == [], f"許可リストに載っているが、もう該当しない物: {stale}"
    assert all(ALLOWED_WITHOUT_TICKET.values())  # 理由は空にしない


def test_the_scan_catches_a_writer_without_a_ticket(tmp_path: Path) -> None:
    src = (
        "from asterism.crosswalk_runtime import ALIGNMENT_GRAPH\n"
        "async def sneaky(client, a):\n"
        "    await client.sparql_update(f'INSERT DATA {{ GRAPH <{ALIGNMENT_GRAPH}> {{ <{a}> a <x> }} }}')\n"
        "async def polite(client, a, *, ticket):\n"
        "    await client.sparql_update(f'INSERT DATA {{ GRAPH <{ALIGNMENT_GRAPH}> {{ <{a}> a <x> }} }}')\n"
        "async def reader(client):\n"
        "    return await client.sparql_select(f'SELECT * WHERE {{ GRAPH <{ALIGNMENT_GRAPH}> {{ ?s ?p ?o }} }}')\n"
    )
    assert sorted(_writers(src)) == [("polite", True), ("sneaky", False)]
