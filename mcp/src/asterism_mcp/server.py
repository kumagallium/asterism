# ruff: noqa: E501, RUF001
"""FastMCP server entry point for asterism self-built tools.

We keep this module thin on purpose: tool *bodies* live in
:mod:`asterism_mcp.tools` and stay testable without a transport. This file
only:

1. Reads environment-driven config (Oxigraph URL).
2. Constructs a :class:`fastmcp.FastMCP` instance.
3. Registers each tool body as an MCP-exposed callable.
4. Provides a CLI entry that picks HTTP or stdio transport.

The HTTP transport is what compose / Crucible / Dify connect to. The CLI
defaults to port 8002; the container image binds 8000 instead, because
Crucible fixes the container-side port there (see infra/asterism/Dockerfile),
and both composes map host 8002 onto it. The stdio transport is for Claude
Desktop / Cline / Cursor local users who spawn the server as a subprocess.
"""

from __future__ import annotations

import inspect
import logging
import os
from collections.abc import Callable
from typing import Annotated, Final, Literal

from asterism.catalog import (
    find_datasets,
    list_metrics,
    registry_root,
    resolve_tool_names,
    tool_sources,
)
from asterism.exposure import raw_sparql_enabled
from asterism.outer_errors import CODE_CLOSED, NOT_READY_MESSAGE
from asterism.query_tools import (
    QueryTool,
    QueryToolError,
    ToolParam,
    run_query_tool,
)
from asterism.store_outer import OuterReadError, OuterStore
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware
from fastmcp.tools import Tool
from pydantic import Field

from asterism_mcp.tools import (
    CurveNotFoundError,
    SparqlNotReadOnlyError,
    answer_knowledge_question,
    dataset_descriptions,
    list_operations,
    list_relations,
    list_sources,
    provenance_of,
    schema_summary,
    sparql_query,
    template_curve_fetch,
)

logger = logging.getLogger(__name__)


# ----------------------------------------------------------------------------
# Settings
# ----------------------------------------------------------------------------


#: 取り下げ直後に古い一覧の名前で呼んだとき（戸口の ``outside_scope``）。名前の種類（取り下げた・無い）は言わない。
#: 戸口の文（``api`` の ``OUTSIDE_SCOPE_MESSAGE``）と同じ文（検査で固定）
OUTSIDE_SCOPE_MESSAGE = (
    "指定した範囲は、いま読める範囲にありません。データセットの一覧を取り直してください"
)


#: 「出来ている」の確認を覚えておく秒数。準備中 → 出来た、の切り替わりは遅れてよい。出来た → 準備中 は、
#: 次の問い自体が 503 になって誤りで終わるので害が無い（空の答えは返らない）。
READY_MEMORY_S = 2.0


class _ReadyGate(Middleware):
    """外側のストアが準備中・停止・未設定のとき、道具の呼び出しは**全部**が同じ「準備中」の誤りで終わる。
    store に触れない道具（registry・組み込み由来）も、空の答え（0 件・見つからない）で偽らない。
    つないだ先が戸口でない（生の Oxigraph・別のサーバ）ときは、「準備中」でなく、その区分と直し方
    （戸口の URL を渡す）を返す。URL そのものは出さない。"""

    #: 提案を届ける道具（アプリ内 /mcp だけ）。外側のストアを読まないので、外側の準備に依らない
    WRITE_TOOLS = frozenset({"append_rows", "resync_rows"})

    def __init__(self, get_client) -> None:  # type: ignore[no-untyped-def]
        self._get_client = get_client
        self._ready_until = 0.0

    async def on_call_tool(self, context, call_next):  # type: ignore[no-untyped-def]
        import time

        if getattr(context.message, "name", None) in self.WRITE_TOOLS:
            return await call_next(context)
        if time.monotonic() >= self._ready_until:
            store = self._get_client()
            ping = getattr(store, "ping", None)
            if ping is not None:  # 読むだけの代役（テスト）は持たない。本物の OuterStore は必ず持つ
                try:
                    ok = await ping()
                except OuterReadError as exc:
                    logger.warning("outer store refused the readiness check: %s", exc.code)
                    raise ToolError(
                        f"公開データにつながっていません（{exc.code}）。"
                        "ASTERISM_OUTER_DOOR_URL に、公開データの読み取り専用の URL（アプリのアドレスの末尾を "
                        "/outer にした物）を渡してください"
                    ) from exc
                except Exception as exc:
                    logger.warning("outer store readiness check failed: %s", type(exc).__name__)
                    ok = False
                if not ok:
                    self._ready_until = 0.0
                    refusal = getattr(store, "last_refusal", None)
                    if refusal is not None and refusal.code == CODE_CLOSED:
                        raise ToolError(refusal.message)  # 閉じたまま: 待っても変わらない文
                    raise ToolError(NOT_READY_MESSAGE)
                self._ready_until = time.monotonic() + READY_MEMORY_S
        try:
            return await call_next(context)
        except OuterReadError as exc:
            # 一覧を持ったまま取り下げに遭った呼び手: 何が起きたか（範囲が変わった）と次の一手（一覧の取り直し）
            # が分かる文にする。在った／無かった（取り下げ・未公開・もともと無い）の区別は出さない
            if exc.code == "outer_door.outside_scope":
                raise ToolError(OUTSIDE_SCOPE_MESSAGE) from exc
            if exc.not_ready:
                self._ready_until = 0.0
                if exc.code == CODE_CLOSED:
                    raise ToolError(exc.message) from exc
                raise ToolError(NOT_READY_MESSAGE) from exc
            raise


class Settings:
    """Resolve from environment, mirroring the upload-api conventions."""

    def __init__(self, env: dict[str, str] | None = None) -> None:
        e = env if env is not None else os.environ
        # 外側の戸口（読むだけ・``GET``/``POST <url>/query``）。compose では、今までの名前
        # ``oxigraph`` の小さな中継（``/query`` だけ）が戸口へ流す。デスクトップは
        # ``http://127.0.0.1:<port>/outer``。内側のストアの在りか・外側のストアの更新の口は、
        # ここにも環境変数にも出ない。
        self.outer_door_url = (
            e.get("ASTERISM_OUTER_DOOR_URL")
            or e.get("CSV2RDF_OXIGRAPH_URL")
            or "http://oxigraph:7878"
        )
        # 束の手元のストア（``asterism-agent serve``）。戸口を持たない外側のストアとして直に読む。
        self.outer_local_url = (e.get("ASTERISM_OUTER_LOCAL_URL") or "").strip() or None
        # Exposure profile (ADR store-mcp-split): when False, the arbitrary
        # read-only SPARQL escape (`sparql_query`) is NOT registered, so this
        # deployment exposes only the vetted typed tools. Default CLOSED — a
        # fresh deployment must not publish a graph-wide root-extraction escape
        # merely by omission (see asterism.exposure).
        self.expose_raw_sparql = raw_sparql_enabled(e)


# ----------------------------------------------------------------------------
# build_server: assemble a FastMCP instance + tool bindings
# ----------------------------------------------------------------------------


def build_server(
    settings: Settings | None = None,
    *,
    store: OuterStore | None = None,
    get_store: Callable[[], OuterStore] | None = None,
) -> FastMCP:
    """Construct the FastMCP server with all tools registered.

    ``store`` / ``get_store`` で外側のストアの読み手
    （:class:`~asterism.store_outer.OuterStore`）を差し込む（テスト・アプリ内の ``/mcp``）。
    無ければ、設定から最初の使用時に作る: 束の手元のストアが在れば直に、無ければ外側の戸口越しに
    読む。**この型以外（内側のクライアントなど）は受けない。**
    """
    cfg = settings or Settings()
    mcp: FastMCP = FastMCP(name="asterism-mcp-tools")

    # FastMCP runs each tool call through asyncio anyway; keeping the
    # client at module scope on the server lets us share the HTTPX pool
    # across tool invocations.
    state: dict[str, OuterStore | None] = {"client": store}

    def get_client() -> OuterStore:
        existing = state["client"]
        if existing is not None:
            return existing
        if get_store is not None:
            return get_store()
        new = (
            OuterStore.raw(cfg.outer_local_url)
            if cfg.outer_local_url
            else OuterStore.via_door(cfg.outer_door_url)
        )
        state["client"] = new
        return new

    mcp.add_middleware(_ReadyGate(get_client))

    @mcp.tool(
        name="template_curve_fetch",
        description=(
            "Fetch the raw x[]/y[] arrays plus contextual metadata "
            "(property names, units, sample IRI, figure label, aggregate "
            "min/max) for a single starrydata curve, given its IRI. "
            "Use this when the AI needs point-level reasoning over a curve "
            "(e.g. 'what is Seebeck at 300 K?') beyond what xMin/xMax/yMin/yMax "
            "alone can answer. ``max_points`` thins the arrays over the "
            "WHOLE x range (both ends and each bucket's min/max y kept), "
            "never just the leading points."
        ),
    )
    async def _template_curve_fetch(
        curve_iri: str,
        max_points: int | None = None,
    ) -> dict[str, object]:
        client = get_client()
        try:
            return await template_curve_fetch(curve_iri, client, max_points=max_points)
        except CurveNotFoundError as exc:
            return {
                "iri": str(exc),
                "found": False,
                "error": "curve not found in Oxigraph",
            }
        except ValueError as exc:
            return {
                "iri": curve_iri,
                "found": False,
                "error": str(exc),
            }

    # #20 P4-2: sample_search / property_ranking are no longer registered here as
    # hardcoded tools — they are declared as CONTENT in
    # datasets/starrydata/query_tools.yaml and registered dynamically below
    # (``_register_declared_query_tools``), so any dataset gets the same typed
    # surface by shipping its own query_tools.yaml. The hardcoded bodies remain in
    # asterism_mcp.tools (kept by the equivalence test that pins content==hardcoded).

    @mcp.tool(
        name="provenance_of",
        description=(
            "Return the PROV chain behind a starrydata entity IRI (curve, "
            "sample, or paper): curve -> sample -> paper -> digitization -> "
            "ingestion. Use this to show where a cited number came from "
            "(which figure was digitized, from which paper, when ingested). "
            "A step may carry a `verification` field (kind, basis, role, at, via) "
            "saying how that item was confirmed; a step without it simply has no "
            "verification copy (it may still be being built, or be out of scope)."
        ),
    )
    async def _provenance_of(iri: str) -> dict[str, object]:
        try:
            return await provenance_of(iri, get_client())
        except ValueError as exc:
            return {"iri": iri, "found": False, "error": str(exc)}

    # ----- #18 generic Ask layer: schema-agnostic foundation (LLM-free) -----

    @mcp.tool(
        name="schema_summary",
        description=(
            "Introspect the vocabulary ACTUALLY present in the store — classes, "
            "predicates, and per-class predicate shapes, with usage counts — "
            "making NO starrydata assumptions. Use this FIRST when answering "
            "questions over a user-designed schema you have not seen, so you can "
            "write correct sparql_query calls instead of guessing predicate "
            "names. graph=None inspects the default (canonical) graph."
        ),
    )
    async def _schema_summary(
        graph: str | None = None,
        max_classes: int = 50,
        max_predicates: int = 100,
        predicates_per_class: int = 25,
    ) -> dict[str, object]:
        return await schema_summary(
            get_client(),
            graph=graph,
            max_classes=max_classes,
            max_predicates=max_predicates,
            predicates_per_class=predicates_per_class,
            registry_root=registry_root(),
        )

    @mcp.tool(
        name="find_datasets",
        description=(
            "Discover WHICH datasets this server holds and what may be called on "
            "each — the entry point when you do not already know the dataset. "
            "Returns per dataset: id, name, description, the classes its design "
            "declares, its citable graph, its typed tools (name + params) "
            "under the EXACT names you must send, and its origins — the files it "
            "was built from (name, sha256) and, when a file lives in a source "
            "server such as Graphium, home {server, id, name} (the material's id "
            "there). A dataset imported from a table of a paper also carries "
            "source_paper {dataset_id, name, label, caption} — cite it as 'from "
            "table N of paper X'. Ask here when the question is WHERE a dataset's rows came "
            "from; provenance_of answers for a single IRI only. Narrow with keywords "
            "(case-insensitive substring; ALL must match). Call this FIRST, then "
            "the typed tool it names, and only then fall back to schema_summary + "
            "sparql_query for something no typed tool covers. Reads the registry "
            "live, so a dataset promoted after this server started is listed."
        ),
    )
    async def _find_datasets(
        keywords: Annotated[
            list[str] | None,
            Field(
                description=(
                    "Narrowing terms matched as case-insensitive substrings over "
                    "id, name, description, declared classes, and tool "
                    "names/descriptions. ALL terms must match. Omit to list "
                    "everything."
                )
            ),
        ] = None,
        include_drafts: Annotated[
            bool,
            Field(
                description=(
                    "Also list datasets that are not citable yet (design drafts, "
                    "retracted). Their tools answer from no promoted graph — only "
                    "useful when inspecting the workbench, not when answering."
                )
            ),
        ] = False,
        limit: Annotated[
            int, Field(description="Maximum datasets to return.", ge=1, le=500)
        ] = 50,
    ) -> dict[str, object]:
        # ADR dataset-description-in-the-store.md §7.1: catalog.py stays
        # synchronous and store-free, so the store read happens here and is
        # handed in. Best-effort: a store failure degrades to no descriptions
        # (empty-string, same as an absent metadata.ttl) rather than losing the
        # whole discovery call — one bad store round trip must not hide every
        # dataset (the same "1 つの不良が全部を隠さない" contract catalog.py
        # already keeps for a malformed on-disk artifact).
        try:
            descriptions = await dataset_descriptions(get_client())
        except Exception:
            logger.warning("find_datasets: dataset_descriptions failed (continuing)", exc_info=True)
            descriptions = {}
        return find_datasets(
            keywords,
            include_drafts=include_drafts,
            limit=limit,
            descriptions=descriptions,
        )

    @mcp.tool(
        name="answer_knowledge_question",
        description=(
            "Answer a KNOWLEDGE question a theme kept (its name starts with kq_, e.g. "
            "kq_thermal_conductivity_factors_lowers) from the lines a person confirmed: "
            "what lowers / raises / affects a term, what it is made of, or what kinds of "
            "it there are; which methods make / measure a term, what it makes / measures, "
            "what turns into it / what it turns into, what competes with it, its "
            "properties / which materials have a property, and which properties are not "
            "yet recorded for it. Returns the question, the term it is about, a count and the "
            "items — each with its label, the relation, the part it goes through "
            "(via_label), the reason, who drafted it (ai / human) and when (for the "
            "not-yet-recorded properties: the other terms that have each one, as "
            "others / others_count). Rows of the new types carry `sentence`, the line in "
            "words: use it as is and do not assemble the direction yourself; "
            "`target_position` says whether the question's term is the from / to / either "
            "end of the line. Drafts and "
            "unconfirmed lines never appear. Takes only the question's name — no query. "
            "Data questions are NOT answered here (use their typed tools)."
        ),
    )
    async def _answer_knowledge_question(
        tool_name: Annotated[
            str,
            Field(description="The knowledge question's name, e.g. kq_<term>_factors_lowers."),
        ],
    ) -> dict[str, object]:
        try:
            return await answer_knowledge_question(
                tool_name, get_client(), registry_root=registry_root()
            )
        except ValueError as exc:
            return {"tool_name": tool_name, "found": False, "error": str(exc)}

    @mcp.tool(
        name="list_relations",
        description=(
            "Return the catalog of relations the app knows, as structured data: "
            "the relation list (each with its sentence form, direction, the kinds "
            "allowed at both ends), how each relation maps to a predicate, and the "
            "app's own recorded predicates. Takes no arguments; write NO SPARQL, "
            "code or IRIs. Returns {relations, predicates, source} where source is "
            "'store' (read from the store) or 'code' (built-in fallback). Use it to "
            "learn which relations exist and how they read before asking knowledge "
            "questions."
        ),
    )
    async def _list_relations() -> dict[str, object]:
        return await list_relations(get_client())

    @mcp.tool(
        name="list_operations",
        description=(
            "Return the catalog of OPERATIONS — the calls this app makes to outside "
            "MCP servers (its sources and its home) — as structured data. Each "
            "operation has a sentence form, direction (read / write), the target "
            "it reaches by ROLE (target_server: source | home, target_role: list | "
            "get | knowledge | add), the kinds it takes and returns, how those "
            "kinds map onto the tool's arguments and result (args, returns), who "
            "calls it today (caller), the approval it needs and whether it can be "
            "undone. Takes no arguments. DESCRIPTIVE ONLY: you cannot run an "
            "operation through this server, and a row is not permission to call "
            "anything. Returns {operations, kinds, source} where source is 'store' "
            "or 'code' (built-in fallback)."
        ),
    )
    async def _list_operations() -> dict[str, object]:
        return await list_operations(get_client())

    @mcp.tool(
        name="list_sources",
        description=(
            "Return the catalog of SOURCES — the outside MCP servers this app is "
            "registered to read from (and its home, the one it sends originals "
            "to) — as structured data. Each source has name, enabled, transport "
            "(stdio | http, the kind only), is_home, reading (how it is read: "
            "'copy' = copied into the graph and fixed by version), roles (role, "
            "the tool that plays it over there, and the operation row in "
            "list_operations), gives (the kinds it can be read as) and takes (the "
            "kinds it accepts). Takes no arguments. It never includes a launch "
            "command, arguments, environment, working directory or URL, and it "
            "does not let you call a source. Returns {sources, count}; empty when "
            "nothing is registered."
        ),
    )
    async def _list_sources() -> dict[str, object]:
        return await list_sources(get_client())

    @mcp.tool(
        name="list_metrics",
        description=(
            "List the METRICS this server can compute, as structured data: every "
            "typed tool whose answer is a number, a ranking, a breakdown or a "
            "series (not a plain fact list). Each metric carries name (the EXACT "
            "tool name to call), title, description, output_kind, params (name, "
            "type, required, default, enum), values (the value columns with "
            "quantity_kind / unit when declared) and owner {kind, id, name}: "
            "kind 'dataset' = one dataset's metric, kind 'shared' = a metric the "
            "shared vocabulary owns, answered ACROSS datasets (it also carries "
            "terms and answering_datasets). Write NO SPARQL or code: pick a "
            "metric here, then call the tool it names. Narrow with keywords "
            "(case-insensitive substring; ALL must match). Reads the registry "
            "live, so a metric added after this server started is listed."
        ),
    )
    async def _list_metrics(
        keywords: Annotated[
            list[str] | None,
            Field(
                description=(
                    "Narrowing terms matched as case-insensitive substrings over "
                    "the metric's name, title, description and its owner's id / "
                    "name. ALL terms must match. Omit to list everything."
                )
            ),
        ] = None,
        include_drafts: Annotated[
            bool,
            Field(
                description=(
                    "Also list metrics of datasets that are not citable yet "
                    "(design drafts, retracted)."
                )
            ),
        ] = False,
        limit: Annotated[
            int, Field(description="Maximum metrics to return.", ge=1, le=1000)
        ] = 200,
    ) -> dict[str, object]:
        return list_metrics(keywords, include_drafts=include_drafts, limit=limit)

    # The arbitrary-SPARQL escape hatch is gated by the deployment exposure
    # profile: a sensitive store (topology B) sets ASTERISM_EXPOSE_RAW_SPARQL=0
    # so consumers get ONLY the vetted typed tools (and schema_summary). Typed
    # tools above are always registered. See asterism.exposure / ADR.
    if cfg.expose_raw_sparql:

        @mcp.tool(
            name="sparql_query",
            description=(
                "Run an arbitrary READ-ONLY SPARQL SELECT/ASK against the store "
                "and get back flat rows ({columns, rows, count, truncated}). The "
                "schema-agnostic escape hatch: pair it with schema_summary (call "
                "that first to learn the vocabulary) to answer questions over any "
                "graph, including user-designed schemas. Update-form queries "
                "(INSERT/DELETE/...) are rejected — read-only by contract."
            ),
        )
        async def _sparql_query(query: str, max_rows: int = 200) -> dict[str, object]:
            try:
                return await sparql_query(query, get_client(), max_rows=max_rows)
            except (ValueError, SparqlNotReadOnlyError) as exc:
                return {"error": str(exc), "columns": [], "rows": [], "count": 0}

    # ----- #20 P4-2: per-dataset typed tools declared as content -----
    _register_declared_query_tools(mcp, get_client)

    return mcp


# ----------------------------------------------------------------------------
# #20 P4-2: register content-declared query tools as typed FastMCP tools
# ----------------------------------------------------------------------------
#
# Each dataset's datasets/{name}/query_tools.yaml declares named, parameterized,
# read-only SPARQL operations (the typed path, generalized beyond starrydata).
# We turn each into a real FastMCP tool whose input schema is SYNTHESIZED from
# the declared parameters (so an agent sees property_ranking(property_y, top_n,
# max_plausible), not a generic dict). No code is generated: the handler is a
# fixed closure over the declared QueryTool, and we only set its __signature__.

_PY_TYPE: Final[dict[str, type]] = {"integer": int, "number": float}


def _param_annotation(p: ToolParam) -> object:
    """Base Python annotation for a declared parameter (enum -> Literal)."""
    if p.type == "enum" and p.enum:
        return Literal[tuple(p.enum)]  # type: ignore[misc]
    return _PY_TYPE.get(p.type, str)


def _make_query_tool_handler(tool: QueryTool, get_client):
    """An async handler with a signature synthesized from ``tool``'s parameters."""

    async def handler(**kwargs: object) -> dict[str, object]:
        # Drop unset optionals so the engine applies declared defaults / OPTIONAL.
        args = {k: v for k, v in kwargs.items() if v is not None}
        try:
            return await run_query_tool(get_client(), tool, args)
        except QueryToolError as exc:
            return {"tool": tool.name, "error": str(exc), "count": 0, "items": []}

    sig_params: list[inspect.Parameter] = []
    annotations: dict[str, object] = {}
    for p in tool.params:
        base = _param_annotation(p)
        if p.required:
            ann = Annotated[base, Field(description=p.description)]
            default: object = inspect.Parameter.empty
        elif p.default is not None:
            ann = Annotated[base, Field(description=p.description)]
            default = p.default
        else:
            ann = Annotated[base | None, Field(description=p.description)]
            default = None
        sig_params.append(
            inspect.Parameter(
                p.name, inspect.Parameter.KEYWORD_ONLY, default=default, annotation=ann
            )
        )
        annotations[p.name] = ann
    annotations["return"] = dict
    handler.__signature__ = inspect.Signature(sig_params)  # type: ignore[attr-defined]
    handler.__annotations__ = annotations
    handler.__name__ = tool.name
    # object-cards-ui.md §3: the answer's shape, so an AI calling this tool
    # knows what to do with the result without parsing column names.
    handler.__doc__ = f"{tool.description or tool.title}\n\nResult kind: {tool.output_kind}."
    return handler


def _declared_fingerprint() -> tuple[object, ...]:
    """宣言が変わったかを安く見分ける印（ファイルの時刻と大きさ）。

    見るのは、道具の一覧を決める入力だけ: 見本を出すかの環境変数・レジストリの場所・
    各データセットの ``query_tools.yaml``・共有のことばの配線（``wired.json``・
    ``knowledge.json`` — ``for_terms`` の問いを出すかを決める）。"""
    reg = registry_root()
    marks: list[object] = [os.environ.get("ASTERISM_BUNDLED_TOOLS", ""), str(reg)]
    if reg is None:
        return tuple(marks)
    paths: list[str] = []
    try:
        with os.scandir(reg) as it:
            for child in it:
                if child.is_dir():
                    paths.append(os.path.join(child.path, "query_tools.yaml"))
    except OSError:
        return tuple(marks)
    paths += [os.path.join(reg, "vocab-shared", f) for f in ("wired.json", "knowledge.json")]
    for path in sorted(paths):
        try:
            st = os.stat(path)
        except OSError:
            continue
        marks.append((path, st.st_mtime_ns, st.st_size))
    return tuple(marks)


class _DeclaredQueryTools(Middleware):
    """宣言された型つきの道具を、動いている間も宣言に合わせる。

    登録は起動の時に 1 回だったので、起動の後に公開したデータセットの道具（指標）は、
    ``find_datasets`` には出るのに ``tools/list`` に無く、呼べなかった。一覧と呼び出しの
    前に宣言を読み直し、足された道具を出し、消えた道具を引っ込め、中身の変わった道具を
    入れ替える。宣言のファイルが変わっていなければ何もしない（:func:`_declared_fingerprint`）。
    宣言の道具でない名前（``@mcp.tool`` の道具・アプリが足す書き込みの道具）は触らない。"""

    def __init__(self, mcp: FastMCP, get_client) -> None:
        self._mcp = mcp
        self._get_client = get_client
        self._served: dict[str, QueryTool] = {}
        self._mark: tuple[object, ...] | None = None

    def sync(self) -> None:
        """宣言に合わせる。失敗しても一覧・呼び出しは止めない（前の登録のまま続ける）。"""
        try:
            self._sync()
        except Exception:
            logger.warning("declared query tools could not be synced", exc_info=True)

    def _remove(self, name: str) -> None:
        # FastMCP 3 以降は local_provider、2 系はサーバ自身が remove_tool を持つ
        owner = getattr(self._mcp, "local_provider", None) or self._mcp
        owner.remove_tool(name)

    def _sync(self) -> None:
        mark = _declared_fingerprint()
        if mark == self._mark:
            return
        sources = tool_sources()
        names = resolve_tool_names(sources)
        wanted = {names[ds][t.name]: t for ds, tools in sources.items() for t in tools}
        for name in [n for n, t in self._served.items() if wanted.get(n) != t]:
            try:
                self._remove(name)
            except Exception:  # 既に無い道具を消そうとしても、同期は続ける
                logger.debug("declared tool %s was already gone", name, exc_info=True)
            del self._served[name]
        for name, tool in wanted.items():
            if name in self._served:
                continue
            handler = _make_query_tool_handler(tool, self._get_client)
            try:
                self._mcp.add_tool(
                    Tool.from_function(
                        handler,
                        name=name,
                        # FunctionTool.from_function keeps an explicit ``description``
                        # verbatim over the wrapped function's docstring, so the
                        # "Result kind" line handler.__doc__ carries has to be
                        # repeated here too or a caller listing tools never sees it.
                        description=handler.__doc__,
                    )
                )
            except Exception:  # 1 つの悪い宣言で、ほかの道具を隠さない
                logger.warning("declared tool %s could not be registered", name, exc_info=True)
                continue
            self._served[name] = tool
        self._mark = mark

    async def on_list_tools(self, context, call_next):
        self.sync()
        return await call_next(context)

    async def on_call_tool(self, context, call_next):
        self.sync()
        return await call_next(context)


def _register_declared_query_tools(mcp: FastMCP, get_client) -> None:
    """Register every dataset's declared query tools as typed FastMCP tools.

    Tool names are the declared names; if two datasets declare the same name the
    later one is prefixed with ``{dataset}_`` to avoid a collision. Names already
    taken by a hardcoded tool are likewise prefixed (defensive).
    """
    # Tools come from the workbench registry (registry/<id>/query_tools.yaml) —
    # what the user's catalog shows. The repo-bundled examples (datasets/<name>/)
    # are dev/demo content, served only with ASTERISM_BUNDLED_TOOLS=1, so this
    # surface never lists datasets that exist nowhere in the UI. Source order and
    # the collision rule live in asterism.catalog so find_datasets reports the
    # SAME served name a caller must send (a discovery answer naming a tool that
    # is not registered is worse than no discovery at all).
    #
    # 登録は起動の時に 1 回、その後は一覧・呼び出しのたびに宣言と突き合わせる
    # （:class:`_DeclaredQueryTools`）。
    declared = _DeclaredQueryTools(mcp, get_client)
    declared.sync()
    mcp.add_middleware(declared)


# ----------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------

_DEFAULT_HOST: Final[str] = "0.0.0.0"
_DEFAULT_PORT: Final[int] = 8002


def _main(argv: list[str] | None = None) -> int:
    import argparse

    p = argparse.ArgumentParser(
        prog="asterism",
        description="asterism self-built FastMCP tools server.",
    )
    p.add_argument(
        "--transport",
        choices=("http", "stdio"),
        default="http",
        help="MCP transport. http for compose / Crucible / Dify; stdio for local agents.",
    )
    p.add_argument("--host", default=_DEFAULT_HOST)
    p.add_argument("--port", type=int, default=_DEFAULT_PORT)
    p.add_argument("--log-level", default="info")
    args = p.parse_args(argv)

    logging.basicConfig(level=args.log_level.upper(), format="%(asctime)s %(message)s")
    mcp = build_server()

    if args.transport == "stdio":
        mcp.run(transport="stdio")
    else:
        # FastMCP's HTTP transport listens on ``/mcp`` by default.
        mcp.run(transport="http", host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
