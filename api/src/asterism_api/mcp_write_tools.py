"""Write tools for the app's own ``/mcp`` endpoint (local / single-user mode).

The standalone MCP server (``asterism_mcp.server.build_server``) stays
read-only: it is the security boundary in front of the hosted store. A tool
that grows a dataset lives only here, on the endpoint the app mounts for its
one local user.

Step 4b（ADR proposal-confirmation-model.md §14）: these tools carry **no store client and no app
key**. They deliver a *proposal* to the app's inbox (``POST /api/inbox/rows``) over ASGI, from a
loopback client; the inbox does the ingest / promote and writes the round record. The tool's answer
is the inbox's answer, unchanged.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx


def _inbox_client(app: Any) -> httpx.AsyncClient:
    """アプリの受け口を叩く client（ASGI・loopback から来た要求）。鍵は付けない。"""
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 0)),
        base_url="http://127.0.0.1",
        timeout=httpx.Timeout(600, connect=10),
    )


async def _deliver(
    get_app: Callable[[], Any], dataset_id: str, payload: dict[str, Any]
) -> dict[str, Any]:
    """提案を受け口へ届け、受け口の答えをそのまま返す（失敗も ``{dataset_id, error, status}``）。"""
    try:
        async with _inbox_client(get_app()) as http:
            res = await http.post("/api/inbox/rows", json={"dataset_id": dataset_id, **payload})
    except httpx.HTTPError as exc:
        error = f"inbox unreachable: {type(exc).__name__}"
        return {"dataset_id": dataset_id, "error": error, "status": 503}
    try:
        data = res.json()
    except ValueError:
        return {"dataset_id": dataset_id, "error": res.text[:300], "status": res.status_code}
    if res.status_code == 422:  # 決まった形でない
        return {"dataset_id": dataset_id, "error": "invalid proposal shape", "status": 400}
    if res.status_code != 200:
        detail = data.get("detail") if isinstance(data, dict) else data
        code = detail.get("code") if isinstance(detail, dict) else None
        if isinstance(detail, dict):
            detail = detail.get("message") or str(detail)
        failed: dict[str, Any] = {
            "dataset_id": dataset_id,
            "error": str(detail),
            "status": res.status_code,
        }
        if isinstance(code, str):
            failed["code"] = code
        return failed
    return data  # type: ignore[no-any-return]


def register_write_tools(mcp: Any, *, get_app: Callable[[], Any]) -> None:
    """Register the write tools on a FastMCP ``mcp``.

    ``get_app`` is called at tool-call time (the app exists once built). The tools hold neither a
    store client nor the app's key: they call the app's inbox (``POST /api/inbox/rows``).
    """

    @mcp.tool(
        name="append_rows",
        description=(
            "Append new rows to a PROMOTED dataset's live graph. Generic: any "
            "dataset whose design reads JSON array files. The dataset's design "
            "is not changed; a row identical to one already sent is not "
            "added again (the batch is idempotent); a changed row with the same "
            "id is added alongside — replacing is not supported. The first design is "
            "approved by a "
            "person in the app (attach a file in the chat); this tool only grows it. "
            "``file_name`` is the design's source name (e.g. judgments.json); "
            "``rows`` is a list of flat JSON objects, one per record; "
            "``child_files`` maps other source names (e.g. rule_terms.json) to "
            "their rows, appended in the same call. Re-sending the same rows "
            "is a no-op (idempotent_replay). Failures are returned as "
            "{dataset_id, error, status}, never raised."
        ),
    )
    async def _append_rows(
        dataset_id: str,
        file_name: str,
        rows: list[dict[str, Any]],
        child_files: dict[str, list[dict[str, Any]]] | None = None,
    ) -> dict[str, Any]:
        return await _deliver(
            get_app,
            dataset_id,
            {
                "op": "append",
                "file_name": file_name,
                "rows": rows,
                "child_files": child_files,
            },
        )

    # 後で要ること（source_origins が main に入ったら）: 全置換のあと、置き換えたファイル名の
    # source_origins の行だけ sha256 を作り直す（home は付けない）。
    @mcp.tool(
        name="resync_rows",
        description=(
            "Replace a PUBLISHED dataset's whole source set and rebuild its citable graph "
            "(re-ingest + promote) — the idempotent full resync. Use when rows "
            "changed or disappeared at the origin; append_rows only adds. "
            "``files`` maps each source name (must end with .json, e.g. "
            "judgments.json) to ALL its rows (a flat JSON object per record; an "
            "empty list means that kind has 0 rows). Files not listed are "
            "dropped from the source. IRIs stay the same because they come from "
            "the row ids; the old version is retired. During the rebuild "
            "append_rows answers 409 until promote completes. The first design is "
            "approved by a person in the app; an unpublished dataset, or all-empty "
            "files, is refused. The rebuild runs to completion even if this call "
            "is cancelled; call again to see the result. Returns "
            "{dataset_id, version, triples, promoted}; failures are returned as "
            "{dataset_id, error, status}, never raised."
        ),
    )
    async def _resync_rows(
        dataset_id: str,
        files: dict[str, list[dict[str, Any]]],
    ) -> dict[str, Any]:
        return await _deliver(
            get_app,
            dataset_id,
            {"op": "resync", "files": files},
        )
