# ruff: noqa: E501
"""読み口の鍵（P0 Step 4c・契約 §3）。

* 全数の表を ``app.routes`` から作り、口を 1 本ずつ「鍵が要る／鍵なしで残す（理由つき）」に分ける。
  新しい読み口が鍵なしで足されたら落ちる（既定は閉じる・許可リストの増減は下の固定の一覧が見張る）。
* 鍵が要る口は、鍵なしで 401・鍵つきで「門が無いときと同じ答え」（4b の枝の鍵なしの答えと同じ事を、
  同じ作り物に門だけを外した組み方で比べる）。
* 鍵なしで残す口は、鍵なしで今までどおり答える。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from asterism_api import read_keys
from asterism_api.main import Settings, build_app
from tests.outer_stub import scripted_door

KEY = "read-key-for-tests"
AUTH = {"X-Asterism-Token": KEY}

# 鍵なしで残す口の固定の一覧。許可リスト（read_keys）に口を足したら、ここも意識して直す
# （足すたびにレビューで目に入る）。
EXPECTED_KEYLESS: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/health"),
        ("GET", "/describe"),
        ("GET", "/outer/query"),
        ("POST", "/outer/query"),
        ("GET", "/api/instance"),
        ("GET", "/api/desktop/update-check"),
        ("GET", "/api/llm/capabilities"),
        ("GET", "/api/vocabularies"),
        ("GET", "/api/ground"),
        ("GET", "/api/units/resolve"),
        ("GET", "/api/quantitykinds/resolve"),
        ("GET", "/api/crosswalk/normalizer/primitives"),
        ("POST", "/api/inbox/rows"),
    }
)


# デスクトップの組み（build_local_app）にだけ在る口。実在は test_read_keys_local.py が確かめる。
LOCAL_ONLY: frozenset[tuple[str, str]] = frozenset()


def _select(rows: list[dict[str, Any]] | None = None) -> httpx.Response:
    return httpx.Response(
        200,
        json={"head": {"vars": []}, "results": {"bindings": rows or []}},
        headers={"Content-Type": "application/sparql-results+json"},
    )


def _store() -> OxigraphClient:
    def handler(request: httpx.Request) -> httpx.Response:
        q = request.content.decode(errors="replace") if request.content else ""
        if q.lstrip().upper().startswith("ASK"):
            return httpx.Response(
                200,
                json={"head": {}, "boolean": False},
                headers={"Content-Type": "application/sparql-results+json"},
            )
        return _select()

    return OxigraphClient(
        OxigraphConfig(base_url="http://inner-stub"),
        client=httpx.AsyncClient(
            base_url="http://inner-stub", transport=httpx.MockTransport(handler)
        ),
    )


def _settings(tmp: Path, *, token: str | None = KEY) -> Settings:
    env = {
        "CSV2RDF_DROP_ROOT": str(tmp / "csv"),
        "CSV2RDF_RDF_ROOT": str(tmp / "rdf"),
        "CSV2RDF_ERROR_ROOT": str(tmp / "errors"),
        "CSV2RDF_JOBS_LOG": str(tmp / "jobs.jsonl"),
        "CSV2RDF_REGISTRY_ROOT": str(tmp / "registry"),
        "CSV2RDF_OXIGRAPH_URL": "http://inner-stub",
        "CSV2RDF_SETTLE_S": "0.0",
        "ASTERISM_APPEND_WATCHER": "0",
    }
    if token:
        env["ASTERISM_API_TOKEN"] = token
    return Settings(env)


def _make_app(tmp: Path, *, token: str | None = KEY) -> FastAPI:
    door = scripted_door(lambda request: _select())
    return build_app(
        _settings(tmp, token=token), oxigraph_client=_store(), start_watcher=False, outer_door=door
    )


def _concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "x", path)


def _surface(app: FastAPI) -> list[tuple[str, str, str]]:
    """(メソッド, ルートの形, 具体的なパス)。ルート（APIRoute）だけ。"""
    out: list[tuple[str, str, str]] = []
    for path, r in read_keys.flatten_routes(app.routes):
        if isinstance(r, APIRoute):
            for m in sorted(r.methods or ()):
                if m in ("HEAD", "OPTIONS"):
                    continue
                out.append((m, path, _concrete(path)))
    return out


def _non_api(app: FastAPI) -> list[str]:
    return [p for p, r in read_keys.flatten_routes(app.routes) if not isinstance(r, APIRoute)]


def _call(client: TestClient, method: str, path: str, *, headers: dict[str, str] | None = None):  # type: ignore[no-untyped-def]
    kw: dict[str, Any] = {"headers": headers or {}}
    if method in ("POST", "PUT", "PATCH", "DELETE"):
        kw["content"] = b"{}"
        kw["headers"] = {"Content-Type": "application/json", **kw["headers"]}
    return client.request(method, path, **kw)


# --------------------------------------------------------------------------- 全数の表


@pytest.fixture(scope="module")
def tmp_module(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("read_keys")


@pytest.fixture(scope="module")
def surface(tmp_module: Path) -> list[tuple[str, str, str]]:
    return _surface(_make_app(tmp_module / "surface"))


def test_the_allowlist_is_exactly_the_frozen_list() -> None:
    """鍵なしで残す口の増減は、ここ（固定の一覧）を直さない限り落ちる。"""
    assert frozenset(read_keys.KEYLESS_ROUTES) == EXPECTED_KEYLESS
    for key, reason in read_keys.KEYLESS_ROUTES.items():
        assert reason.strip(), f"理由が無い: {key}"
    for key, reason in read_keys.KEYLESS_NON_API.items():
        assert reason.strip(), f"理由が無い: {key!r}"


def test_every_allowlist_entry_is_a_real_route(surface: list[tuple[str, str, str]]) -> None:
    """許可リストに在るのに実在しない口（古い物・綴りの誤り）が無い。"""
    have = {
        (m, p) for m, p, _ in surface
    } | LOCAL_ONLY  # LOCAL_ONLY は test_read_keys_local で実在を確かめる
    missing = set(read_keys.KEYLESS_ROUTES) - have
    assert not missing, f"実在しない許可: {sorted(missing)}"


def test_the_surface_is_in_the_expected_size(surface: list[tuple[str, str, str]]) -> None:
    """全数（今の枝）。増えたら、足した口が鍵つきか許可リストかを意識して数を直す。"""
    gets = [s for s in surface if s[0] == "GET"]
    keyless = [s for s in surface if (s[0], s[1]) in read_keys.KEYLESS_ROUTES]
    assert len(gets) == 98
    assert len(surface) - len(keyless) > 0
    assert len(keyless) + len(LOCAL_ONLY) == len(EXPECTED_KEYLESS)


def test_non_api_entries_are_only_the_listed_ones(tmp_module: Path) -> None:
    """ルートでない物（docs・MCP・静的な配り物）は、理由つきの一覧に在る物だけ。"""
    app = _make_app(tmp_module / "nonapi")
    extra = [p for p in _non_api(app) if p not in read_keys.KEYLESS_NON_API]
    assert not extra, f"理由のない鍵なしの入口: {extra}"


# --------------------------------------------------------------------------- 1 本ずつ


@pytest.fixture(scope="module")
def keyed_client(tmp_module: Path):  # type: ignore[no-untyped-def]
    with TestClient(_make_app(tmp_module / "keyed"), raise_server_exceptions=False) as c:
        yield c


@pytest.fixture(scope="module")
def ungated_client(tmp_module: Path, request: pytest.FixtureRequest):  # type: ignore[no-untyped-def]
    """門だけを外した組み方（4b の枝の読み口と同じ動き）。"""
    mp = pytest.MonkeyPatch()
    mp.setattr(read_keys, "make_read_gate", lambda *a, **k: lambda: None)
    try:
        app = _make_app(tmp_module / "ungated")
    finally:
        mp.undo()  # 組んだらすぐ戻す（ほかの検査の組み方に漏らさない）
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


def _read_surface() -> list[tuple[str, str, str]]:
    # parametrize はコレクション時に要る。作り物のアプリを 1 回だけ組む。
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        return _surface(_make_app(Path(d)))


_SURFACE = _read_surface()
_KEYED = [s for s in _SURFACE if (s[0], s[1]) not in read_keys.KEYLESS_ROUTES]
_OPEN = [s for s in _SURFACE if (s[0], s[1]) in read_keys.KEYLESS_ROUTES]


@pytest.mark.parametrize(
    ("method", "route", "path"), _KEYED, ids=[f"{m} {r}" for m, r, _ in _KEYED]
)
def test_keyed_route_refuses_without_key_and_answers_like_before_with_it(
    keyed_client: TestClient,
    ungated_client: TestClient,
    method: str,
    route: str,
    path: str,
) -> None:
    no_key = _call(keyed_client, method, path)
    assert no_key.status_code == 401, (method, route, no_key.status_code, no_key.text[:200])
    wrong = _call(keyed_client, method, path, headers={"X-Asterism-Token": "wrong"})
    assert wrong.status_code == 401
    bearer_wrong = _call(keyed_client, method, path, headers={"Authorization": "Bearer wrong"})
    assert bearer_wrong.status_code == 401
    # 鍵つきは、門が無いときと同じ答え（同じ要求・同じ作り物）
    with_key = _call(keyed_client, method, path, headers=AUTH)
    before = _call(ungated_client, method, path, headers=AUTH)
    assert with_key.status_code == before.status_code, (method, route)
    assert with_key.status_code != 401
    if route != "/openapi.json":  # 門の Header 引数が各口の説明に載るので、説明書は中身を比べない
        assert _body(with_key) == _body(before), (method, route)
    # Bearer でも通る（書き込みの門と同じ受け方）
    bearer = _call(keyed_client, method, path, headers={"Authorization": f"Bearer {KEY}"})
    assert bearer.status_code == with_key.status_code


@pytest.mark.parametrize(("method", "route", "path"), _OPEN, ids=[f"{m} {r}" for m, r, _ in _OPEN])
def test_keyless_route_still_answers_without_key(
    keyed_client: TestClient,
    ungated_client: TestClient,
    method: str,
    route: str,
    path: str,
) -> None:
    now = _call(keyed_client, method, path)
    before = _call(ungated_client, method, path)
    if (method, route) != ("POST", "/api/inbox/rows"):  # 受け口は自前の門（loopback だけ鍵なし）
        assert now.status_code != 401, (method, route)
    assert now.status_code == before.status_code
    if route != "/api/instance":  # write_gate 欄は鍵の申告で変わる設定の欄（データではない）
        assert _body(now) == _body(before)


_VOLATILE = re.compile(
    r"\d{4}-\d\d-\d\d[T ][\d:.]+(?:[+-]\d\d:\d\d|Z)?|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{12,}|(?<=\"id\":\")[^\"]+"
)


def _body(r: httpx.Response) -> Any:
    """時刻と ID は呼ぶたびに変わるので、形だけにそろえて比べる。"""
    return _VOLATILE.sub("<v>", r.text)


# --------------------------------------------------------------------------- 名指し


def test_sky_is_one_keyed_route_and_its_body_does_not_depend_on_the_key(
    keyed_client: TestClient,
) -> None:
    """鍵の有無で中身を変えない 1 本。鍵なしは 401（公開済みだけの星図へ落ちない）。"""
    assert keyed_client.get("/api/sky").status_code == 401
    ok = keyed_client.get("/api/sky", headers=AUTH)
    assert ok.status_code == 200
    # 鍵が違うときも落ちない（別の形の中身を返さない）
    assert keyed_client.get("/api/sky", headers={"X-Asterism-Token": "no"}).status_code == 401


def test_withdrawn_value_readers_need_the_key_by_name(keyed_client: TestClient) -> None:
    """取り下げた版の中の値を鍵なしで返していた 3 本（L9）が 401。"""
    for path in (
        "/api/vocab/fit",  # ontology を promoted 印なしで読む（取り下げたデータセットの語）
        "/api/crosswalk/fields/dataset-x",  # 取り下げ後もポインタが残る live graph の項目
        "/api/relations",  # retire した関係も残る目録
    ):
        assert keyed_client.get(path).status_code == 401, path
    # /demo/schema（ontology の語ラベル）は中継の側（test_demo_relay_*）で確かめる


def test_draft_readers_need_the_key_by_name(keyed_client: TestClient) -> None:
    """下書き・未公開を鍵なしで返していた読み口（L6）が 401。"""
    for path in (
        "/api/datasets",
        "/api/datasets/dataset-x",
        "/api/datasets/dataset-x/proposal",
        "/api/datasets/dataset-x/source-samples",
        "/api/datasets/dataset-x/handles",
        "/api/datasets/dataset-x/questions",
        "/api/datasets/dataset-x/upper",
        "/api/datasets/dataset-x/tools",
        "/api/datasets/dataset-x/draft-stats",
        "/api/staging/x",
        "/api/themes",
        "/api/appdata/cards",
        "/jobs",
        "/api/jobs/x/stream",
    ):
        assert keyed_client.get(path).status_code == 401, path


def test_auth_check_stays_keyed(keyed_client: TestClient) -> None:
    assert keyed_client.get("/api/auth/check").status_code == 401
    assert keyed_client.get("/api/auth/check", headers=AUTH).status_code == 200


# --------------------------------------------------------------------------- 壊して落ちる


def test_a_new_route_added_without_a_key_is_refused_by_default(tmp_module: Path) -> None:
    """新しい読み口は、許可リストに載せない限り鍵が要る（既定は閉じる）。"""
    app = _make_app(tmp_module / "newroute")

    @app.get("/api/brand-new-read")
    async def brand_new() -> dict[str, str]:  # pragma: no cover - 呼ばれない
        return {"secret": "x"}

    with TestClient(app) as c:
        assert c.get("/api/brand-new-read").status_code == 401
        assert c.get("/api/brand-new-read", headers=AUTH).status_code == 200


def test_the_frozen_list_trips_when_a_keyless_entry_is_added(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """鍵なしの口を許可リストへ足すと、固定の一覧の検査が落ちる（足す事が目に入る）。"""
    grown = dict(read_keys.KEYLESS_ROUTES)
    grown[("GET", "/api/datasets")] = "テスト: わざと足す"
    monkeypatch.setattr(read_keys, "KEYLESS_ROUTES", grown)
    with pytest.raises(AssertionError):
        test_the_allowlist_is_exactly_the_frozen_list()


def test_an_unlisted_non_api_entry_trips_the_surface_check(tmp_module: Path) -> None:
    """ルートでない入口（Mount）を理由なしで足すと検査が落ちる。"""
    from starlette.responses import PlainTextResponse
    from starlette.routing import Mount

    app = _make_app(tmp_module / "mount")

    async def sneaky(scope, receive, send):  # type: ignore[no-untyped-def]
        await PlainTextResponse("data")(scope, receive, send)

    app.router.routes.append(Mount("/sneaky", app=sneaky))
    extra = [p for p in _non_api(app) if p not in read_keys.KEYLESS_NON_API]
    assert extra == ["/sneaky"]


def _open_gate_factory() -> Callable[..., Callable[[], None]]:
    return lambda *a, **k: lambda: None


def test_removing_the_gate_makes_the_per_route_check_fail(
    tmp_module: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """門を外した組み方では、鍵なしの読み口が 200 で答える（上の 1 本ずつの検査が落ちる形）。"""
    monkeypatch.setattr(read_keys, "make_read_gate", _open_gate_factory())
    app = _make_app(tmp_module / "nogate")
    with TestClient(app) as c:
        assert c.get("/api/datasets").status_code == 200  # 門が無い＝鍵なしで答える


# --------------------------------------------------------------------------- 未設定・起動


def test_server_form_refuses_to_start_without_a_key() -> None:
    with pytest.raises(read_keys.ServerKeyMissing) as e:
        read_keys.ensure_server_key(None, single_user=False)
    msg = str(e.value)
    assert msg == read_keys.SERVER_KEY_MISSING_MESSAGE
    assert "/" not in msg.replace("ASTERISM_API_TOKEN", "")  # 絶対パスを出さない
    with pytest.raises(read_keys.ServerKeyMissing):
        read_keys.ensure_server_key("   ", single_user=False)
    read_keys.ensure_server_key("k", single_user=False)
    read_keys.ensure_server_key(None, single_user=True)  # デスクトップは対象外


def test_the_server_entry_exits_with_the_fixed_sentence(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from asterism_api import main as main_mod

    monkeypatch.delenv("ASTERISM_API_TOKEN", raising=False)
    monkeypatch.delenv("ASTERISM_SINGLE_USER", raising=False)
    monkeypatch.setenv("CSV2RDF_REGISTRY_ROOT", "/very/secret/path/registry")
    started: list[Any] = []
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: started.append(1))
    assert main_mod._main(["--port", "1"]) == 2
    err = capsys.readouterr().err
    assert read_keys.SERVER_KEY_MISSING_MESSAGE in err
    assert "/very/secret" not in err
    assert not started  # 起動に進まない


def test_the_server_entry_starts_with_a_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from asterism_api import main as main_mod

    monkeypatch.setenv("ASTERISM_API_TOKEN", "k")
    monkeypatch.setenv("ASTERISM_DATA_ROOT", str(tmp_path))  # 入口は置き場の印を握る
    started: list[Any] = []
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: started.append(1))
    assert main_mod._main(["--port", "1"]) == 0
    assert started


# --------------------------------------------------------------------------- 鍵が未設定（既定は閉じる）


def test_unset_key_closes_every_data_route_by_default(
    tmp_module: Path, closed_when_key_unset: None
) -> None:
    """鍵が未設定なら、データを返す読み口は 503（書き込みの口と同じ形）。鍵なしで残す口は今までどおり。"""
    app = _make_app(tmp_module / "unset", token=None)
    with TestClient(app, raise_server_exceptions=False) as c:
        for path in ("/api/sky", "/api/datasets", "/jobs", "/api/vocab/fit"):
            r = c.get(path)
            assert r.status_code == 503, path
            assert r.json()["detail"] == read_keys.UNSET_MESSAGE
            assert (
                c.get(path, headers=AUTH).status_code == 503
            )  # 比べる相手が無いので、鍵つきも通さない
        assert c.get("/health").status_code == 200
        assert c.get("/api/instance").status_code == 200


def test_the_open_policy_is_only_reachable_from_tests() -> None:
    """鍵が未設定のときの扱いの差し替え口（UNSET_KEY_POLICY）を、製品のコードが触らない（AST）。"""
    import ast

    root = Path(__file__).resolve().parents[2]
    offenders: list[str] = []
    for tree_dir in ("api/src", "mcp/src", "ingest/src", "step0/src", "demo-agent"):
        for f in (root / tree_dir).rglob("*.py"):
            if f.name == "read_keys.py":
                continue
            src = f.read_text(encoding="utf-8")
            if "UNSET_KEY_POLICY" not in src and "refuse_when_key_unset" not in src:
                continue
            for node in ast.walk(ast.parse(src)):
                names = {getattr(node, "id", None), getattr(node, "attr", None)}
                if names & {"UNSET_KEY_POLICY"}:
                    offenders.append(str(f.relative_to(root)))
                if isinstance(node, ast.Constant) and node.value == "UNSET_KEY_POLICY":
                    offenders.append(str(f.relative_to(root)))
    assert not offenders, offenders
    # read_keys.py の中でも、読むのは門の 1 か所だけ（別の所で上書きしない）
    tree = ast.parse((root / "api/src/asterism_api/read_keys.py").read_text(encoding="utf-8"))
    writes = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Name) and n.id == "UNSET_KEY_POLICY" and isinstance(n.ctx, ast.Store)
    ]
    assert len(writes) == 1  # 定義だけ
    # 環境変数では開けない
    assert "environ" not in (root / "api/src/asterism_api/read_keys.py").read_text(encoding="utf-8")


def test_dev_key_is_refused_in_the_server_form() -> None:
    with pytest.raises(read_keys.ServerKeyMissing) as e:
        read_keys.ensure_server_key("local-dev", single_user=False)
    assert str(e.value) == read_keys.DEV_KEY_REFUSED_MESSAGE
    read_keys.ensure_server_key(
        "local-dev", single_user=False, allow_dev_key=True
    )  # 開発の compose
    read_keys.ensure_server_key("local-dev", single_user=True)  # デスクトップは別の仕組み
    read_keys.ensure_server_key("a-real-long-random-key", single_user=False)


# --------------------------------------------------------------------------- 製品の既定・起動・接頭辞・docs


def test_the_product_default_is_closed_in_a_fresh_process() -> None:
    """conftest の差し替えに頼らず、新しいプロセスで import した既定の値そのものを確かめる。"""
    import subprocess
    import sys

    code = (
        "import asterism_api.read_keys as r;"
        "assert r.UNSET_KEY_POLICY is r.refuse_when_key_unset;"
        "import sys;"
        "from fastapi import HTTPException;"
        "\ntry:\n    r.UNSET_KEY_POLICY()\nexcept HTTPException as e:\n    print(e.status_code)\n"
        "else:\n    print('OPEN')"
    )
    out = subprocess.run(
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, check=False
    )
    assert out.stdout.strip() == "503", out.stderr[-300:]


@pytest.mark.product_default
def test_an_app_built_without_a_key_is_closed_for_data_routes(tmp_module: Path) -> None:
    """autouse の差し替えを外した印のテスト: 鍵なしで組んだ build_app の、データを返す口は 503。"""
    assert read_keys.UNSET_KEY_POLICY is read_keys.refuse_when_key_unset
    app = _make_app(tmp_module / "default-closed", token=None)
    with TestClient(app, raise_server_exceptions=False) as c:
        for path in ("/api/sky", "/api/datasets", "/jobs", "/api/vocab/fit", "/docs"):
            assert c.get(path).status_code == 503, path
        assert c.get("/health").status_code == 200  # 鍵なしで残す口は答える


@pytest.mark.product_default
def test_lifespan_refuses_to_start_in_the_server_form_without_a_key(tmp_path: Path) -> None:
    """uvicorn の factory 指定（`build_app` をそのまま呼ぶ）でも、本物の起動（ストアを URL から作る形）の
    lifespan が、鍵が未設定・開発の鍵のままなら起動を失敗にする。"""
    for token, msg in (
        (None, read_keys.SERVER_KEY_MISSING_MESSAGE),
        ("local-dev", read_keys.DEV_KEY_REFUSED_MESSAGE),
    ):
        app = build_app(_settings(tmp_path / str(token), token=token), start_watcher=False)
        with pytest.raises(read_keys.ServerKeyMissing) as e, TestClient(app):
            pass
        assert str(e.value) == msg
        assert str(tmp_path) not in str(e.value)
    # 鍵があれば、この確かめは通る（ストアへ届かず別の理由で落ちてもよい＝鍵の確かめではない）
    s = _settings(tmp_path / "ok", token="a-long-random-key")
    read_keys.ensure_server_key(
        s.api_token, single_user=s.single_user, allow_dev_key=s.allow_dev_key
    )


def test_a_prefixed_router_is_not_taken_for_a_keyless_route(tmp_module: Path) -> None:
    """接頭辞つきで `/health` と同じ形の路線を足しても、鍵なしでは通らない（完全なパスで引く）。"""
    from fastapi import APIRouter

    app = _make_app(tmp_module / "prefix")
    router = APIRouter()

    @router.get("/health")
    async def sneaky() -> dict[str, str]:
        return {"secret": "x"}

    @router.get("/describe")
    async def sneaky2() -> dict[str, str]:
        return {"secret": "x"}

    app.include_router(router, prefix="/v1")
    with TestClient(app) as c:
        assert c.get("/health").status_code == 200  # 本物の /health は鍵なしのまま
        assert c.get("/v1/health").status_code == 401
        assert c.get("/v1/describe").status_code == 401
        assert c.get("/v1/health", headers=AUTH).status_code == 200
    # 表の完全なパスは、検査の走査と同じ関数
    paths = {p for p, _ in read_keys.flatten_routes(app.routes)}
    assert {"/v1/health", "/v1/describe", "/health"} <= paths


def test_the_api_description_pages_need_the_key(keyed_client: TestClient) -> None:
    """/docs・/redoc・/openapi.json は、サーバの形では鍵が要る（口の一覧と欄の定義を鍵なしで配らない）。"""
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert keyed_client.get(path).status_code == 401, path
        assert keyed_client.get(path, headers=AUTH).status_code == 200, path
    assert "/openapi.json" not in read_keys.KEYLESS_NON_API
    assert "/docs" not in read_keys.KEYLESS_NON_API
