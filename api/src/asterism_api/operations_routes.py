"""``GET /api/operations`` — 操作の目録（外の MCP を呼ぶ道の説明・O0）。

正は ``asterism.operation_catalog``（design.md §24.5・ADR operation-catalog.md）。読み取りだけ・
認証なし（秘密を含まない閉じた定義だけ。サーバ名・道具名・起動コマンドは入っていない）。

**説明だけ。** ここから操作は実行できない。呼び口（``mcp_client_routes``・``source_push``・
``knowledge_copy``）はこの目録を読まない。

返り ``{operations, kinds, source}``: ``source`` は ``"store"``（ストアの正本）か ``"code"``
（ストアが無い・空・壊れているときのコードの目録）。MCP の ``list_operations`` と同じ形。
"""

from __future__ import annotations

from typing import Any

from asterism import operation_store
from fastapi import FastAPI, Request


def register_operations(app: FastAPI) -> None:
    @app.get("/api/operations")
    async def operations_list(request: Request) -> dict[str, Any]:
        return await operation_store.listing(getattr(request.app.state, "client", None))
