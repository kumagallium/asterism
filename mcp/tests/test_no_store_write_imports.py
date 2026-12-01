"""``asterism_mcp``（外側の部品）が、内側・写す役のクライアントを import しない検査。

ADR ``docs/architecture/proposal-confirmation-model.md`` §3。外側の部品が受け取れるのは
読むだけの型（``asterism.store_outer``）だけにする。内側のクライアント（``asterism.store_inner``）と
外側へ書くクライアント（``asterism.store_copy``）は、ここから取り込めない。

今は自明に通る検査（実際の抜け道＝``asterism_mcp`` が ``OxigraphClient`` を直接作る所は、
まだ塞がない）。
検査の関数そのものも、わざと足した import で落ちることを確かめる。

拾う形: ``import asterism.store_inner [as x]``・``from asterism.store_inner import …``・
``from asterism import store_inner``、および**文字列の定数**に ``asterism.store_inner``／
``asterism.store_copy``（とその下位）が現れること（``importlib.import_module("…")``・
``__import__("…")`` を含む）。
拾えない形: 文字列を連結して組み立てた名前・``getattr`` で引いた名前・``asterism`` を別名で
import してから属性で辿る形（``import asterism as a; a.store_inner``）。これらは検査では防げない
（レビューで見る）。
"""

from __future__ import annotations

import ast
from pathlib import Path

import asterism_mcp

FORBIDDEN = ("asterism.store_inner", "asterism.store_copy", "asterism.oxigraph_client")


def forbidden_imports(source: str) -> list[str]:
    """``source`` が import している、禁じられたモジュール（``import`` と ``from`` の両方）。"""
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in FORBIDDEN:
                    found.append(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module in FORBIDDEN:
                found.append(node.module)
            elif node.module == "asterism":
                for alias in node.names:
                    full = f"asterism.{alias.name}"
                    if full in FORBIDDEN:
                        found.append(full)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            value = node.value.strip()
            if any(value == f or value.startswith(f + ".") for f in FORBIDDEN):
                found.append(value)
    return found


def test_checker_catches_every_spelling() -> None:
    assert forbidden_imports("import asterism.store_inner") == ["asterism.store_inner"]
    assert forbidden_imports("import asterism.store_copy as c") == ["asterism.store_copy"]
    assert forbidden_imports("from asterism.store_inner import InnerStore") == [
        "asterism.store_inner"
    ]
    assert forbidden_imports("from asterism import store_copy") == ["asterism.store_copy"]
    # 関数の中の遅れた import も拾う
    assert forbidden_imports("def f():\n    from asterism.store_copy import OuterStoreWriter") == [
        "asterism.store_copy"
    ]
    assert forbidden_imports("from asterism.store_outer import OuterStore\nimport asterism") == []
    # importlib・__import__ ・文字列の定数
    code = 'import importlib\nimportlib.import_module("asterism.store_inner")'
    assert forbidden_imports(code) == ["asterism.store_inner"]
    assert forbidden_imports('__import__("asterism.store_copy")') == ["asterism.store_copy"]
    assert forbidden_imports('NAME = "asterism.store_copy.OuterStoreWriter"') == [
        "asterism.store_copy.OuterStoreWriter"
    ]
    assert forbidden_imports('import asterism.store_inner as x') == ["asterism.store_inner"]


def test_asterism_mcp_does_not_import_the_inner_or_writer_clients() -> None:
    root = Path(asterism_mcp.__file__).parent
    files = sorted(root.rglob("*.py"))
    assert files, "asterism_mcp の下に .py が見つからない"
    offenders = {
        str(p.relative_to(root)): bad
        for p in files
        if (bad := forbidden_imports(p.read_text(encoding="utf-8")))
    }
    assert offenders == {}
