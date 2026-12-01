"""``/api/relations`` — 関係の目録（組み込み＋人が足した関係）。

正は ``asterism.relation_catalog``（design.md §23.13・ADR relation-catalog.md）。

* ``GET /api/relations`` — 読み取り・認証なし（秘密を含まない閉じた定義だけ）。既定は組み込み＋
  足した関係（重ねた目録）。足した関係が 0 件なら組み込みだけの目録と同じ。``?source=store`` は
  ストアの正本（R0d・``relation_store``）から読んだ同じ形の目録。``?usage=1`` で足した関係の
  使われ方（``{lines, ledger, drafts}``）を付ける。
* ``POST /api/relations``・``PATCH /api/relations/{name}``・
  ``POST /api/relations/{name}/retire``・``DELETE /api/relations/{name}`` —
  人が関係を足す・直す・使うのをやめる・消す（R3a）。
  ほかの書き込みの口と同じ ``write_auth``。組み込みの関係は 403。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from asterism import record_store, records, relation_catalog, relation_store
from asterism import record_ticket as rt
from asterism.outer_mirror import OuterWithdrawError
from fastapi import FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict

from asterism_api import record_tickets

logger = logging.getLogger(__name__)


class _LangText(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ja: str | None = None
    en: str | None = None

    def as_dict(self) -> dict[str, str]:
        return {k: v for k, v in (("ja", self.ja), ("en", self.en)) if v is not None}


class RelationAddBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: _LangText
    definition: _LangText
    symmetric: bool = False
    to_property_only: bool = False
    sentence: _LangText | None = None
    exact_match: str | None = None
    unstated_key: str | None = None


class RelationPatchBody(BaseModel):
    """直せるのは表示名・文・説明・``exact_match`` だけ（名前・述語・向き・終端は変えない）。"""

    model_config = ConfigDict(extra="forbid")

    label: _LangText | None = None
    sentence: _LangText | None = None
    definition: _LangText | None = None
    exact_match: str | None = None


#: 「直す」の提案の detail の頭。後ろに、直した項目のあとの値（JSON）が続く。
UPDATE_DETAIL = "update:"


def _matches_update(rel: Any, want: dict[str, Any]) -> bool:
    """直したあとの値が、目録の今の値と合うか（言語別の欄は、書いた言語だけ比べる）。"""
    for key, value in want.items():
        have = getattr(rel, key, None)
        if isinstance(value, dict):
            if not hasattr(have, "get") or any(have.get(k) != v for k, v in value.items()):
                return False
        elif have != value:
            return False
    return True


def register_relations(
    app: FastAPI, cfg: Any = None, *, write_auth: Sequence[Any] = ()
) -> None:
    def _client(request: Request) -> Any:
        client = getattr(request.app.state, "client", None)
        if client is None:
            raise HTTPException(503, "store is not available")
        return client

    def _now() -> str:
        return datetime.now(UTC).isoformat()

    def _ticket(request: Request) -> Any:
        """人の操作の記録の札（関係の目録）。"""
        return record_tickets.person(
            request,
            records.ENTRY_RELATION_CATALOG,
            single_user=bool(getattr(cfg, "single_user", True)),
        )

    def _root() -> Any:
        return getattr(cfg, "registry_root", None)

    single_user = bool(getattr(cfg, "single_user", True))

    async def _begin(client: Any, ticket: rt.RecordTicket, decl: rt.Declaration) -> None:
        """①確かめを書きかけで書く。失敗したら操作も失敗（まだ何も書いていない）。"""
        ticket.declare(decl)
        try:
            await record_store.begin(client, ticket)
        except Exception as exc:
            logger.warning("relation catalog: could not write the record", exc_info=True)
            raise HTTPException(503, "確かめの記録を書けませんでした") from exc

    def _decl(
        verb: str, name: str, at: str, *, on: str, label: str = "", outcome: str = "",
        detail: str = "",
    ) -> rt.Declaration:
        fact = rt.catalog_fact(str(relation_store.relation_iri(name)), label or name)
        return rt.Declaration(
            verb=verb,
            fact=fact,
            at=at,
            on=on,
            says="catalog-item" if on == "proposal" else "",
            evidence_text=label,
            proposer=record_tickets.confirmer(single_user),
            outcome=outcome,
            detail=detail,
        )

    async def _sweep(client: Any, items: list[record_store.PendingItem]) -> dict[str, str]:
        """起動時の片づけの決まり（契約 §3.3「線のそのほかの道・用語・目録」）。ストアが言葉の
        とおりなら閉じ・違えば消す。

        足す（confirm）は「在る」で決める（同じ名前は足せない＝在る事が足した事を意味する）。
        **直す（detail が ``update:…``）は、直したあとの値がストアの今の値と合うときだけ閉じる**
        （在るだけでは、直す前から在る）。"""
        try:
            rels, _ = await relation_store.read_human(client)
        except Exception:
            return {
                it.id: record_store.keep("relation-catalog-unreadable") for it in items
            }
        names = {str(relation_store.relation_iri(r.name)): r for r in rels}
        out: dict[str, str] = {}
        for it in items:
            if it.fact is None or it.fact.kind != records.FACT_CATALOG_ITEM or not it.fact.parts:
                out[it.id] = record_store.keep(f"not-a-catalog-fact:{it.verb}")
                continue
            r = names.get(it.fact.parts[0])
            if it.verb == records.VERB_CONFIRM and it.detail.startswith(UPDATE_DETAIL):
                try:
                    want = json.loads(it.detail[len(UPDATE_DETAIL) :])
                except ValueError:
                    out[it.id] = record_store.keep("update-detail-unparsable")
                    continue
                ok = r is not None and _matches_update(r, want)
            elif it.verb == records.VERB_CONFIRM:
                ok = r is not None
            elif it.verb == records.VERB_RETIRE:
                ok = r is not None and r.retired
            elif it.verb == records.VERB_RETRACT:
                ok = r is None
            else:
                out[it.id] = record_store.keep(f"no-rule:{it.verb}")
                continue
            out[it.id] = record_store.SWEEP_SETTLE if ok else record_store.SWEEP_ABORT
        return out

    if app is not None:
        if not hasattr(app.state, "record_sweepers"):
            app.state.record_sweepers = {}
        app.state.record_sweepers[records.ENTRY_RELATION_CATALOG] = _sweep

    def _fail(exc: Exception) -> HTTPException:
        if isinstance(exc, relation_store.RelationInputError):
            return HTTPException(400, str(exc))
        if isinstance(exc, relation_store.RelationExists):
            return HTTPException(409, str(exc))
        if isinstance(exc, relation_store.RelationForbidden):
            return HTTPException(403, str(exc))
        if isinstance(exc, relation_store.RelationNotFound):
            return HTTPException(404, f"relation not found: {exc.args[0]}")
        logger.warning("relation write failed", exc_info=exc)
        return HTTPException(502, f"relation catalog write failed: {exc}")

    @app.get("/api/relations")
    async def list_relations(
        request: Request,
        source: str = Query("code", pattern="^(code|store)$"),
        usage: bool = Query(False),
    ) -> dict[str, Any]:
        """``{"relations": [...], "predicates": [...]}``。``source=store`` はストアから読む。"""
        if source == "code":
            out = relation_catalog.overlay_catalog_to_json()
        else:
            client = _client(request)
            try:
                out = await relation_store.read_catalog(client)
            except Exception as exc:
                raise HTTPException(502, f"relation catalog read failed: {exc}") from exc
        if usage:
            client = _client(request)
            for r in out["relations"]:
                if r.get("builtin"):
                    continue
                try:
                    r["usage"] = await relation_store.usage(
                        client, r["name"], registry_root=_root()
                    )
                except Exception as exc:
                    raise HTTPException(502, f"relation usage failed: {exc}") from exc
        return out

    @app.post("/api/relations", status_code=201, dependencies=list(write_auth))
    async def add_relation(body: RelationAddBody, request: Request) -> dict[str, Any]:
        client = _client(request)
        spec = {
            "label": body.label.as_dict(),
            "definition": body.definition.as_dict(),
            "symmetric": body.symmetric,
            "to_property_only": body.to_property_only,
            "sentence": body.sentence.as_dict() if body.sentence else None,
            "exact_match": body.exact_match,
            "unstated_key": body.unstated_key,
        }
        at = _now()
        label = body.label.ja or body.label.en or ""
        try:
            async with _ticket(request) as ticket:

                async def first(name: str) -> None:
                    decl = _decl(records.VERB_CONFIRM, name, at, on="proposal", label=label)
                    await _begin(client, ticket, decl)

                rel = await relation_store.add_relation(
                    client, spec, at=at, ticket=ticket, before_write=first
                )
            await relation_store.refresh_human(client)
        except HTTPException:
            raise
        except OuterWithdrawError:
            raise  # 外側から外せなかった: 握らず上げる（503）
        except Exception as exc:
            raise _fail(exc) from exc
        return {"relation": relation_catalog.relation_to_json(rel)}

    @app.patch("/api/relations/{name}", dependencies=list(write_auth))
    async def patch_relation(
        name: str, body: RelationPatchBody, request: Request
    ) -> dict[str, Any]:
        client = _client(request)
        fields = body.model_fields_set
        kwargs: dict[str, Any] = {}
        for key in ("label", "sentence", "definition"):
            value = getattr(body, key)
            if key in fields and value is not None:
                kwargs[key] = value.as_dict()
        if "exact_match" in fields:
            kwargs["exact_match"] = body.exact_match
        try:
            async with _ticket(request) as ticket:
                # 直す: 前の提案を指す欄（rec:replaces は事実を指す）が使えないので、提案の
                # detail に、直したあとの値を書く（片づけが、ストアの今の値と比べられる形）
                changed = UPDATE_DETAIL + json.dumps(kwargs, sort_keys=True, ensure_ascii=False)
                await _begin(
                    client,
                    ticket,
                    _decl(records.VERB_CONFIRM, name, _now(), on="proposal", detail=changed),
                )
                rel = await relation_store.update_relation(client, name, ticket=ticket, **kwargs)
            await relation_store.refresh_human(client)
        except HTTPException:
            raise
        except OuterWithdrawError:
            raise  # 外側から外せなかった: 握らず上げる（503）
        except Exception as exc:
            raise _fail(exc) from exc
        return {"relation": relation_catalog.relation_to_json(rel)}

    @app.post("/api/relations/{name}/retire", dependencies=list(write_auth))
    async def retire_relation(name: str, request: Request) -> dict[str, Any]:
        client = _client(request)
        at = _now()
        try:
            async with _ticket(request) as ticket:
                await _begin(client, ticket, _decl(records.VERB_RETIRE, name, at, on="fact"))
                rel = await relation_store.retire_relation(client, name, at=at, ticket=ticket)
            await relation_store.refresh_human(client)
        except HTTPException:
            raise
        except OuterWithdrawError:
            raise  # 外側から外せなかった: 握らず上げる（503）
        except Exception as exc:
            raise _fail(exc) from exc
        return {"relation": relation_catalog.relation_to_json(rel)}

    @app.delete("/api/relations/{name}", dependencies=list(write_auth))
    async def delete_relation(name: str, request: Request) -> dict[str, Any]:
        client = _client(request)
        try:
            async with _ticket(request) as ticket:
                await _begin(
                    client,
                    ticket,
                    _decl(records.VERB_RETRACT, name, _now(), on="fact", outcome="deleted"),
                )
                await relation_store.delete_relation(
                    client, name, registry_root=_root(), ticket=ticket
                )
            await relation_store.refresh_human(client)
        except HTTPException:
            raise
        except relation_store.RelationInUse as exc:
            # 使われている: 画面は「使うのをやめる」を勧める
            raise HTTPException(
                409, {"detail": "relation is in use", "usage": exc.usage}
            ) from exc
        except OuterWithdrawError:
            raise  # 外側から外せなかった: 握らず上げる（503）
        except Exception as exc:
            raise _fail(exc) from exc
        return {"deleted": name}
