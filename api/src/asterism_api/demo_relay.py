"""同じ入口の ``/demo/*`` の中継（P0 Step 4c）。

``demo-agent`` は内側の部品で、鍵を確かめない。**鍵は api の入口（アプリ全体の読み口の門
``read_keys``）が確かめ、通った要求だけをここから ``demo-agent`` へ渡す**。``demo-agent`` の
ポートへ直に届く形は残さない（デスクトップ＝子プロセスを loopback で・サーバ＝内部の網だけ・
デモの compose＝ホストのポートを公開しない）。鍵そのものは ``demo-agent`` へ渡さない。
"""

from __future__ import annotations

import httpx
from fastapi import APIRouter, Request
from starlette.responses import JSONResponse, Response

from asterism_api.llm_roles import PLAIN_HEADERS, answer_headers

_DEMO_FORWARD_HEADERS = frozenset(
    {
        "accept",
        "content-type",
        "x-api-key",
        "x-llm-provider",
        "x-llm-model",
        "x-llm-api-base",
        "x-llm-max-tokens",
    }
)


def _safe_relay_path(path: str, raw_path: bytes | None) -> bool:
    """``/demo/`` の下に収まるパスか。``..``・``.``・空の区切り・バックスラッシュ・
    エンコードされた区切り（``%2f``・``%5c``）・解いても ``%`` が残る形は、通さない。"""
    if raw_path is not None:
        low = raw_path.lower()
        if b"%2f" in low or b"%5c" in low:
            return False
    if "\\" in path or "%" in path or "\x00" in path:
        return False
    return all(seg not in ("", ".", "..") for seg in path.split("/"))


def create_demo_relay(demo_base_url: str, client: httpx.AsyncClient | None = None) -> APIRouter:
    """Same-origin ``/demo/*`` relay — the in-process equivalent of prod caddy's
    ``reverse_proxy /demo/* demo-agent:8090`` (no prefix strip).

    The prod SPA is built with ``VITE_DEMO_AGENT_URL='/'`` and fetches
    ``/demo/*`` on its own origin; this router forwards those calls to the
    demo-agent child. Only the Ask contract headers are forwarded — notably
    NOT the injected ``X-Asterism-Token`` (the child must never receive the
    write token). ``/demo/ask`` may run several blocking LLM calls with no
    internal timeout, so the read timeout is unlimited.
    """
    http = client or httpx.AsyncClient(
        base_url=demo_base_url,
        timeout=httpx.Timeout(connect=5.0, read=None, write=30.0, pool=None),
    )
    router = APIRouter()

    @router.api_route("/demo/{path:path}", methods=["GET", "POST"])
    async def relay(path: str, request: Request) -> Response:
        # 解いたあとのパスが /demo/ の外へ出る形（.. ・空の区切り・エンコードされた区切り）は、
        # 上流へ送らず 400。
        if not _safe_relay_path(path, request.scope.get("raw_path")):
            return JSONResponse({"error": "bad demo path"}, status_code=400)
        headers = {
            name: value
            for name, value in request.headers.items()
            if name.lower() in _DEMO_FORWARD_HEADERS and name.lower() not in PLAIN_HEADERS
        }
        # Ask は「答える AI」（design §21）。その組を X-LLM-* に畳んで渡す
        headers.update(answer_headers(request.headers))
        body = await request.body()
        try:
            upstream = await http.request(
                request.method,
                f"/demo/{path}",
                params=request.url.query or None,
                content=body or None,
                headers=headers,
            )
        except httpx.HTTPError as exc:
            return JSONResponse({"error": f"demo-agent unreachable: {exc}"}, status_code=502)
        return Response(
            content=upstream.content,
            status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type"),
        )

    return router
