"""同じ入口の ``/demo/*`` の中継（P0 Step 4c）。

``demo-agent`` は内側の部品で、鍵を確かめない。**鍵は api の入口（アプリ全体の読み口の門
``read_keys``）が確かめ、通った要求だけをここから ``demo-agent`` へ渡す**。``demo-agent`` の
ポートへ直に届く形は残さない（デスクトップ＝子プロセスを loopback で・サーバ＝内部の網だけ・
デモの compose＝ホストのポートを公開しない）。鍵そのものは ``demo-agent`` へ渡さない。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from asterism import loopback_auth
from fastapi import APIRouter, Request
from starlette.responses import JSONResponse, Response

from asterism_api.llm_roles import PLAIN_HEADERS, answer_headers

logger = logging.getLogger(__name__)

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


USAGE_HEADER = "x-asterism-usage"
_USAGE_INT_KEYS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
_USAGE_MAX_HEADER = 2048
_USAGE_MAX_TOKENS = 10**9


def parse_usage_header(value: str | None) -> dict[str, Any] | None:
    """demo-agent が返事に添える使用量のヘッダ（JSON）を読む。壊れた・足りない・範囲外は None
    （記録しないだけ。返事は壊さない）。"""
    if not value or len(value) > _USAGE_MAX_HEADER:
        return None
    try:
        raw = json.loads(value)
    except ValueError:
        return None
    if not isinstance(raw, dict):
        return None
    provider, model = raw.get("provider"), raw.get("model_id")
    if not (isinstance(provider, str) and isinstance(model, str) and provider and model):
        return None
    out: dict[str, Any] = {"provider": provider[:80], "model_id": model[:200]}
    for k in _USAGE_INT_KEYS:
        v = raw.get(k, 0)
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= _USAGE_MAX_TOKENS:
            return None
        out[k] = v
    if sum(out[k] for k in _USAGE_INT_KEYS) <= 0:
        return None
    return out


async def record_usage(
    headers: Any,
    status_code: int,
    on_usage: Callable[[dict[str, Any]], Awaitable[None]] | None,
) -> None:
    """demo-agent の返事のヘッダ ``X-Asterism-Usage`` を読んで、1 回の Ask につき 1 行だけ記録する
    （**api が demo-agent を呼ぶ全部の道がこの 1 つの関数を使う**: ``/demo/*`` の中継・チャットの
    「答えて」）。ヘッダが無い・壊れている・200 でない・記録が失敗するときは、
    記録しないだけで答えは壊さない。
    ヘッダは呼び手の返事へは渡さない（読んだら終わり）。"""
    if on_usage is None or status_code != 200:
        return
    event = parse_usage_header(headers.get(USAGE_HEADER))
    if event is None:
        return
    try:
        await on_usage(event)
    except Exception:  # best-effort — 記録の失敗で答えを壊さない
        logger.warning("demo-agent: recording the Ask usage failed", exc_info=True)


def create_demo_relay(
    demo_base_url: str,
    client: httpx.AsyncClient | None = None,
    on_usage: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> APIRouter:
    """Same-origin ``/demo/*`` relay — the in-process equivalent of prod caddy's
    ``reverse_proxy /demo/* demo-agent:8090`` (no prefix strip).

    The prod SPA is built with ``VITE_DEMO_AGENT_URL='/'`` and fetches
    ``/demo/*`` on its own origin; this router forwards those calls to the
    demo-agent child. Only the Ask contract headers are forwarded — notably
    NOT the injected ``X-Asterism-Token`` (the child must never receive the
    write token). ``/demo/ask`` may run several blocking LLM calls with no
    internal timeout, so the read timeout is unlimited.

    Ask の使用量（P0 Step 4c）: demo-agent は鍵を持たず api を呼ばない。返事のヘッダ
    ``X-Asterism-Usage`` に使用量を添えるだけで、**この中継が読んで ``on_usage`` で api の中で
    記録し、画面へ渡す返事からは落とす**（返事の本文・状態は変えない）。ヘッダが無い・壊れている・
    記録が失敗するときは、記録しないだけで返事は壊さない。
    """
    # ``auth``: デスクトップでは、子（demo-agent）の口に起動ごとの合言葉が掛かっている。宛先の
    # 出どころが登録と同じときだけ付く（asterism.loopback_auth）。サーバの形では何も付かない。
    http = client or httpx.AsyncClient(
        base_url=demo_base_url,
        timeout=httpx.Timeout(connect=5.0, read=None, write=30.0, pool=None),
        auth=loopback_auth.BearerAuth(),
        mounts=loopback_auth.DIRECT_MOUNTS,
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
        if request.method == "POST" and path == "ask":
            await record_usage(upstream.headers, upstream.status_code, on_usage)
        return Response(
            content=upstream.content,
            status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type"),
        )

    return router
