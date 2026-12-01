# ruff: noqa: E501, RUF001
"""読み口の鍵（P0 Step 4c・ADR proposal-confirmation-model.md §15）。

データを返す口は**全部、鍵が要る**（無ければ 401。書き込みの口と同じ文言）。
鍵なしで残すのは、下の ``KEYLESS_ROUTES``（理由つきの許可リスト）に載せた口だけ。
載せていない口は、あとから足されても自動で鍵が要る（既定は閉じる）。

* 門はアプリ全体の依存（``FastAPI(dependencies=[...])``）として 1 か所に置く。口ごとの
  ``dependencies=`` に頼らない（付け忘れで鍵なしの口が増えるのを防ぐ）。
* ``GET /api/sky`` は鍵が要る 1 本。鍵の有無で中身を変える分岐は持たない。
* 鍵の判定は書き込みの門と同じ関数（``Authorization: Bearer`` か ``X-Asterism-Token``・定数時間）。
* **サーバの形で鍵が未設定なら、起動を失敗にする**（``ensure_server_key``・C16）。鍵が
  未設定のままアプリの部品（``build_app``）を直に組んだ場合も、**既定は閉じる**
  （データを返す読み口は 503・書き込みの口と同じ形）。開ける差し替え口 ``UNSET_KEY_POLICY`` は
  検査の側（``api/tests/conftest.py``）だけが使い、環境変数では開けない。
* 許可リストの引きは、**ルートの実体 → 接頭辞つきの完全なパス**の表で行う
  （``include_router(prefix=…)`` の接頭辞が入る。検査の走査と同じ ``flatten_routes``）。
* ``/docs``・``/redoc``・``/openapi.json`` も、サーバの形では鍵が要る（口の一覧と欄の定義を
  鍵なしで配らない）。FastAPI 組み込みをやめ、同じ名前の普通のルートとして付ける（門が掛かる）。
* ルートでない物（``/mcp`` の入口・静的な配り物）は、``KEYLESS_NON_API`` に理由つきで載せる。
  ``/mcp`` は自前の入口の門（``mcp_mount._McpDoor``）を持つ。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Final

from fastapi import Header, HTTPException, Request

# (メソッド, ルートの形) -> 理由。ルートの形は ``APIRoute.path``（``{id}`` のまま）。
KEYLESS_ROUTES: Final[dict[tuple[str, str], str]] = {
    ("GET", "/health"): "疎通の確認だけ（窓の起動待ち・運用の見張り）。ストアの中身を返さない",
    ("GET", "/describe"): "ID を引く口（引用された ID は誰でも引ける）。確定の写しと札だけを返す",
    ("GET", "/outer/query"): "外側の読むだけの戸口（外の部品が鍵なしで読む。公開済みの写しだけ）",
    ("POST", "/outer/query"): "外側の読むだけの戸口（同上）",
    (
        "GET",
        "/api/instance",
    ): "この環境の名前・版・設定（データを返さない。鍵の要否の申告だけ鍵で変わる）",
    ("GET", "/api/desktop/update-check"): "外の更新フィードの結果だけ（データを返さない）",
    ("GET", "/api/llm/capabilities"): "AI の提供元の機能の表（コードの定数）",
    ("GET", "/api/vocabularies"): "同梱の語彙の目録（コードの定数）",
    ("GET", "/api/ground"): "同梱の語彙への当て先（コードの定数）",
    ("GET", "/api/units/resolve"): "同梱の単位の表で引く（コードの定数）",
    ("GET", "/api/quantitykinds/resolve"): "同梱の量の種類の表で引く（コードの定数）",
    ("GET", "/api/crosswalk/normalizer/primitives"): "同梱の変換の部品の一覧（コードの定数）",
    ("POST", "/api/inbox/rows"): (
        "提案を届ける口。自前の門を持つ（単一ユーザーの loopback は鍵なし・サーバの形は鍵）。"
        "ストアから読んだ物を返さない"
    ),
}

# ルートでない物（Starlette の Route／Mount）。名前は ``route.path``。
KEYLESS_NON_API: Final[dict[str, str]] = {
    "/mcp": "MCP の入口（読むだけの道具は外側の戸口と同じ読み手・同じ範囲。単一ユーザーの loopback だけ）",
    "/mcp/": "MCP の入口の末尾スラッシュ付き（同上）",
    "": "静的な配り物（画面のファイル）。データを返さない",
    "/": "静的な配り物（画面のファイル）。データを返さない",
}

UNAUTHORIZED_MESSAGE: Final[str] = "利用許可コードが違います"
UNSET_MESSAGE: Final[str] = (
    "利用許可コード (管理者が設定する API token) が未設定のため、この操作はできません"
)


def refuse_when_key_unset() -> None:
    """鍵が未設定のときの扱い（既定）: 閉じる。データを返す読み口は 503。"""
    raise HTTPException(503, UNSET_MESSAGE)


# 鍵が未設定のときの扱い。**製品の既定は「閉じる」**。環境変数では変えられない（本番で誤って
# 開く道を作らない）。鍵を決めずにアプリを組む検査だけが、``api/tests/conftest.py`` の自動の
# 仕掛けで差し替える。この名前を使う製品のコードが無い事は ``test_read_keys.py`` が AST で固定する。
UNSET_KEY_POLICY: Callable[[], None] = refuse_when_key_unset


def make_read_gate(
    get_token: Callable[[], str | None],
    credential_ok: Callable[[str | None, str | None], bool],
    get_routes: Callable[[], Any] | None = None,
) -> Callable[..., None]:
    """アプリ全体の依存として使う門を作る。

    ``get_token`` は今の鍵（未設定は None）。``credential_ok`` は ``(Authorization, X-Asterism-Token)``
    を受けて、鍵が合うかを返す（書き込みの門と同じ判定）。``get_routes`` はアプリの ``routes``
    （接頭辞つきの完全なパスの表を作る元）。
    """
    table: dict[int, set[str]] = {}
    keep: list[Any] = []  # 表に入れたルートの実体を生かしておく（id が使い回されない）

    def full_paths(route: Any) -> set[str]:
        if get_routes is None:
            return {getattr(route, "path", "")}
        if id(route) not in table:
            table.clear()
            keep.clear()
            for path, r in flatten_routes(get_routes()):
                table.setdefault(id(r), set()).add(path)  # 同じルーターを 2 回 include した物は集合
                keep.append(r)
        return table.get(id(route), set())  # 表に無い物は空＝許可リストに当たらない＝鍵が要る

    def read_gate(
        request: Request,
        authorization: str | None = Header(default=None),
        x_asterism_token: str | None = Header(default=None),
    ) -> None:
        route: Any = request.scope.get("route")
        paths = full_paths(route) if route is not None else set()
        # 鍵なしで通すのは、そのルートの実体が持つ完全なパスの**全部**が許可リストに在るときだけ
        # （同じルーターを接頭辞つき・なしで 2 回 include した物は、1 つでも外なら鍵が要る）
        if paths and all((request.method, p) in KEYLESS_ROUTES for p in paths):
            return
        if not get_token():
            # 鍵が未設定。既定は閉じる（書き込みの門と同じ 503）。差し替え口は、検査の側
            # （api/tests/conftest.py）だけが使う。製品のコードからは開けない（検査で固定）。
            UNSET_KEY_POLICY()
            return
        if not credential_ok(authorization, x_asterism_token):
            raise HTTPException(401, UNAUTHORIZED_MESSAGE)

    return read_gate


class ServerKeyMissing(RuntimeError):
    """サーバの形で鍵が未設定。文は決まっていて、パス・秘密を含まない。"""


SERVER_KEY_MISSING_MESSAGE: Final[str] = (
    "サーバの形で起動するには、環境変数 ASTERISM_API_TOKEN（利用許可コード）を設定してください。"
    "未設定のままでは起動しません。"
)


# 開発の鍵（compose.yaml・vite・scripts が使う、明らかに開発用の固定の値）
DEV_KEY: Final[str] = "local-dev"
DEV_KEY_REFUSED_MESSAGE: Final[str] = (
    "開発用の鍵のままでは、サーバの形で起動しません。ASTERISM_API_TOKEN に、長い乱数を設定してください。"
)


def ensure_server_key(
    token: str | None, *, single_user: bool, allow_dev_key: bool = False
) -> None:
    """サーバの形で鍵が未設定、または開発の鍵のままなら、起動を失敗にする（C16）。

    デスクトップ（単一ユーザー・loopback のみ）は、``asterism-local`` が鍵を決めて
    loopback の要求に足すので対象外。開発の鍵は、開発の compose だけが
    ``ASTERISM_ALLOW_DEV_KEY=1`` で許す（本番の compose は許さない）。
    """
    if single_user:
        return
    if not (token or "").strip():
        raise ServerKeyMissing(SERVER_KEY_MISSING_MESSAGE)
    if token is not None and token.strip() == DEV_KEY and not allow_dev_key:
        raise ServerKeyMissing(DEV_KEY_REFUSED_MESSAGE)


def flatten_routes(routes: Any, prefix: str = "") -> list[tuple[str, Any]]:
    """アプリの ``routes`` を平らにして ``(完全なパス, ルート)`` の列にする。

    FastAPI の新しい版は、``include_router`` したルーターを 1 つの入れ物
    （``_IncludedRouter``）として持つ。その中のルートも拾う（検査が見落とさないため）。
    """
    out: list[tuple[str, Any]] = []
    for r in routes:
        inner = getattr(r, "original_router", None)
        if inner is not None:
            ctx = getattr(r, "include_context", None)
            pre = prefix + (getattr(ctx, "prefix", "") or "")
            out.extend(flatten_routes(inner.routes, pre))
        else:
            out.append((prefix + getattr(r, "path", ""), r))
    return out
