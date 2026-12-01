"""Serve the MCP endpoint from the app itself, at ``/mcp``.

Why this exists
---------------
The MCP tools already ship in the desktop bundle, but reaching them meant
spawning ``asterism_mcp.server`` as a *separate* stdio subprocess — which
forces the person registering the server to supply, by hand:

* the interpreter path inside ``Asterism.app`` (the bundled console script's
  shebang points at the build machine),
* ``CSV2RDF_REGISTRY_ROOT`` (``<data home>/sources/registry`` — not the data
  home itself),
* ``CSV2RDF_OXIGRAPH_URL`` — whose port :func:`asterism_api.local._free_port`
  picks fresh on *every* launch, so any value written into a client config is
  stale after the next restart.

None of those are knowable without reading this source tree. Mounted here they
are not asked at all: the app already holds them, and the endpoint rides the
same fixed port as the SPA the user is looking at. Registration collapses to
one URL — ``http://127.0.0.1:8765/mcp`` — which is the whole point (ADR
mcp-endpoint-on-the-app.md).

Scope: local / single-user mode only. The hosted deployment keeps the separate
MCP front container, where the store↔MCP split is the security boundary (ADR
store-mcp-split.md); nothing here changes that app.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fastapi import FastAPI

    from asterism_api.main import Settings

logger = logging.getLogger(__name__)

MCP_PATH = "/mcp"


class _FixedPathApp:
    """Call ``app`` as if the request had arrived at ``path``.

    Starlette's ``Mount("/mcp", …)`` only matches ``/mcp/**`` — a bare ``/mcp``
    falls through to ``redirect_slashes`` and answers 307. A 307 preserves
    method and body, so *some* MCP clients survive it, but the URL we hand out
    must work in the client that does not follow redirects on POST. So the
    exact path gets its own route, and this shim rewrites the scope the way a
    Mount would have.
    """

    def __init__(self, app: Any, path: str, mount_path: str) -> None:
        self._app = app
        self._path = path
        self._mount_path = mount_path

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") == "http":
            scope = dict(
                scope,
                path=self._path,
                root_path=scope.get("root_path", "") + self._mount_path,
            )
        await self._app(scope, receive, send)


class _McpDoor:
    """``/mcp`` の入口の門（P0 Step 4c）。MCP の層に認証は無いので、入口で断る。

    * 単一ユーザーの形（デスクトップ）: 相手が loopback **かつ** ``Host`` が loopback の名前の
      ときだけ通す。
      ほかは 403（鍵を持っていても通さない。0.0.0.0 に bind しても LAN から届かない）。
      判定は「loopback の要求にだけ鍵を足す」のと同じ関数（``loopback.py``）。
    * それ以外の形: 鍵が要る（無ければ 401）。
    """

    def __init__(self, app: Any, get_settings: Any) -> None:
        self._app = app
        self._get_settings = get_settings

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") in ("http", "websocket"):
            from starlette.responses import JSONResponse

            from asterism_api.loopback import host_is_loopback, is_loopback_client

            cfg = self._get_settings()
            refusal: tuple[int, str] | None = None
            if cfg.single_user:
                if not (is_loopback_client(scope.get("client")) and host_is_loopback(scope)):
                    refusal = (403, "このアドレスからは開けません。")
            else:
                from asterism_api.main import _write_credential_ok

                hdr = {
                    k.decode("latin-1").lower(): v.decode("latin-1")
                    for k, v in scope.get("headers", [])
                }
                presented = (hdr.get("authorization"), hdr.get("x-asterism-token"))
                if not _write_credential_ok(cfg, *presented):
                    refusal = (401, "利用許可コードが違います")
            if refusal is not None:
                if scope["type"] == "http":
                    body = {"detail": refusal[1]}
                    await JSONResponse(body, status_code=refusal[0])(scope, receive, send)
                else:
                    await send({"type": "websocket.close", "code": 1008})
                return
        await self._app(scope, receive, send)


def attach_mcp(app: FastAPI, settings: Settings | None = None) -> bool:
    """Mount the MCP streamable-HTTP endpoint on ``app`` at ``/mcp``.

    Returns False (and logs why) when the MCP tools are not installed — an api
    venv without the ``local`` extra must still start, minus this endpoint.

    Two routes are appended, both before the SPA catch-all mount that
    ``build_local_app`` adds afterwards: an exact ``/mcp`` (via
    :class:`_FixedPathApp`) and ``/mcp/**`` for clients that write the trailing
    slash. The session manager's lifespan is chained onto the app's own — the
    streamable-HTTP transport refuses to serve without it.
    """
    try:
        from asterism_mcp.server import build_server
    except ImportError as exc:  # pragma: no cover - depends on install extras
        logger.warning(
            "MCP endpoint disabled: %s — install with: uv pip install -e '.[local]'",
            exc,
        )
        return False

    from starlette.routing import Mount, Route

    from asterism_api.mcp_write_tools import register_write_tools
    from asterism_api.outer_routes import reader_of

    # アプリ内の /mcp の読む道具は、外側のストアを戸口と同じ読み手・同じ範囲で読む
    # （HTTP は挟まない）。
    # 外側が出来るまでは、道具の呼び出しが 503「準備中」で失敗する（内側へは読みに行かない）。
    reader_cache: dict[str, Any] = {}

    def _get_store() -> Any:
        door = app.state.outer_door
        if reader_cache.get("door") is not door:
            reader_cache["door"] = door
            reader_cache["store"] = reader_of(door)
        return reader_cache["store"]

    server = build_server(get_store=_get_store)
    # 書き込みツールはアプリ内の /mcp だけ（単独の MCP サーバは読み取り専用のまま）。
    register_write_tools(server, get_app=lambda: app)
    mcp_app = server.http_app(path="/")

    def _settings() -> Settings:
        from asterism_api.main import Settings as _S

        return settings if settings is not None else _S()

    door = lambda inner: _McpDoor(inner, _settings)  # noqa: E731

    app.router.routes.append(
        Route(
            MCP_PATH,
            endpoint=door(_FixedPathApp(mcp_app, "/", MCP_PATH)),
            methods=["GET", "POST", "DELETE"],
        )
    )
    app.router.routes.append(Mount(MCP_PATH, app=door(mcp_app)))

    outer = app.router.lifespan_context

    @asynccontextmanager
    async def with_mcp(app_: FastAPI) -> AsyncIterator[None]:
        async with mcp_app.lifespan(app_), outer(app_):
            yield

    app.router.lifespan_context = with_mcp
    return True
