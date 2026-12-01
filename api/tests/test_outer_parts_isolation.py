# ruff: noqa: E501, RUF001
"""外側の部品は外側の型だけを受ける（取り込みの検査・契約 §2.1・§8.2・ADR §14）。

3 つの検査（どれも、ソースを AST で走査する。わざと足して落ちることを作ったソース片で確かめる）:

1. 外側の部品のモジュールは、内側のクライアント（``asterism.store_inner``）・外側へ書くクライアント
   （``asterism.store_copy``）・生のクライアント（``asterism.oxigraph_client``）を import しない
2. 外側の読み手（``OuterStore``）を作ってよいのは、決まったモジュールだけ（内側の部品は作らない）
3. ``demo-agent``（プロセスごと内側）は ``asterism_mcp``（外側の部品）を import しない

拾う形: ``import x``・``from x import …``・``from asterism import store_inner``・文字列の定数に
``asterism.store_inner`` 等が現れること（``importlib.import_module("…")``・``__import__`` を含む）。
拾えない形: 文字列を連結して組み立てた名前・``getattr``（レビューで見る）。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

#: 外側の部品（外側のストアだけを読む）のモジュール
OUTER_PARTS: list[str] = [
    "mcp/src/asterism_mcp",  # パッケージごと
    "ingest/src/asterism/agent_bundle.py",
    "ingest/src/asterism/catalog.py",
    "ingest/src/asterism/evidence.py",
    "ingest/src/asterism/knowledge.py",
    "ingest/src/asterism/answer_tools.py",
    "api/src/asterism_api/outer_door.py",
    "api/src/asterism_api/outer_routes.py",
    "api/src/asterism_api/describe.py",
    "api/src/asterism_api/togomcp_sync.py",
    "api/src/asterism_api/export_routes.py",
]
#: 外側の部品が import してはならない物（内側・外側へ書く・生のクライアント）
FORBIDDEN_FOR_OUTER = (
    "asterism.store_inner",
    "asterism.store_copy",
    "asterism.oxigraph_client",
)

#: 外側の読み手 ``OuterStore`` を作ってよいモジュール（理由つき）。内側の部品は作らない
OUTER_STORE_BUILDERS: dict[str, str] = {
    "ingest/src/asterism/store_outer.py": "型の定義",
    "ingest/src/asterism/outer_mirror.py": "写す役（外側の姿を直に読む）",
    "api/src/asterism_api/main.py": "起動で写す役へ渡す読み手（外側の姿を直に読む）",
    "api/src/asterism_api/outer_cli.py": "道具 asterism-outer（写す役へ渡す）",
    "api/src/asterism_api/outer_routes.py": "戸口と同じ読み手（/describe・/api/sparql・アプリ内 /mcp・束）",
    "mcp/src/asterism_mcp/server.py": "単体の MCP の読み手（戸口越し・束の手元のストア）",
}
_OUTER_STORE_CTORS = {"wrap", "open", "via_door", "over", "raw"}

#: ``demo-agent`` が import してはならない物
FORBIDDEN_FOR_DEMO_AGENT = ("asterism_mcp",)


def _matches(name: str, forbidden: tuple[str, ...]) -> str | None:
    for f in forbidden:
        if name == f or name.startswith(f + "."):
            return f
    return None


def forbidden_imports(source: str, forbidden: tuple[str, ...]) -> list[str]:
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if hit := _matches(alias.name, forbidden):
                    found.append(hit)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if hit := _matches(node.module, forbidden):
                found.append(hit)
            else:
                for alias in node.names:
                    if hit := _matches(f"{node.module}.{alias.name}", forbidden):
                        found.append(hit)
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and (hit := _matches(node.value.strip(), forbidden))
        ):
            found.append(hit)
    return found


def outer_store_builders(source: str) -> list[str]:
    """``OuterStore.<作り方>(…)`` の呼び（``OuterStore`` を作る所）。"""
    out: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _OUTER_STORE_CTORS
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "OuterStore"
        ) or (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "OuterStore"
        ):
            out.append(ast.unparse(node.func))
    return out


def _py_files(rel: str) -> list[Path]:
    p = ROOT / rel
    return sorted(p.rglob("*.py")) if p.is_dir() else [p]


def _scan_sources() -> dict[str, str]:
    out: dict[str, str] = {}
    for d in ("ingest/src", "api/src", "mcp/src", "demo-agent"):
        for f in (ROOT / d).rglob("*.py"):
            if ".venv" in f.parts or f.name.startswith("test_"):
                continue
            out[str(f.relative_to(ROOT))] = f.read_text(errors="ignore")
    return out


# --- 1. 外側の部品は、内側・生のクライアントを import しない --------------------------------


def test_outer_parts_do_not_import_the_inner_or_raw_clients() -> None:
    offenders: dict[str, list[str]] = {}
    for rel in OUTER_PARTS:
        for f in _py_files(rel):
            bad = forbidden_imports(f.read_text(encoding="utf-8"), FORBIDDEN_FOR_OUTER)
            if bad:
                offenders[str(f.relative_to(ROOT))] = bad
    assert offenders == {}


def test_check_1_catches_every_spelling() -> None:
    fb = FORBIDDEN_FOR_OUTER
    assert forbidden_imports("import asterism.store_inner", fb) == ["asterism.store_inner"]
    assert forbidden_imports("from asterism.oxigraph_client import OxigraphClient", fb) == [
        "asterism.oxigraph_client"
    ]
    assert forbidden_imports("from asterism import store_copy", fb) == ["asterism.store_copy"]
    assert forbidden_imports("def f():\n    from asterism.oxigraph_client import OxigraphClient", fb)
    assert forbidden_imports('importlib.import_module("asterism.store_inner")', fb)
    assert forbidden_imports('__import__("asterism.oxigraph_client")', fb)
    assert forbidden_imports("import asterism.store_outer", fb) == []
    assert forbidden_imports("from asterism.store_outer import OuterStore", fb) == []


def test_planting_a_raw_client_import_into_an_outer_part_fails(tmp_path: Path) -> None:
    """わざと足すと落ちる: 外側の部品に生のクライアントの import を足したソースは、検査に引っかかる。"""
    real = (ROOT / "mcp/src/asterism_mcp/server.py").read_text(encoding="utf-8")
    planted = real + "\nfrom asterism.oxigraph_client import OxigraphClient\n"
    assert forbidden_imports(real, FORBIDDEN_FOR_OUTER) == []
    assert forbidden_imports(planted, FORBIDDEN_FOR_OUTER) == ["asterism.oxigraph_client"]


# --- 2. 外側の読み手を作ってよいのは、決まったモジュールだけ ---------------------------------


def test_only_listed_modules_build_an_outer_store() -> None:
    offenders = {
        rel: calls
        for rel, text in _scan_sources().items()
        if rel not in OUTER_STORE_BUILDERS and (calls := outer_store_builders(text))
    }
    assert offenders == {}


def test_inner_parts_do_not_build_an_outer_store() -> None:
    """内側の部品（取り込み・watcher・demo-agent など）は ``OuterStore`` を作らない。"""
    for rel in ("ingest/src/asterism/watcher.py", "ingest/src/asterism/substrate.py", "demo-agent/app.py"):
        assert outer_store_builders((ROOT / rel).read_text(encoding="utf-8")) == []


def test_check_2_catches_a_planted_builder() -> None:
    assert outer_store_builders("s = OuterStore.via_door('http://x')") == ["OuterStore.via_door"]
    assert outer_store_builders("s = OuterStore.raw(url)") == ["OuterStore.raw"]
    assert outer_store_builders("s = OuterStore(client)") == ["OuterStore"]
    assert outer_store_builders("x = other.wrap(c)") == []


# --- 3. demo-agent は asterism_mcp を import しない ------------------------------------------


def test_demo_agent_does_not_import_the_mcp_package() -> None:
    offenders = {
        str(f.relative_to(ROOT)): bad
        for f in sorted((ROOT / "demo-agent").glob("*.py"))
        if (bad := forbidden_imports(f.read_text(encoding="utf-8"), FORBIDDEN_FOR_DEMO_AGENT))
    }
    assert offenders == {}


def test_check_3_catches_a_planted_import() -> None:
    fb = FORBIDDEN_FOR_DEMO_AGENT
    assert forbidden_imports("from asterism_mcp.tools import schema_summary", fb) == ["asterism_mcp"]
    assert forbidden_imports("import asterism_mcp", fb) == ["asterism_mcp"]
    assert forbidden_imports("def f():\n    from asterism_mcp import server", fb)
    assert forbidden_imports("from asterism.answer_tools import schema_summary", fb) == []


# --- 推移（実際に import して、読み込まれたモジュールを見る） -----------------------------------

#: 外側の部品を import しても、読み込まれてはならないモジュール（別名・再輸出越し・importlib・
#: import の鎖のどれで届いても、ここで拾う）
FORBIDDEN_LOADED = (
    "asterism.store_inner",
    "asterism.store_copy",
    "asterism.oxigraph_client",
    "asterism.outer_mirror",
)
OUTER_PART_MODULES = (
    "asterism_mcp",
    "asterism_mcp.server",
    "asterism_mcp.tools",
    "asterism.store_outer",
    "asterism.agent_bundle",
    "asterism.catalog",
    "asterism.evidence",
    "asterism.knowledge",
    "asterism.answer_tools",
)


def _loaded_after_import(module: str, extra: str = "") -> list[str]:
    import subprocess
    import sys

    code = (
        f"import sys, importlib\n{extra}\nimportlib.import_module({module!r})\n"
        f"print(','.join(m for m in {list(FORBIDDEN_LOADED)!r} if m in sys.modules))"
    )
    out = subprocess.run(
        [sys.executable, "-I", "-W", "ignore", "-c", code], capture_output=True, text=True, timeout=120
    )
    assert out.returncode == 0, out.stderr[-500:]
    return [m for m in out.stdout.strip().split(",") if m]


@pytest.mark.parametrize("module", OUTER_PART_MODULES)
def test_importing_an_outer_part_never_loads_the_inner_or_raw_clients(module: str) -> None:
    assert _loaded_after_import(module) == []


def test_the_loaded_modules_check_catches_a_chain() -> None:
    """わざと壊して落ちる: 禁じたモジュールを間接に import する物（別名・importlib の文字列連結）を拾う。"""
    extra = "n = 'asterism.' + 'store' + '_copy'\nimportlib.import_module(n)"
    assert "asterism.store_copy" in _loaded_after_import("asterism.catalog", extra)
