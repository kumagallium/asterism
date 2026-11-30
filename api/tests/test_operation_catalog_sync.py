"""操作の目録の行が、今の呼び口のコードとずれていないかを見張る（O0）。

行は説明用で、実行の根拠ではない（呼び口は目録を読まない）。だから写しがずれても何も
壊れず、気づけない。ここで落とす。"""

from __future__ import annotations

import dataclasses
import inspect
from pathlib import Path

from asterism import operation_catalog as oc
from fastapi.testclient import TestClient

from asterism_api import knowledge_copy, mcp_client_routes, source_push
from asterism_api.main import build_app
from asterism_api.mcp_client import SourceProvider

from .test_local import _LOCAL_URL, _fake_oxigraph, _settings


def test_rows_are_exactly_the_source_provider_roles() -> None:
    fields = {f.name for f in dataclasses.fields(SourceProvider)}
    assert set(oc.roles()) == fields


def test_screen_rows_match_the_call_allowlist() -> None:
    by_role = {o["target_role"]: o for o in oc.OPERATIONS}
    screen = {o["target_role"] for o in oc.OPERATIONS if o["caller"] == "screen"}
    assert screen == set(mcp_client_routes.CALL_ARGS_ALLOWED)
    for role, allowed in mcp_client_routes.CALL_ARGS_ALLOWED.items():
        assert {a["name"] for a in by_role[role]["args"] if a["screen"]} == allowed
    # 画面の口から呼べない行は、画面から渡せる引数を持たない
    for o in oc.OPERATIONS:
        if o["caller"] != "screen":
            assert not [a for a in o["args"] if a["screen"]]


def test_arguments_the_code_sends_are_in_the_rows() -> None:
    by_role = {o["target_role"]: o for o in oc.OPERATIONS}
    # add: source_push が実際に渡す引数の名前
    push = inspect.getsource(source_push)
    for arg in by_role["add"]["args"]:
        assert f'"{arg["name"]}":' in push, arg["name"]
    # get: 内部の呼び出しは id と inline: True
    get_src = inspect.getsource(mcp_client_routes.McpServerRegistry.get_source_file)
    assert '{"id": file_id, "inline": True}' in get_src
    inline = next(a for a in by_role["get"]["args"] if a["name"] == "inline")
    assert inline["fixed"] == "true"
    # list: 内部の呼び出しは exts だけ
    list_src = inspect.getsource(mcp_client_routes.McpServerRegistry.list_source_items)
    assert '{"exts": [e.lower() for e in exts]}' in list_src
    # knowledge: 引数なし
    assert by_role["knowledge"]["args"] == []
    assert "reg.client, server, tool, {}" in inspect.getsource(knowledge_copy)


def test_the_callers_do_not_read_the_catalog() -> None:
    # 行は実行の根拠にしない: 呼び口のモジュールは目録を import しない
    from asterism_api import knowledge_import, mcp_client

    for mod in (mcp_client_routes, mcp_client, source_push, knowledge_copy, knowledge_import):
        src = inspect.getsource(mod)
        assert "operation_catalog" not in src and "operation_store" not in src, mod.__name__


def test_get_api_operations_returns_the_rows(tmp_path: Path) -> None:
    app = build_app(_settings(tmp_path), oxigraph_client=_fake_oxigraph(), start_watcher=False)
    with TestClient(app, base_url=_LOCAL_URL) as client:
        r = client.get("/api/operations")
    assert r.status_code == 200
    body = r.json()
    # 偽のストアは空を返すので、コードの目録に戻る
    assert body["source"] == "code"
    assert [o["name"] for o in body["operations"]] == [o["name"] for o in oc.OPERATIONS]
    assert body["kinds"] == oc.catalog_to_json()["kinds"]
