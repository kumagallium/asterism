# ruff: noqa: E501, RUF001
"""利用者に見える文に、内部の名前と比喩を出さない検査（P0 Step 5・契約 §0-2・§6.9-13）。

* ``test_no_internal_name_in_any_string_of_the_sources``: ``api/src``・``ingest/src``・``mcp/src``・``demo-agent`` の
  全部の文字列の定数を、構文木で集めて調べる（docstring・ログの呼び出しの引数・文でない識別子は除く）。
  禁止の語は「外側のストア」「外側」「戸口」「写す役」（日本語）と「outer store」「outer door」「door」（英語）。
  利用者に見えない・管理する人だけが見る文は ``OPERATOR_ONLY`` に理由つきで挙げる（挙げた物の数は固定。
  増やすときは、利用者に見えない事を確かめてから）
* ``test_step5_sentences_have_no_short_internal_words``: Step 5 の利用者に見える文の定数（集める所は
  ``step5_sentences``）に、1〜2 文字の内部の語（口・札・控え・回…）を使わない。ふつうの文には含まれる語なので、
  ソース全体には掛けない
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
ROOTS = ("api/src", "ingest/src", "mcp/src", "demo-agent")

#: 禁止の語。日本語は部分一致、英語は語の切れ目で（``outer-door-parse-`` のようなスレッド名は文でないので除く）
FORBIDDEN = re.compile(r"外側|戸口|写す役|\bouter[ -]store\b|\bouter[ -]door\b|\bthe outer\b|\bdoor\b|\bmirror(?:ed|ing)? (?:the )?(?:store|role)\b", re.IGNORECASE)

_LOG_NAMES = {"debug", "info", "warning", "warn", "error", "exception", "critical", "log"}

#: 利用者に見えない（管理する人・開発者だけが見る）物。(ファイル, 文字列に含まれる断片, 理由)
OPERATOR_ONLY: tuple[tuple[str, str, str], ...] = (
    ("api/src/asterism_api/local.py", "the outer store (a running Oxigraph)", "コマンドの --help（管理する人向け。引数名 --outer-store-url と同じ呼び名）。設定の名前と同じ呼び名のまま残す（design §26.14 の判断）"),
    ("api/src/asterism_api/outer_cli.py", "内側と外側の URL が要ります", "コマンド asterism-outer の引数の誤り（管理する人向け。引数名 --outer-url と同じ呼び名）。設定の名前と同じ呼び名のまま残す（design §26.14 の判断）"),
    ("api/src/asterism_api/outer_door.py", "つないだ先の印が外側ではない", "OuterView.detail。HTTP の返事に出ない（state の語だけ出る）"),
    ("api/src/asterism_api/outer_door.py", "外側のストアが設定されていない", "同上"),
    ("api/src/asterism_api/outer_door.py", "外側のストアが外へつなげないと確かめられていない", "同上"),
    ("api/src/asterism_api/outer_door.py", "外側のストアに届かない", "同上"),
    ("api/src/asterism_api/read_keys.py", "外側の読むだけの戸口", "鍵なしの口の一覧の理由（開発者向けの台帳。画面・返事に出ない）"),
    ("api/src/asterism_api/read_keys.py", "外側の戸口と同じ読み手", "同上"),
    ("ingest/src/asterism/outer_netcheck.py", "外側のストアが外へつなげない事を確かめる守り", "起動を断るときの、管理する人向けの文（環境変数の名前を含む）。設定の名前と同じ呼び名のまま残す（design §26.14 の判断）"),
    ("ingest/src/asterism/outer_marks.py", "外側へ写すグラフへ、印の関数を通らずに書いた", "AssertionError（作りの誤りを検出する文。画面・返事に出ない）"),
    ("ingest/src/asterism/store_role.py", "外側のストア", "起動のときの、ストアの取り違えを知らせる文（管理する人向け。環境変数 ASTERISM_OUTER_STORE_URL の名前を含む）。設定の名前と同じ呼び名のまま残す（design §26.14 の判断）"),
    ("ingest/src/asterism/store_role.py", "外側", "同上"),
    ("ingest/src/asterism/store_copy.py", "外側のストア", "store_role の取り違えの文に差し込む呼び名。設定の名前と同じ呼び名のまま残す（design §26.14 の判断）"),
    ("ingest/src/asterism/store_outer.py", "外側のストア", "同上"),
)


def _sources() -> Iterator[Path]:
    for root in ROOTS:
        for p in sorted((REPO / root).rglob("*.py")):
            parts = set(p.parts)
            if parts & {"tests", ".venv", "node_modules", "__pycache__"} or p.name.startswith("test_"):
                continue
            yield p


def _docstring_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            b = n.body
            if b and isinstance(b[0], ast.Expr) and isinstance(b[0].value, ast.Constant) and isinstance(b[0].value.value, str):
                ids.add(id(b[0].value))
    return ids


def _in_log_call(node: ast.AST, parents: dict[int, ast.AST]) -> bool:
    q = parents.get(id(node))
    while q is not None:
        if isinstance(q, ast.Call):
            f = q.func
            name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
            if name in _LOG_NAMES:
                return True
        q = parents.get(id(q))
    return False


def _is_sentence(value: str) -> bool:
    """識別子・URL・スレッド名（空白も日本語も無い）は文でない。"""
    return bool(re.search(r"\s", value)) or bool(re.search(r"[぀-ヿ一-鿿]", value))


def scan_sources() -> list[tuple[str, int, str]]:
    """禁止の語を含む文字列の定数 ``(相対パス, 行, 値)``（docstring・ログ・識別子を除く）。"""
    hits: list[tuple[str, int, str]] = []
    for p in _sources():
        tree = ast.parse(p.read_text())
        docs = _docstring_ids(tree)
        parents = {id(c): n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
        rel = str(p.relative_to(REPO))
        for n in ast.walk(tree):
            if (
                isinstance(n, ast.Constant)
                and isinstance(n.value, str)
                and id(n) not in docs
                and _is_sentence(n.value)
                and FORBIDDEN.search(n.value)
                and not _in_log_call(n, parents)
            ):
                hits.append((rel, n.lineno, n.value))
    return hits


def test_no_internal_name_in_any_string_of_the_sources() -> None:
    allowed = {(f, frag): why for f, frag, why in OPERATOR_ONLY}
    unexplained = [
        (rel, line, value[:80])
        for rel, line, value in scan_sources()
        if not any(f == rel and frag in value for f, frag in allowed)
    ]
    assert not unexplained, (
        "利用者に見える文に、内部の名前（外側・戸口・写す役・outer store・outer door・door）が在る。"
        "「公開データ」などに言い換えるか、利用者に見えない文なら OPERATOR_ONLY に理由つきで挙げる:\n"
        + "\n".join(f"  {r}:{ln} {v!r}" for r, ln, v in unexplained)
    )


def test_every_operator_only_entry_still_matches_something() -> None:
    """挙げた物が、もう無い文を指したまま残らない（言い換えたら表からも消す）。"""
    hits = scan_sources()
    for f, frag, _why in OPERATOR_ONLY:
        assert any(rel == f and frag in value for rel, _ln, value in hits), (f, frag)


def test_the_scan_catches_a_forbidden_word(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """壊して落ちる事: 利用者向けの文に「外側のストア」を入れると、検査が拾う（走査の道具そのものの確かめ）。"""
    bad = tmp_path / "x"
    bad.mkdir()
    (bad / "m.py").write_text(
        'import logging\nlog = logging.getLogger("x")\n'
        'MSG = "外側のストアは準備中です"\n'
        'EN = "the outer store is not ready"\n'
        'log.warning("外側のストア の警告はログなので拾わない")\n'
        'KEY = "outer-door-parse-"\n'
        'def f():\n    """外側のストア（docstring は拾わない）"""\n'
    )
    monkeypatch.setattr(f"{__name__}.REPO", tmp_path)
    monkeypatch.setattr(f"{__name__}.ROOTS", ("x",))
    got = scan_sources()
    assert sorted(v for _r, _l, v in got) == ["the outer store is not ready", "外側のストアは準備中です"]


# ---------------------------------------------------------------------------
# Step 5 の文の定数（1〜2 文字の語も禁止）

SHORT_BANNED = ("口", "札", "控え", "回の", "戸", "門", "door", "ticket", "run", "gate", "retired")


def step5_sentences() -> dict[str, str]:
    """Step 5 で利用者に見える文の定数を集める（名前 → 文）。足したときは、ここに足す。"""
    from asterism import outer_errors, outer_mirror

    from asterism_api import describe as describe_mod

    out: dict[str, str] = {
        "outer_errors.NOT_READY_MESSAGE": outer_errors.NOT_READY_MESSAGE,
        "outer_mirror.LOCK_WAIT_MESSAGE": outer_mirror.LOCK_WAIT_MESSAGE,
        "outer_mirror.NOT_CURRENT_MESSAGE": outer_mirror.NOT_CURRENT_MESSAGE,
    }
    for lang, text in describe_mod.CHECKING_SENTENCES.items():
        out[f"describe.CHECKING_SENTENCES[{lang}]"] = text
    for lang, table in describe_mod.RETIRED_SENTENCES.items():
        for (kind, role), text in table.items():
            out[f"describe.RETIRED_SENTENCES[{lang}][{kind},{role}]"] = text
    # 削除を止める文（main.py の f 文字列。定数を取り出す）
    tree = ast.parse((REPO / "api/src/asterism_api/main.py").read_text())
    for n in ast.walk(tree):
        if isinstance(n, ast.JoinedStr):
            head = "".join(v.value for v in n.values if isinstance(v, ast.Constant) and isinstance(v.value, str))
            if head.startswith("いまは削除できません"):
                out["main.delete_unavailable"] = head
    return out


def test_step5_sentences_have_no_short_internal_words() -> None:
    sentences = step5_sentences()
    assert "main.delete_unavailable" in sentences  # 集め損ねていない
    assert len(sentences) >= 3 + 2 + 16 + 1
    for name, text in sentences.items():
        for bad in (*SHORT_BANNED, "外側", "戸口", "写す役", "outer"):
            assert bad not in text, (name, bad, text)
