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

    from asterism_api import dataset_locks, process_lock
    from asterism_api import describe as describe_mod

    out: dict[str, str] = {
        "outer_errors.NOT_READY_MESSAGE": outer_errors.NOT_READY_MESSAGE,
        "outer_mirror.LOCK_WAIT_MESSAGE": outer_mirror.LOCK_WAIT_MESSAGE,
        "outer_mirror.NOT_CURRENT_MESSAGE": outer_mirror.NOT_CURRENT_MESSAGE,
        "dataset_locks.BUSY_MESSAGE": dataset_locks.BUSY_MESSAGE,
        "process_lock.ALREADY_RUNNING_MESSAGE": process_lock.ALREADY_RUNNING_MESSAGE,
    }
    # デスクトップの画面（殻・分割画面・UI）の「すでに動いています」の文。ja／en とも同じ文で、内部の名前を使わない
    import json

    for lang in ("ja", "en"):
        settings = json.loads((REPO / f"ui/src/i18n/locales/{lang}/settings.json").read_text())
        out[f"ui.backendDown.alreadyRunning[{lang}]"] = settings["backendDown"]["alreadyRunning"]
    splash = (REPO / "desktop/splash/index.html").read_text()
    for lang, m in zip(("ja", "en"), re.finditer(r"'card\.alreadyRunning':\s*'([^']+)'", splash), strict=True):
        out[f"splash.card.alreadyRunning[{lang}]"] = m.group(1)
    shell = (REPO / "desktop/src-tauri/src/lib.rs").read_text()
    m = re.search(r'"menu\.alreadyRunning" => \{\s*if ja \{\s*"([^"]+)"\s*\} else \{\s*"([^"]+)"', shell)
    assert m is not None, "殻の menu.alreadyRunning を集め損ねた"
    out["shell.menu.alreadyRunning[ja]"] = m.group(1)
    out["shell.menu.alreadyRunning[en]"] = m.group(2)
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
    assert len(sentences) >= 4 + 2 + 16 + 1 + 1 + 2 + 2 + 2
    for name, text in sentences.items():
        for bad in (*SHORT_BANNED, "外側", "戸口", "写す役", "outer"):
            if bad == "run":  # 「running」（動いている）は普通の語。内部の語としての「run」だけ断る
                assert not re.search(r"\brun\b", text), (name, bad, text)
                continue
            assert bad not in text, (name, bad, text)


ALREADY_RUNNING_JA = "アプリがすでに動いています。開いている Asterism を終了してから、もう一度開いてください。"
ALREADY_RUNNING_EN = "Asterism is already running. Quit the running Asterism, then open it again."


def test_the_already_running_sentence_is_the_same_on_every_screen() -> None:
    """殻のメニュー・分割画面・UI の 3 か所が、決めた文のまま（ja／en）。比喩・内部の名前を使わない。"""
    sentences = step5_sentences()
    for key in ("ui.backendDown.alreadyRunning", "splash.card.alreadyRunning", "shell.menu.alreadyRunning"):
        ja = sentences[f"{key}[ja]"]
        assert ja.rstrip("。") == ALREADY_RUNNING_JA.rstrip("。"), key
        assert sentences[f"{key}[en]"].rstrip(".") == ALREADY_RUNNING_EN.rstrip("."), key
        for bad in ("ロック", "印", "PID", "lock", "flock", "バックエンド", "backend", "プロセス", "process"):
            assert bad not in ja + sentences[f"{key}[en]"], (key, bad)


# ---------------------------------------------------------------------------
# 文の中身を固定する（禁止の語の走査だけでは、別の文に替えても通る）。文を変えたら、ここも ADR §17 の表も直す

#: ADR §17.3 の表と同じ物（日本語・英語）。〈日付〉は ``{date}``
EXPECTED_RETIRED = {
    "ja": {
        ("withdrawn", "held"): "この ID のデータは、{date}（UTC）に取り下げられました",
        ("withdrawn", "pointed"): "この ID を指していたデータは、{date}（UTC）に取り下げられました",
        ("deleted", "held"): "この ID のデータは、{date}（UTC）に削除されました",
        ("deleted", "pointed"): "この ID を指していたデータは、{date}（UTC）に削除されました",
        ("replaced", "held"): "この ID のデータは、{date}（UTC）の更新で無くなりました",
        ("replaced", "pointed"): "この ID を指していたデータは、{date}（UTC）の更新で無くなりました",
        ("detached", "held"): "この ID の内容は、{date}（UTC）に取り外されました",
        ("detached", "pointed"): "この ID を指していた内容は、{date}（UTC）に取り外されました",
    },
    "en": {
        ("withdrawn", "held"): "The data for this ID was withdrawn on {date} (UTC)",
        ("withdrawn", "pointed"): "The data that referred to this ID was withdrawn on {date} (UTC)",
        ("deleted", "held"): "The data for this ID was deleted on {date} (UTC)",
        ("deleted", "pointed"): "The data that referred to this ID was deleted on {date} (UTC)",
        ("replaced", "held"): "The data for this ID was removed by an update on {date} (UTC)",
        ("replaced", "pointed"): "The data that referred to this ID was removed by an update on {date} (UTC)",
        ("detached", "held"): "The content of this ID was detached on {date} (UTC)",
        ("detached", "pointed"): "The content that referred to this ID was detached on {date} (UTC)",
    },
}
EXPECTED_CHECKING = {
    "ja": "この ID の状態を確かめている所です。少し待ってから、もう一度開いてください",
    "en": "We are checking the status of this ID. Please wait a moment and open it again",
}
EXPECTED_CONSTANTS = {
    "outer_errors.NOT_READY_MESSAGE": "公開データの準備中です。出来てから、もう一度お試しください",
    "outer_mirror.LOCK_WAIT_MESSAGE": "公開データの更新に時間が掛かっています。しばらく待ってから、もう一度押してください（操作は行っていません）",
    "outer_mirror.NOT_CURRENT_MESSAGE": "公開データを最新にできませんでした。少し待ってから、もう一度押してください（操作は行っていません）",
    "dataset_locks.BUSY_MESSAGE": "このデータセットは、別の操作の途中です。少し待ってから、もう一度押してください（操作は行っていません）",
}
#: 返事・道具の誤りの文のうち、定数でなく関数の中に在る物。(ファイル, その文字列に含まれる断片)。ファイルの文字列の
#: 定数のどこかに、この断片が（そのままの字で）在る事を確かめる
EXPECTED_FRAGMENTS = (
    ("api/src/asterism_api/outer_door.py", "公開データが時間内に答えませんでした"),
    ("api/src/asterism_api/outer_door.py", "公開データが問いに失敗しました"),
    ("api/src/asterism_api/outer_door.py", "公開データの時間切れで、答えが途中で切れました。問いを絞ってください"),
    ("api/src/asterism_api/outer_door.py", "公開データの読み出しで失敗しました"),
    ("api/src/asterism_api/outer_door.py", "指定した範囲は、いま読める範囲にありません。データセットの一覧を取り直してください"),
    ("api/src/asterism_api/main.py", "公開データが設定されていません"),
    ("api/src/asterism_api/main.py", "公開データに届きません。届くようになってから、もう一度お試しください"),
    ("api/src/asterism_api/main.py", "いまは削除できません。管理する人に、この語を伝えてください: "),
    ("ingest/src/asterism/store_outer.py", "公開データに届きません（準備中かもしれません）"),
    ("ingest/src/asterism/store_outer.py", "公開データは準備中です（届きません）"),
    ("ingest/src/asterism/store_outer.py", "公開データが断りました"),
    ("ingest/src/asterism/store_outer.py", "公開データの答えを読めません"),
    ("ingest/src/asterism/outer_mirror.py", "公開データから外せませんでした（操作は行っていません）: "),
    ("ingest/src/asterism/outer_mirror.py", "公開データに届きません（操作は行っていません）。届くようになってから、もう一度押してください"),
    ("mcp/src/asterism_mcp/server.py", "公開データにつながっていません（"),
    ("mcp/src/asterism_mcp/server.py", "ASTERISM_OUTER_DOOR_URL に、公開データの読み取り専用の URL（アプリのアドレスの末尾を "),
)


def _constant_text(rel: str) -> str:
    tree = ast.parse((REPO / rel).read_text())
    return "\n".join(
        n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)
    )


def test_the_sentences_are_exactly_the_ones_in_the_adr_table() -> None:
    from asterism import outer_errors, outer_mirror

    from asterism_api import describe as describe_mod

    assert describe_mod.RETIRED_SENTENCES == EXPECTED_RETIRED
    assert describe_mod.CHECKING_SENTENCES == EXPECTED_CHECKING
    assert EXPECTED_CONSTANTS["outer_errors.NOT_READY_MESSAGE"] == outer_errors.NOT_READY_MESSAGE
    assert EXPECTED_CONSTANTS["outer_mirror.LOCK_WAIT_MESSAGE"] == outer_mirror.LOCK_WAIT_MESSAGE
    assert EXPECTED_CONSTANTS["outer_mirror.NOT_CURRENT_MESSAGE"] == outer_mirror.NOT_CURRENT_MESSAGE
    from asterism_api import dataset_locks

    assert EXPECTED_CONSTANTS["dataset_locks.BUSY_MESSAGE"] == dataset_locks.BUSY_MESSAGE


@pytest.mark.parametrize(("rel", "fragment"), EXPECTED_FRAGMENTS)
def test_the_sentences_inside_functions_are_the_expected_ones(rel: str, fragment: str) -> None:
    assert fragment in _constant_text(rel), (rel, fragment)
