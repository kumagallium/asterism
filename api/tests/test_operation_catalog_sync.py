"""操作の目録の行が、今の呼び口のコードとずれていないかを見張る（O0）。

行は説明用で、実行の根拠ではない（呼び口は目録を読まない）。だから写しがずれても何も
壊れず、気づけない。ここで落とす。"""

from __future__ import annotations

import dataclasses
import inspect
from pathlib import Path

import pytest
from asterism import operation_catalog as oc
from fastapi.testclient import TestClient

from asterism_api import knowledge_copy, knowledge_import, mcp_client_routes, source_push
from asterism_api.main import build_app
from asterism_api.mcp_client import (
    McpToolError,
    SourceProvider,
    parse_source_file,
    parse_source_items,
)

from .test_local import _LOCAL_URL, _TEST_TOKEN, _fake_oxigraph, _settings


def test_rows_are_exactly_the_source_provider_roles() -> None:
    fields = {f.name for f in dataclasses.fields(SourceProvider)}
    assert set(oc.roles()) == fields


def test_screen_rows_match_the_call_allowlist() -> None:
    by_role = {o["target_role"]: o for o in oc.OPERATIONS}
    screen = {o["target_role"] for o in oc.OPERATIONS if "screen" in o["callers"]}
    assert screen == set(mcp_client_routes.CALL_ARGS_ALLOWED)
    for role, allowed in mcp_client_routes.CALL_ARGS_ALLOWED.items():
        assert {a["name"] for a in by_role[role]["args"] if a["screen"]} == allowed
    # 画面の口から呼べない行は、画面から渡せる引数を持たない
    for o in oc.OPERATIONS:
        if "screen" not in o["callers"]:
            assert not [a for a in o["args"] if a["screen"]]


def test_arguments_the_code_sends_are_in_the_rows() -> None:
    by_role = {o["target_role"]: o for o in oc.OPERATIONS}
    # add: source_push が道具に渡す 3 つ（書き戻しの dict の "name" と取り違えない書き方で見る）
    push = inspect.getsource(source_push)
    assert {a["name"] for a in by_role["add"]["args"]} == {"bytes_base64", "name", "mimeType"}
    for sent in ('"bytes_base64": payload', '"name": label,', '"mimeType": mimetypes'):
        assert sent in push, sent
    # get: 内部の呼び出しは id と inline: True
    get_src = inspect.getsource(mcp_client_routes.McpServerRegistry.get_source_file)
    assert '{"id": file_id, "inline": True}' in get_src
    inline = next(a for a in by_role["get"]["args"] if a["name"] == "inline")
    assert inline["fixed"] == "true"
    # list: 内部の呼び出しは exts と limit（既定の件数で切られないように上限を渡す）
    list_src = inspect.getsource(mcp_client_routes.McpServerRegistry.list_source_items)
    assert '{"exts": [e.lower() for e in exts], "limit": SOURCE_LIST_LIMIT}' in list_src
    # knowledge: 引数なし（写す口・入れる口の 2 か所とも）
    assert by_role["knowledge"]["args"] == []
    assert "reg.client, server, tool, {}" in inspect.getsource(knowledge_copy)
    assert "tool, {}" in inspect.getsource(knowledge_import)


def _payload(rows: list[dict], prefix: str = "") -> dict:
    """行の ``returns`` の必須の欄だけで作った、相手の返りの最小の形。"""
    out = {}
    for r in rows:
        if r["required"] and r["path"].startswith(prefix):
            key = r["path"][len(prefix) :]
            out[key] = "eA==" if key == "bytes_base64" else "x"
    return out


def test_required_return_fields_are_what_the_parsers_require() -> None:
    by_role = {o["target_role"]: o for o in oc.OPERATIONS}
    # list: 必須の欄だけの行は読める。必須の欄を 1 つ欠くと、その行は飛ばされる
    item = _payload(by_role["list"]["returns"], "items[].")
    assert set(item) == {"id", "name"}
    assert len(parse_source_items({"items": [item]})) == 1
    for key in item:
        assert parse_source_items({"items": [{k: v for k, v in item.items() if k != key}]}) == []
    # get: 必須の欄だけで読める。1 つ欠くと失敗
    file = _payload(by_role["get"]["returns"])
    assert set(file) == {"id", "name", "bytes_base64"}
    assert parse_source_file(file).data == b"x"
    for key in file:
        with pytest.raises(McpToolError):
            parse_source_file({k: v for k, v in file.items() if k != key})
    # 行に書いた返りの欄は、読み手が実際に読む欄
    items_src = inspect.getsource(parse_source_items)
    for r in by_role["list"]["returns"]:
        assert f'"{r["path"].removeprefix("items[].")}"' in items_src, r["path"]
    file_src = inspect.getsource(parse_source_file)
    for r in by_role["get"]["returns"]:
        assert f'"{r["path"]}"' in file_src, r["path"]
    # add: id が無ければ失敗・duplicate は合流の印
    push = inspect.getsource(source_push)
    assert {r["path"]: r["required"] for r in by_role["add"]["returns"]} == {
        "id": True,
        "duplicate": False,
    }
    assert 'data.get("id")' in push and 'data.get("duplicate") is True' in push


def test_the_write_road_goes_only_to_the_home_after_confirm() -> None:
    add = next(o for o in oc.OPERATIONS if o["target_role"] == "add")
    push = inspect.getsource(source_push)
    assert add["target_server"] == "home" and "source_home()" in push
    assert add["approval"] == "pass" and "send_originals()" in push
    # /call の許可の一覧に add は無い（HTTP からは呼べない）
    assert "add" not in mcp_client_routes.CALL_ARGS_ALLOWED


def test_the_callers_do_not_read_the_catalog() -> None:
    # 行は実行の根拠にしない: 呼び口のモジュールは目録を import しない
    from asterism_api import mcp_client

    for mod in (mcp_client_routes, mcp_client, source_push, knowledge_copy, knowledge_import):
        src = inspect.getsource(mod)
        assert "operation_catalog" not in src and "operation_store" not in src, mod.__name__


def test_get_api_operations_returns_the_rows(tmp_path: Path) -> None:
    app = build_app(_settings(tmp_path), oxigraph_client=_fake_oxigraph(), start_watcher=False)
    with TestClient(app, base_url=_LOCAL_URL) as client:
        assert client.get("/api/operations").status_code == 401  # 鍵が要る（P0 Step 4c）
        r = client.get("/api/operations", headers={"X-Asterism-Token": _TEST_TOKEN})
    assert r.status_code == 200
    body = r.json()
    # 偽のストアは空を返すので、コードの目録に戻る
    assert body["source"] == "code"
    assert [o["name"] for o in body["operations"]] == [o["name"] for o in oc.OPERATIONS]
    assert body["kinds"] == oc.catalog_to_json()["kinds"]
