"""``register_records(app, cfg, write_auth=…)`` — 記録を引く口（内側・鍵が要る）。

ADR ``docs/architecture/proposal-confirmation-model.md`` の「引く口」。読むだけ。

* ``GET /api/records`` — 確かめの行（どの入口でも同じ形）。絞り方: 何を・どの入口とまとまり・
  いつ・言葉と種類・ページ
* ``GET /api/records/placements`` — 置いた記録の行（事実・種類・いつ）
* ``GET /api/records/facts/{id}`` — 1 つの事実の提案・確かめ・置いた記録・結びと、2 つの軸の今の状態
* ``POST /api/records/backfill`` — 型の前からある物に記録を付ける（Step 3・既定は下見）。
  :mod:`asterism_api.records_backfill`
* ``GET /api/records/check`` — 検査。X1（ストアと置いた記録）・X2（書きかけ）・
  X3（台帳で確認済みなのに確かめが無い）・R1（確かめはあるのに置かれていない）・R2（置かれているが確かめが無い）・R3（取り下げたのに公開へ戻った版）

鍵は書き込みの鍵と同じ依存（``write_auth``）。デスクトップは、今の単一ユーザーの扱いのまま。
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from asterism import record_store
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse

if TYPE_CHECKING:  # pragma: no cover
    from asterism_api.main import Settings

__all__ = ["register_records"]

logger = logging.getLogger(__name__)


def register_records(
    app: FastAPI, cfg: Settings | None = None, *, write_auth: Sequence[Any] = ()
) -> None:
    from asterism_api.records_backfill import register_backfill

    register_backfill(app, cfg, write_auth=write_auth)

    def _client(request: Request) -> Any:
        client = getattr(request.app.state, "client", None)
        if client is None:
            raise HTTPException(503, "store is not available")
        return client

    @app.get("/api/records", dependencies=list(write_auth))
    async def records_list(
        request: Request,
        fact: str | None = Query(None, description="事実の ID"),
        entry: str | None = Query(None, description="入口"),
        batch: str | None = Query(None, description="まとまりの鍵"),
        verb: str | None = Query(None, description="言葉"),
        kind: str | None = Query(None, description="確かめの種類"),
        since: str | None = Query(None),
        until: str | None = Query(None),
        limit: int = Query(100, ge=0, le=1000),
        offset: int = Query(0, ge=0),
    ) -> JSONResponse:
        try:
            rows = await record_store.list_confirmations(
                _client(request),
                fact=fact,
                entry=entry,
                batch=batch,
                verb=verb,
                kind=kind,
                since=since,
                until=until,
                limit=limit,
                offset=offset,
            )
        except HTTPException:
            raise
        except Exception as exc:
            logger.warning("records list failed", exc_info=True)
            raise HTTPException(502, f"records read failed: {exc}") from exc
        return JSONResponse({"rows": rows, "limit": limit, "offset": offset})

    @app.get("/api/records/placements", dependencies=list(write_auth))
    async def records_placements(
        request: Request,
        fact: str | None = Query(None),
        kind: str | None = Query(None, description="事実の種類"),
        since: str | None = Query(None),
        until: str | None = Query(None),
        limit: int = Query(100, ge=0, le=1000),
        offset: int = Query(0, ge=0),
    ) -> JSONResponse:
        try:
            rows = await record_store.list_placements(
                _client(request),
                fact=fact,
                kind=kind,
                since=since,
                until=until,
                limit=limit,
                offset=offset,
            )
        except HTTPException:
            raise
        except Exception as exc:
            logger.warning("records placements failed", exc_info=True)
            raise HTTPException(502, f"records read failed: {exc}") from exc
        return JSONResponse({"rows": rows, "limit": limit, "offset": offset})

    @app.get("/api/records/facts/{fact_id}", dependencies=list(write_auth))
    async def records_fact(request: Request, fact_id: str) -> JSONResponse:
        try:
            out = await record_store.fact_detail(_client(request), fact_id)
        except HTTPException:
            raise
        except Exception as exc:
            logger.warning("records fact failed", exc_info=True)
            raise HTTPException(502, f"records read failed: {exc}") from exc
        if out.get("fact") is None and not (out["proposals"] or out["placements"]):
            raise HTTPException(404, f"fact {fact_id!r} not found")
        return JSONResponse(out)

    @app.get("/api/records/check", dependencies=list(write_auth))
    async def records_check(
        request: Request,
        deep: int = Query(0, ge=0, le=1, description="1 = also run X5 (c) (slow)"),
    ) -> JSONResponse:
        try:
            reader = None
            backfill_reader = None
            confirmer = ("person", "local-user")
            if cfg is not None and getattr(cfg, "registry_root", None) is not None:
                from asterism_api import record_tickets
                from asterism_api.knowledge_review import make_ledger_reader
                from asterism_api.records_backfill import make_backfill_reader

                reader = make_ledger_reader(cfg.registry_root)
                backfill_reader = make_backfill_reader(cfg.registry_root) if deep else None
                confirmer = record_tickets.confirmer(bool(getattr(cfg, "single_user", True)))
            out = await record_store.check(
                _client(request),
                backfill_reader=backfill_reader,
                confirmer=confirmer,
                ledger_reader=reader,
                chat_reader=getattr(request.app.state, "record_chat_reader", None),
                sweep_reasons=getattr(request.app.state, "record_sweep_reasons", None),
            )
        except HTTPException:
            raise
        except Exception as exc:
            logger.warning("records check failed: %s", type(exc).__name__)
            raise HTTPException(502, "records check failed") from exc
        return JSONResponse(out)
