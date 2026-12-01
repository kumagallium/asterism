"""内部の呼び（アプリの中から自分のルートを叩く ``make_http``）は、記録の札の引数を必ず持つ。

運ばないと、人の札を新しく開く道ができる。札を開くルートを呼ぶ道は札を運び、開かないルートだけ
``ticket=None`` を明示する（引数の無い呼びは、この検査が落とす）。
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "asterism_api"


def _calls() -> list[tuple[str, int, ast.Call]]:
    out = []
    for path in sorted(SRC.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and (
                (isinstance(node.func, ast.Name) and node.func.id == "make_http")
                or (isinstance(node.func, ast.Attribute) and node.func.attr == "make_http")
            ):
                out.append((path.name, node.lineno, node))
    return out


def test_every_make_http_call_names_a_ticket_argument() -> None:
    calls = _calls()
    assert len(calls) >= 8  # 検査が空を見ていない
    bad = [f"{n}:{ln}" for n, ln, c in calls if "ticket" not in {k.arg for k in c.keywords}]
    assert bad == [], f"make_http に札の引数が無い呼び: {bad}"


def test_make_http_itself_requires_the_ticket_keyword() -> None:
    tree = ast.parse((SRC / "chat_attach.py").read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "make_http")
    names = [a.arg for a in fn.args.kwonlyargs]
    defaults = dict(zip(names, fn.args.kw_defaults, strict=True))
    assert "ticket" in names and defaults["ticket"] is None  # 既定なし（None＝必須）
