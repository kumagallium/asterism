# ruff: noqa: E501
"""外側の口のうち、アプリの route として在る物（``POST /api/sparql``・``GET /describe``）。

契約 §2.1・§2.2（``main.py`` から切り出した）。どちらも **外側のストアを戸口と同じ読み手・同じ範囲で**
読む（``OuterStore.over(DoorTransport(door))``）。内側のストアは読まない。外側が出来ていなければ
（出来た印が無い・届かない・つないだ先の印が違う）503「準備中」を返す。

* ``/api/sparql``: 4 種の読む問いを通す（CONSTRUCT／DESCRIBE の穴＝H29 はここで直る）。利用者の
  ``FROM`` は断る（範囲は戸口が決める）。
* ``/describe``: 公開中の版と ontology だけを引く（今までと同じ答え。未公開データセットの ontology は
  範囲に入らなくなる）。知らない ID は 404（Turtle も HTML も）。
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any

from asterism import outer_errors, retired_ids, substrate
from asterism.store_outer import OuterReadError, OuterStore
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from asterism_api import describe as describe_mod
from asterism_api import registry
from asterism_api.outer_door import DoorError, DoorTransport, OuterDoor

if TYPE_CHECKING:
    from asterism_api.main import Settings

logger = logging.getLogger(__name__)


class SparqlRequest(BaseModel):
    """Body for POST /api/sparql: a read-only SPARQL query (escape hatch)."""

    query: str


def _coded(status: int, code: str, message: str) -> HTTPException:
    # 待てば開く 503（not_ready）だけ ``Retry-After``。閉じたまま（closed）は付けない
    headers = {"Retry-After": outer_errors.retry_after()} if code == outer_errors.CODE_NOT_READY else None
    return HTTPException(status, detail={"code": code, "message": message}, headers=headers)


#: 返事の中身を、宣言した種類のまま読ませる（ブラウザに中身を当てさせない）
NOSNIFF = {"X-Content-Type-Options": "nosniff"}
#: このモジュールの口（``/describe``・``/api/sparql``・``/api/auth/check``）の返事には、必ず付ける
_NOSNIFF_PREFIXES = ("/describe", "/api/sparql", "/api/auth/check")


class _NosniffMiddleware:
    """``/describe`` などの全部の返事（成功・誤り・503 のどれも）に ``X-Content-Type-Options: nosniff``。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith(_NOSNIFF_PREFIXES):
            await self.app(scope, receive, send)
            return

        async def wrapped(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                if not any(k.lower() == b"x-content-type-options" for k, _ in headers):
                    headers.append((b"x-content-type-options", b"nosniff"))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, wrapped)


#: 410・503（消えた ID・確かめ中）の返事は、覚えさせない
NO_STORE = {**NOSNIFF, "Cache-Control": "no-store"}


def html_page(
    markup: str, status_code: int = 200, *, no_store: bool = False, retry_after: bool = False
) -> HTMLResponse:
    """HTML の返事の**出口の 1 か所**。``markup`` は ``describe`` のテンプレートの関数が作った物
    （値は、テンプレートの側で必ず ``html.escape`` を通してから入っている）。種類と文字コードを宣言し、
    ``nosniff`` を付ける。"""
    return HTMLResponse(
        markup,
        status_code=status_code,
        media_type="text/html",
        headers=(
            {**NO_STORE, "Retry-After": outer_errors.RETRY_AFTER_S}
            if retry_after
            else (NO_STORE if no_store else NOSNIFF)
        ),
    )


def turtle_page(body: str, status_code: int = 200, *, no_store: bool = False) -> Response:
    """Turtle の返事の出口。種類と文字コードを宣言し、``nosniff`` を付ける。"""
    return Response(
        body,
        status_code=status_code,
        media_type="text/turtle; charset=utf-8",
        headers=NO_STORE if no_store else NOSNIFF,
    )


def reader_of(door: OuterDoor) -> OuterStore:
    """アプリの中の戸口越しの読み手（``/describe``・``/api/sparql``・アプリ内 ``/mcp`` が共有）。"""
    return OuterStore.over(DoorTransport(door))


async def _resolve_id_move(reader: OuterStore, iri: str) -> substrate.IdMoveResolution:
    """Where an old id leads today, over the published scope.

    The single resolution both views use: a reader and a machine following the
    same stale citation must not be told two different stories.
    """
    return await substrate.follow_id_move(
        reader,
        iri,
        ledger_graphs=await substrate.moved_graphs(reader),
        scope_graphs=await substrate.canonical_graphs(reader),
    )


def _graph_media_type(ctype: str) -> str:
    """戸口が返した種類（``text/turtle``・``application/n-triples``）の文字コードを明示する。"""
    base = ctype.split(";", 1)[0].strip().lower()
    return f"{base}; charset=utf-8" if base in ("text/turtle", "application/n-triples") else "text/plain; charset=utf-8"


def register_outer_routes(app: FastAPI, cfg: Settings, *, write_auth: list[Any]) -> None:
    app.add_middleware(_NosniffMiddleware)
    def _door() -> OuterDoor:
        door = getattr(app.state, "outer_door", None)
        assert isinstance(door, OuterDoor)
        return door

    def _graph_display(graphs: list[str], lang: str) -> dict[str, dict[str, str]]:
        """Resolve source graph IRIs to something a reader recognises.

        ``…/graph/canonical/<dataset_id>[/v<n>]`` → the dataset's own name (so
        the 出どころ column never shows ``dataset-9422ba7c``), and
        ``…/graph/ontology/<id>`` → 「ことば」. Unresolvable graphs are simply
        omitted; the renderer then drops the column rather than showing an
        internal id. Resolution lives here so ``describe.py`` stays free of any
        registry dependency.
        """
        names = {
            str(m.get("id")): str(m.get("name") or "")
            for m in registry.list_datasets(cfg.registry_root)
        }
        info: dict[str, dict[str, str]] = {}
        for graph in graphs:
            base = re.sub(r"/v\d+$", "", graph)
            if base.startswith(substrate.CANONICAL_GRAPH_BASE):
                dataset_id = base[len(substrate.CANONICAL_GRAPH_BASE) :]
                name = names.get(dataset_id)
                if name:
                    info[graph] = {"name": name, "dataset_id": dataset_id}
            elif base.startswith(substrate.ONTOLOGY_GRAPH_BASE):
                info[graph] = {"name": describe_mod.shared_terms_label(lang)}
        return info

    @app.get("/describe")
    async def describe_iri(
        iri: str,
        format: str | None = None,
        lang: str | None = None,
        accept: str | None = Header(default=None),
        accept_language: str | None = Header(default=None),
    ) -> Response:
        """Dereference one IRI against the PUBLISHED (canonical + ontology)
        scope — ADR instance-iri-base.md phase 2. Content-negotiated: Turtle
        for machines (Accept: text/turtle / ?format=ttl), HTML for browsers.
        Tokenless by design: a bounded read of already-published data (same
        exposure class as the typed tools, narrower than the raw-SPARQL
        escape) — see the module docstring of :mod:`asterism_api.describe`.

        Reads the OUTER store through the read-only door (Step 4b): while the
        outer store is not built (or unreachable) it answers 503 "準備中", never
        reading the inner store.

        For a browser every failure answers in HTML too: this is where someone
        who was handed a citation lands, and a raw JSON ``detail`` is a dead end
        for them (ADR kantan-mode-two-tier-ux.md K11)."""
        iri = iri.strip()
        page_lang = describe_mod.pick_language(lang, accept_language)
        wants_turtle = format in ("ttl", "turtle", "nt") or (
            format is None
            and accept is not None
            and ("text/turtle" in accept or "application/n-triples" in accept)
        )
        if not describe_mod.valid_iri(iri):
            if wants_turtle:
                raise HTTPException(400, "iri must be an absolute http(s) IRI")
            return html_page(describe_mod.render_bad_request(iri, lang=page_lang), 400)
        door = _door()
        try:
            await door.require_ready()
        except DoorError as exc:
            if wants_turtle:
                raise _coded(exc.status, exc.code, exc.message) from exc
            return html_page(
                describe_mod.render_not_ready(lang=page_lang, state=getattr(exc, "state", None)),
                503,
            )
        reader = reader_of(door)

        async def _retired(target: str) -> retired_ids.Retired | None:
            """消えた ID の控え（外側のストアを直に読む。内側は読まない）。秘密が使えなければ ``None``。"""
            sec = getattr(app.state, "retired_secret", None)
            direct = getattr(app.state, "outer_direct_reader", None)
            if sec is None or not sec.usable or direct is None:
                return None
            return await retired_ids.lookup(direct, retired_ids.key_of(sec.secret, target))

        def _checking_turtle() -> HTTPException:
            return HTTPException(
                503,
                detail={
                    "code": "retired_ids.checking",
                    "message": describe_mod.CHECKING_SENTENCES["en"],
                },
                headers={"Cache-Control": "no-store", "Retry-After": outer_errors.RETRY_AFTER_S},
            )

        try:
            if wants_turtle:
                graphs = await describe_mod.describe_graphs(reader)
                q_out, q_in = describe_mod.turtle_queries(iri, None)
                turtle = await reader.sparql_construct(q_out) if graphs else ""
                inbound = await reader.sparql_construct(q_in) if graphs else ""
                if inbound.strip():
                    turtle = f"{turtle}\n{inbound}"
                if not turtle.strip():
                    # 返事の順（契約 §6.4）: データが在る → 引っ越し先が在る → 控えが成り立つ（410）
                    # → 控えが書きかけ（503）→ 404。外側が空でも、控えは見る
                    if graphs:
                        moved = await _resolve_id_move(reader, iri)
                        if moved.targets:
                            return turtle_page(describe_mod.moved_turtle(iri, list(moved.targets)))
                    ret = await _retired(iri)
                    if ret is not None and ret.state == retired_ids.STATE_SETTLED:
                        return turtle_page(
                            describe_mod.retired_turtle(iri, ret.kind, ret.role, ret.at),
                            410,
                            no_store=True,
                        )
                    if ret is not None:
                        raise _checking_turtle()
                    if not graphs:
                        raise HTTPException(404, "no published data on this instance")
                    raise HTTPException(404, "unknown IRI")
                # 確かめの種類（外側の確かめのグラフ）の行を添える。返事の順（上）は変えない
                verification_ttl = await describe_mod.fetch_verification_turtle(reader, iri)
                if verification_ttl:
                    turtle = f"{turtle}\n{verification_ttl}"
                return turtle_page(turtle)
            data = await describe_mod.fetch_description(reader, iri)
        except HTTPException:
            raise
        except OuterReadError as exc:
            if exc.not_ready:
                if wants_turtle:
                    raise _coded(503, exc.code, exc.message) from exc
                return html_page(describe_mod.render_not_ready(lang=page_lang), 503)
            logger.warning("describe: outer door refused: %s", exc.code)
            if wants_turtle:
                raise HTTPException(502, "upstream SPARQL error") from exc
            return html_page(describe_mod.render_upstream_error(lang=page_lang), 502)
        except Exception as exc:
            # Same posture as /api/sparql: never echo upstream details.
            logger.exception("describe error")
            if wants_turtle:
                raise HTTPException(502, "upstream SPARQL error") from exc
            return html_page(describe_mod.render_upstream_error(lang=page_lang), 502)
        moved_from: str | None = None
        if data is None:
            # 返事の順（契約 §6.4）。1 データが在る（ここへ来ない）→ 2 引っ越し先が在る →
            # 3 控えが成り立つ（410）→ 4 書きかけ（503）→ 5 404（台帳に在るが行き先が無い物を含む）
            try:
                moved = await _resolve_id_move(reader, iri)
                if len(moved.targets) == 1:
                    # One destination: show the data itself, saying which older id
                    # the reader followed to get here.
                    data = await describe_mod.fetch_description(reader, moved.targets[0])
                    if data is not None:
                        moved_from, iri = iri, moved.targets[0]
                if data is None:
                    if moved.targets:
                        return html_page(
                            describe_mod.render_moved(
                                iri,
                                list(moved.targets),
                                lang=page_lang,
                                truncated=moved.truncated,
                            )
                        )
                    ret = await _retired(iri)
                    if ret is not None and ret.state == retired_ids.STATE_SETTLED:
                        return html_page(
                            describe_mod.render_retired(
                                iri, ret.kind, ret.role, ret.at, lang=page_lang
                            ),
                            410,
                            no_store=True,
                        )
                    if ret is not None:
                        return html_page(
                            describe_mod.render_checking(iri, lang=page_lang),
                            503,
                            no_store=True,
                            retry_after=True,
                        )
                    if moved.forwarded:
                        # 台帳に在るが、行き先が外側に無い（本文の文は今のまま・状態は 404 にそろえる）
                        return html_page(
                            describe_mod.render_moved(iri, [], lang=page_lang), 404
                        )
                    graphs = await substrate.canonical_graphs(reader)
                    return html_page(
                        describe_mod.render_not_found(iri, len(graphs), lang=page_lang), 404
                    )
            except OuterReadError as exc:
                if exc.not_ready:
                    return html_page(describe_mod.render_not_ready(lang=page_lang), 503)
                return html_page(describe_mod.render_upstream_error(lang=page_lang), 502)
        verification = await describe_mod.fetch_verification(reader, iri)
        return html_page(
            describe_mod.render_html(
                iri,
                data,
                lang=page_lang,
                graph_info=_graph_display(list(data["graphs"]), page_lang),
                iri_base=cfg.iri_base,
                moved_from=moved_from,
                verification=verification,
            )
        )

    @app.get("/api/auth/check", dependencies=write_auth)
    async def auth_check() -> dict[str, bool]:
        """鍵だけを見る軽い口（設定の「鍵の確認」）。外側のストアには触れない
        （外側が準備中でも、鍵の合否だけを 200／401／503 で返す）。"""
        return {"ok": True}

    @app.post("/api/sparql", dependencies=write_auth)
    async def sparql(body: SparqlRequest) -> Response:
        """Read-only SPARQL relay over the OUTER store, through the same door and the
        same read scope as ``/outer/query`` (ADR proposal-confirmation-model.md §14).

        SELECT / ASK answer SPARQL-Results JSON; CONSTRUCT / DESCRIBE answer Turtle. A
        query that is not one read form, that carries its own ``FROM`` / ``FROM NAMED``
        (the scope is the door's, not the caller's), or that reaches out with ``SERVICE``
        is refused with 400. While the outer store is not built: 503 "準備中".
        """
        if not cfg.expose_raw_sparql:
            # Exposure profile = typed-only: the raw SPARQL escape is withheld.
            raise HTTPException(
                403,
                "この配備では生 SPARQL は無効です (型付きツールのみ公開). "
                "ASTERISM_EXPOSE_RAW_SPARQL=1 で有効化できます",
            )
        q = body.query.strip()
        if not q:
            raise HTTPException(400, "query is required")
        try:
            shape, text, ctype = await _door().execute(q, internal=True)
        except DoorError as exc:
            raise _coded(exc.status, exc.code, exc.message) from exc
        except Exception as exc:
            # Do NOT echo the raw exception: it may embed the store URL / connection
            # details (info disclosure). Log server-side, return generic.
            logger.exception("sparql relay error")
            raise HTTPException(502, "upstream SPARQL error") from exc
        if shape.kind in ("select", "ask"):
            import json

            return JSONResponse(json.loads(text), headers=NOSNIFF)
        return Response(text, media_type=_graph_media_type(ctype), headers=NOSNIFF)
