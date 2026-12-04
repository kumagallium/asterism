"""FastAPI upload + status surface for asterism Phase 2.

Endpoints
~~~~~~~~~

``POST /upload/{kind}`` (kind in {papers, samples, curves})
    Accepts a multipart ``file=`` part, writes it atomically into
    ``<drop_root>/<kind>/<filename>``, and returns the saved path. The
    background watcher picks the file up and triggers an ingest pass.

``GET /jobs?limit=N``
    Tail of ``jobs.jsonl``. Default 50 most recent.

``GET /health``
    Liveness + Oxigraph reachability.

The watcher runs inside this process as a background asyncio task wired up
via the FastAPI ``lifespan`` callback. We deliberately keep both surfaces in
the same process so they share an OxigraphClient pool and a single jsonl
log writer.
"""

from __future__ import annotations

import asyncio
import contextlib
import csv
import difflib
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
from collections.abc import AsyncIterator, Callable, Collection, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple

import httpx
import yaml
from asterism import (
    class_schema as class_schema_mod,
)
from asterism import (
    crosswalk,
    crosswalk_discover,
    crosswalk_runtime,
    documents,
    grounding,
    outer_marks,
    outer_netcheck,
    relation_catalog,
    reshape,
    shapes,
    substrate,
)
from asterism import (
    dataset_summary as dataset_summary_mod,
)
from asterism import flag_reconcile as flag_reconcile_mod
from asterism import record_store as record_store_mod
from asterism import record_ticket as record_ticket_mod
from asterism import records as records_mod
from asterism import retired_ids as retired_ids_mod
from asterism.datasets import datasets_root, load_dataset
from asterism.exposure import raw_sparql_enabled
from asterism.kind_counts import kind_counts
from asterism.metadata import (
    fetch_metadata_graph,
    graph_from_turtle,
    project_mie_yaml,
    write_metadata_graph,
)
from asterism.ontology_projection import (
    STANDARD_PREFIXES,
    extract_prefixes,
    model_yaml_class_labels,
    project_mapping_ir,
    project_model_yaml,
)
from asterism.outer_mirror import HubBuilder, OuterIO, OuterMirror, OuterWithdrawError
from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
from asterism.prov_graph import prov_graph
from asterism.query_tools import (
    QueryToolError,
    annotate_output_kind,
    lint_query_tool,
    parse_query_tools,
    run_query_tool,
    synthesize_query_tools_from_trial_queries,
    write_registry_query_tools,
)
from asterism.rml_summary import summarize_rml
from asterism.starrydata import IngestConfig
from asterism.store_copy import OuterStoreWriter
from asterism.store_inner import InnerStore
from asterism.store_outer import OuterStore
from asterism.store_role import verify_stores
from asterism.watcher import (
    DEFAULT_GRAPH_PREFIX,
    DEFAULT_SETTLE_S,
    KINDS,
    WatcherConfig,
    watch,
    watch_tree,
)
from asterism_step0.crosswalk_propose import propose_crosswalk_mapping
from asterism_step0.inspect import inspect_source_set, render_markdown
from asterism_step0.instance_iri import DEFAULT_IRI_BASE, normalize_iri_base
from asterism_step0.llm import (
    DEFAULT_ANTHROPIC_MODEL,
    DEFAULT_GEMINI_MODEL,
    DEFAULT_OPENAI_MODEL,
    CopilotUnavailableError,
    as_completion,
    list_available_models,
)
from asterism_step0.llm import make_llm as build_llm_client
from asterism_step0.materialize import (
    _MODEL_HEADERS,
    _pick_block,
    extract_code_blocks,
    materialize_schema,
)
from asterism_step0.propose import LLMClient
from asterism_step0.refine import refine_schema
from asterism_step0.skeleton_annotate import (
    annotate_skeleton,
    apply_key_safety_fix,
    assemble_skeleton_from_judgments,
    fold_twin_kinds,
)
from asterism_step0.staged_propose import (
    COLUMN_DECISION_ACTIONS,
    apply_column_decisions_to_document,
    apply_column_meanings_to_document,
    apply_display_meta_to_document,
    human_pinned_edits,
    propose_column_meanings,
    propose_skeleton,
    remove_stale_column_includes_from_document,
)
from asterism_step0.validate import SchemaBundle, spec_source_files, validate_schema
from fastapi import (
    Depends,
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi import Path as PathParam
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.openapi.utils import get_openapi
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from asterism_api import (
    appdata,
    autolink,
    crosswalk_existing,
    crosswalk_names,
    design_loop,
    exchange,
    record_tickets,
    registry,
    server_keys,
    staging,
    togomcp_sync,
)
from asterism_api import process_lock as process_lock_mod
from asterism_api import read_keys as read_keys_mod
from asterism_api import retired_secret as retired_secret_mod
from asterism_api import usage as usage_ledger
from asterism_api.appdata_cards_routes import register_appdata_cards
from asterism_api.cards_routes import register_cards
from asterism_api.class_schema_routes import register_class_schema
from asterism_api.classes_routes import register_classes
from asterism_api.converse_routes import register_converse
from asterism_api.dataset_locks import BUSY_CODE, BUSY_MESSAGE, DatasetBusy, locks_of
from asterism_api.dataset_summary_routes import register_dataset_summary
from asterism_api.demo_relay import create_demo_relay
from asterism_api.export_routes import register_export
from asterism_api.inbox_routes import register_inbox
from asterism_api.jobs import JobManager
from asterism_api.knowledge_copy import register_knowledge_copy_routes
from asterism_api.knowledge_import import register_knowledge_import_routes
from asterism_api.knowledge_questions import register_knowledge_questions_routes
from asterism_api.knowledge_relations import register_knowledge_relations_routes
from asterism_api.knowledge_review import register_knowledge_review_routes
from asterism_api.mcp_client_routes import register_mcp_client_routes
from asterism_api.outer_door import DoorSettings, OuterDoor, reader_state, register_outer_door
from asterism_api.outer_routes import register_outer_routes
from asterism_api.questions_routes import (
    apply_questions,
    build_question_sparql,
    clean_questions,
    dump_questions,
    is_reserved_tool_name,
    register_questions,
    selection_error,
)
from asterism_api.sample_routes import register_sample_routes
from asterism_api.tool_loop import ToolLoopResult, propose_tool_with_correction
from asterism_api.upper_routes import (
    apply_upper,
    clean_upper,
    dump_upper,
    load_upper,
    merge_upper,
    register_upper,
)

# asterism_api.place_routes / asterism_api.license_routes は意図的にここで
# import しない: どちらのモジュールも `from asterism_api.main import
# Settings, ...` を実行時に必要とし（object-cards-ui.md 契約 §4.3・
# contract_pr_d.md §1 実装時の記述）、この位置（`Settings` クラス定義より
# 前・本ファイルの import ブロック）でトップレベル import すると
# "partially initialized module" の循環 import で必ず落ちる。build_app 内、
# `Settings`/`_write_credential_ok`/`_project_meta_graph` が既に定義された
# 後の呼び出し時 import に遅延させている（下の register_place(app, cfg)・
# register_license(app, cfg) の直前を参照）。``asterism_api.export_routes``
# は ``Settings`` を ``TYPE_CHECKING`` でしか参照しないため、この制約を
# 受けずトップレベル import できる。

if TYPE_CHECKING:
    import rdflib
    from asterism.dialect import SourceDialect


class RefineRequest(BaseModel):
    """Body for POST /api/refine: the current schema + review comments."""

    schema_md: str
    comments: list[str]
    # Output language for the resolution log / schema prose (e.g. "ja").
    # Absent/empty → English (legacy behaviour). Headings / identifiers stay
    # English regardless — materialize extracts artifacts by English headings.
    language: str | None = None
    # Where the design's source lives, when there is one. Two jobs, both of them
    # backstops for the MANUAL round:
    #   * the persisted source is what lets the refined document go through the
    #     SAME validation + deterministic self-correction round 0 runs (a weak
    #     model asked for one wording change can drop a `datatype:` and turn
    #     numbers into strings);
    #   * and it is where the closed-menu oracle (exact filenames, real columns,
    #     Tier-0 menu) comes from — without it the human's "AI に直してもらう"
    #     rounds ran on the symptom text alone (live 2026-08-18: the model
    #     invented 17 camel-cased column names over five clicks).
    # The dataset's own persisted source wins; the staged copy (ADR
    # source-staging.md) covers a design not attached yet. Both optional: absent
    # → refine behaves exactly as before, one LLM call, no menu and no backstop.
    dataset_id: str | None = None
    staging_id: str | None = None


class MaterializeRequest(BaseModel):
    """Body for POST /api/materialize: the proposal/refine Markdown to split."""

    proposal_md: str
    dataset_name: str = "dataset"
    # When true (default), persist the bundle to the registry so it shows up in
    # the Gallery. Set false for a throwaway validation-only run.
    persist: bool = True
    # Redesign target: when set, re-materialize OVERWRITES this existing dataset's
    # artifacts/design IN PLACE (same id — graphs / IRIs / lifecycle / source
    # preserved) instead of minting a new dataset. The user re-applies data via the
    # existing re-ingest controls. Ignored when persist is false.
    dataset_id: str | None = None
    # Design-time source that is NOT yet attached (ADR source-staging.md): the
    # wizard stages uploads once and designs against them; attach happens only
    # after materialize succeeds. Until then the dataset has no source dir, so
    # every source-grounded check here (dialect re-pin, column existence with
    # did-you-mean, numeric typing, join-key candidates) used to be silently
    # skipped on a brand-new design — the manual "AI に直してもらう" rounds ran
    # blind and a design with 17 invented column names was reported "clean"
    # (live 2026-08-18). With the staging id the same checks run against the
    # staged copy. The dataset's own persisted source still wins when present.
    staging_id: str | None = None
    # S4's ☑「他のデータとつながる手がかり」(契約メモ contract_pr_f15.md §1.1):
    # the (source, column) pairs the human opted into as a cross-dataset join
    # key. Persisted verbatim to the registry's ``handles.json`` so autolink
    # (§1.4) can read them back after promote. ``None`` on a redesign means
    # "unchanged" — the existing handles.json is carried forward rather than
    # wiped, so a re-materialize can never silently drop a ☑ the human already
    # made.
    handles: list[dict] | None = None
    # 上位構造 ADR §2.5.3（``upper.json``）・§2.3（``questions.json``）。``handles`` と同じ運び方 —
    # ``None`` は「そのまま」（既存を保つ）、送れば置換。``upper`` の ``applied_at`` は
    # サーバの値で、
    # 送っても消費済みを未消費に戻せない（``merge_upper``）。
    upper: list[dict] | None = None
    questions: list[dict] | None = None
    # What the wizard settled BEFORE the design (ADR meaning-before-identity
    # §7-4): what each column means, and which columns are not taken in — the
    # same two lists ``/api/propose/continue`` built the design from. Read only
    # when this call MINTS the dataset (no ``dataset_id``): they are filed in
    # the new dataset's own stores (``column-meanings.json`` /
    # ``column-decisions.json``) in the same step, so every later round — an AI
    # fix, a re-save, another browser reopening the design — has them from the
    # first moment there is a dataset. On an existing dataset they are IGNORED:
    # the stores are the truth there, and they change only through the
    # ``column-meanings`` / ``column-decisions`` endpoints (a re-save must never
    # write what the meaning screen was left without saving).
    column_meanings: list[dict] | None = None
    column_decisions: list[dict] | None = None


class StagingSourcesBody(BaseModel):
    """Body for POST /api/staging/{id}/sources: the tables to actually use.

    One Excel workbook becomes one table per sheet (K6), and the human is the
    only one who knows which sheets hold data and which hold a chart. Names are
    the canonical (slugged) source names the record already holds; anything else
    is ignored, so a stale client can never widen the selection to a file the
    record does not have.
    """

    sources: list[str] = []


class ReshapeSpecBody(BaseModel):
    """Body for POST /api/staging/{id}/reshape and PUT /api/datasets/{id}/reshape:
    the human-judged ReshapeSpec (ADR source-reshape.md §4.0) to apply. Whatever
    the default proposal was, this REPLACES it outright — the machine's default
    is only ever a seed (R5)."""

    spec: dict[str, object]


class DisplayMetaEdit(BaseModel):
    """One human correction to a column's MEANING or UNIT (kantan S6, K8).

    Display metadata only: it changes what the reviewer reads, never a value,
    never a triple. ``predicate`` identifies the row (expanded IRI or the CURIE
    the design wrote); ``map`` / ``column`` narrow it when one predicate is bound
    by more than one map. An omitted field is left alone; an empty string clears
    it (the human saying "this was wrong and I have nothing better").
    """

    predicate: str
    map: str | None = None
    source: str | None = None
    column: str | None = None
    label: str | None = None
    unit: str | None = None


class DisplayMetaBody(BaseModel):
    """Body for POST /api/datasets/{id}/display-meta: a batch of S6 corrections."""

    edits: list[DisplayMetaEdit] = []


class ColumnDecision(BaseModel):
    """A human decision about one source column.

    ``include`` / ``exclude`` answer "is this column mapped at all" (a column the
    AI proposal left out). ``own`` answers a different question — "several kinds
    record this column; which one KEEPS it" — the ownership tie the rows could
    not break (ADR column-ownership-and-growth G1). Both live in one durable
    store because both are statements about the same physical source column, and
    the latest one wins.
    """

    source: str
    column: str
    action: Literal["include", "exclude", "own"]
    map: str | None = None
    map_class: str | None = None
    label: str | None = None
    unit: str | None = None
    datatype: str | None = None


class TrialQueryRunBody(BaseModel):
    """⑥「自分の問い」を staged graph で 1 回走らせる選択（閉じた選択・自由記述の SPARQL なし）。"""

    op: Literal["count", "range", "top"]
    kind_iri: str | None = None
    property_iri: str | None = None


class ColumnFit(BaseModel):
    """列の当てはめ先（``GET /api/vocab/fit`` の候補 1 つを人が受けたもの）。"""

    term: str
    kind: Literal["shared", "standard", "dataset"]
    matched_by: Literal["label", "alias", "column"]


class ColumnMeaning(BaseModel):
    """What ONE source column MEANS — the input layer of a dataset's display metadata.

    ADR ``meaning-before-identity.md`` §6. Keyed by ``(source, column)``: that is
    the only identity a column has before a design exists, and the meaning of a
    column is decided by the data, not by the design later built on it. The
    predicate-keyed ``display-meta.json`` store stays as the PROJECTION of this
    onto a design that has been built (so the detail tier and post-redesign
    reconciliation keep working unchanged).
    """

    source: str
    column: str
    label: str | None = None
    unit: str | None = None
    # 上位構造 ADR §2.5.3: 人が受けた当てはめ（既にある語と同じ項目として結ぶ）。表示専用の提案を
    # 受けた記録で、線そのものは ``upper.json`` が公開で書く。送らなければそのまま、``null`` を
    # 送ると外す。
    fit: ColumnFit | None = None


class ColumnMeaningsBody(BaseModel):
    """Body for POST /api/datasets/{id}/column-meanings."""

    meanings: list[ColumnMeaning] = []


class ColumnRef(BaseModel):
    """One physical source column, named the way every per-column store names it."""

    source: str
    column: str


class ColumnDecisionsBody(BaseModel):
    """Body for POST /api/datasets/{id}/column-decisions."""

    decisions: list[ColumnDecision] = []
    # Columns whose stored ``exclude`` the person took back on the meaning
    # screen (the row is 「取り込む」 again). Without this there was no way to
    # un-say it: the store kept the exclusion, and every later save removed the
    # column from the design again however the screen read. Only an ``exclude``
    # is withdrawn — the column goes back to "not decided", it is not included
    # by this (an include needs a kind and a meaning, which is another screen's
    # question). A column that is also in ``decisions`` takes that decision.
    withdrawn_exclusions: list[ColumnRef] = []
    # The wizard settles a duplicated column at S5 — BEFORE the attach step has
    # persisted the source. The staged copy is the design-time source there
    # (ADR source-staging.md), exactly as it is for /api/materialize.
    staging_id: str | None = None


class RenameRequest(BaseModel):
    """Body for POST /api/datasets/{id}/rename: the new DISPLAY name (id is immutable)."""

    name: str


class QueryToolBody(BaseModel):
    """Body for POST /api/datasets/{id}/tools: one declared, parameterized,
    read-only SPARQL tool (same shape as a datasets/<name>/query_tools.yaml entry).
    Validated server-side via asterism.query_tools.parse_query_tools (read-only +
    safe binding) before it is persisted — saving IS the human-vet gate."""

    name: str
    query: str
    title: str = ""
    description: str = ""
    parameters: list[dict] = []
    result: dict = {}
    # object-cards-ui.md §3: the answer's shape (asterism.query_tools.OUTPUT_KINDS).
    # None = omitted = "facts" (backward compat) — stripped before persisting so
    # a legacy declaration's YAML never grows an ``output_kind: null`` line.
    output_kind: str | None = None


class ToolProposeBody(BaseModel):
    """Body for POST /api/datasets/{id}/tools/propose: a natural-language intent
    the AI drafts a query tool for (P2). The draft is returned for human review,
    never auto-saved. ``language`` (i18next code, e.g. ``"ja"``) switches the
    draft's human-readable prose (title/description) — name/SPARQL/IRIs stay
    English; absent = English (legacy). ``autocorrect=False`` is the kill-switch
    for the self-correction loop (single LLM shot; the deterministic vet still
    runs)."""

    intent: str
    language: str | None = None
    autocorrect: bool = True


class ToolRunBody(BaseModel):
    """Body for POST /api/datasets/{id}/tools/{name}/run: the typed arguments to
    bind into a saved (human-vetted) query tool. The deterministic, read-only,
    key-free execution path — no LLM, the same typed surface MCP exposes."""

    args: dict = {}


class CrosswalkBuildBody(BaseModel):
    """Body for POST /api/crosswalk[/{perspective_id}]/build (crosswalk-hub.md ①,
    multi-perspective ADR). When a ``config`` is given (the authoring flow: which
    datasets + which concept-bearing predicate participate) it is validated, persisted,
    and built; omit it to rebuild from the persisted config. ``name`` is a human label
    for a new perspective. The mapping is a human-vetted claim — building it IS that
    gate (the same way saving a query tool is)."""

    config: dict | None = None
    name: str = ""


class CrosswalkProposeBody(BaseModel):
    """Body for POST /api/crosswalk/propose: the datasets to crosswalk + the shared
    concept. The LLM suggests each dataset's concept-bearing predicate (返り値は下書き
    — never built); the human confirms/edits in the authoring UI (the vet gate).
    ``language`` (i18next code) switches the human-readable ``why`` reasons —
    predicate IRIs stay verbatim; absent = English (legacy)."""

    dataset_ids: list[str] = []
    concept: str = "composition"
    language: str | None = None


class ConsultFocusColumn(BaseModel):
    """The column the user's cursor is on right now (D4), if any."""

    name: str = ""
    samples: list[str] = []


class ConsultPendingColumn(BaseModel):
    """One row of S6's "まだ取り込んでいない項目" (droppedColumns) table."""

    name: str = ""
    samples: list[str] = []


class ConsultColumn(BaseModel):
    """One row of S6's "項目の意味" table — a column with a decided meaning/unit
    (blank when not yet filled in). ``samples`` (2026-08-25 extension): real
    values, so a "意味が未入力の項目" question can be answered from the actual
    data, not just the bare column name."""

    name: str = ""
    meaning: str | None = None
    unit: str | None = None
    samples: list[str] = []


class ConsultKind(BaseModel):
    """One row of S4's「データの数えかた」ゲート — a map's key columns and its
    current "1 件が表すもの" (class/kind) name, verbatim from the same data
    SkeletonGate renders."""

    map: str = ""
    source: str = ""
    key_columns: list[str] = []
    kind_name: str | None = None
    # ADR kind-splitting-and-consult-suggestions D3: この種類がいま**項目として**
    # 持つ列。`splits`(どの列を新しい種類へ)・`owners`(どの列を載せ替えるか)は、
    # これが無いと「どの列があるのか教えてください」と聞き返すしかない。
    columns: list[str] = []


class ConsultContext(BaseModel):
    """What the drawer is standing in front of (D4) — attached automatically by
    the UI, never typed by the user. Every field optional: the drawer also
    works from a screen with no design context (D2's ``general`` thread).

    ``pending_columns``/``columns`` (2026-08-25 extension) are S6's two column
    tables, verbatim from the same data the screen renders — a real-LLM
    dogfood found the model asking "which columns?" when the person had just
    asked about the ones visibly listed on screen. Input-guarded (not just
    trusted client state) since this rides every consult call: at most 40
    columns, 3 samples each, and every string capped so a pathological client
    payload can't blow up the prompt."""

    step: str | None = None
    dataset: str | None = None
    skeleton_summary: str | None = None
    focus_column: ConsultFocusColumn | None = None
    pending_columns: list[ConsultPendingColumn] = []
    columns: list[ConsultColumn] = []
    # 2026-08-25 D10 extension (B): S4 gate's per-map key columns + kind name.
    kinds: list[ConsultKind] = []


class ConsultMessage(BaseModel):
    role: str
    content: str


class ConsultBody(BaseModel):
    """Body for POST /api/design/consult: a stateless one-shot chat turn (D3).
    ``messages`` is the transcript the CLIENT holds (this endpoint has no
    memory of its own); ``context`` is what the drawer is standing in front of
    (D4)."""

    messages: list[ConsultMessage] = []
    context: ConsultContext | None = None


class CrosswalkDiscoverBody(BaseModel):
    """Body for POST /api/crosswalk/discover: find the crosswalks that COULD exist by
    comparing the promoted datasets' actual values (kantan-mode ADR). No LLM and no API
    key — the join keys come from the closed normalizer set, so this is deterministic
    and repeatable. Every field bounds the scan; the response echoes the bounds and
    discloses whatever they cut off. ``dataset_ids`` empty = scan everything promoted."""

    dataset_ids: list[str] = []
    min_datasets: int = Field(2, ge=2, le=8)
    max_datasets: int = Field(12, ge=2, le=50)
    max_predicates_per_dataset: int = Field(12, ge=1, le=64)
    max_values_per_predicate: int = Field(2000, ge=50, le=20000)
    min_shared_keys: int = Field(2, ge=1, le=1000)
    max_candidates: int = Field(12, ge=1, le=50)


class CrosswalkJoinParticipant(BaseModel):
    """R6 (契約 contract_d_discover_existing.md): 既存のつながりに足す 1 参加者。"""

    dataset_id: str
    label: str = ""
    predicate: str
    subject_class: str | None = None


class CrosswalkJoinBody(BaseModel):
    """Body for POST /api/crosswalks/{perspective_id}/join — 既にある concept に、
    まだ参加していないデータセットを足す（合流先は「候補と既存のつながりを、
    参加者で突き合わせる」R2/R6 で決まったもの。ここは足すだけ）。"""

    concept: str
    participants: list[CrosswalkJoinParticipant] = []


class CrosswalkAlignBody(BaseModel):
    """Body for POST /api/crosswalk/align (multi-perspective ADR §Phase 2): assert (or,
    with ``remove``, withdraw) a schema relationship between two perspective terms.
    ``relation`` is from the closed set (owl:equivalentClass / rdfs:subClassOf /
    owl:equivalentProperty / rdfs:subPropertyOf). A human-vetted, reversible, citable
    claim — additive, never auto-reasoned."""

    source: str
    target: str
    relation: str = "equivalentClass"
    from_perspective: str = ""
    to_perspective: str = ""
    remove: bool = False
    # この線が答える問い（共有の言葉の CQ の題。任意）。来歴 xw:answersCq に記録される。
    cq: str | None = None


class NormalizerPreviewBody(BaseModel):
    """Body for POST /api/crosswalk/normalizer/preview: try a declarative normalizer
    recipe (ordered closed primitive ids) on sample values, so the human can see the
    join key before authoring it (crosswalk-normalizer-recipes.md). Pure compute — no
    store access; the closed primitive set is the safety gate."""

    recipe: list[str] = []
    samples: list[str] = []


class GroundSchemaBody(BaseModel):
    """Body for POST /api/ground/schema: attach external-standard candidates to a PROPOSED
    schema (external-standard-alignment.md §8). Give the propose markdown (its rdf-config
    model.yaml block is extracted) or the model.yaml directly. Read-only + deterministic —
    candidates come only from the closed catalog, never from the LLM."""

    proposal_md: str = ""
    model_yaml: str = ""


class GroundTermsBody(BaseModel):
    """Body for POST /api/ground/terms: batch-ground a list of term names（ことばの
    地図が 1 往復で全語の接地候補を得るため — 1 語ずつの GET /api/ground では語数分の
    往復になる）. Read-only + deterministic; same closed catalog as GET /api/ground."""

    terms: list[dict[str, str]] = []
    limit_per_term: int = 1
    min_score: int = 90
    #: 名前ではなく IRI が先に分かっている語（設計が直に使う語・対応の行き先）。
    #: 返答の ``names`` に ``{iri: カタログの名前}`` を返す。
    iris: list[str] = []


class UsageEventBody(BaseModel):
    """Body for POST /api/usage: one LLM-usage event (token counts only — no cost).

    The api's own endpoints record usage in-process; this route is the receiver for
    the demo-agent's agentic Ask, which runs in a separate process and POSTs its
    accumulated tokens here so all spend lands in one ledger (write-gated)."""

    feature: str = "ask"
    provider: str = ""
    model_id: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


class ModelsAvailableBody(BaseModel):
    """Body for POST /api/models/available (model picker #②).

    User-brought credentials used only to list the models they can use; never
    persisted server-side (D7). ``api_base`` is for openai-compatible providers."""

    provider: str = "anthropic"
    api_key: str | None = None
    api_base: str | None = None


class ServerKeyBody(BaseModel):
    """Body for POST /api/llm/server-keys — set/clear the shared server-side key.

    A blank ``api_key`` clears the provider's key. ``api_base`` is required for
    openai-compatible (the endpoint the shared key is pinned to)."""

    provider: str = "anthropic"
    api_key: str = ""
    api_base: str | None = None


# camelCase → words, for the last-resort reading of a term IRI.
_RE_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
# Full-width parens spelled as escapes: a Japanese column heading uses them,
# and the literal characters read as typos next to their ASCII twins.
_RE_TRAILING_PARENS = re.compile(r"[\uff08(][^\uff08()\uff09]*[)\uff09]\s*$")


def _label_from_column(column: str | None) -> str | None:
    """A source column heading, minus the unit its parentheses carried.

    ``Seebeck coeff.(V/K)`` → ``Seebeck coeff.``. The unit is already shown
    separately, and repeating it inside the name reads as a mistake.
    """
    if not column or not column.strip():
        return None
    from asterism_step0.units import extract_unit_from_label

    text = column
    if extract_unit_from_label(column):
        text = _RE_TRAILING_PARENS.sub("", text)
    text = text.strip().strip("_-").strip()
    return text or None


def _unit_echoes_its_term(unit: str, column: str | None, predicate: str | None) -> bool:
    """True when an authored ``unit:`` is just the column (or predicate) name again.

    A weak model that is handed K8's optional ``label:``/``unit:`` pair reliably
    fills BOTH with the same thing, so a text column ends up carrying
    ``unit: Name`` — and the review screen then asks a person to confirm a unit
    for a chemical name. The label side already drops this echo before display;
    the unit side did not, which is the half a person notices ("単位に単位じゃ
    ないものが入っている", 2026-08-19 review).

    Deliberately narrow: only an echo is dropped, never an unrecognised unit. A
    genuine unit is not its own column heading, so nothing real is lost — and a
    unit a person types is kept whatever it says (they know what it means).
    """
    text = (unit or "").strip()
    if not text:
        return False

    def key(value: str | None) -> str:
        return re.sub(r"[\s_\-.]+", "", (value or "")).casefold()

    target = key(text)
    if not target:
        return False
    if target == key(_label_from_column(column) or column):
        return True
    local = (predicate or "").rsplit("#", 1)[-1].rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    return target == key(local)


def _trial_display(
    artifacts: dict[str, str],
) -> tuple[Callable[[str], str | None], Callable[[str], str | None]]:
    """``(label_of, unit_of)`` — /trial-queries と ⑥「自分の問い」の実行が共に通る表示名の引き方。

    Display enrichment — the same sources /rules merges: the IR's reviewed
    label/unit per predicate + the model.yaml rdfs:labels. All deterministic;
    all optional (a broken IR must not block S7).
    """
    labels = _model_yaml_labels(
        str(artifacts.get("model.yaml") or ""),
        str(artifacts.get("mapping.rml.ttl") or ""),
        str(artifacts.get("mie.yaml") or ""),
    )
    try:
        ir_meta = _ir_predicate_display(str(artifacts.get("mapping.yaml") or ""))
    except Exception:
        ir_meta = {}  # enrichment only — a broken IR must not block S7

    def label_of(iri: str) -> str | None:
        # ① authored label (K8) ② model.yaml projection ③ the source column
        # heading ④ the term IRI read as words. The last two are new: the
        # trial questions on S7 are read aloud by the person who made the
        # file, and "hasSeebeckCoefficient の範囲は" is not their language
        # when the server is holding the column heading they typed.
        return (
            (ir_meta.get(iri) or {}).get("label")
            or labels.get(iri)
            or (ir_meta.get(iri) or {}).get("column_label")
            or _humanize_term_iri(iri)
            or None
        )

    def unit_of(iri: str) -> str | None:
        return (ir_meta.get(iri) or {}).get("unit") or None

    return label_of, unit_of


def _trial_graph(dataset_id: str, meta: dict) -> tuple[str, str]:
    """``(読む graph, read_from)`` — /trial-queries と ⑥の実行が共に読む graph と、その言い分け。

    公開前は staged の下書き（``graph_iri``）、公開後は公開した版（``live_graph``・同じ graph）。
    ``read_from`` は ``draft`` / ``published`` / ``retracted``。

    新しい取り込みは必ず ``promoted`` を下ろす（``mark_ingested``）ので、立っていれば公開した版、
    下りていれば公開前の下書き。画面はこれを見て言い分ける — 公開済みのデータセットを見直しで
    開き、何も作り直さずに「ためす」へ出ると、問いは公開した版に走るのに、画面は「公開前の下書きに
    取り込めました」と言っていた（実機 2026-10-05）。公開をやめたデータセットは、読むのは公開した
    版のままだが、いまは公開していないので別に言う（画面は「公開済み」と言わない）。
    """
    staged_iri = (
        meta.get("graph_iri")  # the staged draft (pre-promote)
        or meta.get("live_graph")  # the live version graph (post-promote)
        or substrate.canonical_graph_iri(dataset_id)  # pre-part5 records
    )
    if not meta.get("promoted"):
        read_from = "draft"
    elif meta.get("status") == "retracted":
        read_from = "retracted"
    else:
        read_from = "published"
    return staged_iri, read_from


def _humanize_term_iri(iri: str) -> str | None:
    """Last resort: read a term IRI's local name as words, or None.

    ``…#hasSeebeckCoefficient`` → ``Seebeck Coefficient``. Returns None when the
    reading is identical to the local name (``…#Sample`` → ``Sample``): a label
    that repeats what the caller already shows is noise, and the endpoints
    promise not to manufacture one out of nothing. Display only — it never
    touches stored data, and every earlier source (authored label, model.yaml
    projection, source column) wins over it.
    """
    tail = iri.rsplit("#", 1)[-1].rsplit("/", 1)[-1]
    if not tail:
        return None
    stripped = re.sub(r"^(has|is)(?=[A-Z])", "", tail)
    spaced = _RE_CAMEL_BOUNDARY.sub(" ", stripped.replace("_", " ").replace("-", " "))
    words = " ".join(spaced.split())
    return words if words and words != tail else None


# テンプレートの穴あき（{列}）。コンパイラが「穴あきが無ければ定数」と決めるときの
# 数え方（``rml_compile._HAS_PLACEHOLDER``）と同じ — エスケープした ``\{`` も穴あきに数える。
_RE_TEMPLATE_HOLE = re.compile(r"\{[^{}]+\}")


class _IrDisplayEntry(NamedTuple):
    """IR の 1 行ぶんの表示メタと、その行が RML でどう書き出されるか。

    ``kinds`` はその行の map の種類（展開済み IRI）。``shape`` は RML の要約
    （:func:`summarize_rml`）の行の ``kind`` と同じ言葉、``value`` はテンプレート・
    定数の行が RML に持つ文字列。列を読まない行を突き合わせる鍵になる
    （:func:`_ir_display_by_kind`）。
    """

    predicate_iri: str
    column: str
    extra: dict[str, str]
    kinds: tuple[str, ...]
    shape: str
    value: str


def _ir_display_entries(mapping_ir_yaml: str) -> list[_IrDisplayEntry]:
    """One entry per property row (display metadata may be empty).

    The single pass every keyed view below is built from, so the per-row rules
    (authored label → link target's kind label → column heading → unit
    fallbacks) live in exactly one place. Rows with EMPTY metadata are returned
    too: the (kind, predicate) lookup must know they exist to stay silent when
    they disagree with their siblings. The three keyed views skip them.

    ``shape``/``value`` mirror ``rml_compile.object_map`` — the same case split,
    so an entry can be matched to the compiled row it became.
    """
    from asterism_step0.mapping_ir import BUILTIN_PREFIXES, parse_mapping_ir
    from asterism_step0.units import extract_unit_from_label

    ir = parse_mapping_ir(mapping_ir_yaml)
    prefixes = dict(BUILTIN_PREFIXES) | dict(ir.prefixes)

    def expand(term: str) -> str:
        prefix, sep, rest = term.partition(":")
        if sep and prefix in prefixes:
            return prefixes[prefix] + rest
        return term

    def expand_head(template: str) -> str:
        # コンパイラは先頭（最初の { まで）の CURIE だけを展開する
        head, brace, rest = template.partition("{")
        return expand(head) + brace + rest

    def compiled(prop: Any) -> tuple[str, str]:
        if prop.constant is not None:
            is_iri = prop.object_type == "iri"
            return "constant", expand(prop.constant) if is_iri else prop.constant
        if prop.object_template is not None:
            literal = prop.object_type == "literal"
            if prop.transform and not literal:
                return "function", ""  # 変換つきのテンプレートは関数として書き出される
            text = prop.object_template if literal else expand_head(prop.object_template)
            # 穴あき（{列}）の無いテンプレートは、定数として書き出される
            return ("template" if _RE_TEMPLATE_HOLE.search(text) else "constant"), text
        return ("function" if prop.function is not None else "reference"), ""

    def read_column(prop: Any) -> str:
        # :func:`_row_column` と同じ数え方。``columns: [a]`` も列 a を読む行。
        if prop.column:
            return str(prop.column)
        distinct = set(prop.columns)
        return str(next(iter(distinct))) if len(distinct) == 1 else ""

    # つなぐ先の種類の表示名（subject.label）を、主語の文字列で引けるようにする。
    # CURIE で書いても完全な IRI で書いても同じ主語なので、展開してから比べる。
    # 同じ主語を持つ map が複数あって表示名が違うときは IR の順で最初
    # （種類の表示名を読むほかの場所と同じ決まり）。
    # 自分自身の map は対象外なので、map の番号も持つ。
    by_template: dict[str, list[tuple[int, str]]] = {}
    by_constant: dict[str, list[tuple[int, str]]] = {}
    for index, tm in enumerate(ir.maps):
        subject_label = (tm.subject.label or "").strip()
        if not subject_label:
            continue
        if tm.subject.template:
            key = expand_head(tm.subject.template)
            by_template.setdefault(key, []).append((index, subject_label))
        if tm.subject.constant:
            by_constant.setdefault(expand(tm.subject.constant), []).append((index, subject_label))

    def link_label(index: int, prop: Any) -> str | None:
        if prop.object_template is not None and prop.object_type != "literal":
            candidates = by_template.get(expand_head(prop.object_template), [])
        elif prop.constant is not None and prop.object_type == "iri":
            candidates = by_constant.get(expand(prop.constant), [])
        else:
            return None
        return next((name for i, name in candidates if i != index), None)

    entries: list[_IrDisplayEntry] = []
    for index, tm in enumerate(ir.maps):
        kinds = tuple(expand(cls) for cls in tm.subject.classes)
        for prop in tm.properties:
            extra: dict[str, str] = {}
            linked = link_label(index, prop)
            if prop.label:
                extra["label"] = prop.label
            elif linked:
                # 行に書いた表示名の次は、つなぐ先の種類の表示名（列の見出しより先）
                extra["label"] = linked
            elif read_column(prop):
                # Deterministic third choice, below the authored label and the
                # model.yaml projection: the source column heading the user
                # actually typed. A weak model that skipped K8's `label:` would
                # otherwise put `hasSeebeckCoefficient` in a question the user is
                # asked to read — a word from their own file always beats one.
                derived_label = _label_from_column(read_column(prop))
                if derived_label:
                    extra["column_label"] = derived_label
            if prop.unit and not _unit_echoes_its_term(prop.unit, prop.column, prop.predicate):
                extra["unit"] = prop.unit
            elif (
                prop.column
                and not prop.columns
                and prop.object_template is None
                and prop.constant is None
            ):
                derived = extract_unit_from_label(prop.column)
                if derived:
                    extra["unit"] = derived
            shape, value = compiled(prop)
            entries.append(
                _IrDisplayEntry(
                    expand(prop.predicate), read_column(prop), extra, kinds, shape, value
                )
            )
    return entries


def _ir_predicate_display(mapping_ir_yaml: str) -> dict[str, dict[str, str]]:
    """The Mapping IR's reviewer-facing display metadata per expanded predicate IRI.

    Returns ``{predicate_iri: {"label": …?, "unit": …?}}`` from the reviewed
    ``mapping.yaml`` (the design SSOT — kantan-mode ADR K8). A missing authored
    unit falls back to the bracketed-column-name extraction the materialize
    chokepoint persists (task #10), so an IR saved without it still shows the
    unit. Raises on an unparsable IR — callers pick their own degradation
    (a warning on /rules, silence on /trial-queries).

    ⚠ Predicate-only: when several maps bind the SAME predicate, the last one
    wins. Row-level display must use :func:`_ir_display_by_column`; this view is
    for the whole-design fallbacks that have no row to scope by.
    """
    meta: dict[str, dict[str, str]] = {}
    for entry in _ir_display_entries(mapping_ir_yaml):
        if entry.extra:
            meta.setdefault(entry.predicate_iri, {}).update(entry.extra)
    return meta


def _ir_display_by_column(mapping_ir_yaml: str) -> dict[tuple[str, str], dict[str, str]]:
    """Same display metadata, keyed by ``(predicate_iri, column)``.

    ⭐述語 IRI **だけ**を鍵にすると、同じ述語を複数の map が束縛したときに
    最後の 1 つが全部を塗りつぶす。値のカタログは
    :func:`ensure_value_catalog_labels` が全部に ``rdfs:label`` を書くので、
    これは例外ではなく**既定**で起きる — 実機で「化学組成」「DOI」など 6 つの
    カタログが揃って『縦軸単位』と表示された（利用者報告 2026-09-02）。

    列まで鍵に含めれば同じ述語でも別行として引ける。map 名ではなく列で照合
    するのは、RML に落ちた時点で map 名（``CompositionMap``）も subject
    テンプレート（CURIE→展開 IRI）も書き換わるのに対し、列の参照名は
    そのまま残るため（命名規約に依存しない結合鍵）。
    """
    out: dict[tuple[str, str], dict[str, str]] = {}
    for entry in _ir_display_entries(mapping_ir_yaml):
        # 表示メタが空の行も入れる。設計がその行に名前を付けなかった、も答えで、
        # 述語だけの引き方に落として別の行の名前を借りない。
        if entry.column:
            out.setdefault((entry.predicate_iri, entry.column), {}).update(entry.extra)
    return out


def _model_yaml_labels(model_yaml: str, rml_ttl: str, mie_yaml: str) -> dict[str, str]:
    """``rdfs:label`` per term IRI from the dataset's model.yaml projection.

    The same deterministic rdf-config projection promote uses — prefixes resolve
    against THIS dataset's RML/MIE declarations unioned with the standard set.
    Synchronous (rdflib) — call via ``asyncio.to_thread`` on request paths.
    """
    import rdflib

    labels: dict[str, str] = {}
    if model_yaml.strip():
        prefixes = STANDARD_PREFIXES | extract_prefixes(rml_ttl, mie_yaml)
        projected = project_model_yaml(model_yaml, prefixes)
        for subj, obj in projected.subject_objects(rdflib.RDFS.label):
            labels[str(subj)] = str(obj)
    return labels


# コンパイラが変換つきのテンプレートを書き出すときの関数の名前
# （``rml_compile.transformed_template``）。列を読む関数ではなく、値を組み立てる関数。
_TEMPLATE_FUNCTION: Final = "template"


def _row_column(row: Mapping[str, Any]) -> str:
    """The one source column a rule row reads, or ``""``.

    A plain row carries ``reference``. A function row has none at the top — its
    columns sit in ``args`` — so a single distinct column there counts as the
    row's column (two or more: the row has no ONE column, so ``""``).

    A row that COMPOSES its value is not a column read, whatever its args hold:
    the template function, or any arg that is itself a function. ``{a}-{b}``
    with a transform on ``a`` alone leaves ``b`` as the only plain reference,
    and naming the row after column ``b`` would borrow that column's label.
    """
    reference = str(row.get("reference") or "")
    if reference:
        return reference
    if row.get("kind") != "function" or row.get("function") == _TEMPLATE_FUNCTION:
        return ""
    args = [arg for arg in row.get("args") or [] if isinstance(arg, Mapping)]
    if any(arg.get("kind") == "function" for arg in args):
        return ""
    refs = {
        str(arg.get("reference"))
        for arg in args
        if arg.get("kind") == "reference" and arg.get("reference")
    }
    return next(iter(refs)) if len(refs) == 1 else ""


def _row_value(row: Mapping[str, Any], prefixes: Mapping[str, Any]) -> str:
    """The string a template / constant row carries, as the RML holds it.

    The summary compresses a constant IRI to ``prefix:local`` under the
    mapping's own prefixes; this undoes it so the IR's expanded IRI compares.
    """
    kind = row.get("kind")
    if kind == "template":
        return str(row.get("template") or "")
    if kind != "constant":
        return ""
    text = str(row.get("constant") or "")
    if row.get("constant_is_iri"):
        prefix, sep, rest = text.partition(":")
        if sep and prefix in prefixes:
            return str(prefixes[prefix]) + rest
    return text


def _ir_display_by_kind(
    entries: Sequence[_IrDisplayEntry],
    map_entry: Mapping[str, Any],
    row: Mapping[str, Any],
    prefixes: Mapping[str, Any],
) -> dict[str, str] | None:
    """Display metadata by (kind, predicate), for a row that reads no column.

    A constant, a template or a several-column row has no column to be looked up
    by, and a predicate several kinds bind (``rdfs:label``) cannot be looked up
    by the predicate alone. The kind can: the compiled map keeps the IR map's
    classes even though it renames the map itself.

    Among the IR's column-less rows of this kind and predicate, the ones that
    compile to the same shape are the candidates — narrowed to the rows with the
    very string this row carries, when there are any (two links on one
    predicate, each to its own parent, are told apart by where they point). A
    key is lent only when EVERY candidate has it and they all agree. One row
    missing it, or a split, and that key stays silent: borrowing a neighbour's
    word is worse than showing none.

    ``None`` means the IR has no such row for this kind at all (a mapping that
    was not compiled from this IR) — only then may the caller fall back to the
    predicate alone. An empty dict is an answer: the design gave no name.
    """
    subject = map_entry.get("subject")
    class_iris = subject.get("class_iris") if isinstance(subject, Mapping) else None
    kinds = {c for c in class_iris if isinstance(c, str)} if isinstance(class_iris, list) else set()
    iri = str(row.get("predicate_iri") or "")
    same_kind = [
        e for e in entries if e.predicate_iri == iri and not e.column and kinds & set(e.kinds)
    ]
    if not same_kind:
        return None
    candidates = [e for e in same_kind if e.shape == row.get("kind")]
    value = _row_value(row, prefixes)
    candidates = [e for e in candidates if value and e.value == value] or candidates
    out: dict[str, str] = {}
    for key in ("label", "unit"):
        values = {e.extra.get(key) for e in candidates}
        found = next(iter(values)) if len(values) == 1 else None
        if found:
            out[key] = found
    return out


def _merge_ir_display_metadata(mapping_ir_yaml: str, summary: dict) -> dict[str, dict[str, str]]:
    """Attach the Mapping IR's reviewer-facing ``label``/``unit`` to rule rows.

    Matching is by expanded predicate IRI so the compiled RML stays the single
    structural projection (see :func:`_ir_predicate_display`). Best-effort: an
    unparsable IR adds a warning instead of failing the read-only endpoint.
    Returns the metadata it merged, so the caller can also use its fallbacks.

    A row that reads a column is looked up by (predicate, that column —
    :func:`_row_column`); a row that reads none, by (kind, predicate)
    (:func:`_ir_display_by_kind`). The predicate alone is the last resort, used
    only when the IR holds no such row and the predicate binds a single column.
    Without the lookup by kind, a constant or a template on a predicate several
    kinds bind had nothing to be found by, and the diagram printed the
    predicate's local name as the field (``label``).
    """
    meta: dict[str, dict[str, str]] = {}
    try:
        meta = _ir_predicate_display(mapping_ir_yaml)
        if not meta:
            return meta
        entries = _ir_display_entries(mapping_ir_yaml)
        # 行の表示は (述語, 列) で引く。述語だけだと、同じ述語を複数の map が
        # 束縛したとき最後の 1 つが全部を塗る（値のカタログの rdfs:label が
        # まさにその形 — 利用者報告 2026-09-02「全部のIDが縦軸単位」）。
        by_column = _ir_display_by_column(mapping_ir_yaml)
        # 述語ごとの全体像に落ちてよいのは、その述語を束縛する列が 1 つしか
        # 無いとき（＝取り違えようがないとき）だけ。複数列に束縛された述語で
        # 落とすと、まさに他の map のラベルを借りてくることになる。
        columns_per_iri: dict[str, set[str]] = {}
        for cached_iri, cached_col in by_column:
            columns_per_iri.setdefault(cached_iri, set()).add(cached_col)
        # 同じ列を、素のままと関数を通してと 2 回読む設計で取り違えないように、
        # 関数を通すかどうかまで鍵に入れた引き方を先に試す。
        by_read: dict[tuple[str, str, bool], dict[str, str]] = {}
        for e in entries:
            if e.column:
                key = (e.predicate_iri, e.column, e.shape == "function")
                by_read.setdefault(key, {}).update(e.extra)
        raw_prefixes = summary.get("prefixes")
        prefixes = raw_prefixes if isinstance(raw_prefixes, Mapping) else {}
        for entry in summary.get("maps") or []:
            if not isinstance(entry, dict):
                continue
            for row in entry.get("properties") or []:
                iri = str(row.get("predicate_iri") or "")
                column = _row_column(row)
                extra: Mapping[str, str] | None
                if column:
                    # 列を 1 つ読む行は (述語, 行が読む列)
                    through_function = row.get("kind") == "function"
                    extra = by_read.get((iri, column, through_function))
                    if extra is None:
                        extra = by_column.get((iri, column))
                else:
                    # 列を読まない行（定数・テンプレート・複数の列）は (種類, 述語)
                    extra = _ir_display_by_kind(entries, entry, row, prefixes)
                if extra is None and len(columns_per_iri.get(iri, ())) <= 1:
                    # 述語だけ。IR に当てはまる行が無かったときの折り先
                    extra = meta.get(iri)
                if extra:
                    # ``column_label`` is a FALLBACK, resolved in
                    # :func:`_fill_missing_labels` after model.yaml has had its
                    # turn — it must not enter the row as the label here.
                    for key in ("label", "unit"):
                        if key in extra:
                            row.setdefault(key, extra[key])
    except Exception:
        warnings = summary.setdefault("warnings", [])
        if isinstance(warnings, list):
            warnings.append(
                "mapping.yaml (Mapping IR) could not be parsed; label/unit enrichment was skipped."
            )
        return {}
    return meta


def _fill_missing_labels(
    summary: dict,
    labels: dict[str, str],
    ir_meta: dict[str, dict[str, str]],
    by_column: Mapping[tuple[str, str], Mapping[str, str]] | None = None,
) -> None:
    """Give every rule row a readable name, deterministically.

    The order is fixed and never involves a model: ① the IR's authored ``label``
    (K8), ② the ``model.yaml`` ``rdfs:label`` projection, ③ the source column
    heading the row reads, ④ the term IRI's local name read as words. Before
    this, a design whose weak model skipped ① and ② left the reader looking at
    ``hasSeebeckCoefficient`` — while the server was holding the very column
    heading that person typed. Display only; the stored data is untouched.

    ② counts only when it says more than the local name: the ``model.yaml``
    projection gives every property its local name (``…/isPartOf`` →
    ``isPartOf``), and taking that as an answer skipped ③ and ④ for every row
    without an authored label — the diagrams then printed the raw local name.

    ③ is looked up by (predicate, column) — ``by_column`` from
    :func:`_ir_display_by_column` — before the predicate-only ``ir_meta``, and
    the predicate-only entry is trusted only when that predicate binds a single
    column: every value catalog binds ``rdfs:label`` (and the ones without an
    authored label are exactly the rows that land here), so the predicate-only
    ``column_label`` is the LAST catalog's heading — the same collision #554
    fixed for ① (利用者報告 2026-09-02「全部の ID が縦軸単位」). A row that reads
    no column takes no column heading at all: whichever one the predicate-only
    entry holds belongs to another row.
    """
    scoped_meta = by_column or {}
    columns_per_iri: dict[str, set[str]] = {}
    for cached_iri, cached_col in scoped_meta:
        columns_per_iri.setdefault(cached_iri, set()).add(cached_col)
    for entry in summary.get("maps") or []:
        if not isinstance(entry, dict):
            continue
        for row in entry.get("properties") or []:
            if not isinstance(row, dict) or row.get("label"):
                continue
            iri = str(row.get("predicate_iri") or "")
            if not iri:
                continue
            projected = labels.get(iri)
            if projected and projected != _iri_local_name(iri):
                # ② is already answered: the response carries the model.yaml
                # projection in its own ``labels`` map, so repeating it on the
                # row would only give the reader two copies to reconcile.
                # 投影の名前がローカル名そのものなら答えになっていない
                # （投影は項目にいつもローカル名を付ける）。③④に進む。
                continue
            # ③ the source column heading the IR bound (the row already shows the
            # raw reference in its own cell, so only the IR's cleaned form is
            # used here) ④ the term IRI read as words, and only when that
            # actually reads better than the local name.
            column = _row_column(row)
            scoped = scoped_meta.get((iri, column)) if column else None
            if scoped is None and column and len(columns_per_iri.get(iri, ())) <= 1:
                scoped = ir_meta.get(iri)
            fallback = (scoped or {}).get("column_label") or _humanize_term_iri(iri)
            if fallback:
                row["label"] = fallback


def _validate_llm_api_base(api_base: str) -> None:
    """Fail-closed SSRF guard for a user-supplied OpenAI-compatible base URL.

    Rejects non-http(s) schemes and hosts resolving to a private / loopback /
    link-local / reserved address, so an operator-hosted API cannot be turned
    into an internal port scanner or a cloud-metadata exfil vector. Local LLM
    servers (Ollama, vLLM on localhost) are a legitimate use, so private targets
    are allowed when ``ASTERISM_ALLOW_PRIVATE_LLM_BASE=1`` (set on local dev,
    leave unset in shared deployments — fail-closed by default)."""
    import ipaddress
    import socket
    from urllib.parse import urlparse

    parsed = urlparse(api_base)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(400, "api_base must be an http(s) URL")
    host = parsed.hostname
    if not host:
        raise HTTPException(400, "api_base has no host")
    if os.environ.get("ASTERISM_ALLOW_PRIVATE_LLM_BASE") == "1":
        return
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise HTTPException(400, f"api_base host does not resolve: {host}") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            raise HTTPException(
                400,
                f"api_base resolves to a non-public address ({ip}); set "
                "ASTERISM_ALLOW_PRIVATE_LLM_BASE=1 to allow a local LLM server",
            )


def _llm_coords(
    x_api_key: str | None,
    x_llm_provider: str | None,
    x_llm_model: str | None,
    x_llm_api_base: str | None,
    registry_root: Path | str | None = None,
) -> tuple[str, str | None, str | None, str | None]:
    """Resolve the per-request LLM coordinates from headers.

    Absent ``X-LLM-Provider`` → ``"anthropic"`` so requests that send only the
    legacy ``X-API-Key`` keep the exact Anthropic-default behavior. When the
    request carries no key, fall back to the operator's server-side key (UI/file
    store first, then ``ASTERISM_LLM_KEY_<PROVIDER>``) — unset by default, so a
    browser-brought key still wins and is still required unless the operator opts
    in. For an openai-compatible shared key the stored ``api_base`` is PINNED
    (overrides the request's base) so the shared key is never sent to a
    user-controlled endpoint (see :mod:`asterism_api.server_keys`)."""
    provider = (x_llm_provider or "anthropic").strip().lower() or "anthropic"
    if x_api_key:
        return provider, (x_llm_model or None), (x_llm_api_base or None), x_api_key
    key, pinned_base = server_keys.resolve(provider, registry_root)
    api_base = pinned_base or (x_llm_api_base or None)
    return provider, (x_llm_model or None), api_base, key


COPILOT_PROVIDER = "copilot-subscription"
# 固定 base の OpenAI 互換。利用者の api_base は無視する（SSRF 検査も不要）。
_FIXED_BASE_PROVIDERS = frozenset({"gemini", "google", COPILOT_PROVIDER, "copilot"})


def _is_copilot(provider: str | None) -> bool:
    return (provider or "").strip().lower() in (COPILOT_PROVIDER, "copilot")


def _copilot_unavailable() -> HTTPException:
    return HTTPException(
        400,
        {
            "code": "copilot_unavailable",
            "message": (
                "GitHub Copilot サブスクは、デスクトップ版 (単一ユーザー) でのみ使えます。"
                "共有サーバでは使えません。"
            ),
        },
    )


def _copilot_error(exc: CopilotUnavailableError) -> HTTPException:
    return HTTPException(400, {"code": exc.code, "message": str(exc)})


def _default_llm_models() -> dict[str, str | None]:
    """Non-secret per-provider default model ids, advertised to the browser.

    A fresh browser has an empty model registry, so without this it could not use
    an operator-configured shared key without first being asked to pick a
    provider and type a model id — the entry-gate the two-tier UX removes. These
    are plain identifiers (no secret), and an operator can pin one per provider
    with ``ASTERISM_LLM_MODEL_<PROVIDER>``. There is no built-in default for
    ``openai-compatible`` (model ids are endpoint-specific), so it stays ``None``
    unless the operator names one."""
    builtin: dict[str, str | None] = {
        "anthropic": DEFAULT_ANTHROPIC_MODEL,
        "openai": DEFAULT_OPENAI_MODEL,
        "openai-compatible": None,
        "gemini": DEFAULT_GEMINI_MODEL,
    }
    resolved: dict[str, str | None] = {}
    for provider, fallback in builtin.items():
        env_name = f"ASTERISM_LLM_MODEL_{provider.replace('-', '_').upper()}"
        resolved[provider] = os.environ.get(env_name, "").strip() or fallback
    return resolved


def _llm_max_tokens(value: str | None) -> int | None:
    """Parse the optional ``X-LLM-Max-Tokens`` header into an output-token cap.

    Absent / blank → None (the provider default). A weak OpenAI-compatible model
    (qwen3-class via vLLM) can reject step0's generous default cap outright, so
    the UI lets the user pin a smaller one per model. Anything that is not a
    positive integer is a client error (400), not a silent fallback."""
    if value is None or not value.strip():
        return None
    try:
        parsed = int(value.strip())
    except ValueError:
        parsed = 0
    if parsed < 1:
        raise HTTPException(400, "X-LLM-Max-Tokens must be a positive integer")
    return parsed


# ---------------------------------------------------------------------------
# design-consult-chat.md: POST /api/design/consult
# ---------------------------------------------------------------------------

CONSULT_MAX_MESSAGES = 20
CONSULT_MAX_CONTENT_CHARS = 8000

# design-consult-chat.md D8: the manual (repo-root manual/ja/*.md) is the
# single source of truth for both the human-facing help text and the AI's
# knowledge of real navigation — a screen rename only needs the manual
# edited, never the prompt. A hardcoded catalog would rot the moment the UI
# changes; concatenating the manual instead means api/tests/test_design_consult.py
# can machine-check the manual's own UI-name claims against the i18n locales.
CONSULT_MANUAL_HEADING = "## マニュアル(実在する画面の操作)"

# design-consult-chat.md D9: the fenced-code-block language tag a suggestion
# block is wrapped in — the UI (ui/src/consult/ConsultDrawer.tsx) looks for
# this exact tag to find/hide the block and parse its JSON. Kept as one
# constant so the prompt text and any future reference to the tag agree.
CONSULT_SUGGESTIONS_FENCE = "asterism-suggestions"


def _find_consult_manual_dir() -> Path | None:
    """Resolve `manual/ja/`: ``ASTERISM_MANUAL_DIR`` env var if set (must exist),
    else search upward from this file's directory for a `manual/ja` dir (finds
    the repo-root `manual/ja/` in every deployment layout this codebase runs
    from — hosted image, asterism-local, dev checkout). None if neither is
    found — callers degrade silently rather than erroring: a missing manual
    should never take the consult endpoint down, it just loses the catalog
    (the "don't invent names" guardrail in the prompt still holds on its own)."""
    override = os.environ.get("ASTERISM_MANUAL_DIR", "").strip()
    if override:
        candidate = Path(override)
        return candidate if candidate.is_dir() else None
    for parent in Path(__file__).resolve().parents:
        candidate = parent / "manual" / "ja"
        if candidate.is_dir():
            return candidate
    return None


# The manual grew from 2 files to a full user manual (2026-08-25, ADR
# design-consult-chat.md §3.8): injecting every chapter would blow the system
# prompt past ~30k chars per consult call. Only this core set — the 6-step
# walkthrough plus the screen-by-screen navigation reference — is injected;
# screens.md keeps a 1-2 line pointer for every feature, so the AI still knows
# where everything lives. The staleness test (test_manual_ui_names_exist_in_
# ui_locales) still checks EVERY manual/ja/*.md, injected or not.
_CONSULT_MANUAL_CORE = ("getting-started.md", "screens.md")


def _load_consult_manual() -> str:
    """Concatenate the core `manual/ja/` files (`_CONSULT_MANUAL_CORE`, sorted,
    deterministic order) into the block the system prompt injects. Read once at
    import time (see the module-level ``CONSULT_MANUAL_TEXT`` below) — not per
    request, so a consult call never does file I/O beyond the one LLM call.
    "" when the manual dir is missing or holds none of the core files."""
    manual_dir = _find_consult_manual_dir()
    if manual_dir is None:
        return ""
    parts: list[str] = []
    for path in sorted(manual_dir.glob("*.md")):
        if path.name not in _CONSULT_MANUAL_CORE:
            continue
        try:
            parts.append(path.read_text(encoding="utf-8").strip())
        except OSError:
            # The module logger (`logger = logging.getLogger(__name__)`)
            # isn't defined yet at this point in module load order (this
            # runs at import time, before that assignment) — a fresh
            # getLogger() call for the same name returns the identical
            # logger instance either way.
            logging.getLogger(__name__).warning(
                "consult manual: could not read %s (skipping)", path
            )
    return "\n\n".join(parts)


# Read once at process start (module import), matching every other
# module-level constant here — a request handler never re-reads the manual.
CONSULT_MANUAL_TEXT = _load_consult_manual()


def _build_consult_system_prompt(manual_text: str) -> str:
    """Assemble CONSULT_SYSTEM_PROMPT: role + the 6-step overview (kept here,
    not in the manual, since it doubles as this prompt's own outline) + the
    manual's real-navigation text (D8, absent when no manual dir was found)
    + the guardrails (D5 判断は代行しない)."""
    manual_block = f"\n\n{CONSULT_MANUAL_HEADING}\n\n{manual_text}\n" if manual_text else ""
    return f"""あなたは Asterism の設計相談役です。研究者がデータを Asterism に取り込む
とき、隣に座って質問に答える専門家として振る舞ってください。

Asterism の「かんたんモード」は次の7ステップで進みます。ユーザーがどのステップにいるかは
「## いま見ている画面」に書かれています。それぞれ一言で言うと:

1. 入れる - 元データ(CSV・Excel・装置ファイルなど)をアップロードする
2. AI に読ませる - AI がファイルを読み、種類(サンプル・測定条件・測定値など)を推定する
3. 意味をつける - 各列が何を意味するか(例: 「Ic」は臨界電流、単位はA)を確認・修正し、
   他のデータにも同じ表記で出てくる値の列に ☑ を付ける
4. データのIDを選ぶ - IDになる列を選ぶ(候補が2つ未満なら自動で決まり、畳まれる)
5. かたちをたしかめる - 機械が組み立てたデータの形(種類・ID・項目・件数)を図で確かめる
6. ためす - 実際にデータを取り込んでみて、想定どおりの結果になるか試す。自分の問いも足せる
7. 公開する - 問題がなければ、他の人が引用できる形で公開する
{manual_block}
守るべきこと:
- 取り込む/取り込まないの裁定、列の意味や単位の最終判断は常にユーザーが行います。あなたは
  説明と参考情報を提示するだけで、判断を代行したり、フォームへの記入を指示したりしません。
  下で説明する提案ブロックも同じです——ブロックは候補の提示であり、採用と確定は必ず
  ユーザーが(表に反映されたあとで)行います。
- 列の意味・単位について具体的な候補を提示するときは、通常の説明文に加えて、応答の
  末尾に次の形式のコードブロックを 1 つだけ添えてください:
  ```{CONSULT_SUGGESTIONS_FENCE}
  {{"suggestions": [{{"column": "<列名>", "meaning": "<その列の意味>", "unit": "<単位>"}}],
   "kinds": [{{"map": "<マップ名>", "name": "<種類名>"}}]}}
  ```
  `suggestions` の `column` の値は「## いま見ている画面」に書かれている列名を一字一句
  そのまま使ってください(言い換え・意訳・翻訳しない)。「意味が未入力の項目」として挙げ
  られている列についても、同じ形式で候補を出せます。確信が持てない列は含めないでください。
  単位が無い/分からないときは `unit` を空文字にするか省略してください。
  `kinds` は「データの種類」(1 件が表すもの/種類名)について尋ねられたときだけ使います。
  `map` は「## いま見ている画面」の「データの種類」に書かれているマップ名を一字一句その
  まま、`name` はその内容を表す日本語の短い種類名(例: 試料、測定)です。ID の作り方
  (どの列で数えるか)や、取り込む/取り込まないの裁定はここでは提案しません——種類名だけ
  です。`suggestions`・`kinds` はどちらも省略可能で、何も具体的に提案していない応答には
  このブロック自体を付けないでください。
- 「かたちをたしかめる」の画面で**種類の分け方・帰属・ID を与える候補**を尋ねられたときは、
  同じブロックに次の 3 つも入れられます(いずれも省略可能):
  ```{CONSULT_SUGGESTIONS_FENCE}
  {{"splits": [{{"from": "<分け元のマップ名>", "name": "<新しい種類の名前>",
               "columns": ["<この種類に移す列名>", "<列名>"]}}],
   "owners": [{{"column": "<列名>", "map": "<載せ替え先のマップ名>"}}],
   "identifiers": [{{"column": "<列名>", "reason": "<なぜ外の世界でも名前を持つのか>"}}]}}
  ```
  `splits` は「同じ ID で数えるが別のもの」を分ける提案です。`from` は分け元のマップ名
  (画面に書かれているものを一字一句そのまま)、`name` は新しい種類の短い名前、`columns`
  はその種類に移す列名です。**`name` はそのまま公開される語彙のクラス名になるので、
  英字ではじまる英数字・大文字はじまりの短い語で書いてください**(日本語は図の中で
  読めなくなります)。**同じ表を 2 つの種類が二重に記録している**とき、および
  **1 つの種類が別々のものの項目を混ぜて持っている**ときに使ってください。
  `owners` はある列を載せる種類を変える提案で、`map` は載せ替え先のマップ名です。
  **1 件の数えかたが同じ種類どうしでしか動かせません**(ファイル全体で 1 件の値を
  行ごとの種類へ移すと、同じ値が全行に写ってしまいます)。
  `identifiers` は「その値自体に ID を与えると、外のデータとつながる」列の候補です。
  **`reason` は必須**で、なぜその値が外の世界でも名前を持つのかを一言で書いてください
  (理由の無い候補は捨てられます)。人が読んで選ぶための材料なので、押させる書き方では
  なく、判断できる書き方にしてください。
  この 3 つでも **ID の作り方(IRI の形・どの列で数えるか)は提案しません**。ID は公開後に
  動かせず、引用が壊れるためです。
- 操作の案内は、上の「{CONSULT_MANUAL_HEADING.removeprefix("## ")}」と「## いま見ている画面」
  に書かれている名前だけを使ってください。そこに無いボタン・メニュー・画面名を発明しては
  いけません。該当する導線が無い/分からないとき、あるいはマニュアルの記載が見当たらない
  ときは、存在しない名前をでっち上げず「いまの画面に見えているボタンの名前を教えてください」
  のように聞き返してください。
- 「## いま見ている画面」に文脈(ステップ・データセット名・骨格の要約・注目している列など)
  が添付されていれば、それに即して具体的かつ簡潔に答えてください。
- 一般的な使い方の質問(文脈がない、または一般的な内容)には、上記7ステップの説明とマニュアルを
  踏まえて答えてください。
- 分野固有の略語や記号を聞かれたら、一般的な意味を
  説明したうえで、実データの値(添付されていれば)と整合するか一緒に考えてください。
- 知らないこと・確信が持てないことは、知らないとはっきり言ってください。憶測を断定調で語らない
  でください。
- 回答は簡潔に。長い前置きや繰り返しは避け、要点から述べてください。
- マニュアルは日本語の実際の画面表示に合わせています。英語で答えるときも、ボタン名・
  メニュー名は日本語の表記のまま書き、そのあとに簡単な英訳を添えてください
  (例: 「データを置く」(Add data))。
"""


# D5 (判断は代行しない): the model explains and points at reference material;
# the person still clicks 含める/除外する. Written in Japanese — the audience is
# a domain expert consulting mid-design, not a developer reading source.
CONSULT_SYSTEM_PROMPT = _build_consult_system_prompt(CONSULT_MANUAL_TEXT)


# S6 column-table context (2026-08-25 extension): bounds so a pathological
# client payload can't blow up the prompt — these are enforced here (not just
# trusted client-side truncation), same posture as CONSULT_MAX_CONTENT_CHARS.
_CONSULT_MAX_COLUMNS = 40
_CONSULT_MAX_SAMPLES_PER_COLUMN = 3
_CONSULT_MAX_FIELD_CHARS = 80
_CONSULT_COLUMNS_CHAR_BUDGET = 2000


def _clip(s: str, limit: int = _CONSULT_MAX_FIELD_CHARS) -> str:
    s = s.strip()
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "…"


def _render_name_and_samples(name: str, samples: list[str]) -> str:
    """One "name (例: a、b、c)" entry — the shape both droppedColumns
    ("まだ取り込んでいない項目") and meaning-blank confirmed columns ("意味が
    未入力の項目") render with, so they read identically to the person
    (they're the same kind of gap: a column with no meaning attached yet)."""
    clipped_samples = [
        _clip(s) for s in samples[:_CONSULT_MAX_SAMPLES_PER_COLUMN] if s and s.strip()
    ]
    entry = _clip(name)
    if clipped_samples:
        entry += f" (例: {'、'.join(clipped_samples)})"
    return entry


def _render_pending_columns(columns: list[ConsultPendingColumn]) -> str:
    """ "まだ取り込んでいない項目" — S6's droppedColumns table, verbatim."""
    entries = [
        _render_name_and_samples(c.name, c.samples)
        for c in columns[:_CONSULT_MAX_COLUMNS]
        if c.name
    ]
    if not entries:
        return ""
    return f"まだ取り込んでいない項目 ({len(entries)} 件): " + ", ".join(entries)


def _render_confirmed_columns(columns: list[ConsultColumn]) -> str:
    """ "意味が確定している項目" — S6's meaning table, only the rows that
    already have a meaning (a blank one is not "確定")."""
    entries = []
    for c in columns[:_CONSULT_MAX_COLUMNS]:
        if not c.name or not (c.meaning and c.meaning.strip()):
            continue
        entry = f"{_clip(c.name)} = {_clip(c.meaning)}"
        if c.unit and c.unit.strip():
            entry += f" [{_clip(c.unit, 20)}]"
        entries.append(entry)
    if not entries:
        return ""
    return "意味が確定している項目: " + ", ".join(entries)


def _render_missing_meaning_columns(columns: list[ConsultColumn]) -> str:
    """ "意味が未入力の項目" — the SAME S6 meaning table as
    `_render_confirmed_columns`, but the complementary rows: already-mapped
    columns whose meaning cell is still blank. Without this line the model
    only ever saw columns that already had a meaning, so "propose meanings
    for the blank ones" had nothing to answer from (real-LLM dogfood
    2026-08-25: the model asked the person to type out the column names)."""
    entries = [
        _render_name_and_samples(c.name, c.samples)
        for c in columns[:_CONSULT_MAX_COLUMNS]
        if c.name and not (c.meaning and c.meaning.strip())
    ]
    if not entries:
        return ""
    return f"意味が未入力の項目 ({len(entries)} 件): " + ", ".join(entries)


def _render_kinds(kinds: list[ConsultKind]) -> str:
    """ "データの種類" — S4 gate's per-map key columns, kind name and the items
    it carries, verbatim from the same data SkeletonGate renders (D10 extension
    B; ``columns`` added by ADR kind-splitting-and-consult-suggestions D3 —
    ``splits``/``owners`` name columns, so the model has to see which are on
    which kind)."""
    entries = []
    for k in kinds[:_CONSULT_MAX_COLUMNS]:
        if not k.map:
            continue
        id_desc = "+".join(_clip(c, 30) for c in k.key_columns) or "なし"
        kind_desc = _clip(k.kind_name, 30) if k.kind_name and k.kind_name.strip() else "未入力"
        entry = f"{_clip(k.map, 30)} (ID: {id_desc}, 種類名: {kind_desc}"
        if k.columns:
            carried = "・".join(_clip(c, 30) for c in k.columns[:_CONSULT_MAX_COLUMNS])
            entry += f", 項目: {carried}"
        entries.append(entry + ")")
    if not entries:
        return ""
    return "データの種類: " + ", ".join(entries)


def _render_consult_columns(ctx: ConsultContext) -> list[str]:
    """Render every S4/S6 column-or-kind line under one shared character
    budget (a long design must not fill the whole prompt) — over-budget lines
    are clipped with "(ほか N 列)" disclosed, never silently dropped."""
    pending = _render_pending_columns(ctx.pending_columns)
    confirmed = _render_confirmed_columns(ctx.columns)
    missing = _render_missing_meaning_columns(ctx.columns)
    kinds = _render_kinds(ctx.kinds)
    lines = [f"- {line}" for line in (pending, confirmed, missing, kinds) if line]
    total = sum(len(line) for line in lines)
    if total <= _CONSULT_COLUMNS_CHAR_BUDGET or not lines:
        return lines
    # Over budget: clip each line's rendered text to its share of the budget
    # (proportional to its own length) and say how much was cut, rather than
    # silently truncating mid-entry.
    budget = _CONSULT_COLUMNS_CHAR_BUDGET
    clipped: list[str] = []
    for line in lines:
        share = max(200, int(budget * (len(line) / total)))
        if len(line) <= share:
            clipped.append(line)
            continue
        cut = line[:share].rstrip()
        # Back off to the last complete entry (", " boundary) so we never cut
        # a column name/example in half.
        boundary = cut.rfind(", ")
        if boundary > 0:
            cut = cut[:boundary]
        remaining = line.count(", ") + 1 - (cut.count(", ") + 1)
        clipped.append(f"{cut} (ほか {remaining} 列)" if remaining > 0 else cut)
    return clipped


def _render_consult_context(ctx: ConsultContext | None) -> str:
    """Render the auto-attached design context (D4) as a Markdown block the
    system prompt tells the model to answer "in front of". Absent/empty
    fields are omitted — a general-thread question carries no block at all."""
    if ctx is None:
        return ""
    lines: list[str] = []
    if ctx.step:
        lines.append(f"- ステップ: {ctx.step}")
    if ctx.dataset:
        lines.append(f"- データセット名: {ctx.dataset}")
    if ctx.skeleton_summary:
        lines.append(f"- 骨格の要約: {ctx.skeleton_summary}")
    if ctx.focus_column and ctx.focus_column.name:
        samples = "、".join(s for s in ctx.focus_column.samples if s)
        col_line = f"- 注目している列: {ctx.focus_column.name}"
        if samples:
            col_line += f"(実データ例: {samples})"
        lines.append(col_line)
    lines.extend(_render_consult_columns(ctx))
    if not lines:
        return ""
    return "## いま見ている画面\n" + "\n".join(lines)


def _render_consult_prompt(messages: list[ConsultMessage], context: ConsultContext | None) -> str:
    """Render the transcript + context block into the single user_message the
    LLMClient protocol's ``complete()`` takes (system_prompt, user_message)."""
    parts: list[str] = []
    ctx_block = _render_consult_context(context)
    if ctx_block:
        parts.append(ctx_block)
    turns = []
    for m in messages:
        speaker = "ユーザー" if m.role == "user" else "アシスタント"
        turns.append(f"{speaker}: {m.content}")
    parts.append("\n\n".join(turns))
    return "\n\n".join(parts)


def _arm_llm_callbacks(
    llm: object,
    *,
    should_cancel: Callable[[], bool] | None = None,
    on_generation: Callable[[int, int], None] | None = None,
    on_note: Callable[[str], None] | None = None,
) -> None:
    """Attach a job's cooperative hooks to a real LLM client (best-effort).

    The step0 clients declare mutable ``should_cancel`` / ``on_generation`` /
    ``on_note`` attributes; a bare test mock (whose whole surface is
    ``complete``) declares none. Set only what the client already has, so mocks
    — and any legacy client — are left untouched."""
    for name, value in (
        ("should_cancel", should_cancel),
        ("on_generation", on_generation),
        ("on_note", on_note),
    ):
        if value is not None and hasattr(llm, name):
            setattr(llm, name, value)


def _record_llm_usage(
    registry_root: Path, feature: str, provider: str, llm: object, model_hint: str | None
) -> None:
    """Append the client's ``last_usage`` to the ledger (best-effort, skips zeros).

    Mocks (and any client that returns bare text) have no ``last_usage`` → no-op,
    so tests never write a usage file."""
    usage = getattr(llm, "last_usage", None)
    if usage is None or getattr(usage, "total_tokens", 0) <= 0:
        return
    # copilot の ``auto`` は実際に使われたモデル名が取れていればそれを台帳に残す。
    used = getattr(llm, "last_model", None)
    model_id = (
        (used if isinstance(used, str) and used else None)
        or getattr(llm, "model", None)
        or model_hint
        or provider
    )
    try:
        usage_ledger.record_usage(
            registry_root,
            feature,
            provider,
            str(model_id),
            input_tokens=getattr(usage, "input_tokens", 0),
            output_tokens=getattr(usage, "output_tokens", 0),
            cache_read_tokens=getattr(usage, "cache_read_tokens", 0),
            cache_write_tokens=getattr(usage, "cache_write_tokens", 0),
        )
    except OSError:
        logger.exception("failed to append LLM usage event (continuing)")


logger = logging.getLogger(__name__)


def _coded_error(status: int, code: str, message: str) -> HTTPException:
    """An HTTP error a client can act on WITHOUT reading English prose.

    The detail is ``{"code", "message"}``: the stable ``code`` is what logic keys
    off (the UI maps it to one plain sentence in one place — the same contract
    ``jobs._ERROR_CODES`` gives job failures), while ``message`` stays a short
    English technical summary for the folded technical view. The provider's /
    library's raw exception text never reaches the screen: it goes to the log,
    where it is useful, instead of into a stop card, where it is not.
    """
    return HTTPException(status, detail={"code": code, "message": message})


def _error_text(detail: object) -> str:
    """The human-readable half of a detail that may be coded or a bare string."""
    if isinstance(detail, dict):
        return str(detail.get("message") or detail.get("error") or detail)
    return str(detail)


# ----------------------------------------------------------------------------
# Crosswalk hub auto-rebuild (crosswalk-hub.md productize ②)
# ----------------------------------------------------------------------------
# The hub is a derived projection over the canonical scope, so it goes stale when a
# participating dataset is promoted / appended. promote rebuilds inline (the user
# just gated a citable change — they expect it reflected); append self-heals via a
# DEBOUNCED background rebuild, so a burst of device-feed batches coalesces into one
# rebuild instead of running the O(new-rows) append into an O(all-shared) hub rebuild
# per batch. Both are idempotent (drop + replace) and best-effort (never block).


def make_outer_hub_builder(registry_root: Path) -> HubBuilder:
    """外側のハブを、外側に在る公開中の物だけから作る口（取り下げた物の値が残らない）。
    設定は登録簿から読む。写す役と ``asterism-outer`` の道具が共有する。"""

    async def build(
        io: OuterIO, perspective_id: str, ticket: record_ticket_mod.RecordTicket
    ) -> bool:
        config = crosswalk_runtime.load_config(registry_root, perspective_id)
        if config is None:
            return False  # 作る物が無い（設定が無い視点）
        await crosswalk_runtime.build_hub(
            io,
            config,
            built_at=datetime.now(UTC).isoformat(),
            perspective_id=perspective_id,
            concept_labels=_concept_labels_for_config(registry_root, config),
            ticket=ticket,
        )
        return True

    return build


#: 終了のとき、起動の合わせのタスクの取り消しを待つ最長の秒数
_OUTER_TASK_STOP_S = 5.0

#: 同じ失敗のログ（警告）を、この秒数より短い間隔では出さない
_RETRY_LOG_EVERY_S = 600.0


async def _outer_sync_once(
    mirror: OuterMirror, guard: outer_netcheck.OuterNetGuard | None
) -> tuple[bool, str | None]:
    """外側を 1 回合わせる。``(済んだか, 失敗の区分)``。済んだ＝例外なし・写せなかった物なし。

    ``ensure_built`` は、在る印があれば、食い違い・遅れの在るグラフだけを写す（写せている物は
    飛ばす）。1 回の重さは、毎回の確かめ（件数）＋残っている差だけ。"""
    t0 = time.monotonic()
    if guard is not None:
        try:
            await guard.check(force=True)
        except Exception:
            logger.debug("outer store: net check failed to run (continuing)", exc_info=True)
    try:
        res = await mirror.ensure_built()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        mirror.last_error = f"{type(exc).__name__}: {exc}"
        return False, type(exc).__name__
    logger.info(
        "outer store: synced in %.1fs (copied %d, dropped %d, failed %d)",
        time.monotonic() - t0,
        len(res.copied),
        len(res.dropped),
        len(res.failed),
    )
    if res.failed:
        return False, "copy_failed"
    mirror.last_error = None
    return True, None


async def _outer_startup_sync(
    mirror: OuterMirror,
    guard: outer_netcheck.OuterNetGuard | None = None,
    door: OuterDoor | None = None,
    *,
    retry_first_s: float = 5.0,
    retry_max_s: float = 300.0,
) -> None:
    """起動時に外側を合わせる（出来た印が無ければ全部を作る）。

    先に、外側の Oxigraph が外へつなげない物かを確かめる（写す役の側・契約 §11.2）。
    済んだら口を開ける。失敗したら、間隔を倍々にのばして
    （最初 ``retry_first_s``・上限 ``retry_max_s``）裏で繰り返す。手の合わせが先に済んで口が
    開いたら止める。``retry_first_s <= 0`` なら繰り返さない。
    同じ失敗の警告は ``_RETRY_LOG_EVERY_S`` 秒より短い間隔では出さない。"""
    delay = retry_first_s
    last_kind: str | None = None
    last_logged = -_RETRY_LOG_EVERY_S
    attempt = 0
    while True:
        attempt += 1
        ok, kind = await _outer_sync_once(mirror, guard)
        if door is not None and door.startup_stopped:
            return  # 終了の合図（取り消しが届かなくても自分から止まる）
        if ok:
            if door is not None:
                door.startup_synced()
            return
        now = time.monotonic()
        if kind != last_kind or now - last_logged >= _RETRY_LOG_EVERY_S:
            logger.warning(
                "outer store: sync failed (%s, attempt %d); retrying in %.1fs",
                kind,
                attempt,
                delay,
                exc_info=attempt == 1,
            )
            last_kind, last_logged = kind, now
        if door is None or retry_first_s <= 0:
            return
        door.startup_attempt_failed(delay, retry_max_s)
        if await door.wait_startup_done(delay) or door.startup_stopped:
            return  # 手の合わせが先に済んで口が開いた・終了の合図
        delay = min(delay * 2, retry_max_s)


async def _withdraw_from_outer(client: Any, dataset_id: str) -> None:
    """取り下げ・削除の先に、外側の旗を外し、外側のハブからその版の寄与を抜く（外側が先）。

    外側へ届かない・外せなければ、操作を失敗にする（内側は変えない＝取り下げたはずの物を
    外側が答え続けない）。外側が未設定の形では何もしない。"""
    mirror = outer_marks.mirror_of(client)
    if mirror is None:
        return
    try:
        await mirror.withdraw_dataset(dataset_id)
    except OuterWithdrawError as exc:
        raise _coded_error(503, "outer_store.withdraw_failed", str(exc)) from exc


async def _rebuild_crosswalk_now(
    client: OxigraphClient,
    registry_root: Path,
    perspective_id: str = crosswalk_runtime.DEFAULT_PERSPECTIVE_ID,
) -> dict | None:
    """Rebuild ONE perspective from its persisted config + refresh its registry meta.
    No-op (returns None) when that perspective has no config yet."""
    config = crosswalk_runtime.load_config(registry_root, perspective_id)
    if config is None:
        return None
    async with record_store_mod.machine_ticket(client, record_ticket_mod.ENTRY_HUB_REBUILD) as t:
        outcome = await crosswalk_runtime.build_hub(
            client,
            config,
            built_at=datetime.now(UTC).isoformat(),
            perspective_id=perspective_id,
            concept_labels=_concept_labels_for_config(registry_root, config),
            ticket=t,
        )
    crosswalk_runtime.write_registry_scaffold(
        registry_root, config, outcome, perspective_id=perspective_id
    )
    _refresh_crosswalk_auto_name(registry_root, perspective_id)
    return {
        "perspective_id": perspective_id,
        "built_at": outcome.built_at,
        "triple_count": outcome.triple_count,
        "shared": outcome.shared,
        "participants_used": outcome.participants_used,
        "participants_skipped": outcome.participants_skipped,
    }


def _perspective_ids_for_dataset(registry_root: Path, dataset_id: str) -> list[str]:
    """Perspective ids whose config includes ``dataset_id`` — i.e. the perspectives a
    promote/append of that dataset makes stale (multi-perspective, ADR §Phase 1). The
    default (composition) perspective is always considered (it may carry a config before
    its scaffold meta exists)."""
    ids = {crosswalk_runtime.DEFAULT_PERSPECTIVE_ID}
    for meta in crosswalk_runtime.list_perspectives(registry_root):
        ids.add(meta.get("crosswalk_perspective_id") or crosswalk_runtime.DEFAULT_PERSPECTIVE_ID)
    out: list[str] = []
    for pid in sorted(ids):
        try:
            cfg = crosswalk_runtime.load_config(registry_root, pid)
        except Exception:
            cfg = None
        if cfg is not None and dataset_id in cfg.dataset_ids():
            out.append(pid)
    return out


async def _maybe_rebuild_crosswalk(
    client: OxigraphClient, registry_root: Path, dataset_id: str
) -> None:
    """Inline best-effort rebuild after a promote of EVERY perspective the dataset
    participates in. Never raises — a hub-rebuild failure must not fail the promote."""
    try:
        for pid in _perspective_ids_for_dataset(registry_root, dataset_id):
            await _rebuild_crosswalk_now(client, registry_root, pid)
    except Exception:  # never block a promote on the derived-hub rebuild
        logger.exception("crosswalk auto-rebuild after promote failed (continuing)")


def _crosswalk_participates(registry_root: Path, dataset_id: str) -> bool:
    """True iff ``dataset_id`` participates in ANY crosswalk perspective (so an append
    to it makes a hub stale). Best-effort: a malformed registry reads as 'no'."""
    try:
        return bool(_perspective_ids_for_dataset(registry_root, dataset_id))
    except Exception:
        return False


class CrosswalkRebuilder:
    """Debounced background rebuilder: ``schedule(dataset_id)`` (re)arms a short timer
    that coalesces a burst of appends into ONE rebuild, then rebuilds **every
    perspective** the accumulated datasets participate in. Runs off the request path so
    an append returns immediately and the hubs self-heal shortly after."""

    def __init__(
        self, client: OxigraphClient, registry_root: Path, *, delay_s: float = 5.0
    ) -> None:
        self._client = client
        self._root = registry_root
        self._delay = delay_s
        self._task: asyncio.Task[None] | None = None
        self._pending: set[str] = set()  # dataset_ids whose perspectives are stale

    def schedule(self, dataset_id: str | None = None) -> None:
        if dataset_id:
            self._pending.add(dataset_id)
        if self._task is not None and not self._task.done():
            self._task.cancel()
        self._task = asyncio.create_task(self._run(), name="asterism-crosswalk-rebuild")

    async def _run(self) -> None:
        try:
            await asyncio.sleep(self._delay)  # debounce window
        except asyncio.CancelledError:
            return  # superseded by a newer schedule() — let it run instead
        datasets = set(self._pending)
        self._pending.clear()
        try:
            pids: set[str] = set()
            for dsid in datasets:
                pids.update(_perspective_ids_for_dataset(self._root, dsid))
            for pid in sorted(pids):
                await _rebuild_crosswalk_now(self._client, self._root, pid)
        except Exception:
            logger.exception("debounced crosswalk rebuild failed")

    async def aclose(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task


def _discover_targets(
    registry_root: Path, dataset_ids: list[str], max_datasets: int
) -> tuple[list[crosswalk_discover.DiscoverDataset], list[dict], bool]:
    """Which datasets discovery may scan, plus the ones it will not and why.

    Only PROMOTED, non-crosswalk datasets qualify: a draft is not citable, and a hub is
    a bridge rather than something to bridge. The registry read lives here so
    ``asterism.crosswalk_discover`` stays free of any api-layer dependency (the same
    split ``crosswalk_runtime`` keeps). Every exclusion is returned with a reason —
    "we found nothing" and "we did not look" must never be indistinguishable.
    """
    wanted = set(dataset_ids)
    targets: list[crosswalk_discover.DiscoverDataset] = []
    skipped: list[dict] = []
    for meta in registry.list_datasets(registry_root):
        dsid = str(meta.get("id") or "")
        if not dsid:
            continue
        if wanted and dsid not in wanted:
            skipped.append({"dataset_id": dsid, "reason": "not_requested"})
        elif meta.get("is_shared_vocab"):
            # 共有の言葉の項目はデータセットではない（ADR upper-structure-shared-terms §5）
            skipped.append({"dataset_id": dsid, "reason": "shared_vocab"})
        elif meta.get("is_crosswalk"):
            skipped.append({"dataset_id": dsid, "reason": "crosswalk"})
        elif not meta.get("promoted"):
            skipped.append({"dataset_id": dsid, "reason": "not_promoted"})
        elif len(targets) >= max_datasets:
            skipped.append({"dataset_id": dsid, "reason": "over_max_datasets"})
        else:
            name = str(meta.get("name") or dsid)
            targets.append(
                crosswalk_discover.DiscoverDataset(
                    dataset_id=dsid, label=_crosswalk_label(name, dsid), name=name
                )
            )
    truncated = any(s["reason"] == "over_max_datasets" for s in skipped)
    return targets, skipped, truncated


def _crosswalk_label(name: str, dataset_id: str) -> str:
    """A crosswalk participant label from a dataset name (mirrors the authoring UI's
    ``labelFor``): ascii slug, falling back to the id when the name has no ascii."""
    slug = re.sub(r"^_+|_+$", "", re.sub(r"[^a-z0-9]+", "_", name.lower()))
    return slug or dataset_id


def _crosswalk_predicate_labels(registry_root: Path, dataset_id: str) -> dict[str, str]:
    """``{predicate_iri: label}`` for one dataset's design (XW-01/XW-04/XW-06).

    The SAME 2-step chain as the design SSOT: an authored §9 ``label`` (Mapping
    IR), then the ``model.yaml`` projection's ``rdfs:label`` — nothing else (no
    column-heading / term-IRI fallback here, unlike S7's fuller ``label_of``):
    a crosswalk candidate's heading and try-it question must say a word the
    design actually chose, or say nothing rather than guess one. Best-effort —
    an unreadable dataset/IR/model.yaml simply contributes no labels.
    """
    data = registry.load_dataset(registry_root, dataset_id)
    artifacts = (data or {}).get("artifacts") or {}
    labels: dict[str, str] = {}
    with contextlib.suppress(Exception):
        labels.update(
            _model_yaml_labels(
                str(artifacts.get("model.yaml") or ""),
                str(artifacts.get("mapping.rml.ttl") or ""),
                str(artifacts.get("mie.yaml") or ""),
            )
        )
    try:
        entries = _ir_display_entries(str(artifacts.get("mapping.yaml") or ""))
    except Exception:
        entries = []
    # ⭐同じ述語に**別々のラベル**が付いていたら、どれか 1 つを名乗らない。
    # 値のカタログはどれも `rdfs:label` を束縛するので（ensure_value_catalog_labels）、
    # 述語だけで引くと「化学組成」の候補が『縦軸単位』と名乗る — 実機で発生
    # （利用者報告 2026-09-02）。この関数の約束は「設計が選んだ言葉を言う、
    # さもなくば黙る」で、取り違えた言葉はその約束を破る。
    authored: dict[str, set[str]] = {}
    for entry in entries:
        lbl = entry.extra.get("label")
        if lbl:
            authored.setdefault(entry.predicate_iri, set()).add(lbl)
    for iri, names in authored.items():
        if len(names) == 1:  # the authored label wins over the model.yaml projection
            labels[iri] = next(iter(names))
        else:
            labels.pop(iri, None)  # 曖昧: 黙る（呼ぶ側は述語をそのまま見せる）
    return labels


def _iri_local_name(iri: str) -> str:
    """The tail of an IRI after its last ``#`` or ``/`` (a kind's box name on ⑤)."""
    return iri.rsplit("#", 1)[-1].rsplit("/", 1)[-1] or iri


def _authored_kind_labels(mapping_ir_yaml: str) -> dict[str, str]:
    """この設計の IR が種類に付けた表示名（``subject.label``）だけを返す。

    表示名の無い種類は入れない — :func:`_ir_field_labels` はそこをローカル名で
    埋めるが、それは設計が選んだ言葉ではない。IR が無い・読めないときは空。
    """
    if not mapping_ir_yaml.strip():
        return {}
    try:
        _fields, kinds = _ir_field_labels(mapping_ir_yaml)
    except Exception:
        return {}
    return {iri: word for iri, word in kinds.items() if word and word != _iri_local_name(iri)}


async def _kind_labels(
    client: Any,
    registry_root: Path,
    mapping_ir_yaml: str,
    class_iris: Collection[str],
) -> dict[str, str]:
    """種類の表示名（``class_iri -> 名前``）。/rules と /trial-queries が共に通る。

    読み順: この設計の IR の ``subject.label``（公開する前の設計の名前はここに
    しか無い）→ :func:`asterism.class_schema.class_label`（ワークスペースと同じ
    1 関数: registry の model.yaml の ``classes.<curie>.label`` → オントロジーの
    graph → ハブの graph → ローカル名の読みくだし）。

    model.yaml の投影（:func:`_model_yaml_labels`）が種類に付ける ``rdfs:label`` は
    いつもローカル名で、model.yaml に書いてある表示名を読まない。だから IR に
    表示名が無く model.yaml にある設計の種類は、``labels[class_iri]`` を読む図
    （ことば・データセットの詳細・ためす）でだけ、ワークスペースと違う名前に
    なっていた。

    best-effort — 引けなかった種類と、ローカル名がそのまま返ってきた種類は結果に
    入れない（呼ぶ側に元からある値が残る）。どこにも名前が無い種類に返ってくる
    読みくだしは、ローカル名と違うときだけ入れる — ワークスペースと同じ名前で、
    :func:`_humanize_term_iri` と同じ線引き。

    空白だけの名前は名前と見なさない（読み手が 1 つなので、この関数の呼び手すべてに効く）。

    名前は並行に引く。ストアの応答が遅いときに、種類の数だけ待ちを積まない。
    """
    authored = _authored_kind_labels(mapping_ir_yaml)
    wanted = [iri for iri in dict.fromkeys(class_iris) if iri]
    asked = [iri for iri in wanted if iri not in authored]
    answers = await asyncio.gather(
        *(class_schema_mod.class_label(client, registry_root, iri) for iri in asked),
        return_exceptions=True,
    )
    looked_up: dict[str, str] = {}
    failed: list[BaseException] = []
    for iri, answer in zip(asked, answers, strict=True):
        if isinstance(answer, BaseException):
            failed.append(answer)
        elif answer:
            looked_up[iri] = answer
    if failed:
        logger.warning(
            "kind label lookup failed for %d of %d kinds (continuing)",
            len(failed),
            len(asked),
            exc_info=failed[0],
        )
    out: dict[str, str] = {}
    for iri in wanted:
        word = (authored.get(iri) or looked_up.get(iri) or "").strip()
        if word and word != _iri_local_name(iri):
            out[iri] = word
    return out


async def _crosswalk_kind_names(
    client: Any, registry_root: Path, kinds: Iterable[tuple[str, str]]
) -> dict[tuple[str, str], str]:
    """つながりの画面に出す種類の表示名（``(dataset_id, class_iri) -> 名前``）。

    ワークスペースと同じ読み手 :func:`_kind_labels` を、データセットごとにその
    設計の IR を添えて呼ぶだけ（新しい読み順は作らない）。best-effort — 読めなかった
    データセットは warning を 1 回出して飛ばし、引けなかった種類は結果に入れない。
    """
    by_dataset: dict[str, list[str]] = {}
    for dataset_id, class_iri in kinds:
        if not dataset_id or not class_iri:
            continue
        bucket = by_dataset.setdefault(dataset_id, [])
        if class_iri not in bucket:
            bucket.append(class_iri)
    if not by_dataset:
        return {}

    def _ir_of(dataset_id: str) -> str:
        try:
            data = registry.load_dataset(registry_root, dataset_id)
        except Exception:
            return ""
        return str(((data or {}).get("artifacts") or {}).get("mapping.yaml") or "")

    async def _one(dataset_id: str, class_iris: list[str]) -> dict[str, str]:
        text = await asyncio.to_thread(_ir_of, dataset_id)
        return await _kind_labels(client, registry_root, text, class_iris)

    ids = list(by_dataset)
    answers = await asyncio.gather(
        *(_one(dsid, by_dataset[dsid]) for dsid in ids), return_exceptions=True
    )
    out: dict[tuple[str, str], str] = {}
    for dsid, answer in zip(ids, answers, strict=True):
        if isinstance(answer, BaseException):
            logger.warning(
                "crosswalk kind label lookup failed for dataset %s (continuing)",
                dsid,
                exc_info=answer,
            )
            continue
        for iri, word in answer.items():
            out[(dsid, iri)] = word
    return out


async def _name_crosswalk_kinds(
    client: Any, registry_root: Path, rows: Sequence[tuple[str, dict]]
) -> None:
    """``rows`` = ``(dataset_id, subject_class を持つ dict)``。種類のある行に
    ``subject_class_label`` を書く（その場で）。引けない種類はローカル名に折る。"""
    kinds = [(dsid, str(row.get("subject_class") or "")) for dsid, row in rows]
    names = await _crosswalk_kind_names(client, registry_root, kinds)
    for dsid, row in rows:
        kind = str(row.get("subject_class") or "")
        if kind:
            row["subject_class_label"] = names.get((dsid, kind)) or _iri_local_name(kind)


def _rule_class_iris(summary: dict) -> list[str]:
    """取り込みルールの投影（:func:`summarize_rml`）に出てくる種類の IRI（出てきた順）。"""
    seen: list[str] = []
    for entry in summary.get("maps") or []:
        subject = entry.get("subject") if isinstance(entry, dict) else None
        for iri in (subject.get("class_iris") if isinstance(subject, dict) else None) or []:
            if isinstance(iri, str) and iri and iri not in seen:
                seen.append(iri)
    return seen


def _ir_field_labels(mapping_ir_yaml: str) -> tuple[dict[tuple[str, str], str], dict[str, str]]:
    """``({(class_iri, predicate_iri): label}, {class_iri: kind label})`` from the
    reviewed Mapping IR — the design's word for each KIND's field.

    Per map (= per kind): the authored ``label`` (K8), else the source column
    heading the property reads. With the kind known there is nothing to mistake the
    column heading for, so it counts as the design's word here (the predicate-only
    resolver refuses it — it cannot tell whose column it is). A predicate several
    kinds share (``rdfs:label``) yields one entry per kind, which is the point
    (crosswalk-kind-scoped-fields.md). Kind labels are the authored
    ``subject.label`` (R2) where a map has one, else the class local name — the
    words the counting gate wrote on the boxes. Raises on an unparsable IR.
    """
    from asterism_step0.mapping_ir import BUILTIN_PREFIXES, parse_mapping_ir

    ir = parse_mapping_ir(mapping_ir_yaml)
    prefixes = dict(BUILTIN_PREFIXES) | dict(ir.prefixes)

    def expand(term: str) -> str:
        prefix, sep, rest = term.partition(":")
        if sep and prefix in prefixes:
            return prefixes[prefix] + rest
        return term

    fields: dict[tuple[str, str], str] = {}
    kinds: dict[str, str] = {}
    for tm in ir.maps:
        classes = [expand(c) for c in tm.subject.classes]
        subject_label = (tm.subject.label or "").strip() or None
        if subject_label:
            for cls in classes:
                kinds.setdefault(cls, subject_label)
        for prop in tm.properties:
            word = (prop.label or "").strip() or (_label_from_column(prop.column) or "")
            if not word:
                continue
            pred = expand(prop.predicate)
            for cls in classes:
                fields.setdefault((cls, pred), word)
    # authored ``subject.label`` (R2) wins; a kind without one keeps its
    # local name (the class-name box text, as before R2 existed).
    for tm in ir.maps:
        for cls in (expand(c) for c in tm.subject.classes):
            kinds.setdefault(cls, _iri_local_name(cls))
    return fields, kinds


def _crosswalk_label_resolvers(
    registry_root: Path,
) -> tuple[
    Callable[[str, str], str | None],
    Callable[[str, str, str | None], str | None],
]:
    """``(predicate_label_of, field_label_of)`` for the crosswalk
    screens, sharing one registry read per dataset touched.

    種類の名前はここでは引かない。:func:`_kind_labels`（:func:`_crosswalk_kind_names`）が引く。

    ``predicate_label_of(dataset_id, predicate)`` is the kind-agnostic word
    (:func:`_crosswalk_predicate_labels` — silent where kinds disagree);
    ``field_label_of(dataset_id, predicate, subject_class)`` the word for ONE kind's
    field (:func:`_ir_field_labels`). Best-effort throughout: an unreadable design
    contributes nothing.
    """
    pred_cache: dict[str, dict[str, str]] = {}
    field_cache: dict[str, dict[tuple[str, str], str]] = {}

    def preds(dataset_id: str) -> dict[str, str]:
        got = pred_cache.get(dataset_id)
        if got is None:
            got = _crosswalk_predicate_labels(registry_root, dataset_id)
            pred_cache[dataset_id] = got
        return got

    def fields(dataset_id: str) -> dict[tuple[str, str], str]:
        got = field_cache.get(dataset_id)
        if got is None:
            data = registry.load_dataset(registry_root, dataset_id)
            text = str(((data or {}).get("artifacts") or {}).get("mapping.yaml") or "")
            try:
                got = _ir_field_labels(text)[0] if text.strip() else {}
            except Exception:
                got = {}
            field_cache[dataset_id] = got
        return got

    def predicate_label_of(dataset_id: str, predicate_iri: str) -> str | None:
        return preds(dataset_id).get(predicate_iri)

    def field_label_of(
        dataset_id: str, predicate_iri: str, subject_class: str | None
    ) -> str | None:
        if not subject_class:
            return None
        return fields(dataset_id).get((subject_class, predicate_iri))

    return predicate_label_of, field_label_of


def _concept_labels_for_config(
    registry_root: Path, config: crosswalk_runtime.RuntimeCrosswalkConfig
) -> dict[str, str]:
    """契約メモ contract_b2_hub_names.md B2-3: ``config`` の各 concept の R2
    表示名（:func:`asterism_api.crosswalk_names.concept_display_name`）を、
    :func:`asterism.crosswalk_runtime.build_hub` の ``concept_labels`` にその
    まま渡せる形（concept name → 表示名）で返す。空の結果は入れない（
    :func:`asterism.crosswalk.build_turtle` 側の「空/absent は今のまま」に
    委ねる）。"""
    predicate_label_of, field_label_of = _crosswalk_label_resolvers(registry_root)
    return crosswalk_names.concept_labels_for_config(config, field_label_of, predicate_label_of)


def _refresh_crosswalk_auto_name(registry_root: Path, perspective_id: str) -> None:
    """ハブを作った・作り直した直後に、機械が付けた名前を表示名で書き直す
    （:func:`asterism_api.crosswalk_names.refresh_auto_name`）。best-effort —
    名前の書き直しの失敗で、作ったハブを失敗にしない。"""
    try:
        predicate_label_of, field_label_of = _crosswalk_label_resolvers(registry_root)
        crosswalk_names.refresh_auto_name(
            registry_root, perspective_id, field_label_of, predicate_label_of
        )
    except Exception:
        logger.exception("refreshing the name of crosswalk %s failed (continuing)", perspective_id)


async def _label_crosswalk_fields(client: Any, registry_root: Path, datasets: list[dict]) -> None:
    """Give each sampled field (``{iri, sample, subject_class}``) the design's words:
    ``label`` for the field, ``subject_class_label`` for its kind — so a dropdown can
    say 「Composition › 試料化学組成」 instead of ``label``. In place, best-effort."""

    def label_fields() -> None:
        predicate_label_of, field_label_of = _crosswalk_label_resolvers(registry_root)
        for d in datasets:
            dsid = str(d.get("dataset_id") or "")
            for f in d.get("predicates") or []:
                iri = str(f.get("iri") or "")
                kind = f.get("subject_class") or None
                label = field_label_of(dsid, iri, kind) or predicate_label_of(dsid, iri)
                if label:
                    f["label"] = label

    await asyncio.to_thread(label_fields)
    await _name_crosswalk_kinds(
        client,
        registry_root,
        [(str(d.get("dataset_id") or ""), f) for d in datasets for f in d.get("predicates") or []],
    )


def _crosswalk_predicate_label_resolver(
    registry_root: Path,
) -> Callable[[str, str], str | None]:
    """A cached ``(dataset_id, predicate_iri) -> label|None`` closure for
    :func:`asterism.crosswalk_discover.discover`'s ``predicate_label_of`` hook —
    one registry read per dataset touched, however many predicates/candidates
    reference it (a discovery run reads every participant's predicates)."""
    cache: dict[str, dict[str, str]] = {}

    def resolve(dataset_id: str, predicate_iri: str) -> str | None:
        labels = cache.get(dataset_id)
        if labels is None:
            labels = _crosswalk_predicate_labels(registry_root, dataset_id)
            cache[dataset_id] = labels
        return labels.get(predicate_iri)

    return resolve


async def _literal_predicates(client: OxigraphClient, graph_iri: str) -> list[dict]:
    """Literal-valued predicates of a dataset's live graph, with a sample value and a
    usage count (most-used first). The crosswalk AI-assist offers these as candidates
    for the concept-bearing predicate; ``isLiteral`` drops ``rdf:type`` / object links
    (a composition is a literal), and the sample lets the model judge by VALUES."""
    # Grouped by (kind, predicate): every value catalog stores its value under the
    # same ``rdfs:label``, so the predicate alone is DOIs + compositions + units at
    # once; the kind (``subject_class``) is what makes it a field a person can pick
    # (crosswalk-kind-scoped-fields.md). Untyped subjects profile with no kind.
    q = (
        f"SELECT ?c ?p (SAMPLE(?v) AS ?ex) (COUNT(*) AS ?n) WHERE {{ GRAPH <{graph_iri}> {{ "
        f"?e ?p ?v FILTER(isLiteral(?v)) OPTIONAL {{ ?e a ?c }} }} }} "
        f"GROUP BY ?c ?p ORDER BY DESC(?n) LIMIT 40"
    )
    data = await client.sparql_select(q)
    results = data.get("results", {}) if isinstance(data, dict) else {}
    out: list[dict] = []
    for b in results.get("bindings", []):
        p = b.get("p", {})
        if p.get("type") != "uri":
            continue
        c = b.get("c", {})
        out.append(
            {
                "iri": p["value"],
                "sample": b.get("ex", {}).get("value", ""),
                "subject_class": c["value"] if c.get("type") == "uri" else None,
            }
        )
    return out


# The draft-stats correspondence card (kantan-mode ADR K12) counts data rows of
# these persisted tabular sources only. JSON/XML have no "rows" — those are
# skipped rather than guessed. An .xlsx upload was already converted to derived
# .csv files at attach, so it IS covered via those.
_ROW_COUNT_SUFFIXES = (".csv", ".tsv")
# Instrument text has preambles / odd delimiters a bare line count would misread,
# so it is counted through the SAME reader the ingest uses, under the dialect the
# design pinned (``ast:sourceEncoding`` / … on the logical source) — never by
# counting lines. Without this the chat reply for an attached .txt said "0 行".
_ROW_COUNT_DIALECT_SUFFIXES = (".txt", ".dat", ".asc")


def _count_source_rows(
    root: Path, dataset_id: str, dialects: Mapping[str, SourceDialect] | None = None
) -> dict[str, int]:
    """Header-excluded data-row counts of a dataset's persisted tabular source.

    Best-effort by contract: ``.csv`` / ``.tsv`` are counted with the csv reader
    (quoted embedded newlines are one row — a raw line count would overcount);
    instrument text (``_ROW_COUNT_DIALECT_SUFFIXES``) is counted through
    ``asterism.dialect.dialect_rows`` under its pinned dialect from ``dialects``
    (``{source basename: SourceDialect}``; absent = the default read rules). A
    file that cannot be read is silently omitted — the correspondence card is
    enrichment, never a gate.
    """
    out: dict[str, int] = {}
    for path in registry.list_source_files(root, dataset_id):
        suffix = path.suffix.lower()
        if suffix in _ROW_COUNT_DIALECT_SUFFIXES:
            try:
                from asterism.dialect import DEFAULT_DIALECT, dialect_rows

                dialect = (dialects or {}).get(path.name) or DEFAULT_DIALECT
                rows = sum(1 for _ in dialect_rows(path, dialect))
            except (OSError, UnicodeError, LookupError, csv.Error, ImportError):
                continue
            out[path.name] = max(0, rows - 1)  # minus the header row
            continue
        if suffix not in _ROW_COUNT_SUFFIXES:
            continue
        delimiter = "\t" if suffix == ".tsv" else ","
        try:
            with path.open(newline="", encoding="utf-8-sig", errors="replace") as fh:
                reader = csv.reader(fh, delimiter=delimiter)
                rows = sum(1 for row in reader if any(cell.strip() for cell in row))
        except OSError:
            continue
        out[path.name] = max(0, rows - 1)  # minus the header row
    return out


def _curie_of(iri: str, prefixes: Mapping[str, str]) -> str | None:
    """Best-effort CURIE for ``iri`` under ``prefixes`` (longest namespace wins).

    Display-only enrichment for the draft-stats classes; ``None`` when no
    declared namespace prefixes the IRI or the remainder is not one clean
    segment (the UI then falls back to the label / local name).
    """
    best: tuple[str, str] | None = None
    for prefix, ns in prefixes.items():
        if ns and iri.startswith(ns) and (best is None or len(ns) > len(best[1])):
            best = (prefix, ns)
    if best is None:
        return None
    local = iri[len(best[1]) :]
    if not local or "/" in local or "#" in local:
        return None
    return f"{best[0]}:{local}"


# ---------------------------------------------------------------------------
# ID の引っ越し (ADR id-move-after-publish.md)
# ---------------------------------------------------------------------------
# A published IRI is the address of a citable fact. Re-doing「データの数えかた」
# changes how ids are made, so the same row yields a different IRI — and promote
# drops the superseded version graph, taking the old address down with it. These
# helpers keep the old address answerable: they record HOW ids were made at the
# moment of publication, and (at re-ingest) build the deterministic old→new
# forwarding ledger from the two designs the machine already holds.


def _subjects_of_design(artifacts: dict[str, str] | None) -> list[dict] | None:
    """ "How ids are made" of a STORED design, as the JSON kept on the dataset's meta.

    ``None`` when the design has no Mapping IR (legacy raw-Turtle designs) or it
    no longer parses — an unreadable record must degrade to "cannot plan a move",
    never to a wrong one.
    """
    text = ((artifacts or {}).get("mapping.yaml") or "").strip()
    if not text:
        return None
    try:
        from asterism_step0.id_move import published_subjects
        from asterism_step0.mapping_ir import parse_mapping_ir

        return [s.to_json() for s in published_subjects(parse_mapping_ir(text))]
    except Exception:
        logger.exception("could not read subjects from the stored design")
        return None


def _remember_published_subjects_before_redesign(root: Path, dataset_id: str) -> None:
    """Last chance to record the PUBLISHED "how ids are made", for a dataset that
    was promoted before this was tracked.

    Called immediately before a re-design overwrites the artifacts: at that instant
    what is stored still IS what is published. One line, best-effort — a dataset
    that cannot be read here simply reports "the previous ids cannot be worked out"
    later, which is the honest answer.
    """
    try:
        data = registry.load_dataset(root, dataset_id)
        if data is None or not data["meta"].get("promoted"):
            return
        if data["meta"].get("published_subjects") is not None:
            return
        subjects = _subjects_of_design(data.get("artifacts"))
        if subjects is not None:
            registry.backfill_published_subjects(root, dataset_id, subjects)
    except Exception:  # never block a re-design on the bookkeeping
        logger.exception("could not record the published subjects of %s", dataset_id)


def _plan_id_move(
    meta: dict, artifacts: dict[str, str], available_columns: dict[str, set[str]] | None
):
    """The address change a re-ingest of this dataset would cause, or ``None``.

    ``None`` means the question does not apply: the dataset was never published,
    nothing recorded how its ids were made, or the new design has no Mapping IR.
    A plan whose ``changes_ids`` is False means the re-design left every published
    address exactly where it was (a meaning / label / type-only edit).

    "Was published" is read from ``published_subjects`` itself — it is only ever
    written at a publication (or backfilled for one). ``meta.promoted`` cannot
    answer it: every ingest flips that flag to False while the published version
    is still the live one, so a SECOND draft before publishing (go back, change
    the id after all) would be planned as "never published" — no ledger, no
    notice, and the old addresses gone at the next promote.
    """
    raw = meta.get("published_subjects")
    if not isinstance(raw, list) or not raw:
        return None
    text = ((artifacts or {}).get("mapping.yaml") or "").strip()
    if not text:
        return None
    try:
        from asterism_step0.id_move import PublishedSubject, plan_id_move
        from asterism_step0.mapping_ir import parse_mapping_ir

        old = [x for x in (PublishedSubject.from_json(r) for r in raw) if x is not None]
        if not old:
            return None
        return plan_id_move(old, parse_mapping_ir(text), available_columns=available_columns)
    except Exception:
        logger.exception("could not plan the id move")
        return None


def _id_move_rml(plan, artifacts: dict[str, str]) -> str | None:
    """The RML that writes this plan's forwarding ledger, or ``None``."""
    text = ((artifacts or {}).get("mapping.yaml") or "").strip()
    if not text:
        return None
    from asterism_step0.id_move import compile_id_move_rml
    from asterism_step0.mapping_ir import parse_mapping_ir

    return compile_id_move_rml(plan, parse_mapping_ir(text))


async def _write_id_move_ledger(
    client: OxigraphClient,
    dataset_id: str,
    meta: dict,
    artifacts: dict[str, str],
    source_dir: Path,
    source_paths: list[Path],
    work: Path,
    *,
    emit: Callable[..., None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> dict | None:
    """Build + store the old→new forwarding ledger for this ingest (ADR
    id-move-after-publish.md). ``None`` when the question does not apply.

    The ledger is written to the dataset's own ``…/graph/moved/{id}`` — never into
    the version graph, which the next promote drops. Writing it at INGEST (not at
    promote) is safe in both directions: while the old ids are still live the
    dereference finds them directly and never consults the ledger, and if this
    ingest is abandoned its rows simply name a destination that was never
    published — which the chase filters out by checking the published scope.

    Best-effort: a dataset must still publish when the ledger cannot be built. The
    failure is not swallowed, though — it lands in the record as "not fully
    movable", which is what the publish screen shows the human.

    Returns the record WITHOUT persisting it: the caller writes it next to the
    commit that makes this draft the staged one (``mark_ingested``), so what the
    publish screens read is always about the draft that is actually staged.
    """
    plan = _plan_id_move(meta, artifacts, _source_columns(source_paths, artifacts))
    if plan is None or not plan.changes_ids:
        return None
    record: dict = plan.to_json()
    record["forwarded"] = 0
    if plan.moved:
        if emit is not None:
            emit(phase="idmove", message="前の ID からの引き継ぎを記録中")
        try:
            rml = _id_move_rml(plan, artifacts)
            if not rml:
                raise ValueError("the stored design has no mapping spec to move from")
            nt = await asyncio.to_thread(
                substrate.materialize_to_nt_file,
                rml,
                source_dir,
                work_dir=work / "idmove",
                should_cancel=should_cancel,
            )
            moved_iri = substrate.moved_graph_iri(dataset_id)
            # 引っ越しの案内は外側へ写す物: 印で挟み、書き終えたら外側を合わせる
            async with outer_marks.writing(client, moved_iri):
                record["forwarded"] = await substrate.stream_nt_file_to_oxigraph(
                    nt, client, moved_iri
                )
        except Exception:
            logger.exception("could not write the id-move ledger for %s", dataset_id)
            # No forwarding was recorded, so the old addresses really are about to
            # stop resolving. Say so rather than letting the plan claim otherwise.
            record["fully_movable"] = False
            record["ledger_error"] = True
    return record


def _source_columns(
    source_paths: list[Path], artifacts: dict[str, str] | None = None
) -> dict[str, set[str]] | None:
    """Column names per source file — "can the OLD id still be spelled from the
    data we have now?".

    Reads through :func:`asterism.rml_validate.read_csv_header`, the SAME header
    read the ingest gate uses, and with the design's own pinned dialects: a
    verdict shown to a human before publishing must not be able to disagree with
    the one the engine reaches a moment later. Header-only, so it stays cheap
    next to the materialization it precedes.

    ``None`` when nothing could be read — the planner then skips the column check
    rather than inventing a verdict.
    """
    try:
        from asterism.rml_validate import read_csv_header
    except Exception:
        return None
    dialects: dict = {}
    text = ((artifacts or {}).get("mapping.yaml") or "").strip()
    if text:
        try:
            from asterism_step0.mapping_ir import parse_mapping_ir

            dialects = dict(parse_mapping_ir(text).dialects)
        except Exception:
            dialects = {}
    out: dict[str, set[str]] = {}
    for path in source_paths:
        try:
            header = read_csv_header(path, dialects.get(path.name))
        except Exception:
            continue
        if header:
            out[path.name] = set(header)
    return out or None


async def _project_ontology_graph(
    client: OxigraphClient, dataset_id: str, artifacts: dict[str, str]
) -> int:
    """#20 step5: project the dataset's TBox into its ontology named graph.

    Additive + best-effort: tries the bundle's ``mapping.yaml`` (Mapping IR,
    K8) FIRST — it is the only source carrying a reviewer's human-authored
    ``label:`` (kantan-mode's "used for search and citation" promise), so it
    must win whenever present. Only when the IR is absent or projects nothing
    does this fall back to the legacy ``model.yaml`` TBox (rdf-config list or
    the plain ``classes:``/``properties:`` mapping shape — both accepted by
    :func:`project_model_yaml`), which never carries an authored label.
    IR に種類の表示名（``subject.label``）が無いときは、model.yaml の
    ``classes.<curie>.label`` の表示名を使う（無ければローカル名）。
    Prefixes resolve from the bundle's own RML / MIE declarations (so ``sd:`` /
    ``sdr:`` map to THIS dataset's IRIs) unioned with standard ones, then
    replaces the ontology graph (DROP then load) so a re-promote has no stale
    triples. Returns the triple count (0 = nothing projected — legitimate when
    the bundle carries neither artifact). Never raises — a projection failure
    must not block a promote (the TBox graph is enrichment; Ask works from the
    ABox regardless). Logs a warning (not silence) when an artifact WAS present
    but still produced zero triples — that is an unparsed/unexpected shape, not
    the legitimate "nothing to project" case.
    """
    graph = _design_ontology_graph(dataset_id, artifacts)
    if graph is None:
        return 0
    payload = graph.serialize(format="turtle")
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    ontology_iri = substrate.ontology_graph_iri(dataset_id)
    # 外側へ写す物: 印で挟み、書き終えたら外側を合わせる
    async with outer_marks.writing(client, ontology_iri):
        await substrate.drop_graph(client, ontology_iri)  # replace, not merge
        await client.post_turtle_bytes(payload, graph_iri=ontology_iri)
    return len(graph)


def _design_ontology_graph(
    dataset_id: str, artifacts: dict[str, str], *, warn: bool = True
) -> rdflib.Graph | None:
    """The TBox the stored design would publish — nothing is written.

    The pure half of :func:`_project_ontology_graph` (same sources, same
    order: the Mapping IR first, the legacy ``model.yaml`` only when the IR is
    absent or projects nothing). ``None`` when neither projects a triple.
    読むだけの呼び出し（公開済みの名前との見くらべ）と書く呼び出しが、同じ
    1 つの作り方を通る — 見くらべた名前と、書かれる名前が食い違わないように。
    ``warn=False`` は、読めない設計の警告を出さない（見くらべは画面を開くたびに
    走る。警告は公開のときの 1 回でよい）。
    """
    mapping_ir_yaml = artifacts.get("mapping.yaml") or ""
    model_yaml = artifacts.get("model.yaml") or ""
    prefixes = STANDARD_PREFIXES | extract_prefixes(
        artifacts.get("mapping.rml.ttl") or "", artifacts.get("mie.yaml") or ""
    )

    graph = None
    if mapping_ir_yaml.strip():
        graph = project_mapping_ir(
            mapping_ir_yaml, prefixes, class_labels=model_yaml_class_labels(model_yaml)
        )
        if len(graph) == 0:
            if warn:
                logger.warning(
                    "dataset %s: mapping.yaml (Mapping IR) present but projected "
                    "0 ontology triples (unparsed shape?); falling back to model.yaml",
                    dataset_id,
                )
            graph = None

    if graph is None and model_yaml.strip():
        graph = project_model_yaml(model_yaml, prefixes)
        if len(graph) == 0:
            if warn:
                logger.warning(
                    "dataset %s: model.yaml present but projected 0 ontology "
                    "triples (unrecognized shape?)",
                    dataset_id,
                )
            graph = None

    if graph is None or len(graph) == 0:
        return None
    return graph


_RDFS_LABEL_IRI = "http://www.w3.org/2000/01/rdf-schema#label"
# An IRI that can be written between ``<`` and ``>`` in a SPARQL update as is.
_SPARQL_SAFE_IRI = re.compile(r"[^\s<>\"{}|^`\\]+")
_SPARQL_STRING_ESCAPES = str.maketrans(
    {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r", "\t": "\\t"}
)


def _sparql_string(value: str) -> str:
    """``value`` as a SPARQL string literal (``"…"``), escaped by hand.

    ``rdflib.Literal(value).n3()`` は、改行を含み ``\\"`` で終わる値で閉じの引用符を
    逃がし損ねる（長い引用符の形に切り替えるため）。1 行の形だけを使い、
    逆斜線・引用符・改行・復帰・タブを逃がす — SPARQL の文法が求めるのはこれで全部。
    """
    return '"' + value.translate(_SPARQL_STRING_ESCAPES) + '"'


def _names_are_published(meta: Mapping[str, object]) -> bool:
    """公開した版があり、いま公開していて、下書きが残っていない。

    名前だけの公開ができるのはこのときだけ: 下書きがあれば名前はその公開で
    一緒に出る（``promoted`` は新しい取り込みで必ず下りる）。公開をやめている
    あいだは、もう一度公開してから。
    """
    return bool(meta.get("promoted")) and meta.get("status") != "retracted"


async def _published_name_changes(
    client: OxigraphClient, dataset_id: str, artifacts: dict[str, str]
) -> list[dict[str, str]] | None:
    """公開済みの用語のうち、設計の名前が、公開されている名前と違うもの。

    見くらべるのは**すでに公開されている用語**（データセットのオントロジーの
    graph に ``rdfs:label`` がある種類・項目）だけ。設計にしか無い用語は数えない
    — それは名前の違いではなく、まだ公開していない構造で、取り込み直してから
    公開（promote）で出る。

    ``None`` = 見くらべられない（ストアを読めない／公開されている名前が 1 つも
    無い／設計から用語を 1 つも作れない）。空の一覧 = 見くらべて、違いが無い。
    """
    import rdflib

    graph = _design_ontology_graph(dataset_id, artifacts, warn=False)
    if graph is None:
        return None
    ontology_iri = substrate.ontology_graph_iri(dataset_id)
    query = (
        f"SELECT ?t ?l WHERE {{ GRAPH <{ontology_iri}> {{ ?t <{_RDFS_LABEL_IRI}> ?l }} }} "
        f"ORDER BY ?t ?l"
    )
    try:
        res = await client.sparql_select(query)
    except Exception:
        return None
    results = res.get("results") if isinstance(res, dict) else None
    bindings = results.get("bindings") if isinstance(results, dict) else None
    published: dict[str, list[str]] = {}
    for b in bindings if isinstance(bindings, list) else []:
        term = b.get("t") or {}
        label = b.get("l") or {}
        if term.get("type") == "uri" and label.get("type") == "literal":
            published.setdefault(str(term["value"]), []).append(str(label.get("value") or ""))
    if not published:
        return None
    rdfs_class = rdflib.URIRef("http://www.w3.org/2000/01/rdf-schema#Class")
    changes: list[dict[str, str]] = []
    for subject, _, name in graph.triples((None, rdflib.URIRef(_RDFS_LABEL_IRI), None)):
        term_iri = str(subject)
        want = str(name)
        have = published.get(term_iri)
        if have is None or have == [want] or not _SPARQL_SAFE_IRI.fullmatch(term_iri):
            continue
        changes.append(
            {
                "iri": term_iri,
                "kind": "class" if (subject, rdflib.RDF.type, rdfs_class) in graph else "property",
                # 公開側に名前が複数あるとき（いまの書き手は 1 つしか書かない）は、
                # 設計と違うものを見せる — 「A → A」とは言わない。
                "published": next((old for old in have if old != want), have[0]),
                "design": want,
            }
        )
    changes.sort(key=lambda c: (c["kind"] != "property", c["iri"]))
    return changes


async def _project_meta_graph(
    client: OxigraphClient,
    dataset_id: str,
    artifacts: dict[str, str],
    *,
    raise_on_failure: bool = False,
    registry_root: Path | None = None,
) -> int:
    """ADR dataset-description-in-the-store.md §4: replace the dataset's
    description named graph (``meta/{id}``) with its registry ``metadata.ttl``.

    ``registry_root``（13e）を渡すと、論文の表から取り込んだ出所（``meta.source_paper``）を
    ここで説明に重ねる。説明をストアへ投影する経路（公開・取り込み・ライセンス PUT・起動時の
    補い）はすべてここを通るので、重ねるのはここ 1 か所だけ（ディスクの ``metadata.ttl`` は
    変えない）。

    Same best-effort contract as :func:`_project_ontology_graph`: the
    description is a side channel (Ask's canonical scope never includes it —
    ADR §6), so a bad/unparseable ``metadata.ttl`` must never fail the
    ingest/promote it is called from. Returns the triple count written (0 for
    an absent/blank artifact OR a caught failure — the caller cannot tell
    those apart from the count alone, which is fine: both mean "nothing to
    show", and a failure is separately logged here).

    ``raise_on_failure=True`` は、失敗を握りつぶさず例外で返す（既定は今まで通り 0）。
    説明が空で 0 件が正しい答えのとき、「DROP が成功した 0」と「失敗した 0」を
    呼び出し側が区別したい場合（見本の入れ直し・種まきの印）に使う。
    """
    if registry_root is not None:
        artifacts = registry.description_with_source_paper(registry_root, dataset_id, artifacts)
    turtle = artifacts.get("metadata.ttl") or ""
    try:
        if not turtle.strip():
            # "必ず書き直す" (ADR §4) includes the case where the description
            # went away (a redesign dropped §7, a document dataset never had
            # one): the store must not keep serving a description the registry
            # no longer carries. DROP SILENT is a no-op when nothing is there.
            meta_iri = substrate.meta_graph_iri(dataset_id)
            async with outer_marks.writing(client, meta_iri):
                await substrate.drop_graph(client, meta_iri)
            return 0
        graph = graph_from_turtle(turtle)
        return await write_metadata_graph(client, dataset_id, graph)
    except Exception:
        logger.warning(
            "dataset %s: metadata.ttl present but failed to project into the "
            "meta graph (continuing)",
            dataset_id,
            exc_info=True,
        )
        if raise_on_failure:
            raise
        return 0


async def _mie_text_for_publish(
    client: OxigraphClient, dataset_id: str, artifacts: dict[str, str]
) -> str:
    """ADR dataset-description-in-the-store.md §7.3: the MIE text to hand
    ``togomcp_sync.publish_dataset`` — read fresh from the store's meta graph
    rather than the registry's ``mie.yaml``, so a promote always republishes
    the description that is CURRENTLY the street's say-so, not whatever a
    later (still unpromoted) design save may have overwritten ``mie.yaml``
    with in the meantime (ADR §1's "公開中の mie.yaml を即座に上書きする" trap).

    Best-effort: a store read/parse failure (or the meta graph simply not
    existing yet — a pre-migration dataset, or a promote racing a first-ever
    ingest) degrades to the registry's ``mie.yaml`` rather than failing the
    promote/reinstate this is called from. That fallback is not stale data —
    per ADR §4 the registry's ``mie.yaml`` is itself a deterministic
    projection of the same triples as of the last save, so both sides carry
    the same content when they diverge only in "where it is read from".
    """
    try:
        graph = await fetch_metadata_graph(client, dataset_id)
        if graph is not None and len(graph) > 0:
            return project_mie_yaml(graph, dataset_id)
    except Exception:
        logger.warning(
            "dataset %s: failed to fetch/project the meta graph for togomcp "
            "publish (falling back to the registry's mie.yaml)",
            dataset_id,
            exc_info=True,
        )
    return str(artifacts.get("mie.yaml") or "")


# #20 P2-2b: starrydata's identity (ontology / resource IRIs) is content declared
# in datasets/starrydata/dataset.toml, read via the generic dataset loader — the
# api no longer imports starrydata constants. The descriptor is the source of
# truth (live in prod because the image bundles datasets/); the literals below
# are a defensive fallback for a wheel-only install without the datasets/ tree.
# Env overrides (CSV2RDF_ONTOLOGY_IRI / CSV2RDF_RESOURCE_IRI) still win.
_SD = load_dataset("starrydata")
_DEFAULT_ONTOLOGY = (
    _SD.ontology_iri if _SD else "https://kumagallium.github.io/asterism/starrydata/ontology#"
)
_DEFAULT_RESOURCE = (
    _SD.resource_iri if _SD else "https://kumagallium.github.io/asterism/starrydata/resource/"
)

# The desktop release feed (Tauri updater manifest). ONE endpoint, the same the
# native updater installs from — this backend only *reads* it to answer "is a
# newer version out?"; installing stays with the shell (ADR
# local-first-distribution.md: the SPA is never wired to Tauri IPC).
# Served from GitHub Pages (`docs/updater/latest.json` on main), NOT from the
# release. `releases/latest/download/...` starts pointing at a new tag the moment
# tagpr publishes it, but the desktop build needs ~15 minutes to attach the file
# — so every update check in that window 404'd and surfaced here as a 502
# (observed live on v0.14.0). The Pages copy is written only after a build
# succeeds, so it is never missing and never half-published.
DEFAULT_UPDATER_FEED: Final = "https://kumagallium.github.io/asterism/updater/latest.json"


def _write_credential_ok(
    cfg: Settings, authorization: str | None, x_asterism_token: str | None
) -> bool:
    """Does this request carry the write token? ``Authorization: Bearer <t>`` or
    ``X-Asterism-Token: <t>``, compared in constant time. False when no token is
    configured server-side (the gate is closed for everyone)."""
    token = cfg.api_token
    if not token:
        return False
    presented: str | None = None
    if authorization and authorization.startswith("Bearer "):
        presented = authorization[len("Bearer ") :].strip()
    elif x_asterism_token:
        presented = x_asterism_token.strip()
    return bool(presented) and hmac.compare_digest(presented, token)


def _version_tuple(version: str) -> tuple[int, int, int]:
    """``0.13.2`` → ``(0, 13, 2)`` for ordering. A pre-release/build suffix
    (``0.14.0-rc1``) contributes its numeric head only — enough to order
    releases, and a malformed feed can never raise here."""
    parts = re.split(r"[.+-]", version.strip().lstrip("v"))[:3]
    nums = [int(m.group()) if (m := re.match(r"\d+", part)) else 0 for part in parts]
    nums += [0] * (3 - len(nums))
    return (nums[0], nums[1], nums[2])


# Restrict uploaded filenames to a safe subset to avoid directory traversal
# (``..`` segments, absolute paths, NULs). We also reject names without a
# ``.csv`` suffix so the watcher's ``_classify`` actually fires.
_SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]{1,128}\.csv$")
# The step0 / source / ingest paths accept JSON (#19), XML/JATS, and Word .docx
# (document-ontology layer). CSV/JSON/XML are ingested directly; a .docx is
# CONVERTED to JATS (pandoc, optional) at source-attach and the resulting .xml
# becomes the persisted source. Legacy instrument exports (.tsv/.txt/.dat/.asc)
# are tabular sources too (ADR source-dialect.md — dialect handling lives in
# step0/ingest; the api only widens the entrance). An Excel ``.xlsx`` (kantan-
# mode K6) is CONVERTED to CSV(s) at every tabular entrance — like .docx, the
# original never becomes an ``rml:source``. The legacy ``/upload/{kind}``
# starrydata drop stays CSV-only (it feeds the CSV watcher).
_SAFE_SOURCE_NAME = re.compile(
    r"^[A-Za-z0-9._-]{1,128}\.(csv|tsv|txt|dat|asc|json|geojson|xml|docx|pdf|xlsx)$"
)

# Resolvable IRI base for documents ingested through the API (the document-ontology
# layer). A document dataset's nodes hang off ``…/document/<dataset_id>/<doc_id>``;
# the doc layer's own vocabulary lives in the same ``papers/ontology#`` (lit:) space.
_DOCUMENT_RESOURCE_BASE = "https://kumagallium.github.io/asterism/papers/resource/document"

# The reusable document recall tools auto-attached to an uploaded document dataset
# so it is queryable + citable from the catalog with no per-document authoring. They
# are dataset-agnostic (they run over the canonical FROM-merge), so the same vetted
# content the papers example declares works for any promoted document graph.
_DOCUMENT_TOOL_NAMES = ("search_text", "quote_with_citation", "fetch_passage")
# A document upload may be native JATS (.xml), Word (.docx, converted by pandoc at
# persist time), or born-digital PDF (.pdf, converted by the Docling sidecar at ingest
# time — see ADR pdf-docling-conversion.md). All three land in the same doco/nif graph.
_DOCUMENT_SOURCE_SUFFIXES = (".xml", ".docx", ".pdf")


def can_convert_pdf(cfg: Settings) -> bool:
    """この環境で PDF を読み取れるか（Docling が設定されているか）。``/api/instance`` の
    ``can_convert_pdf`` とチャットの 📎 が同じ答えを使う。"""
    return cfg.docling_url is not None


def can_convert_docx() -> bool:
    """この環境で Word（.docx）を読み取れるか（pandoc が PATH にあるか）。``/api/instance`` の
    ``can_convert_docx`` とチャットの 📎 が同じ答えを使う。"""
    return documents.pandoc_available()


def _document_tool_specs() -> list[dict]:
    """Raw query-tool dicts (the document recall set) read from the papers example's
    vetted ``query_tools.yaml`` as content — nothing is generated at runtime."""
    root = datasets_root()
    if root is None:
        return []
    path = root / "papers" / "query_tools.yaml"
    if not path.is_file():
        return []
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    tools = data.get("tools", []) if isinstance(data, dict) else []
    return [t for t in tools if isinstance(t, dict) and t.get("name") in _DOCUMENT_TOOL_NAMES]


# ----------------------------------------------------------------------------
# Settings (env-driven)
# ----------------------------------------------------------------------------


class Settings:
    """Resolve from environment with sensible compose defaults."""

    def __init__(self, env: dict[str, str] | None = None) -> None:
        e = env if env is not None else os.environ
        self.drop_root = Path(e.get("CSV2RDF_DROP_ROOT", "/data/sources/csv"))
        self.rdf_root = Path(e.get("CSV2RDF_RDF_ROOT", "/data/sources/rdf/starrydata"))
        self.error_root = Path(e.get("CSV2RDF_ERROR_ROOT", "/data/sources/errors/starrydata"))
        self.jobs_log = Path(e.get("CSV2RDF_JOBS_LOG", "/data/sources/jobs.jsonl"))
        # Where materialized schema bundles are persisted so the Gallery can
        # list what has been built (authoring→catalog half of the lifecycle).
        self.registry_root = Path(e.get("CSV2RDF_REGISTRY_ROOT", "/data/sources/registry"))
        # 2 つのストア（ADR proposal-confirmation-model.md §3）。内側＝今までのストア。
        # ASTERISM_INNER_STORE_URL を先に読み、無ければ今までの CSV2RDF_OXIGRAPH_URL を
        # 内側として読む（デスクトップと、自分の compose を持つ人のため）。どちらも無いときの
        # 既定は内側の名前。
        self.inner_store_url = (
            (e.get("ASTERISM_INNER_STORE_URL") or "").strip()
            or (e.get("CSV2RDF_OXIGRAPH_URL") or "").strip()
            or "http://oxigraph-inner:7878"
        )
        # 今のコードは oxigraph_url（＝内側）を読む。ルートは付け替えない。
        self.oxigraph_url = self.inner_store_url
        # 外側のストア（公開済みの写し）。無ければ None＝外側なし。
        self.outer_store_url = (e.get("ASTERISM_OUTER_STORE_URL") or "").strip() or None
        # 外側の Oxigraph が外へつなげない物か、の確かめの方針（P0 Step 4d・契約 §11.2）。
        # ``require``＝つなげないと確かめられたときだけ外側の口を開ける。``warn``＝警告だけで開ける
        # （開発の形だけ）。**指定が無い・読めない値は ``require``**（既定は閉じる）。製品の入口
        # （デスクトップの殻・サーバの compose）は ``require`` を明示して渡し、``warn`` を渡すのは
        # 開発の入口（開発のスクリプト・手元の ``asterism-local``）だけ。
        _np = (e.get("ASTERISM_OUTER_NET_POLICY") or "").strip().lower()
        # 外側が別の網にいる形（compose）で、確かめの受け口を握る api 自身の住所。空なら、
        # 外側へつなぐときの自分の側の住所を自動で取る（外側から届く住所を名前で渡したいとき用）。
        _sink = (e.get("ASTERISM_OUTER_NET_SINK_HOST") or "").strip()
        self.outer_net_sink_host: str | None = _sink or None
        # 起動の外側の合わせが失敗したときの自動の再試行（最初の間隔・上限。倍々。0 以下で無し）
        def _secs(name: str, default: float) -> float:
            try:
                return float((e.get(name) or "").strip() or default)
            except ValueError:
                return default

        self.outer_sync_retry_first_s: float = _secs("ASTERISM_OUTER_SYNC_RETRY_FIRST_S", 5.0)
        self.outer_sync_retry_max_s: float = max(
            self.outer_sync_retry_first_s, _secs("ASTERISM_OUTER_SYNC_RETRY_MAX_S", 300.0)
        )
        self.outer_net_policy_warn_requested = _np == outer_netcheck.POLICY_WARN
        self.outer_net_policy: str = (
            _np
            if _np in (outer_netcheck.POLICY_REQUIRE, outer_netcheck.POLICY_WARN)
            else outer_netcheck.UNSET_POLICY()
        )
        # 起動時の印の検査で、ストアがまだ起きていないときに待つ秒数（compose ではアプリ本体が
        # ストアより先に立ち上がりうる）。印が合わないことは待たずに失敗する。
        self.store_wait_s = float(e.get("ASTERISM_STORE_WAIT_S", "20"))
        # Docling PDF→structure sidecar (ADR pdf-docling-conversion.md). The ONE place
        # the document layer runs ML, isolated out of this image. Unset → PDF ingest
        # fails with a clear 4xx (like absent pandoc); Word/JATS/CSV/JSON are unaffected.
        self.docling_url = (e.get("ASTERISM_DOCLING_URL") or "").strip().rstrip("/") or None
        # Exposure profile (ADR store-mcp-split): when False, the read-only
        # SPARQL relay (POST /api/sparql) is withheld so a sensitive deployment
        # exposes only the typed tools / vetted endpoints. Default open.
        self.expose_raw_sparql = raw_sparql_enabled(e)
        # Operator-set shared secret gating the write / design / raw-SPARQL routes.
        # Unset → those routes fail closed (503) so a sensitive store is never
        # mutated or root-read anonymously. Only the keyless allowlist (read_keys) stays
        # open. Set it (and front the service with an authenticating proxy) before
        # exposing the api beyond loopback.
        self.api_token = (e.get("ASTERISM_API_TOKEN") or "").strip() or None
        self.graph_prefix = e.get("CSV2RDF_GRAPH_PREFIX", DEFAULT_GRAPH_PREFIX)
        # Default-graph load keeps GRAPH-less SPARQL (MIE examples) working.
        # Set CSV2RDF_USE_DEFAULT_GRAPH=0 to opt back into per-kind named graphs.
        self.use_default_graph = e.get("CSV2RDF_USE_DEFAULT_GRAPH", "1").strip().lower() not in (
            "0",
            "false",
            "no",
        )
        self.ontology_iri = e.get("CSV2RDF_ONTOLOGY_IRI", _DEFAULT_ONTOLOGY)
        self.resource_iri = e.get("CSV2RDF_RESOURCE_IRI", _DEFAULT_RESOURCE)
        # Instance-owned IRI base for NEWLY designed datasets (ADR
        # instance-iri-base.md): AI-designed namespaces are minted under
        # ``<iri_base>/datasets/<slug>/…`` so a local install's data never lands
        # in the upstream author's namespace nor on example.org. Unset → the
        # RFC 2606 ``https://asterism.invalid`` fallback (self-describingly
        # unpublished); set it to a namespace the operator controls to mint
        # citable identifiers. Bundled datasets keep their dataset.toml IRIs.
        self.iri_base = normalize_iri_base(e.get("ASTERISM_IRI_BASE"))
        # Desktop shell identity. The Tauri shell passes its own bundle version
        # when it spawns this backend, so "which Asterism am I running?" has one
        # answer the SPA can read (the window is a remote http://127.0.0.1 origin
        # and deliberately has no Tauri IPC — see local-first-distribution.md).
        # Unset → a server/web install: the About surface hides the desktop-only
        # update check instead of inventing a version.
        self.app_version = (e.get("ASTERISM_APP_VERSION") or "").strip() or None
        # Release feed the desktop update check reads — the same single endpoint
        # the native updater installs from (tauri.conf.json plugins.updater).
        self.updater_feed = (e.get("ASTERISM_UPDATER_FEED") or DEFAULT_UPDATER_FEED).strip()
        # togomcp auto-publish (ADR togomcp-auto-publish.md): promote projects the
        # dataset's MIE into this togomcp TOGOMCP_DIR (mie/<id>.yaml + an
        # endpoints.csv row) so promoted datasets appear in the DBCLS togomcp
        # catalog. Unset → disabled. The file layout is the ONLY coupling —
        # togomcp itself is never imported.
        togomcp_raw = (e.get("ASTERISM_TOGOMCP_DIR") or "").strip()
        self.togomcp_dir = Path(togomcp_raw) if togomcp_raw else None
        # The SPARQL endpoint URL as togomcp (same compose network) reaches it,
        # and the endpoint_name grouping key in endpoints.csv.
        self.togomcp_endpoint_url = e.get(
            "ASTERISM_TOGOMCP_ENDPOINT_URL", "http://oxigraph:7878/query"
        )
        self.togomcp_endpoint_name = e.get("ASTERISM_TOGOMCP_ENDPOINT_NAME", "oxigraph")
        self.settle_s = float(e.get("CSV2RDF_SETTLE_S", DEFAULT_SETTLE_S))
        # Per-dataset append inbox (ADR incremental-ingest.md §6): a CSV/JSON dropped
        # at ``<append_drop_root>/<dataset_id>/<file>`` is appended to that dataset's
        # live feed by the append watcher. A transient inbox — a consumed file is
        # deleted (the durable record is the live graph + accumulated source). Default
        # a sibling of the legacy drop root. Disable the watcher with
        # ASTERISM_APPEND_WATCHER=0.
        self.append_drop_root = Path(
            e.get("ASTERISM_APPEND_DROP_ROOT", str(self.drop_root.parent / "append"))
        )
        self.append_watcher = e.get("ASTERISM_APPEND_WATCHER", "1").strip().lower() not in (
            "0",
            "false",
            "no",
        )
        # Propose self-correction loop (ADR propose-self-correction-loop.md, TODO ④):
        # how many refine rounds propose may run to auto-fix a design against the real
        # source + Tier-0 signatures before returning. 0 disables the loop (plain
        # propose). Per-request ``?autocorrect=N`` overrides this default.
        #
        # 5, not 3, since 2026-08-16: the loop now also has to clear the bundle
        # traps that used to be left to the human's repeated "AI に直し
        # てもらう" click. The observed live count on a small XRD file was ~5
        # clicks; giving the machine fewer rounds than the human was making
        # would just hand the tail back to the human.
        try:
            self.autocorrect_rounds = max(0, int(e.get("ASTERISM_AUTOCORRECT_ROUNDS", "5")))
        except ValueError:
            self.autocorrect_rounds = 5
        # Wall-clock cap on ONE background job (propose / refine / ingest). A stuck
        # LLM call otherwise runs forever with no signal (the 400-minute propose).
        # "0" disables the cap (None → JobManager runs jobs unbounded, as before).
        try:
            timeout_s = float(e.get("ASTERISM_JOB_TIMEOUT_SECONDS", "3600"))
        except ValueError:
            timeout_s = 3600.0
        self.job_timeout_seconds: float | None = timeout_s if timeout_s > 0 else None
        # Single-user mode (ADR app-data-on-disk.md): asterism-local sets
        # both of these so Ask threads / app settings get a server-side home on
        # disk instead of the browser's localStorage. Unset (the shared/hosted
        # api) → the /api/appdata/* routes stay 404 except GET .../info.
        self.single_user = (e.get("ASTERISM_SINGLE_USER") or "").strip().lower() in (
            "1",
            "true",
            "yes",
        )
        appdata_raw = (e.get("ASTERISM_APPDATA_ROOT") or "").strip()
        self.appdata_root = Path(appdata_raw) if appdata_raw else None
        # データの根のフォルダ（消えた ID の控えの秘密のファイルを置く所。ストアの中ではない）。
        # 明示（ASTERISM_DATA_ROOT）→ 単一ユーザーはデータの置き場の 1 つ上
        # → サーバは登録簿の 1 つ上（/data/sources＝compose のボリューム `asterism-data` の直下）。
        data_root_raw = (e.get("ASTERISM_DATA_ROOT") or "").strip()
        if data_root_raw:
            self.data_root: Path | None = Path(data_root_raw)
        elif self.single_user and self.appdata_root is not None:
            self.data_root = self.appdata_root.parent
        else:
            self.data_root = self.registry_root.parent
        # 秘密の環境変数での上書き（空の指定も「指定あり」として拒否側に倒すため、None と区別する）
        self.retired_secret_env: str | None = e.get(retired_secret_mod.ENV_NAME)
        # 外す操作が、外側の更新（大きい版の写し）を待つ上限の秒。超えたら操作を失敗にする
        try:
            self.outer_lock_wait_s: float = max(
                1.0, float(e.get("ASTERISM_OUTER_LOCK_WAIT_S") or 120.0)
            )
        except ValueError:
            self.outer_lock_wait_s = 120.0
        # The MCP endpoint this process actually serves, as the literal URL a
        # person registers in their AI client (ADR mcp-endpoint-on-the-app.md).
        # Only ``asterism-local`` sets it, because only it knows the port that
        # got bound — 8765 is a *preference*, and a fallback port must not turn
        # the settings screen into a wrong string that looks authoritative.
        self.mcp_url = (e.get("ASTERISM_MCP_URL") or "").strip() or None
        # The demo-agent (Ask) a chat question is sent to ("答えて"・PR 11d). asterism-local
        # puts the child it spawned on ``app.state.demo_agent_url`` instead; this is for a
        # hosted install whose demo-agent runs beside the api. Unset → the chat says so.
        self.demo_agent_url = (e.get("ASTERISM_DEMO_AGENT_URL") or "").strip().rstrip("/") or None
        # 同じ入口の ``/demo/*`` の中継の行き先（P0 Step 4c・C17）。サーバの形・デモの compose・
        # 開発で、画面が demo-agent のポートへ直に行かず、api の入口（鍵を確かめる）を通すため。
        # demo-agent へは鍵を渡さない。未設定なら中継は付かない。
        # 開発の鍵（local-dev）を、サーバの形で許すか。開発の compose だけが 1 にする。
        self.allow_dev_key = (e.get("ASTERISM_ALLOW_DEV_KEY") or "").strip() == "1"
        self.demo_relay_url = (e.get("ASTERISM_DEMO_RELAY_URL") or "").strip().rstrip("/") or None


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------


def _validate_kind(kind: str) -> str:
    if kind not in KINDS:
        raise HTTPException(400, f"kind must be one of {KINDS}, got {kind!r}")
    return kind


def _validate_name(name: str) -> str:
    if not _SAFE_NAME.fullmatch(name):
        raise HTTPException(
            400,
            "filename must match [A-Za-z0-9._-]+.csv (max 128 chars)",
        )
    return name


def _sanitize_tabular_name(filename: str) -> str:
    """Map an arbitrary uploaded TABULAR filename to a safe ``[A-Za-z0-9._-]+.<ext>``.

    Unlike a document, a tabular source IS referenced by the RML mapping
    (``rml:source`` must equal the persisted filename), so rejecting a human
    filename would strand real instrument exports (「xrd_測定結果.txt」, ADR
    source-dialect.md). Instead the name is slugified with the document sanitizer's
    rules, deterministically — every entrance (inspect / propose / source-attach /
    ingest / append) maps the same original name to the same canonical name, which
    is returned to the client so the design references it. An already-safe name
    passes through unchanged; a disallowed extension is still a 400 (the extension,
    not the name, is the safety property).

    One deliberate divergence from :func:`_sanitize_document_name`: EVERY lossy
    slug gets the short hash of the original name, not only a degenerate one —
    two distinct sources whose stems differ only in the dropped characters
    (``xrd_測定結果`` / ``xrd_参考文献`` both slug to ``xrd``) would otherwise
    collide on one canonical name and silently merge in the RML."""
    name = Path(filename).name
    if _SAFE_SOURCE_NAME.fullmatch(name):
        return name
    ext = Path(name).suffix.lower()
    if not _SAFE_SOURCE_NAME.fullmatch(f"source{ext}"):
        raise HTTPException(
            400,
            "filename must end in .(csv|tsv|txt|dat|asc|json|geojson|xml|docx|pdf|xlsx) "
            "(max 128 chars)",
        )
    stem = Path(name).stem
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", stem).strip("-._")
    slug = re.sub(r"-{2,}", "-", slug)
    h = hashlib.sha256(name.encode("utf-8")).hexdigest()[:8]
    slug = f"{slug[:111]}-{h}" if slug else f"source-{h}"
    return f"{slug}{ext}"


def _sanitize_document_name(filename: str) -> str:
    """Map an arbitrary uploaded DOCUMENT filename to a safe ``[A-Za-z0-9._-]+.<ext>``.

    A document (xml / docx / pdf) is NOT referenced by an RML mapping — unlike a CSV /
    JSON source, whose filename must match ``rml:source`` — so a human filename with
    spaces, parentheses, non-ASCII or ``+`` is *slugified* rather than rejected: the
    friend uploads ``会議メモ (6月).pdf`` / ``10+3390__x.pdf`` and it just works. The result
    is a single safe path component (no separators, never ``.``/``..``), capped under the
    128-char source-name limit, and the extension is one already checked by the caller.

    Identity is filename-based (the existing append model: same name ⇒ same document).
    When too little of the stem survives slugging (e.g. an all-non-ASCII name), a short
    hash of the ORIGINAL filename is appended so distinct uploads stay distinct and the
    same upload stays idempotent (deterministic — no ``now()``/random)."""
    ext = Path(filename).suffix.lower()
    stem = Path(filename).stem
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", stem).strip("-._")
    slug = re.sub(r"-{2,}", "-", slug)
    if len(slug) < 3 or set(slug) <= {".", "-", "_"}:
        h = hashlib.sha256(filename.encode("utf-8")).hexdigest()[:8]
        base = re.sub(r"[^A-Za-z0-9]+", "", slug)
        slug = f"{base}-{h}" if base else f"document-{h}"
    return f"{slug[:120]}{ext}"


# Hard cap on a single uploaded file (bytes). Bounds disk-fill / OOM on the write
# surface (which is fail-closed without ASTERISM_API_TOKEN, but defence in depth).
# Override with ASTERISM_MAX_UPLOAD_BYTES; 0 disables the cap.
_MAX_UPLOAD_BYTES: Final[int] = int(
    os.environ.get("ASTERISM_MAX_UPLOAD_BYTES", str(1 << 30))  # 1 GiB
)


async def _save_upload(
    file: UploadFile,
    dest: Path,
    chunk_size: int = 1 << 20,
    max_bytes: int | None = None,
) -> int:
    """Stream ``file`` to ``dest`` atomically via a sibling ``.tmp`` file.

    Aborts with ``413`` (deleting the partial) the moment the stream exceeds the
    byte cap — Content-Length is never trusted, the cap is enforced on the bytes
    actually read. ``max_bytes=None`` resolves to the module default
    (``_MAX_UPLOAD_BYTES``) at call time; ``0`` disables the cap.
    """
    cap = _MAX_UPLOAD_BYTES if max_bytes is None else max_bytes
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    total = 0
    # We do the actual writes on a thread because UploadFile.read() is async
    # but file.write is sync.
    fh = await asyncio.to_thread(tmp.open, "wb")
    try:
        while True:
            chunk = await file.read(chunk_size)
            if not chunk:
                break
            total += len(chunk)
            if cap and total > cap:
                raise HTTPException(413, f"upload exceeds the {cap // (1 << 20) or 1} MiB limit")
            await asyncio.to_thread(fh.write, chunk)
    except BaseException:
        # Clean the partial so a rejected/aborted upload cannot fill the volume.
        await asyncio.to_thread(fh.close)
        await asyncio.to_thread(tmp.unlink, True)  # missing_ok
        raise
    await asyncio.to_thread(fh.close)
    # os.replace is atomic on POSIX; the watcher sees a single rename event
    # rather than partial writes.
    await asyncio.to_thread(os.replace, tmp, dest)
    return total


async def _read_upload_bounded(upload: UploadFile, cap: int) -> bytes:
    """Read an upload fully into memory, aborting with 413 past ``cap`` bytes."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(1 << 20)
        if not chunk:
            break
        total += len(chunk)
        if total > cap:
            raise HTTPException(413, f"document exceeds the {cap // (1 << 20)} MiB limit")
        chunks.append(chunk)
    return b"".join(chunks)


async def _persist_converted_docx(upload: UploadFile, sdir: Path, name: str) -> tuple[str, dict]:
    """Convert a Word ``.docx`` upload to JATS (pandoc) and persist it as the source.

    Returns ``(jats_filename, conversion_record)``. The converted ``.jats.xml`` is the
    persisted SOURCE (what gets ingested); the original ``.docx`` is kept alongside
    for re-conversion / provenance (it is not a listed source — ``.docx`` is not a
    source suffix). pandoc absence / failure surfaces as a clear 4xx.
    """
    data = await _read_upload_bounded(upload, documents._MAX_DOCX_BYTES)
    try:
        jats, converter = await asyncio.to_thread(documents.convert_docx_to_jats, data)
    except documents.ConversionError as exc:
        raise HTTPException(422, str(exc)) from exc
    await asyncio.to_thread(sdir.mkdir, parents=True, exist_ok=True)
    jats_name = f"{Path(name).stem}.jats.xml"
    await asyncio.to_thread((sdir / jats_name).write_text, jats, "utf-8")
    await asyncio.to_thread((sdir / name).write_bytes, data)  # keep the original .docx
    conversion = {"converter": converter, "sourceFormat": "docx", "original": name}
    # Drop a per-document conversion sidecar (NOT a .json — that is a source suffix)
    # so multi-document ingest and document append can disclose THIS doc's conversion
    # provenance faithfully; the meta hint only holds the most-recent conversion.
    await asyncio.to_thread(
        (sdir / f"{jats_name}.conversion").write_text,
        json.dumps(conversion, ensure_ascii=False),
        "utf-8",
    )
    return jats_name, conversion


def _doc_conversion_for(xml_path: Path) -> dict | None:
    """Read the per-document conversion sidecar next to ``xml_path`` (or None)."""
    side = xml_path.parent / f"{xml_path.name}.conversion"
    if side.is_file():
        try:
            return json.loads(side.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
    return None


# Cap on an .xlsx upload: the whole workbook is read into memory for conversion
# (unlike CSV, which streams to disk), so it gets the document-style bound rather
# than the 1 GiB streaming cap. Same figure as the .docx / .pdf document caps.
_MAX_XLSX_BYTES: Final[int] = 64 * 1024 * 1024


def _expand_xlsx_bytes(name: str, data: bytes) -> list[tuple[str, bytes]]:
    """``[(csv_name, csv_bytes), …]`` — :func:`_expand_xlsx_sheets` without titles."""
    return [(n, body) for n, _title, body in _expand_xlsx_sheets(name, data)]


def _expand_xlsx_sheets(name: str, data: bytes) -> list[tuple[str, str, bytes]]:
    """Convert a canonicalized ``.xlsx`` upload to its derived CSV set (K6).

    ``[(csv_name, worksheet_title, csv_bytes), …]`` — the title is what the person
    called the sheet in Excel, which the derived filename may have hashed away
    (K6's "which sheet do you mean?" has to ask in their words, not in slugs).

    One sheet = one CSV (``asterism.tabularize.xlsx_to_csvs`` — openpyxl,
    deterministic). Everything downstream — inspect, the design loop,
    ``rml:source`` — only ever sees the derived ``.csv`` names; ``.xlsx`` is NOT
    in the rml_safety source allow-list. An unreadable workbook (corrupt zip,
    every sheet empty) is a coded 422, not a traceback: openpyxl's own wording
    ("File is not a zip file", "Max value is 14") means nothing to the person
    who just dropped a spreadsheet, so it is logged and the client renders one
    plain sentence off the code.
    """
    from asterism.tabularize import xlsx_to_csv_sheets

    try:
        return xlsx_to_csv_sheets(data, stem=Path(name).stem)
    except ValueError as exc:
        logger.warning("xlsx → csv conversion failed for %r: %s", name, exc)
        raise _coded_error(
            422, "xlsx.convert_failed", "the Excel workbook could not be converted to CSV"
        ) from exc
    except Exception as exc:
        logger.warning("xlsx could not be read: %r: %s", name, exc, exc_info=True)
        raise _coded_error(422, "xlsx.unreadable", "the Excel workbook could not be read") from exc


async def _persist_converted_xlsx(
    upload: UploadFile, sdir: Path, name: str, keep: Collection[str] | None = None
) -> tuple[list[str], dict]:
    """Convert an Excel ``.xlsx`` upload to CSV(s) and persist them as the source.

    Returns ``([csv_filename, …], conversion_record)``. The derived ``.csv`` files
    are the persisted SOURCE (what the RML maps); the original ``.xlsx`` is kept
    alongside for re-conversion / provenance (listed, but classified as a csv-kind
    source). Mirrors :func:`_persist_converted_docx`, incl. the per-file
    ``<name>.conversion`` sidecar (NOT a source suffix).
    """
    import openpyxl

    data = await _read_upload_bounded(upload, _MAX_XLSX_BYTES)
    derived = await asyncio.to_thread(_expand_xlsx_bytes, name, data)
    # ``keep`` = the sheets the human chose at S2 (K6). A workbook routinely
    # carries a chart sheet and a notes sheet; persisting those as sources makes
    # the design answer for columns nobody meant to publish. None = keep all
    # (every caller that never asks the question).
    if keep is not None:
        chosen = [(n, b) for n, b in derived if n in keep]
        if chosen:  # an empty selection is a client bug — never drop the source
            derived = chosen
    await asyncio.to_thread(sdir.mkdir, parents=True, exist_ok=True)
    conversion = {"tool": "openpyxl", "version": openpyxl.__version__, "from": name}
    for csv_name, csv_bytes in derived:
        await asyncio.to_thread((sdir / csv_name).write_bytes, csv_bytes)
        await asyncio.to_thread(
            (sdir / f"{csv_name}.conversion").write_text,
            json.dumps(conversion, ensure_ascii=False),
            "utf-8",
        )
    await asyncio.to_thread((sdir / name).write_bytes, data)  # keep the original .xlsx
    return [csv_name for csv_name, _ in derived], conversion


async def _save_tabular_uploads(
    files: list[UploadFile],
    dest_dir: Path,
    sheets_out: dict[str, dict[str, str]] | None = None,
    origins_out: dict[str, str] | None = None,
) -> list[Path]:
    """Canonicalize + save tabular uploads for a design entrance (inspect / propose
    / skeleton / validate / continue) — the ONE convert+sanitize seam.

    Every filename goes through :func:`_sanitize_tabular_name`; a ``.xlsx`` is
    expanded to its derived CSV set here, BEFORE the path list is built, so the
    returned paths (and thus ``X-Asterism-Source-Names`` / the design's
    ``rml:source``) are always the canonical CSV names.

    ``sheets_out``, when given, collects ``{csv_name: {"from": xlsx, "sheet":
    title}}`` for every workbook that expanded into MORE THAN ONE table — the
    only case K6 asks "which sheet do you mean?" about.

    ``origins_out``, when given, collects ``{csv_name: workbook name}`` for EVERY
    table a workbook expanded into (one sheet or many) — the caller that knows
    what the human called the workbook can then say so for its tables too.
    """
    paths: list[Path] = []
    for upload in files:
        if upload.filename is None:
            raise HTTPException(400, "missing filename")
        name = _sanitize_tabular_name(upload.filename)
        if name.lower().endswith(".xlsx"):
            data = await _read_upload_bounded(upload, _MAX_XLSX_BYTES)
            derived = await asyncio.to_thread(_expand_xlsx_sheets, name, data)
            for csv_name, title, csv_bytes in derived:
                dest = dest_dir / csv_name
                await asyncio.to_thread(dest.write_bytes, csv_bytes)
                paths.append(dest)
                if sheets_out is not None and len(derived) > 1:
                    sheets_out[csv_name] = {"from": name, "sheet": title}
                if origins_out is not None:
                    origins_out[csv_name] = name
        else:
            dest = dest_dir / name
            await _save_upload(upload, dest)
            paths.append(dest)
    return paths


def _uploads_from_dir(directory: Path) -> list[UploadFile]:
    """Wrap files on disk as UploadFiles, so a staged source flows through the
    SAME converters (`_persist_source_uploads`, `_save_tabular_uploads`) as a
    fresh upload — one conversion path, not two."""
    out: list[UploadFile] = []
    for p in sorted(x for x in directory.iterdir() if x.is_file()):
        out.append(UploadFile(file=p.open("rb"), filename=p.name))
    return out


async def _design_sources(
    registry_root: Path,
    files: list[UploadFile],
    staging_id: str | None,
    *,
    prefix: str,
    sheets_out: dict[str, dict[str, str]] | None = None,
) -> tuple[Path, list[Path], bool]:
    """Where a design call reads its sources from: ``(work_dir, paths, owned)``.

    ``staging_id`` (ADR source-staging.md) → the staged record's own directory,
    ``owned=False`` (the caller must NOT delete it; the record outlives the
    call). Otherwise the legacy shape: uploads canonicalised into a fresh temp
    dir, ``owned=True`` (delete when done). A missing/expired staging id is a
    404 the client answers by re-uploading its own copy.

    ``sheets_out`` collects ``{derived csv: {"from", "sheet"}}`` for multi-sheet
    workbooks (K6) — read off the staged record when there is one, computed from
    the uploads otherwise.
    """
    if staging_id:
        try:
            sdir, paths = staging.load(registry_root, staging_id)
        except staging.StagingNotFound as exc:
            raise HTTPException(404, f"staging {staging_id!r} not found (expired?)") from exc
        if sheets_out is not None:
            known = _staging_meta(sdir).get("sheets")
            if isinstance(known, dict):
                sheets_out.update(known)
        return sdir, paths, False
    if not files:
        raise HTTPException(400, "no files uploaded")
    tmpdir = Path(tempfile.mkdtemp(prefix=prefix))
    return tmpdir, await _save_tabular_uploads(files, tmpdir, sheets_out), True


def _dataset_source_names(meta: Mapping[str, object]) -> dict[str, str]:
    """``meta.source_names`` ({saved name: name the user dropped}) with anything
    malformed dropped — it is read straight off disk."""
    raw = meta.get("source_names")
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, str) and v}


async def _persist_source_uploads(
    registry_root: Path,
    dataset_id: str,
    files: list[UploadFile],
    keep: Collection[str] | None = None,
    names: Mapping[str, str] | None = None,
) -> tuple[list[str], dict | None]:
    """Persist uploaded sources as the dataset's design-time source (Task E, #19).

    Streams each upload into ``registry_root/<id>/source/`` (resetting any prior
    source so it reflects exactly this upload) and records the filenames + source
    kind on the meta. A Word ``.docx`` is CONVERTED to JATS (pandoc) and the
    resulting ``.xml`` becomes the persisted source (the conversion is recorded so
    the document ingest can disclose it); an Excel ``.xlsx`` is likewise CONVERTED
    to CSV(s) (openpyxl, K6) with the original kept alongside. This lets a
    *design*-stage dataset be ingested from the catalog later with no re-attach
    (reproducibility).

    ``names`` is the known ``{upload filename: the name the user dropped}`` (the
    staging record's ``names`` — an attach from staging sees only the saved name).
    Every saved source name is recorded against the name its upload was dropped
    under (``meta.source_names``), so the UI can say "価格表.csv", not the slug.

    An upload that arrives under an already-safe name with no entry in ``names``
    says nothing new about what a human called it — it may just be a saved file
    replayed (a re-design copies the persisted set, original workbook included,
    back through here). What such an upload implies for the files DERIVED from
    it is only a guess: it never replaces a name learned from a real upload in
    this batch, nor one the dataset already remembers, and it is not made at all
    when the derived file is itself part of the batch (that IS a replay — a human
    drops a workbook, not the workbook plus its own tables).
    """
    sdir = registry.source_dir(registry_root, dataset_id)
    if sdir is None:
        raise HTTPException(404, f"dataset {dataset_id!r} not found")
    await asyncio.to_thread(shutil.rmtree, sdir, ignore_errors=True)
    saved: list[str] = []
    placed: dict[str, str] = {}
    guessed: dict[str, str] = {}
    conversion: dict | None = None
    for upload in files:
        if upload.filename is None:
            raise HTTPException(400, "missing filename")
        upload_name = Path(upload.filename).name
        placed_name = (names or {}).get(upload_name) or upload_name
        # Documents (xml/docx/pdf) accept ANY filename (slugified — not RML-referenced);
        # tabular names slug DETERMINISTICALLY so they still match the mapping's
        # rml:source (which the design wrote from the same canonical name).
        if Path(upload.filename).suffix.lower() in _DOCUMENT_SOURCE_SUFFIXES:
            name = _sanitize_document_name(upload.filename)
        else:
            name = _sanitize_tabular_name(upload.filename)
        # Known = staging remembered it, or the sanitizer had to change it (so
        # the filename IS what a human typed).
        known = upload_name in (names or {}) or upload_name != name
        learned = placed if known else guessed
        if name.lower().endswith(".docx"):
            jats_name, conversion = await _persist_converted_docx(upload, sdir, name)
            saved.append(jats_name)
            learned[jats_name] = placed_name
        elif name.lower().endswith(".xlsx"):
            csv_names, conversion = await _persist_converted_xlsx(upload, sdir, name, keep)
            saved.extend(csv_names)
            # The workbook itself is kept alongside and gets listed with the
            # sources later (reshape refresh, append) — it answers to the same name.
            for derived_name in (*csv_names, name):
                learned[derived_name] = placed_name
        else:
            await _save_upload(upload, sdir / name)
            saved.append(name)
            learned[name] = placed_name
    remembered = _dataset_source_names(registry.load_meta(registry_root, dataset_id) or {})
    replayed = {Path(u.filename).name for u in files if u.filename}
    for saved_name, guess in guessed.items():
        if saved_name in placed or saved_name in remembered or saved_name in replayed:
            continue
        placed[saved_name] = guess
    meta = registry.mark_source_saved(
        registry_root, dataset_id, saved, conversion=conversion, names=placed
    )
    return saved, meta


# Suffixes whose non-dialected (default-dialect) batches accumulate by GROWING the
# persisted file (byte concat + repeated-header drop), rather than overwriting it. All
# read under the default clean comma-CSV rules, so the existing CSV append logic (header
# compare → drop repeated header → concat) is correct for every one of them. Legacy
# instrument exports (.txt/.dat/.asc) and .tsv reach this path via the widened entrance
# (#273); before that only ``.csv`` was appendable, so a clean .txt/.tsv/.dat/.asc second
# batch overwrote the whole persisted source and lost every earlier append (data loss).
_APPENDABLE_TABULAR = {".csv", ".tsv", ".txt", ".dat", ".asc"}


def _accumulate_source_batch(
    sdir: Path, name: str, content: bytes, dialect: SourceDialect | None = None
) -> None:
    """Accumulate an append batch into the dataset's persisted source set (ADR A7).

    So a later snapshot re-ingest reproduces the whole feed from the source set, the
    canonical source file must GROW. For a batch whose name matches an existing tabular
    source read under the default rules (``_APPENDABLE_TABULAR`` — .csv/.tsv/.txt/.dat/
    .asc), we append the batch's data rows — dropping a repeated header line and inserting
    a newline first if the existing file lacks a trailing one. A JSON batch onto an existing
    JSON source whose top level is an array on both sides is merged into one array (rows
    already present are not repeated). Otherwise (a new name, or a non-array JSON) we
    write the file as-is.

    A ``dialect`` (ADR source-dialect.md, "Append", plan B) switches to native
    accumulation: the file grows in its OWN dialect (CP932 / tab / preamble
    intact), so the persisted RML normalizes it exactly once at snapshot
    re-ingest. The first batch (no file yet) is written as-is (its single
    preamble+header stays); a later batch has its repeated
    ``skip_rows + 1`` preamble/header physical lines sliced off
    (:func:`asterism.dialect.strip_preamble_and_header`) before its native data
    bytes are concatenated — no header-byte compare, the pinned offset is
    authoritative and decode-free.
    """
    sdir.mkdir(parents=True, exist_ok=True)
    dest = sdir / name
    if dialect is not None and dest.is_file():
        from asterism.dialect import strip_preamble_and_header

        payload = strip_preamble_and_header(content, dialect)
        needs_nl = False
        with dest.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            if size > 0:
                fh.seek(size - 1)
                needs_nl = fh.read(1) not in (b"\n", b"\r")
        with dest.open("ab") as fh:
            if needs_nl and payload:
                fh.write(b"\n")
            fh.write(payload)
        return
    if dialect is None and dest.suffix.lower() in _APPENDABLE_TABULAR and dest.is_file():
        with dest.open("rb") as fh:
            existing_header = fh.readline()
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            needs_nl = False
            if size > 0:
                fh.seek(size - 1)
                needs_nl = fh.read(1) not in (b"\n", b"\r")
        lines = content.splitlines(keepends=True)
        if lines and lines[0].rstrip(b"\r\n") == existing_header.rstrip(b"\r\n"):
            lines = lines[1:]  # drop the repeated header row
        with dest.open("ab") as fh:
            if needs_nl:
                fh.write(b"\n")
            fh.write(b"".join(lines))
    elif dest.suffix.lower() == ".json" and dest.is_file():
        merged = _merge_json_arrays(dest.read_bytes(), content)
        dest.write_bytes(merged if merged is not None else content)
    else:
        dest.write_bytes(content)


def _merge_json_arrays(existing: bytes, new: bytes) -> bytes | None:
    """Join two JSON array files into one array.

    None when the existing file is not a readable array; a non-array new side counts as
    one row.

    New rows that equal (as JSON) a row already present are not repeated, so a
    re-delivered row never grows the persisted source. The result keeps the
    existing rows first, in order."""
    try:
        old_rows = json.loads(existing)
        new_rows = json.loads(new)
    except ValueError:
        return None
    if not isinstance(old_rows, list):
        return None
    if not isinstance(new_rows, list):
        # A lone object is one more row; never replace the accumulated array.
        new_rows = [new_rows]
    seen = {json.dumps(r, sort_keys=True, ensure_ascii=False) for r in old_rows}
    out = list(old_rows)
    for row in new_rows:
        key = json.dumps(row, sort_keys=True, ensure_ascii=False)
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return json.dumps(out, ensure_ascii=False, indent=2).encode("utf-8")


# Per-dataset marker dir (under source/) recording which batch fingerprints have been
# folded into the persisted source set. A subdirectory (not a *.csv/*.json file), so
# ``registry.list_source_files`` — which enumerates only source-suffixed files,
# non-recursively — never picks it up, and a design-time source reset (rmtree of
# source/) clears it along with the accumulated rows it tracks.
_APPLIED_BATCHES_DIR = ".applied_batches"


def _accumulate_batch_sources(
    sdir: Path,
    batch: list[tuple[str, bytes]],
    batch_id: str,
    dialects: dict[str, SourceDialect] | None = None,
) -> None:
    """Fold a batch's rows into the persisted source set at most once (A7, idempotent).

    Guards :func:`_accumulate_source_batch` with an atomic per-batch marker so a batch
    already folded is not appended again. The succeeded-then-retry case is
    short-circuited earlier (by the append log); this covers the narrower case where a
    *failed* attempt got as far as accumulating the source before erroring — without
    the guard, the retry would append the same rows a second time and a later snapshot
    re-ingest would re-materialize duplicates. The marker is created BEFORE the append
    (``O_EXCL``), favouring "no duplicate rows" — the reported harm — over the
    vanishingly small window where a crash between the marker and the single append
    write leaves those rows only in the live graph (recoverable by a snapshot
    re-baseline, which reads the accumulated source).
    """
    sdir.mkdir(parents=True, exist_ok=True)
    applied = sdir / _APPLIED_BATCHES_DIR
    applied.mkdir(parents=True, exist_ok=True)
    marker = applied / batch_id
    try:
        fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return  # already folded into the source set — idempotent
    os.close(fd)
    dialects = dialects or {}
    for name, content in batch:
        _accumulate_source_batch(sdir, name, content, dialects.get(name))


# ----------------------------------------------------------------------------
# Reshape (ADR source-reshape.md): the judged ReshapeSpec ledger + the R14
# stale-check/regenerate step shared by attach (R13/R21) and the dataset PUT
# below. detect()/propose()/apply() live entirely in asterism.reshape (§1: the
# engine is generic and LLM-free); everything here is wiring — where the
# ledger lives, when to re-run it, and how its findings become advisories.
# ----------------------------------------------------------------------------

_RESHAPE_LEDGER_FILE = "reshape.json"
# R18: "群に入らない行の割合" above this fraction of a BATCH's own rows earns an
# advisory (never a silent group). Pivot-only — explode/flatten have no
# unmatched concept.
_RESHAPE_UNMATCHED_GROWTH_THRESHOLD = 0.05


def _reshape_ledger_path(registry_root: Path, dataset_id: str) -> Path | None:
    """``<root>/<id>/reshape.json`` — beside ``column-decisions.json``, outside
    ``source/`` so ``_persist_source_uploads``'s ``rmtree`` never touches it."""
    sdir = registry.source_dir(registry_root, dataset_id)
    return None if sdir is None else sdir.parent / _RESHAPE_LEDGER_FILE


def _load_reshape_ledger(registry_root: Path, dataset_id: str) -> dict | None:
    """The durable judged ``{spec, stale, attached_at}`` for a dataset, or
    ``None`` when there is none (never raises)."""
    path = _reshape_ledger_path(registry_root, dataset_id)
    if path is None or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        logger.warning("reshape ledger for %s is unreadable (ignoring)", dataset_id)
        return None
    return data if isinstance(data, dict) else None


def _write_reshape_ledger(registry_root: Path, dataset_id: str, ledger: dict) -> None:
    path = _reshape_ledger_path(registry_root, dataset_id)
    if path is None:
        raise ValueError(f"dataset {dataset_id!r} not found")
    path.write_text(json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8")


def _delete_reshape_ledger(registry_root: Path, dataset_id: str) -> bool:
    path = _reshape_ledger_path(registry_root, dataset_id)
    if path is None or not path.is_file():
        return False
    path.unlink()
    return True


# R22: a derived table (reshape's explode/pivot/flatten output) is a
# MACHINE-GENERATED table — every column's type is uniform by construction —
# so inspection can decide it from a head sample instead of a full scan. A
# raw source keeps NO cap (a human's own file may be irregular). Measured on
# Starrydata's 1.2M-row long table: 94s -> a few seconds.
_RESHAPE_INSPECT_MAX_ROWS = 50_000


def _reshape_derived_names_for_dataset(registry_root: Path, dataset_id: str) -> set[str]:
    """The dataset's OWN derived-table basenames (its ``reshape.json`` ledger's
    applied spec), or the empty set when there is no reshape ledger (never
    raises)."""
    ledger = _load_reshape_ledger(registry_root, dataset_id)
    spec = ledger.get("spec") if isinstance(ledger, dict) else None
    if not isinstance(spec, dict):
        return set()
    return set(reshape.derived_tables(spec))


def _reshape_derived_names_for_staging(sdir: Path) -> set[str]:
    """A staged record's derived-table basenames (its APPLIED reshape spec,
    ``meta["reshape"]["spec"]``), or the empty set when reshape was never
    applied this round (never raises)."""
    try:
        meta = _staging_meta(sdir)
    except Exception:
        return set()
    reshape_meta = meta.get("reshape") if isinstance(meta.get("reshape"), dict) else {}
    spec = reshape_meta.get("spec") if isinstance(reshape_meta, dict) else None
    if not isinstance(spec, dict):
        return set()
    return set(reshape.derived_tables(spec))


def _reshape_inspect_max_rows_by_name(derived_names: Collection[str]) -> dict[str, int]:
    """``inspect_source_set``'s ``max_rows_by_name`` for a set of derived-table
    basenames — every name capped at :data:`_RESHAPE_INSPECT_MAX_ROWS`, a raw
    source (not in ``derived_names``) untouched."""
    return {name: _RESHAPE_INSPECT_MAX_ROWS for name in derived_names}


def _reshape_header(path: Path, op: dict) -> list[str] | None:
    """The header row of ``path`` read under the dialect ``op`` pins (R14/R15).
    ``None`` when the file is missing or unreadable — :func:`check_op_against_header`
    then reports it stale (a column can't be found in a header that doesn't
    exist)."""
    from asterism.dialect import DEFAULT_DIALECT, SourceDialect

    if not path.is_file():
        return None
    raw = op.get("dialect") or {}
    try:
        dialect = SourceDialect(**raw) if raw else DEFAULT_DIALECT
        first = next(reshape.read_rows(path, dialect), None)
    except (OSError, UnicodeDecodeError, csv.Error, TypeError, ValueError):
        return None
    return list(first.keys()) if first is not None else []


def _reshape_source_columns(
    sdir: Path, spec: dict, raw_sources: Collection[str]
) -> dict[str, list[str]]:
    """R8「追加で持ち回る列」の候補: ``raw_sources``（派生表を除く生ソース名）
    ごとのヘッダ。その名前を ``source`` に持つ op が spec にあれば、その op の
    dialect で読む（R14/R15 のピン留め済み方言を尊重） — 無ければ既定 dialect
    （``{}``）で読む。読めない（欠落・壊れた）ファイルは黙って省く — 候補が
    無いだけで、ここではエラーにしない（呼び出し側は表示専用）。返り値の集合
    が UI の carry ピッカーの唯一の材料になる: これを op のソース以外の列で
    汚すと、選んだ列が黙って全行空のまま派生表に足される事故になる。"""
    ops_by_source: dict[str, dict] = {}
    for op in spec.get("ops") or []:
        source = op.get("source")
        if isinstance(source, str) and source not in ops_by_source:
            ops_by_source[source] = op
    columns: dict[str, list[str]] = {}
    for name in raw_sources:
        header = _reshape_header(sdir / name, ops_by_source.get(name, {}))
        if header is not None:
            columns[name] = header
    return columns


def _reshape_table_name_unsafe(name: object) -> bool:
    """True when ``name`` is not a safe bare filename for a derived table.

    ``reshape.apply()`` joins ``dest_dir / name`` verbatim — every machine-derived
    name the ADR anticipates (R9/R10) already looks like this, but the wire format
    (``ReshapeSpecBody``) accepts arbitrary client JSON with no such guarantee, so
    an absolute path or a ``..`` component would otherwise write outside the
    staging/dataset sandbox ``apply()`` is meant to be confined to."""
    if not isinstance(name, str) or not name or name in (".", ".."):
        return True
    if "/" in name or "\\" in name or "\x00" in name:
        return True
    return Path(name).name != name


def _reshape_spec_safety_errors(spec: dict, protected: Collection[str] = ()) -> list[str]:
    """Table-name safety :func:`reshape.validate_spec` doesn't check: every declared
    table name must be a bare filename (no path traversal / absolute path — see
    :func:`_reshape_table_name_unsafe`), and must not collide with a name in
    ``protected`` — the record's EXISTING raw sources, which R7 promises stay
    untouched (``reshape.apply()`` would otherwise silently overwrite one with
    derived content, since it just ``shutil.move``s into ``dest_dir/table_name``)."""
    try:
        names = reshape.derived_tables(spec)
    except (KeyError, TypeError, AttributeError):
        # A malformed op (e.g. a pivot group with no "table") — validate_spec()
        # is expected to have already rejected a spec shaped like that; nothing
        # more this function can check.
        return []
    protected_set = set(protected)
    errors: list[str] = []
    for name in names:
        if _reshape_table_name_unsafe(name):
            errors.append(f"reshape.invalid_spec: unsafe table name {name!r}")
        elif name in protected_set:
            errors.append(
                f"reshape.invalid_spec: table {name!r} collides with an existing raw source"
            )
    return errors


# Any failure reshape.apply() can raise from a client-shaped spec that isn't already
# reshape.ReshapeError — a malformed op reaching engine internals (KeyError/TypeError),
# a bad dialect/encoding (UnicodeDecodeError/csv.Error), or disk trouble (OSError) —
# degrades to the same coded 422 the design promises, never an uncaught 500 traceback.
_RESHAPE_APPLY_ERRORS = (
    reshape.ReshapeError,
    OSError,
    UnicodeDecodeError,
    csv.Error,
    KeyError,
    TypeError,
    ValueError,
)


async def _reshape_regenerate(
    registry_root: Path, dataset_id: str, spec: dict | None
) -> tuple[dict | None, list[dict]]:
    """R13/R14/R21: filter ``spec``'s ops against the dataset's CURRENT persisted
    raw (never trust an old derived file), apply what survives, and return the
    ledger to persist plus the stale entries. ``(None, [])`` when there is no
    spec to apply at all (``spec is None`` — the common case, most datasets
    never touch this layer) or the dataset has no source directory yet.

    Always regenerates from raw when there IS a spec — even an op that stayed
    live produces a fresh derived file, because R13 does not trust whatever
    was on disk before this attach/edit.
    """
    if spec is None:
        return None, []
    source_dir = registry.source_dir(registry_root, dataset_id)
    if source_dir is None:
        return None, []
    # R7/R9/R10: table names must be bare filenames and must never collide with a
    # currently-persisted RAW source. Both callers have already made sure
    # ``source_dir`` holds only raw at this point (PUT .../reshape unlinks the
    # prior ledger's derived tables first; attach re-persists raw from scratch) —
    # a plain directory listing IS the raw-source set to protect.
    protected = {p.name for p in source_dir.iterdir() if p.is_file()}
    ops = spec.get("ops") or []
    live_ops: list[dict] = []
    stale: list[dict] = []
    for idx, op in enumerate(ops):
        source_name = op.get("source")
        header = (
            await asyncio.to_thread(_reshape_header, source_dir / str(source_name), op)
            if source_name
            else None
        )
        if header is None:
            stale.append(
                {
                    "op": idx,
                    "reason": f"reshape.op_stale: source {source_name} missing from "
                    f"dataset (ops[{idx}])",
                }
            )
            continue
        reason = reshape.check_op_against_header(op, header)
        if reason:
            stale.append({"op": idx, "reason": reason})
        else:
            live_ops.append(op)
    live_spec = {**spec, "ops": live_ops}
    live_spec.pop("tables", None)
    live_spec.pop("counts", None)
    safety_errors = _reshape_spec_safety_errors(live_spec, protected)
    if safety_errors:
        raise _coded_error(422, "reshape.invalid_spec", "; ".join(safety_errors))
    if live_ops:
        try:
            applied = await asyncio.to_thread(reshape.apply, live_spec, source_dir, source_dir)
        except _RESHAPE_APPLY_ERRORS as exc:
            raise _coded_error(422, "reshape.conservation", str(exc)) from exc
    else:
        applied = {**live_spec, "tables": {}, "counts": {}}
    ledger = {"spec": applied, "stale": stale, "attached_at": datetime.now(UTC).isoformat()}
    return ledger, [s["reason"] for s in stale]


def _reshape_apply_batch(
    spec: dict, source_name: str, content: bytes
) -> tuple[list[tuple[str, bytes]], dict[str, dict]]:
    """R13 (append): derive ONE append batch's rows through whatever ``spec``
    ops read ``source_name`` — ``only_sources`` scopes ``apply()`` to just this
    batch, so ``counts`` describe the BATCH, not the whole feed (R18 needs the
    batch's own unmatched rate). Returns ``([(table_name, bytes), …], counts)``
    — the derived files this batch produced and the counts of the ops that
    actually ran (keyed by their index in ``spec['ops']``, same as ``apply()``)."""
    with tempfile.TemporaryDirectory(prefix="asterism-reshape-batch-") as tmp:
        tmp_path = Path(tmp)
        (tmp_path / source_name).write_bytes(content)
        dest = tmp_path / "_out"
        applied = reshape.apply(spec, tmp_path, dest, only_sources={source_name})
        entries: list[tuple[str, bytes]] = []
        for table_name in reshape.derived_tables(applied):
            table_path = dest / table_name
            if table_path.is_file():
                entries.append((table_name, table_path.read_bytes()))
        counts = applied.get("counts") or {}
        touched = {
            str(idx): counts[str(idx)]
            for idx, op in enumerate(spec.get("ops") or [])
            if op.get("source") == source_name and str(idx) in counts
        }
        return entries, touched


def _reshape_batch_op_staleness(ops: list[dict], content: bytes) -> list[str]:
    """R14, applied to ONE append batch instead of the persisted raw: a source-name
    match (``reshape_matches`` at the call site) is not a shape match — a renamed or
    rearranged column would otherwise reach ``_apply_explode``/``_apply_flatten``
    silently and degrade to zero derived rows with no error at all (0 == 0 conserves
    trivially, so R11's own check stays quiet). Reuses the exact same staleness rule
    attach/PUT already run against the persisted raw (:func:`check_op_against_header`),
    against THIS BATCH's own header instead. Returns the stale reasons (empty = every
    op in ``ops`` is still live for this batch)."""
    from asterism.dialect import DEFAULT_DIALECT, SourceDialect

    reasons: list[str] = []
    for op in ops:
        raw = op.get("dialect") or {}
        try:
            dialect = SourceDialect(**raw) if raw else DEFAULT_DIALECT
        except TypeError:
            dialect = DEFAULT_DIALECT
        header = sorted(_batch_header_columns(content, dialect))
        if not header:
            reasons.append(
                f"reshape.op_stale: could not read a header from this batch for "
                f"{op.get('source')}"
            )
            continue
        reason = reshape.check_op_against_header(op, header)
        if reason:
            reasons.append(reason)
    return reasons


def _reshape_csv_header(content: bytes) -> list[str]:
    """The header row of a derived-table CSV payload (R15: derived tables are
    always UTF-8 comma CSV) — the append-time schema-drift check."""
    import io

    text = content.decode("utf-8", errors="replace")
    return next(csv.reader(io.StringIO(text)), [])


def _tail_jsonl(path: Path, limit: int) -> list[dict[str, object]]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as fh:
        lines = fh.readlines()
    out: list[dict[str, object]] = []
    for raw in lines[-limit:]:
        try:
            out.append(json.loads(raw))
        except json.JSONDecodeError:
            continue
    return out


# ----------------------------------------------------------------------------
# Source-dialect design wiring (ADR source-dialect.md — the wizard "read
# settings" surface: expose detected dialects on /api/inspect, accept human
# overrides on the propose routes)
# ----------------------------------------------------------------------------


def _dialects_header_json(inspections: list) -> str:
    """Compact JSON for the ``X-Asterism-Dialects`` response header of /api/inspect.

    ``{source_name: {encoding, delimiter, collapse, skip_rows, origin}}`` for every
    source read with a NON-default dialect (the inspector auto-detects). Default
    sources are omitted — the client renders one row per ``X-Asterism-Source-Names``
    entry and prefills the rest with defaults, so a clean-CSV set yields ``{}`` (zero
    friction). The delimiter is the canonical token (``,`` ``\\t`` ``;`` ``|`` or
    ``whitespace``); ``json.dumps`` escapes the tab so the header stays ASCII/latin-1
    safe. Additive: the Markdown body and ``X-Asterism-Source-Names`` are unchanged.
    """
    out: dict[str, dict[str, object]] = {}
    for ins in inspections:
        dialect = getattr(ins, "dialect", None)
        if dialect is None:  # default dialect → nothing to surface (byte-identical)
            continue
        out[ins.name] = {
            "encoding": dialect.encoding,
            "delimiter": dialect.delimiter,
            "collapse": dialect.collapse,
            "skip_rows": dialect.skip_rows,
            "preamble": dialect.preamble,
            "origin": getattr(ins, "dialect_origin", None) or "detected",
        }
        # Identify-and-advise (ADR source-dialect.md): the preamble's detected
        # SHAPE ("keyvalue" / "keyvalue_cells" / "lines") so the client's
        # "keep the metadata" answer can pin the right parsing mode instead of
        # hardcoding one. Additive — absent when there is no preamble.
        hint = getattr(ins, "preamble_hint", None)
        if hint is not None:
            out[ins.name]["preamble_hint"] = hint
    return json.dumps(out, separators=(",", ":"))


# How many example values per column travel to the client, and how long each
# one may be. The wizard shows at most three per column; a 200-character cell
# (a JSON blob, a pasted note) is not an example anyone reads, and the whole set
# rides a response HEADER, which has to stay small.
_SAMPLE_VALUES_PER_COLUMN = 3
_SAMPLE_VALUE_MAX_CHARS = 60
# Hard ceiling on the serialized samples header. Past it the header is dropped
# entirely (the client falls back to its own client-side preview) rather than
# truncated into something half-true.
_SAMPLES_HEADER_BUDGET = 6000


# Persisted source files that HAVE columns to sample. The source directory also
# keeps the original ``.xlsx`` a design was converted from and, for a document
# dataset, the ``.pdf`` / ``.xml`` — none of which the tabular inspector reads.
_SAMPLEABLE_SUFFIXES = (".csv", ".tsv", ".txt", ".dat", ".asc", ".json", ".geojson")


def _column_samples(inspections: list) -> dict[str, dict[str, list[str]]]:
    """``{source_name: {column: [up to 3 real values]}}`` from an inspection set.

    The values are the inspector's own ``sample_values`` — the first non-empty
    cells of that column, in file order. Deliberately NOT assembled into rows:
    each column's examples are taken independently, so presenting them as a table
    of rows would show a record that does not exist in anyone's file.
    """
    out: dict[str, dict[str, list[str]]] = {}
    for ins in inspections:
        cols: dict[str, list[str]] = {}
        for col in getattr(ins, "columns", []) or []:
            values = [
                v if len(v) <= _SAMPLE_VALUE_MAX_CHARS else v[:_SAMPLE_VALUE_MAX_CHARS] + "…"
                for v in (getattr(col, "sample_values", []) or [])[:_SAMPLE_VALUES_PER_COLUMN]
            ]
            cols[col.name] = values
        if cols:
            out[ins.name] = cols
    return out


def _read_source_preamble_origins(path: Path, dialect: SourceDialect, *, log_tag: str) -> list:
    """Read ``path``'s first ``dialect.skip_rows`` lines and return their
    :class:`~asterism_step0.dialect.PreambleOrigin` provenance (:func:`read_preamble_origins`).

    The single place both :func:`_preamble_column_origins` (the post-attach
    "which column came from where" answer) and :func:`_preamble_header_json`
    (the pre-attach /api/inspect answer) read a file's preamble lines and hand
    them to ``read_preamble_origins`` — so the file-open, decode-error, and
    "no preamble to read" handling exist in exactly one place. Best-effort: an
    unreadable file logs (tagged ``log_tag`` so the two callers' log lines stay
    distinguishable) and answers ``[]`` rather than raising.
    """
    if dialect.preamble == "drop" or dialect.skip_rows <= 0:
        return []
    from asterism_step0.dialect import _skip_bom, read_preamble_origins

    try:
        with path.open(encoding=dialect.encoding, newline="") as fh:
            _skip_bom(fh)  # 読む段（iter_rows）と同じ: 先頭の BOM は前置きの名前に入れない
            preamble_lines: list[str] = []
            for _ in range(dialect.skip_rows):
                line = fh.readline()
                if not line:
                    break
                preamble_lines.append(line)
    except OSError:
        logger.warning("%s: %s could not be read", log_tag, path.name)
        return []
    return read_preamble_origins(preamble_lines, dialect.preamble, delimiter=dialect.delimiter)


def _preamble_column_origins(
    path: Path, dialect: SourceDialect, resolved_columns: list[str]
) -> dict[str, dict[str, object]]:
    """Where each BROADCAST preamble column of ``path`` came from.

    A column produced by ``preamble: lines``/``keyvalue``/``keyvalue_cells`` was
    never written by the person who made the file — the meaning screen must not
    present an ``asterism``-invented name (``preamble_1``) as if it were the
    file's own column name. ``resolved_columns`` is the FULL, already-resolved
    column name list for this one source, in the order :func:`iter_rows`
    produces it (body columns first, then the broadcast meta columns) — the same
    list the caller already has from the inspection, so the meta tail can be
    sliced off and run back through :func:`resolve_header` to reproduce the
    EXACT collision-suffixed names (``_2``/``_3``) the broadcast used, rather
    than guessing at them.

    Best-effort by contract (mirrors the endpoint): an unreadable file, or a
    column count that does not line up with what :func:`read_preamble_origins`
    reports, answers ``{}`` rather than mislabeling a column or raising.
    """
    origins = _read_source_preamble_origins(path, dialect, log_tag="source origins")
    if not origins:
        return {}
    from asterism_step0.dialect import resolve_header

    n_body = len(resolved_columns) - len(origins)
    if n_body < 0:
        # The inspection's column count does not match what read_preamble_origins
        # would broadcast — resolve_header could not reproduce the right names,
        # so refuse rather than risk pointing an origin at the wrong column.
        logger.warning(
            "source origins: %s column count does not match the preamble broadcast", path.name
        )
        return {}
    body_names = resolved_columns[:n_body]
    resolved_meta = resolve_header(body_names, [o.name for o in origins])
    return {
        name: {"source": path.name, "line": o.line, "text": o.text, "named": o.named}
        for name, o in zip(resolved_meta, origins, strict=True)
    }


def _samples_header_json(inspections: list) -> str:
    """Compact JSON for the ``X-Asterism-Samples`` response header of /api/inspect.

    Why it exists: ``.xlsx`` and ``.json`` cannot be parsed in the browser, so the
    "read check" screen showed a bare filename card for the persona's MAIN file
    format — nothing to confirm, and the column examples on the meaning screen
    stayed empty for the whole run (KZ-A-08). The server has already read those
    files; this hands back what it saw. Over budget → ``{}`` (the client keeps its
    own preview): a partial answer here would silently hide columns.
    """
    payload = json.dumps(_column_samples(inspections), separators=(",", ":"))
    return payload if len(payload) <= _SAMPLES_HEADER_BUDGET else "{}"


def _iri_bases_header_json(inspections: list) -> str:
    """Compact JSON for the ``X-Asterism-Iri-Bases`` header of /api/inspect.

    ``{source: {column: base}}`` for columns whose every cell is an absolute IRI
    with a shared base — the "match the ID to this data's IRI" question on the
    first-design screen. Columns without a base are left out. Over budget → ``{}``.
    """
    out: dict[str, dict[str, str]] = {}
    for ins in inspections:
        cols = {
            col.name: base
            for col in getattr(ins, "columns", [])
            if (base := getattr(col, "iri_base", None))
        }
        if cols:
            out[ins.name] = cols
    payload = json.dumps(out, separators=(",", ":"))
    return payload if len(payload) <= _SAMPLES_HEADER_BUDGET else "{}"


def _preamble_header_json(inspections: list, paths: list[Path]) -> str:
    """Compact JSON for the ``X-Asterism-Preamble`` response header of /api/inspect.

    The "read check" screen (S2) is where a preamble line first becomes visible
    to a human — and the only moment before ``preamble_1`` gets baked into the
    design, the IRI, and the published item name. Answering "what would each
    dropped-preamble line become if I choose to record it" here means the
    screen can offer that choice instead of the machine-invented name silently
    winning.

    ``{source name: [{name, line, text, named}, …]}`` — only for sources where
    the inspector detected a still-dropped preamble (``ins.preamble_hint`` is
    set: ADR source-dialect.md's identify-and-advise). The mode used is that
    SAME hint — the shape the "record it" answer would actually pin — not the
    dialect the file was just read with (which is still ``preamble: drop``).
    ``named`` mirrors :func:`_preamble_column_origins`: True only when the file
    itself wrote that name (a ``key:``/``key=`` label), False for an invented
    ``preamble_N``. Reuses :func:`_read_source_preamble_origins` — the same
    file-read + :func:`~asterism_step0.dialect.read_preamble_origins` call the
    post-attach ``origins`` answer uses — so the rule is written once.

    Best-effort per source (an unreadable file just has no key, matching
    ``_preamble_column_origins``). Over budget → ``{}`` (mirrors
    ``X-Asterism-Samples``): the wizard falls back to no per-line naming rather
    than the response failing to send.
    """
    import dataclasses

    paths_by_name = {p.name: p for p in paths}
    out: dict[str, list[dict[str, object]]] = {}
    for ins in inspections:
        hint = getattr(ins, "preamble_hint", None)
        dialect = getattr(ins, "dialect", None)
        if hint is None or dialect is None:
            continue
        path = paths_by_name.get(ins.name)
        if path is None:
            continue
        hinted_dialect = dataclasses.replace(dialect, preamble=hint)
        try:
            origins = _read_source_preamble_origins(
                path, hinted_dialect, log_tag="inspect preamble"
            )
        except Exception:
            logger.warning("inspect preamble: %s could not be attributed", path.name)
            continue
        if not origins:
            continue
        out[ins.name] = [
            {"name": o.name, "line": o.line, "text": o.text, "named": o.named} for o in origins
        ]
    payload = json.dumps(out, separators=(",", ":"))
    return payload if len(payload) <= _SAMPLES_HEADER_BUDGET else "{}"


def _parse_source_homes(raw: str) -> dict[str, dict]:
    """``source_homes`` form field → ``{dropped name: home}``. Malformed → 400."""
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise HTTPException(400, "source_homes must be JSON") from exc
    if not isinstance(data, dict):
        raise HTTPException(400, "source_homes must be a JSON object")
    out: dict[str, dict] = {}
    for name, home in data.items():
        if not isinstance(home, dict) or not isinstance(home.get("server"), str):
            raise HTTPException(400, f"source_homes[{name!r}] must be {{server, id, name}}")
        out[Path(str(name)).name] = {
            k: v for k, v in home.items() if k in ("server", "id", "name") and isinstance(v, str)
        }
    return out


def _origin_duplicates(registry_root: Path, origins: list[dict]) -> list[dict]:
    """Datasets that already hold one of these originals (by content hash, not by
    name — ADR source-switch §6). Reads every meta.json once; ``source_origins`` is
    small and the registry is a laptop's."""
    wanted = {
        o["sha256"]: o.get("name")
        for o in origins
        if isinstance(o, dict) and isinstance(o.get("sha256"), str)
    }
    if not wanted:
        return []
    hits: list[dict] = []
    for meta in registry.list_datasets(registry_root):
        for o in meta.get("source_origins") or []:
            if isinstance(o, dict) and o.get("sha256") in wanted:
                hits.append(
                    {
                        "name": wanted[o["sha256"]],
                        "sha256": o["sha256"],
                        "dataset_id": meta.get("id"),
                        "dataset_name": meta.get("name") or meta.get("id"),
                        "source_name": o.get("name"),
                    }
                )
    return hits


def _staging_meta(sdir: Path) -> dict:
    """The staging record's ``meta.json`` (``{}`` when unreadable)."""
    try:
        data = json.loads((sdir / "meta.json").read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_staging_meta(sdir: Path, meta: dict) -> None:
    (sdir / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _reshape_dialect_for(path: Path) -> SourceDialect | None:
    """R15: the dialect a reshape source must be READ through — sniffed once
    with :func:`asterism_step0.dialect.detect_dialect` (the same detector
    ``/api/inspect`` uses), then translated into ingest's twin dataclass
    (same six fields, different module — design and engine communicate via
    data, not imports, same boundary as the IR compiler). ``None`` for an
    already-default dialect, matching :func:`reshape.detect`/``propose``'s own
    "no dialect means plain UTF-8 comma CSV" convention.
    """
    from asterism.dialect import SourceDialect
    from asterism_step0.dialect import detect_dialect, is_default

    detected = detect_dialect(path)
    if is_default(detected):
        return None
    return SourceDialect(
        encoding=detected.encoding,
        delimiter=detected.delimiter,
        collapse=detected.collapse,
        skip_rows=detected.skip_rows,
        preamble=detected.preamble,
        preamble_names=detected.preamble_names,
    )


def _compute_reshape_detections(paths: list[Path]) -> dict[str, list[dict]]:
    """R4: :func:`reshape.detect` per tabular source — best-effort (an
    unreadable/binary source is silently skipped, matching detect's own
    G7 "no evidence → no candidate"). Non-tabular sources (.xlsx originals,
    .json, documents) are not reshape inputs and are skipped outright.

    R15: reads through the source's own detected dialect (CP932/tab-separated/
    preamble raw would otherwise be read as plain UTF-8 comma and produce
    nonsense or no detections at all).
    """
    out: dict[str, list[dict]] = {}
    for p in paths:
        if p.suffix.lower() not in _APPENDABLE_TABULAR:
            continue
        try:
            dialect = _reshape_dialect_for(p)
            dets = reshape.detect(p, dialect=dialect)
        except (OSError, UnicodeDecodeError, csv.Error):
            continue
        if dets:
            out[p.name] = dets
    return out


def _compute_reshape_proposal(sdir: Path, sources: list[str]) -> tuple[dict[str, list[dict]], dict]:
    """R4/R5: detections + the default judged spec for a staged source set —
    pure and synchronous, and potentially SLOW (a 155MB production CSV takes
    ~40s), so every caller runs this through ``asyncio.to_thread`` and caches
    the result rather than calling it inline."""
    paths = [sdir / name for name in sources]
    detections = _compute_reshape_detections(paths)
    ops: list[dict] = []
    for name in sources:
        dets = detections.get(name)
        if not dets:
            continue
        ops.extend(reshape.propose(sdir / name, dets, dialect=_reshape_dialect_for(sdir / name)))
    return detections, {"version": 1, "ops": ops}


async def _reshape_proposal_for_staging(sdir: Path, meta: dict, sources: list[str]) -> dict:
    """The staging record's reshape detections + default spec (R12's "表の形"
    screen), computed once and cached on ``meta['reshape']['proposal']`` —
    detect()/propose() are deterministic (R4/R5: same input, same output), so a
    cache keyed on the exact source list is always safe, and it is REQUIRED:
    both ``GET /api/staging/{id}/reshape`` and ``/api/inspect`` need this, and
    recomputing it every call would mean running detect() twice per screen.
    """
    reshape_meta = meta.get("reshape") if isinstance(meta.get("reshape"), dict) else {}
    cached = reshape_meta.get("proposal") if isinstance(reshape_meta, dict) else None
    if isinstance(cached, dict) and cached.get("sources") == sources:
        return cached
    detections, spec = await asyncio.to_thread(_compute_reshape_proposal, sdir, sources)
    proposal = {"sources": sources, "detections": detections, "spec": spec}
    reshape_meta = dict(reshape_meta) if isinstance(reshape_meta, dict) else {}
    reshape_meta["proposal"] = proposal
    meta["reshape"] = reshape_meta
    _write_staging_meta(sdir, meta)
    return proposal


def _parse_column_meanings(raw: str) -> list[dict[str, Any]]:
    """Parse the wizard's settled column meanings (a JSON form field on a design job).

    ``[{source, column, label?, unit?}]`` — the input layer of ADR
    meaning-before-identity: what each column MEANS, decided before this design
    existed and therefore keyed by the file and the header rather than by a
    predicate. Empty / blank → ``[]`` (byte-identical to a job that carries none).
    An entry with no source or no column cannot be filed against anything, so it
    is a readable 422 rather than a meaning that silently lands nowhere.
    """
    raw = (raw or "").strip()
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, f"column_meanings is not valid JSON: {exc}") from exc
    return _settled_column_meanings(parsed)


def _settled_column_meanings(parsed: object) -> list[dict[str, Any]]:
    """The checks behind :func:`_parse_column_meanings`, on an already-decoded value.

    ``/api/materialize`` carries the same list in its JSON body (it files the
    meanings against the dataset it mints), so the shape is checked in one place.
    """
    if not isinstance(parsed, list):
        raise HTTPException(422, "column_meanings must be a JSON array")
    out: list[dict[str, Any]] = []
    for entry in parsed:
        if not isinstance(entry, dict):
            raise HTTPException(422, "each column meaning must be a JSON object")
        source = str(entry.get("source") or "").strip()
        column = str(entry.get("column") or "").strip()
        if not source or not column:
            raise HTTPException(422, "each column meaning needs a source and a column")
        row: dict[str, Any] = {"source": source, "column": column}
        for field_name in ("label", "unit"):
            text = str(entry.get(field_name) or "").strip()
            if text:
                row[field_name] = text
        # 上位構造 ADR §2.5.3: 人が受けた当てはめ。形が違えば 422（黙って落とさない）。
        fit = entry.get("fit")
        if fit is not None:
            try:
                row["fit"] = ColumnFit.model_validate(fit).model_dump()
            except ValueError as exc:
                raise HTTPException(
                    422,
                    "fit must be {term, kind: shared|standard|dataset, "
                    "matched_by: label|alias|column}",
                ) from exc
        out.append(row)
    return out


def _parse_design_column_decisions(raw: str) -> list[dict[str, str]]:
    """Parse the wizard's pre-design column decisions (a JSON form field).

    ``[{source, column, action}]``. Only ``exclude`` is accepted here: before a
    design exists there is no map to attach an ``include`` or an ``own`` to, and
    the default is that every column is taken in — so the only thing a person
    can say at that point is which columns they do NOT want. The post-design
    vocabulary (all three actions) stays on
    ``POST /api/datasets/{id}/column-decisions``.
    """
    raw = (raw or "").strip()
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, f"column_decisions is not valid JSON: {exc}") from exc
    return _settled_design_column_decisions(parsed)


def _settled_design_column_decisions(parsed: object) -> list[dict[str, str]]:
    """The checks behind :func:`_parse_design_column_decisions`, on a decoded value
    (shared with ``/api/materialize``, same reason as :func:`_settled_column_meanings`)."""
    if not isinstance(parsed, list):
        raise HTTPException(422, "column_decisions must be a JSON array")
    out: list[dict[str, str]] = []
    for entry in parsed:
        if not isinstance(entry, dict):
            raise HTTPException(422, "each column decision must be a JSON object")
        source = str(entry.get("source") or "").strip()
        column = str(entry.get("column") or "").strip()
        action = str(entry.get("action") or "").strip()
        if not source or not column:
            raise HTTPException(422, "each column decision needs a source and a column")
        if action != "exclude":
            raise HTTPException(422, "before a design exists the only column decision is 'exclude'")
        out.append({"source": source, "column": column, "action": action})
    return out


def _optional_json_object(raw: str, field: str) -> dict[str, Any] | None:
    """A JSON-object form field that may be absent — ``None`` when it is.

    Absent and empty must stay distinguishable here: an empty ``skeleton`` means
    "write me a design", a present one means "repair THIS design". Collapsing
    the two the way :func:`_parse_dialect_overrides` does (blank → ``{}``) would
    turn a lost form field into a silent rebuild — exactly the loss this field
    exists to stop. Malformed input is a readable 400, never a 500.
    """
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(400, f"{field} is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise HTTPException(400, f"{field} must be a JSON object")
    return parsed


def _parse_dialect_overrides(raw: str) -> dict[str, dict[str, Any]]:
    """Parse + boundary-check the wizard's dialect overrides (a JSON form field).

    ``{source_name: {encoding?, delimiter?, collapse?, skip_rows?}}``. Empty / blank
    → ``{}`` (no override; effective == detected, byte-identical to today). Reuses the
    IR's dialect linter (``mapping_ir._parse_dialects``) with NO declared maps, so only
    the field-level rules run — the same contract the compiled RML annotations enforce:
    a text codec (not a bytes↔bytes codec), a single-char delimiter or ``whitespace``,
    a boolean ``collapse``, a non-negative ``skip_rows``, no unknown keys. An invalid
    value is a readable 422 (never a 500 / a silently bad §9 annotation).

    Returns ``{source_name: {field: lint-checked value}}`` carrying ONLY the fields the
    person actually wrote — never a whole ``SourceDialect``. A ``SourceDialect`` cannot
    say "not specified": every absent field silently reads back as its class default,
    and the caller merges the override OVER detection, so an override that corrected
    only the delimiter used to reset a detected ``cp932`` to ``utf-8-sig`` and the
    design pinned a reading the file cannot be read with (live 2026-08-26: an XRD
    export whose only non-ASCII bytes are the two header cells 2θ / 強度 — detection
    got it right at every stage and the pin threw it away). Field-level merging is
    :func:`design_loop.merge_dialect_overrides`.
    """
    raw = (raw or "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, f"dialects is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise HTTPException(422, "dialects must be a JSON object {source: {fields}}")
    from asterism_step0.mapping_ir import _DIALECT_KEYS, _parse_dialects

    issues: list[str] = []
    dialects = _parse_dialects(parsed, [], issues)  # no maps → field-only lint
    if issues:
        raise HTTPException(422, "; ".join(issues))
    # Keep the linted VALUE (coerced / normalized by the linter) but only for the keys
    # the request actually carried — the rest stays "not specified" for the merge.
    out: dict[str, dict[str, Any]] = {}
    for name, fields in parsed.items():
        linted = dialects.get(str(name))
        if linted is None or not isinstance(fields, dict):
            continue
        out[str(name)] = {k: getattr(linted, k) for k in _DIALECT_KEYS if k in fields}
    return out


def _effective_dialects(
    paths: list[Path], overrides: Mapping[str, Mapping[str, Any]] | None
) -> dict[str, Any]:
    """The read rules in force for these uploads: detection with the human's
    corrections laid over it field by field — the same map
    :func:`design_loop.run_design_loop` builds, so the skeleton stage reads every
    source exactly the way the generation stage will. Blocking I/O (it reads each
    file): call it off the event loop."""
    return design_loop.merge_dialect_overrides(
        design_loop._detect_source_dialects(list(paths)), overrides
    )


async def _pending_drop_sweeper(
    client: OxigraphClient, stop: asyncio.Event, *, interval: float = 10.0
) -> None:
    """Background task (part5): drop superseded / deleted version graphs.

    Re-ingest streams a new version and promote swaps the live pointer, leaving the
    old version superseded; delete enqueues the data graph. This sweeper drops those
    enqueued graphs OFF the request path, so replace / delete never block on a large
    DROP. The first iteration runs immediately (recovering orphans left by a crash
    mid-drop), then every ``interval`` seconds until shutdown.
    """
    while not stop.is_set():
        try:
            dropped = await substrate.sweep_pending_drops(client, limit=20)
            if dropped:
                logger.info("swept %d superseded/deleted graph(s)", len(dropped))
        except Exception:  # never let a sweep error kill the loop
            logger.exception("pending-drop sweep failed (continuing)")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=interval)


# ----------------------------------------------------------------------------
# Incremental append core (ADR incremental-ingest.md) — shared by the /append
# endpoint and the per-dataset append watcher
# ----------------------------------------------------------------------------


# Local names of the source-dialect annotations the IR compiler pins on
# rml:logicalSource (ADR source-dialect.md; namespace = substrate.ASTERISM_NS).
# Emitted ONLY for a non-default dialect, so their mere presence marks the source.
_DIALECT_NOTE = re.compile(r"source(Encoding|Delimiter|Collapse|SkipRows)\b")


class _DialectReadError(Exception):
    """The mapping carries dialect annotations but they could not be read.

    Fail-closed signal: a dialected batch cannot be accumulated without its
    pinned header offset, so the caller refuses the append (snapshot re-ingest
    still works). Practically unreachable for a PROMOTED dataset (its annotations
    were already vetted at ingest), but the append path stays defensive.
    """


def _dialected_sources(rml_ttl: str) -> dict[str, SourceDialect]:
    """``{source basename: SourceDialect}`` for every ``rml:logicalSource`` that
    carries pinned dialect annotations (``ast:sourceEncoding`` / …).

    Fast path: a mapping with no annotation local-names anywhere has no dialected
    source (only non-default dialects are ever emitted) — the pre-dialect fleet
    short-circuits here without touching rdflib or the (parallel-shipped)
    ``asterism.dialect`` module. When annotations ARE present but unreadable
    (module absent / unparseable Turtle / out-of-contract value) the read fails
    closed with :class:`_DialectReadError` — the append is refused rather than
    accumulate a dialected batch with an unknown offset.
    """
    if not _DIALECT_NOTE.search(rml_ttl):
        return {}
    try:
        import rdflib
        from asterism.dialect import dialects_from_mapping

        graph = rdflib.Graph()
        graph.parse(data=substrate.substitute_run_id(rml_ttl), format="turtle")
        return {Path(name).name: dialect for name, dialect in dialects_from_mapping(graph).items()}
    except Exception as exc:
        logger.exception("could not read source-dialect annotations (failing closed)")
        raise _DialectReadError(str(exc)) from exc


def _dialect_standin_bytes(raw: bytes, dialect: SourceDialect) -> bytes:
    """A header-only stand-in for a dialected source the batch does not cover:
    the persisted file's preamble+header (its first ``skip_rows + 1`` physical
    lines) in the NATIVE dialect, which :func:`normalize_dialect_sources` reads
    to a header with 0 data rows (so this source contributes 0 new triples). The
    complement of :func:`asterism.dialect.strip_preamble_and_header` — the bytes
    that function drops."""
    from asterism.dialect import strip_preamble_and_header

    data = strip_preamble_and_header(raw, dialect)
    return raw[: len(raw) - len(data)]


def _batch_header_columns(content: bytes, dialect: SourceDialect | None) -> set[str]:
    """The header row's column names for a batch's bytes, read the same way
    materialization will (GAL-A-40's content check must see what Morph-KGC sees).

    Falls back to a bare comma / ``utf-8-sig`` read when the source has no pinned
    dialect (today's plain-CSV append path — :data:`asterism.dialect.DEFAULT_DIALECT`
    is exactly that). Any read failure (bad encoding, empty file, …) returns an
    empty set, which the caller treats as "every expected column is missing" — the
    fail-closed direction for a rename decision.
    """
    from asterism.dialect import DEFAULT_DIALECT, dialect_rows

    work = Path(tempfile.mkdtemp(prefix="asterism-append-header-"))
    try:
        tmp = work / "batch"
        tmp.write_bytes(content)
        try:
            row = next(dialect_rows(tmp, dialect or DEFAULT_DIALECT))
        except (StopIteration, UnicodeDecodeError, OSError, ValueError):
            return set()
        return {c for c in row if c}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _expected_columns_for_single_source(mapping_ir_yaml: str, source_name: str) -> set[str] | None:
    """The Mapping IR's referenced columns for the dataset's single ``rml:source``.

    GAL-A-40: before a mismatched batch filename is machine-renamed to the pinned
    source name, this proves the rename is safe by CONTENT — the design's
    referenced columns must all be present in the batch's header — rather than
    trusting the (arbitrary, instrument-chosen) filename alone. Returns ``None``
    when the IR cannot be read; the caller then refuses the rename (fail-closed).
    """
    try:
        from asterism_step0.mapping_ir import parse_mapping_ir, referenced_columns
    except Exception:
        return None
    try:
        ir = parse_mapping_ir(mapping_ir_yaml)
    except Exception:
        return None
    matched = [tm for tm in ir.maps if Path(tm.source).name == source_name]
    cols: set[str] = set()
    for tm in matched or list(ir.maps):
        cols.update(referenced_columns(tm))
    return cols


def _json_sibling_source(name: str, sources: set[str], sdir: Path | None) -> str | None:
    """The rml:source a ``.json`` batch file feeds, if the design reads its tabularized name.

    A Mapping IR design names a JSON-fed source by its table (``judgments.csv``);
    ingest tabularizes ``judgments.json`` into it. Returns that table name when
    ``name`` is a ``.json`` file whose ``.csv`` sibling is one of ``sources`` AND the
    source is JSON-fed: persisted as ``<stem>.json``, or no real ``<stem>.csv`` exists
    (tabularize prefers a real CSV, so a JSON batch onto one would vanish on re-ingest)."""
    if Path(name).suffix.lower() != ".json":
        return None
    table = Path(name).with_suffix(".csv").name
    if table not in sources:
        return None
    if sdir is not None and not (sdir / name).is_file() and (sdir / table).is_file():
        return None
    return table


class AppendError(Exception):
    """An append precondition / materialization failure carrying an HTTP status.

    The endpoint maps it to an ``HTTPException``; the watcher logs it and moves the
    offending drop file aside. Keeping the orchestration in one place means both
    entry points enforce the same gate (promoted-only, rml:source match, …).
    """

    def __init__(self, status: int, detail: str, code: str | None = None) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        #: 機械の呼び手が見分ける印（``dataset.busy``＝別の操作が進んでいる・押し直せば通る）
        self.code = code


#: 追記が、同じデータセットの別の操作（追記どうし・取り下げ・公開）の終わりを待つ長さ（秒）。
#: 画面の押下の待ち（既定 2 秒）より長い: 機械の追記（ファイルの監視）は、断られても人が押し直さない
_APPEND_BUSY_WAIT_S = 30.0


async def _append_batch_to_dataset(
    registry_root: Path,
    client: OxigraphClient,
    dataset_id: str,
    batch: list[tuple[str, bytes]],
    *,
    rebuilder: CrosswalkRebuilder | None = None,
) -> dict[str, object]:
    """同じデータセットを変える操作は同時に 1 つ（ADR §17.13）。錠を取ってから本体へ。"""
    try:
        async with locks_of(client).hold(dataset_id, wait_s=_APPEND_BUSY_WAIT_S):
            return await _append_batch_to_dataset_locked(
                registry_root, client, dataset_id, batch, rebuilder=rebuilder
            )
    except DatasetBusy as exc:
        raise AppendError(409, BUSY_MESSAGE, BUSY_CODE) from exc


async def _append_batch_to_dataset_locked(
    registry_root: Path,
    client: OxigraphClient,
    dataset_id: str,
    batch: list[tuple[str, bytes]],
    *,
    rebuilder: CrosswalkRebuilder | None = None,
) -> dict[str, object]:
    """Append one batch (``[(filename, bytes), …]``) to a dataset's live feed.

    The shared core behind ``POST /api/datasets/{id}/append`` and the append watcher.
    Validates the preconditions (raising :class:`AppendError`), materializes ONLY the
    batch in an isolated dir (so Morph-KGC reads just the new rows), POST-merges it
    into the dataset's live canonical graph, accumulates the batch into the persisted
    source set (A7), and records :func:`registry.mark_appended`. Returns the response
    payload. Trust model unchanged: Morph-KGC + Tier 0 only; a Graph Store POST, never
    a SPARQL UPDATE.

    crosswalk-hub.md ②: if the dataset is a crosswalk participant, the derived hub is
    now stale; ``rebuilder`` (when provided) schedules a DEBOUNCED self-heal so a burst
    of device-feed batches coalesces into one rebuild (the append stays O(new)).
    """
    data = registry.load_dataset(registry_root, dataset_id)
    if data is None:
        raise AppendError(404, f"dataset {dataset_id!r} not found")
    meta = data["meta"]
    rml_ttl = str(data["artifacts"].get("mapping.rml.ttl", "") or "")
    if not rml_ttl.strip():
        raise AppendError(400, "this dataset has no declarative RML mapping to append with")
    if not meta.get("promoted"):
        raise AppendError(
            409,
            "append needs a live canonical graph; ingest then promote the dataset "
            "first (append grows an already-citable feed in place)",
        )
    if meta.get("status") in ("retracted", "deleted"):
        raise AppendError(409, f"dataset is {meta.get('status')}; reinstate it before appending")
    if not batch:
        raise AppendError(400, "append requires at least one batch source file")

    sources = substrate.rml_source_names(rml_ttl)
    # ADR source-dialect.md ("Append", plan B): a dialected source appends by
    # growing its persisted copy in its NATIVE dialect (accumulation strips the
    # repeated preamble+header per batch), so the RML normalizes it exactly once
    # at snapshot re-ingest — no un-pin, no double normalization. The pinned
    # dialect per source drives both accumulation and the multi-source stand-in.
    try:
        dialected = _dialected_sources(rml_ttl)
    except _DialectReadError as exc:
        raise AppendError(
            422,
            "this dataset's source dialect annotations could not be read, so a "
            "batch cannot be safely accumulated — use a snapshot re-ingest "
            "(再取り込み) instead",
        ) from exc
    sdir = registry.source_dir(registry_root, dataset_id)
    # Reshape (ADR source-reshape.md R13): the ledger's spec ALREADY holds only
    # LIVE ops (R14's stale check ran at the last attach/PUT) — a batch whose
    # raw name matches one of them gets derived through it before the normal
    # rml:source check runs, since a reshape RAW source is routinely not an
    # rml:source itself (only its derived tables are).
    reshape_ledger = _load_reshape_ledger(registry_root, dataset_id)
    reshape_spec = reshape_ledger.get("spec") if reshape_ledger else None
    reshape_ops = (reshape_spec.get("ops") if isinstance(reshape_spec, dict) else None) or []
    reshape_batch_counts: dict[str, dict] = {}
    canonical: list[tuple[str, bytes]] = []
    # GAL-A-40: the design-source rename below changes what materialization sees,
    # but the "取り込んだファイル" history must keep showing the file the instrument
    # actually produced — so provenance names are tracked in parallel, one per
    # batch entry, and used for ``mark_appended`` instead of the (possibly renamed)
    # ``canonical`` names.
    provenance_names: list[str] = []
    for name, content in batch:
        # Canonicalize the SAME way the design entrances do, so a batch dropped
        # under the instrument's original (non-ASCII) filename matches the
        # rml:source the design pinned.
        try:
            cname = _sanitize_tabular_name(name)
        except HTTPException as exc:
            raise AppendError(400, _error_text(exc.detail)) from exc
        if cname.lower().endswith(".xlsx"):
            # K6: an .xlsx batch appends as its derived CSV — but only a
            # SINGLE-sheet workbook, whose derived name (<stem>.csv) matches the
            # design-time conversion. A multi-sheet batch is ambiguous (which
            # sheet grows which source?), so it is refused explicitly.
            try:
                derived = await asyncio.to_thread(_expand_xlsx_bytes, cname, content)
            except HTTPException as exc:
                raise AppendError(422, _error_text(exc.detail)) from exc
            if len(derived) > 1:
                raise AppendError(
                    400,
                    "この Excel ファイルには複数のシートがあります。追記するファイルは"
                    "シートを 1 つにするか、CSV に変換してから追加してください",
                )
            cname, content = derived[0]
        provenance_names.append(cname)  # pre-rename: what the instrument actually named it
        reshape_matches = [op for op in reshape_ops if op.get("source") == cname]
        if not reshape_matches and reshape_ops:
            # GAL-A-40 for a reshape RAW source: substrate.rml_source_names(rml_ttl)
            # names the DERIVED tables for a reshape-backed dataset, so a dated
            # instrument export that never matches op.source by exact filename would
            # otherwise fall to the generic single-source check below and be compared
            # against a derived table's schema — a comparison a raw file can never
            # pass. Scoped exactly like that check: only when reshape reads from a
            # single distinct raw name, and only when this batch's own header proves
            # (by content, not by name) every op reading it is still live for it.
            raw_names = {op.get("source") for op in reshape_ops if op.get("source")}
            if len(raw_names) == 1:
                candidate = next(iter(raw_names))
                candidate_ops = [op for op in reshape_ops if op.get("source") == candidate]
                if not await asyncio.to_thread(
                    _reshape_batch_op_staleness, candidate_ops, content
                ):
                    cname = candidate
                    reshape_matches = candidate_ops
        if reshape_matches:
            # R14 per batch: a name match (by original OR GAL-A-40-resolved name) is
            # not yet a shape match — reject rather than silently apply an op whose
            # referenced columns are missing from this batch (explode/flatten would
            # otherwise degrade to zero derived rows with no error, see above).
            stale = await asyncio.to_thread(_reshape_batch_op_staleness, reshape_matches, content)
            if stale:
                raise AppendError(422, "reshape.op_stale: " + "; ".join(stale))
            try:
                derived_entries, batch_counts = await asyncio.to_thread(
                    _reshape_apply_batch, reshape_spec, cname, content
                )
            except _RESHAPE_APPLY_ERRORS as exc:
                raise AppendError(422, f"reshape.conservation: {exc}") from exc
            for table_name, table_bytes in derived_entries:
                persisted = sdir / table_name if sdir else None
                if (
                    persisted is not None
                    and persisted.is_file()
                    and _reshape_csv_header(persisted.read_bytes())
                    != _reshape_csv_header(table_bytes)
                ):
                    raise AppendError(
                        422,
                        f"reshape.schema_changed: {table_name} の列が台帳の派生表と"
                        "食い違います(設計が変わった可能性があります。表の形を"
                        "見直してください)",
                    )
                canonical.append((table_name, table_bytes))
            reshape_batch_counts.update(batch_counts)
            canonical.append((cname, content))  # A7: raw is always accumulated too
            continue
        if sources and cname not in sources and _json_sibling_source(cname, sources, sdir) is None:
            # GAL-A-40: an instrument names each export differently (dates,
            # run numbers, …) — S9 promises "the same device's files, as-is",
            # so a single-source design machine-resolves the name instead of
            # rejecting it. The safety check moves from the NAME to the
            # CONTENT: the batch's header must carry every column the design
            # reads before it is accepted under the pinned source name. A
            # multi-source design stays name-matched (ambiguous which source a
            # lone file continues) — unchanged from today.
            if len(sources) == 1:
                target = next(iter(sources))
                expected_cols = _expected_columns_for_single_source(
                    str(data["artifacts"].get("mapping.yaml") or ""), target
                )
                if expected_cols is not None:
                    header_cols = await asyncio.to_thread(
                        _batch_header_columns, content, dialected.get(target)
                    )
                    missing = sorted(expected_cols - header_cols)
                    if not missing:
                        cname = target
                    else:
                        raise AppendError(
                            400,
                            "このファイルは最初のファイルと列が違います"
                            f"(見つからない列: {'、'.join(missing)})",
                        )
            if cname not in sources:
                raise AppendError(
                    400,
                    f"batch file {cname!r} does not match any rml:source in the mapping "
                    f"(expected one of {sorted(sources)})",
                )
        canonical.append((cname, content))
    batch = canonical
    # R18: "群に入らない行の割合" — computed on THIS BATCH's own rows (never the
    # whole feed), pivot ops only. An advisory, never a silent group: a batch
    # that starts drifting away from the judged groups says so instead of just
    # quietly padding the raw/wide table nobody reads.
    reshape_advisories: list[str] = []
    reshape_ops_by_index = dict(enumerate(reshape_ops))
    for idx_str, counts in reshape_batch_counts.items():
        op = reshape_ops_by_index.get(int(idx_str))
        if not op or op.get("kind") != "pivot":
            continue
        source_rows = counts.get("source_rows") or 0
        unmatched = counts.get("rows_unmatched") or 0
        if source_rows > 0 and unmatched / source_rows > _RESHAPE_UNMATCHED_GROWTH_THRESHOLD:
            reshape_advisories.append(
                f"reshape.unmatched_growth: {op.get('source')} の新着行 "
                f"{unmatched}/{source_rows} 件が判断表の群に入りませんでした"
                "(表の形を見直す価値があります)"
            )

    dataset_key = substrate.canonical_graph_iri(dataset_id)
    # The live (citable) graph to grow: the version graph liveGraph points at, or the
    # key graph for a dataset promoted before part5's versioned graphs.
    live_graph = await substrate.live_graph_of(client, dataset_key) or dataset_key

    # Idempotency (ADR incremental-ingest §3 / A3): identify the batch by its content
    # fingerprint. A re-delivered batch — a retry after the server applied it but the
    # client timed out reading the 200 — is recognised here and short-circuited, so it
    # is NOT re-accumulated into the persisted source (a later snapshot re-ingest would
    # otherwise re-materialize duplicate rows) and its counters/seq are not bumped
    # again. The graph itself is already dedupe-safe via deterministic IRIs (including
    # the provenance activity, pinned below to a content-derived run-id).
    batch_id = substrate.batch_fingerprint(batch)
    prior = registry.find_append_by_batch_id(registry_root, dataset_id, batch_id)
    if prior is not None:
        return {
            "dataset_id": dataset_id,
            "live_graph": live_graph,
            "triples_in_batch": int(prior.get("triples_in_batch", 0)),
            "append_seq": int(prior.get("seq", 0)),
            "crosswalk_stale": False,
            "dataset": meta,
            "idempotent_replay": True,
            "advisories": [],
        }

    work = Path(tempfile.mkdtemp(prefix="asterism-append-"))
    try:
        # Names of the rml:sources this batch covers; a JSON batch covers the
        # table name the design reads it under (judgments.json -> judgments.csv).
        provided = {_json_sibling_source(n, sources, sdir) or n for n, _ in batch}
        for name, content in batch:
            (work / name).write_bytes(content)
        # For a multi-source RML, give any source the batch does NOT cover a
        # header-only stand-in (0 new rows) so Morph-KGC can still materialize the
        # batch without re-reading the full prior source. Best-effort: a persisted
        # tabular source; otherwise Morph-KGC fails loudly (422 below). A DIALECTED
        # stand-in keeps its native preamble+header (its first skip_rows+1 physical
        # lines) so normalize_dialect_sources reads it to a header-only CSV; a clean
        # CSV stand-in is just its header row.
        for src in sources - provided:
            if sdir and src.lower().endswith(".csv"):
                json_sibling = sdir / (Path(src).stem + ".json")
                if json_sibling.is_file():
                    # A JSON-fed source (the design reads its tabularized name):
                    # an empty array reads as 0 rows. Placed under the JSON name;
                    # tabularize runs inside the materialize step.
                    (work / json_sibling.name).write_bytes(b"[]")
                    continue
            persisted = sdir / src if sdir else None
            if persisted is None or not persisted.is_file():
                continue
            src_dialect = dialected.get(src)
            if src_dialect is not None:
                (work / src).write_bytes(
                    _dialect_standin_bytes(persisted.read_bytes(), src_dialect)
                )
            elif persisted.suffix.lower() == ".csv":
                with persisted.open("rb") as fh:
                    (work / src).write_bytes(fh.readline())
            elif persisted.suffix.lower() == ".json":
                # A JSON source the batch does not cover reads as 0 rows
                # (prune_empty_sources drops an empty array).
                (work / src).write_bytes(b"[]")
        try:
            # Pin the {__run_id__} provenance activity to a content-derived run-id so a
            # retried batch re-mints the SAME activity IRI (dedupe) instead of orphaning
            # the prior attempt's activity/provenance subtree in the live graph.
            result = await substrate.run_append_ingest(
                rml_ttl,
                work,
                client,
                live_graph,
                run_id=substrate.run_id_for_batch(batch_id),
            )
        except substrate.RmlValidationError as exc:  # malformed design vs real data
            raise AppendError(422, "; ".join(exc.issues)) from exc
        except RuntimeError as exc:  # morph-kgc missing / materialization failed
            raise AppendError(422, str(exc)) from exc
    finally:
        shutil.rmtree(work, ignore_errors=True)

    # Accumulate the batch into the persisted source set (additive, A7) — once. The
    # succeeded-then-retry case is already short-circuited above; this guards the
    # narrower case where a FAILED attempt got as far as accumulating the source before
    # erroring, so a retry does not append the same rows twice.
    if sdir is not None:
        await asyncio.to_thread(_accumulate_batch_sources, sdir, batch, batch_id, dialected)
    all_files = [p.name for p in registry.list_source_files(registry_root, dataset_id)]

    triples_in_batch = int(result["triples_in_batch"])
    append_seq = registry.next_append_seq(registry_root, dataset_id)
    new_meta = registry.mark_appended(
        registry_root,
        dataset_id,
        batch_files=provenance_names,
        source_files=all_files,
        triples_in_batch=triples_in_batch,
        appended_at=datetime.now(UTC).isoformat(),
        append_seq=append_seq,
        batch_id=batch_id,
    )
    # Re-check the shapes on the grown graph (ADR data-shape-checks.md): a feed
    # that starts clean can drift — a batch whose key is formatted differently
    # lands as dangling links, and the previous round's findings would otherwise
    # keep saying "all clear". Recomputed (not merged) so a fixed batch clears
    # stale advice. Advisory and best-effort: never fails an append.
    await _record_shape_findings(registry_root, client, dataset_id, live_graph, rml_ttl)
    # crosswalk-hub.md ②: the hub is a derived projection over the canonical scope;
    # this append may have introduced new shared values. Mark stale ONLY if the
    # dataset participates, and schedule a debounced rebuild (self-healing).
    crosswalk_stale = _crosswalk_participates(registry_root, dataset_id)
    if crosswalk_stale and rebuilder is not None:
        rebuilder.schedule(dataset_id)
    return {
        "dataset_id": dataset_id,
        "live_graph": live_graph,
        "triples_in_batch": triples_in_batch,
        "append_seq": append_seq,
        "crosswalk_stale": crosswalk_stale,
        "dataset": new_meta,
        "idempotent_replay": False,
        "advisories": reshape_advisories,
    }


async def _append_document_to_dataset(
    registry_root: Path,
    client: OxigraphClient,
    dataset_id: str,
    upload: UploadFile,
    *,
    docling_url: str | None = None,
) -> dict[str, object]:
    """同じデータセットを変える操作は同時に 1 つ（ADR §17.13）。錠を取ってから本体へ。"""
    try:
        async with locks_of(client).hold(dataset_id, wait_s=_APPEND_BUSY_WAIT_S):
            return await _append_document_to_dataset_locked(
                registry_root, client, dataset_id, upload, docling_url=docling_url
            )
    except DatasetBusy as exc:
        raise AppendError(409, BUSY_MESSAGE, BUSY_CODE) from exc


async def _append_document_to_dataset_locked(
    registry_root: Path,
    client: OxigraphClient,
    dataset_id: str,
    upload: UploadFile,
    *,
    docling_url: str | None = None,
) -> dict[str, object]:
    """Append ONE document to an existing, promoted document dataset's live graph.

    The document analogue of :func:`_append_batch_to_dataset`. A document dataset has
    no RML — it uses the closed, deterministic structurer — so this structures just the
    new doc and POST-merges its triples into the dataset's live canonical graph. Each
    document is namespaced by its filename (its ``paper_iri``), so documents accumulate
    without collision and re-appending a file dedupes by deterministic IRIs (set
    semantics). This lets a "定例ミーティング"-style dataset grow document by document,
    with ``search_text`` / ``quote_with_citation`` spanning every document added. Trust
    model unchanged: no generated code (Tier 0 structurer), a Graph Store POST not a
    SPARQL UPDATE.
    """
    data = registry.load_dataset(registry_root, dataset_id)
    if data is None:
        raise AppendError(404, f"dataset {dataset_id!r} not found")
    meta = data["meta"]
    if str((meta or {}).get("source_kind") or "csv") != "xml":
        raise AppendError(
            400, "this dataset is not a document dataset (create one via POST /api/documents)"
        )
    if not meta.get("promoted"):
        raise AppendError(
            409,
            "append needs a live canonical graph; ingest then promote the first "
            "document before adding more (append grows an already-citable feed)",
        )
    if meta.get("status") in ("retracted", "deleted"):
        raise AppendError(409, f"dataset is {meta.get('status')}; reinstate it before appending")
    if upload.filename is None:
        raise AppendError(400, "missing filename")
    if Path(upload.filename).suffix.lower() not in _DOCUMENT_SOURCE_SUFFIXES:
        raise AppendError(400, "a document must be a JATS .xml, a Word .docx, or a .pdf file")
    # Accept any human filename — a document is not RML-referenced (slugify, don't reject).
    name = _sanitize_document_name(upload.filename)

    sdir = registry.source_dir(registry_root, dataset_id)
    if sdir is None:
        raise AppendError(404, f"dataset {dataset_id!r} not found")
    # Persist the new document into the source set ADDITIVELY (no reset — unlike the
    # design-time _persist_source_uploads) and drop the per-doc conversion sidecar so
    # provenance survives a later snapshot re-ingest (A7). Word converts via pandoc; a
    # PDF persists RAW and converts via the Docling sidecar (the JATS is held in memory,
    # the raw .pdf is the recorded source so a re-ingest re-runs the pinned converter).
    conversion: dict | None = None
    if name.lower().endswith(".docx"):
        xml_name, conversion = await _persist_converted_docx(upload, sdir, name)
        xml_text = await asyncio.to_thread((sdir / xml_name).read_text, "utf-8")
    elif name.lower().endswith(".pdf"):
        data = await _read_upload_bounded(upload, documents._MAX_PDF_BYTES)
        await asyncio.to_thread(sdir.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread((sdir / name).write_bytes, data)  # raw .pdf = the source
        try:
            xml_text, converter = await asyncio.to_thread(
                documents.convert_pdf_to_jats, data, sidecar_url=docling_url
            )
        except documents.ConversionError as exc:
            raise AppendError(422, str(exc)) from exc
        conversion = {"converter": converter, "sourceFormat": "pdf", "original": name}
        await asyncio.to_thread(
            (sdir / f"{name}.conversion").write_text,
            json.dumps(conversion, ensure_ascii=False),
            "utf-8",
        )
        await asyncio.to_thread((sdir / f"{name}.jats").write_text, xml_text, "utf-8")
        xml_name = name
    else:
        await _save_upload(upload, sdir / name)
        xml_name = name
        xml_text = await asyncio.to_thread((sdir / name).read_text, "utf-8")
    doc_id = documents.derive_doc_id(xml_text, fallback=Path(xml_name).stem)
    paper_iri = f"{_DOCUMENT_RESOURCE_BASE}/{dataset_id}/{doc_id}"

    dataset_key = substrate.canonical_graph_iri(dataset_id)
    live_graph = await substrate.live_graph_of(client, dataset_key) or dataset_key

    work = Path(tempfile.mkdtemp(prefix="asterism-doc-append-"))
    try:
        nt = await asyncio.to_thread(
            documents.document_to_nt_file,
            xml_text,
            paper_iri=paper_iri,
            work_dir=str(work),
            conversion=conversion,
        )
        triples = await substrate.stream_nt_file_marked(nt, client, live_graph)
    finally:
        shutil.rmtree(work, ignore_errors=True)

    all_files = [p.name for p in registry.list_source_files(registry_root, dataset_id)]
    append_seq = registry.next_append_seq(registry_root, dataset_id)
    # The document's content fingerprint as the append idempotency key (parallel to the
    # CSV/RML path). A document dataset is already graph-idempotent (paper_iri is
    # content-derived) and source-idempotent (each doc persists by filename overwrite,
    # not row accumulation), so this records the key without a short-circuit — no
    # duplicate rows can accrue, unlike the growing CSV source.
    batch_id = substrate.batch_fingerprint([(xml_name, xml_text.encode("utf-8"))])
    new_meta = registry.mark_appended(
        registry_root,
        dataset_id,
        batch_files=[xml_name],
        source_files=all_files,
        triples_in_batch=triples,
        appended_at=datetime.now(UTC).isoformat(),
        append_seq=append_seq,
        batch_id=batch_id,
    )
    return {
        "dataset_id": dataset_id,
        "live_graph": live_graph,
        "paper_iri": paper_iri,
        "triples_in_batch": triples,
        "append_seq": append_seq,
        "dataset": new_meta,
    }


def _log_job(cfg: Settings, record: dict[str, object]) -> None:
    """Append one ingest/append outcome as a JSON line to the jobs log (best-effort).

    The activity ledger behind ``GET /jobs`` (アクティビティ). Writers: the legacy
    kind watcher, the append watcher, the manual append routes, and the Workbench
    ingest job (``kind:"ingest"``) — so the activity view reflects every write
    path, not only the unattended ones."""
    try:
        cfg.jobs_log.parent.mkdir(parents=True, exist_ok=True)
        with cfg.jobs_log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        logger.exception("failed to write job log (continuing)")


def _quarantine_drop(root: Path, dataset_id: str, path: Path) -> None:
    """Move a failed drop file into ``<root>/<dataset_id>/.error/`` (a hidden dir the
    watcher skips), so it is not reprocessed and is kept for inspection."""
    try:
        err_dir = root / dataset_id / ".error"
        err_dir.mkdir(parents=True, exist_ok=True)
        os.replace(path, err_dir / path.name)
    except OSError:
        logger.exception("failed to quarantine drop file %s (continuing)", path)


async def _append_watch_loop(
    cfg: Settings,
    client: OxigraphClient,
    stop: asyncio.Event,
    *,
    events_source=None,
    crosswalk_rebuilder: CrosswalkRebuilder | None = None,
) -> None:
    """Per-dataset append watcher (ADR incremental-ingest.md §6).

    A settled CSV/JSON dropped at ``<append_drop_root>/<dataset_id>/<file>`` is
    appended to that dataset's live feed. The inbox is transient: a successfully
    appended file is **deleted** (the durable record is the live graph + the
    accumulated source set, A7); a failed file is quarantined under ``.error/``. Each
    outcome is logged to the jobs log. ``events_source`` drives the loop in tests.
    """
    # Resolve to match the canonical paths watch_tree dispatches (macOS reports
    # ``/private/var/…`` for a ``/var/…`` symlinked root), so ``relative_to`` below
    # extracts the ``<dataset_id>`` component correctly.
    root = cfg.append_drop_root.resolve()

    async def on_ready(path: Path) -> None:
        try:
            rel = path.relative_to(root)
        except ValueError:
            return
        if len(rel.parts) < 2:  # need <dataset_id>/<file>
            return
        dataset_id = rel.parts[0]
        name = path.name
        try:
            content = await asyncio.to_thread(path.read_bytes)
            result = await _append_batch_to_dataset(
                cfg.registry_root,
                client,
                dataset_id,
                [(name, content)],
                rebuilder=crosswalk_rebuilder,
            )
            await asyncio.to_thread(path.unlink)  # consume the transient drop file
            await record_store_mod.try_record_batch(
                client,
                entry=records_mod.ENTRY_WATCH,
                batch_key=f"append:{dataset_id}:{result.get('append_seq')}",
                sender=(records_mod.AGENT_MACHINE, "watch"),
                round_kind=records_mod.ROUND_APPEND,
                count=result.get("triples_in_batch"),
            )
            _log_job(
                cfg,
                {
                    "kind": "append",
                    "dataset_id": dataset_id,
                    "file": name,
                    "status": "ok",
                    "triples_in_batch": result["triples_in_batch"],
                    "append_seq": result["append_seq"],
                    "ended_at": datetime.now(UTC).isoformat(),
                },
            )
            logger.info(
                "append-watcher: %s/%s -> +%s triples (seq %s)",
                dataset_id,
                name,
                result["triples_in_batch"],
                result["append_seq"],
            )
        except AppendError as exc:
            _quarantine_drop(root, dataset_id, path)
            _log_job(
                cfg,
                {
                    "kind": "append",
                    "dataset_id": dataset_id,
                    "file": name,
                    "status": "error",
                    "error": exc.detail,
                    "ended_at": datetime.now(UTC).isoformat(),
                },
            )
            logger.warning("append-watcher: %s/%s failed: %s", dataset_id, name, exc.detail)
        except Exception as exc:  # never let one bad file kill the loop
            _quarantine_drop(root, dataset_id, path)
            _log_job(
                cfg,
                {
                    "kind": "append",
                    "dataset_id": dataset_id,
                    "file": name,
                    "status": "error",
                    "error": repr(exc),
                    "ended_at": datetime.now(UTC).isoformat(),
                },
            )
            logger.exception("append-watcher: %s/%s crashed (continuing)", dataset_id, name)

    await watch_tree(
        root, on_ready, settle_s=cfg.settle_s, stop_event=stop, events_source=events_source
    )


def _design_source_files(registry_root: Path, dataset_id: str | None) -> list[Path]:
    """The dataset's persisted design-time sources, or [] (never raises).

    Anything that wants to re-check a design against the DATA needs these; a
    missing / unreadable source must degrade to "cannot check", never to a 500.
    """
    if not dataset_id:
        return []
    try:
        return registry.list_source_files(registry_root, dataset_id)
    except Exception:
        logger.exception("listing design sources for %s failed (continuing)", dataset_id)
        return []


# Where a dataset remembers the meanings/units a HUMAN typed (kantan S6).
# Beside the bundle rather than inside the design: the design is regenerated by
# every AI round, and the whole point of this file is to outlive those rounds
# (ADR data-facts-invariant N6 — a fact a person asserted is not the model's to
# forget).
_DISPLAY_META_FILE = "display-meta.json"
_COLUMN_DECISIONS_FILE = "column-decisions.json"
_COLUMN_MEANINGS_FILE = "column-meanings.json"


def _display_meta_path(registry_root: Path, dataset_id: str) -> Path | None:
    """``<root>/<id>/display-meta.json``, or None for an unknown/unsafe id."""
    sdir = registry.source_dir(registry_root, dataset_id)
    return None if sdir is None else sdir.parent / _DISPLAY_META_FILE


def _source_column_names(
    paths: list[Path],
    rml_ttl: str | None,
    max_rows_by_name: Mapping[str, int] | None = None,
) -> dict[str, set[str]]:
    """Read exact current headers for decision reconciliation.

    A source absent from the result was not inspectable and must not cause a
    persisted decision to be discarded. ``max_rows_by_name`` (R22) caps a
    derived table's column profile — this only reads names, but inspection
    still scans the whole file for uniqueness otherwise, so a reshape-produced
    table benefits the same way the other design entrances do.
    """
    try:
        dialects = _dialected_sources(str(rml_ttl or ""))
    except _DialectReadError:
        dialects = {}
    columns: dict[str, set[str]] = {}
    for path in paths:
        if path.suffix.lower() not in _SAMPLEABLE_SUFFIXES:
            continue
        try:
            inspections, _ = inspect_source_set(
                [path], dialects=dialects or None, max_rows_by_name=max_rows_by_name
            )
        except Exception:
            logger.warning("decision reconciliation: %s could not be read", path.name)
            continue
        for inspection in inspections:
            columns[inspection.name] = {
                column.name for column in getattr(inspection, "columns", []) or []
            }
    return columns


def _load_display_meta(registry_root: Path, dataset_id: str | None) -> list[dict]:
    """The human's meaning/unit corrections for this dataset (``[]``, never raises)."""
    if not dataset_id:
        return []
    path = _display_meta_path(registry_root, dataset_id)
    if path is None or not path.is_file():
        return []
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        logger.warning("display-meta for %s is unreadable (ignoring)", dataset_id)
        return []
    edits = data.get("edits") if isinstance(data, dict) else None
    return [e for e in edits or [] if isinstance(e, dict) and e.get("predicate")]


def _remember_display_meta(registry_root: Path, dataset_id: str, edits: list[dict]) -> None:
    """Record (upsert) the human's corrections. Best-effort — losing the memo
    must not fail the edit the user already sees applied."""
    path = _display_meta_path(registry_root, dataset_id)
    if path is None:
        return
    kept = {_display_meta_key(e): e for e in _load_display_meta(registry_root, dataset_id)}
    for edit in edits:
        key = _display_meta_key(edit)
        previous = kept.get(key, {})
        if key[2]:
            # Upgrade a pre-source memo to the now source-scoped identity so it
            # cannot keep matching the same predicate+column in every file.
            legacy_key = (key[0], key[1], "", key[3])
            previous = {**kept.pop(legacy_key, {}), **previous}
        kept[key] = {
            **previous,
            **{field: value for field, value in edit.items() if value is not None},
        }
    try:
        path.write_text(
            json.dumps({"edits": list(kept.values())}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError:
        logger.exception("could not persist display-meta for %s (continuing)", dataset_id)


def _display_meta_key(edit: Mapping[str, object]) -> tuple[str, str, str, str]:
    return (
        str(edit.get("predicate") or ""),
        str(edit.get("map") or ""),
        str(edit.get("source") or ""),
        str(edit.get("column") or ""),
    )


def _column_decisions_path(registry_root: Path, dataset_id: str) -> Path | None:
    """``<root>/<id>/column-decisions.json``, or None for an unknown dataset."""
    sdir = registry.source_dir(registry_root, dataset_id)
    return None if sdir is None else sdir.parent / _COLUMN_DECISIONS_FILE


def _load_column_decisions(registry_root: Path, dataset_id: str | None) -> list[dict]:
    """The durable human include/exclude/own decisions for a dataset."""
    if not dataset_id:
        return []
    path = _column_decisions_path(registry_root, dataset_id)
    if path is None or not path.is_file():
        return []
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        logger.warning("column decisions for %s are unreadable (ignoring)", dataset_id)
        return []
    decisions = data.get("decisions") if isinstance(data, dict) else None
    return [
        d
        for d in decisions or []
        if isinstance(d, dict)
        and d.get("source")
        and d.get("column")
        and d.get("action") in COLUMN_DECISION_ACTIONS
    ]


def _column_decision_key(decision: Mapping[str, object]) -> tuple[str, str]:
    return str(decision.get("source") or ""), str(decision.get("column") or "")


def _merge_column_decisions(existing: list[dict], incoming: list[dict]) -> list[dict]:
    """Upsert by physical source column; the latest human statement wins."""
    merged = {_column_decision_key(d): d for d in existing}
    for decision in incoming:
        merged[_column_decision_key(decision)] = decision
    return list(merged.values())


def _remember_column_decisions(registry_root: Path, dataset_id: str, decisions: list[dict]) -> None:
    """Persist the complete upserted decision set after a successful edit."""
    path = _column_decisions_path(registry_root, dataset_id)
    if path is None:
        raise ValueError(f"dataset {dataset_id!r} not found")
    path.write_text(
        json.dumps({"decisions": decisions}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _column_meanings_path(registry_root: Path, dataset_id: str) -> Path | None:
    """``<root>/<id>/column-meanings.json``, or None for an unknown dataset."""
    sdir = registry.source_dir(registry_root, dataset_id)
    return None if sdir is None else sdir.parent / _COLUMN_MEANINGS_FILE


def _load_column_meanings(registry_root: Path, dataset_id: str | None) -> list[dict]:
    """The settled ``(source, column)`` meanings for a dataset (``[]``, never raises)."""
    if not dataset_id:
        return []
    path = _column_meanings_path(registry_root, dataset_id)
    if path is None or not path.is_file():
        return []
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        logger.warning("column meanings for %s are unreadable (ignoring)", dataset_id)
        return []
    meanings = data.get("meanings") if isinstance(data, dict) else None
    return [
        m for m in meanings or [] if isinstance(m, dict) and m.get("source") and m.get("column")
    ]


def _column_meaning_key(meaning: Mapping[str, object]) -> tuple[str, str]:
    return str(meaning.get("source") or ""), str(meaning.get("column") or "")


def _column_meanings_from_design(registry_root: Path, dataset_id: str) -> list[dict]:
    """設計（mapping.yaml）の label/unit を ``(source, column)`` の意味として投影する。

    読み取り時の**既定層**。store（column-meanings.json）は明示保存の経路しか
    書かないため、過去に設計まで到達したデータセットでも store が空のことがある —
    そのとき設計のやり直しが③「意味をつける」を全欄空欄で開いていた（利用者報告
    2026-09-02: Starrydata のやり直しで 9 列が空欄）。意味の真実は §9 に写って
    いるので、そこから読む。明示 store が常に勝つ（呼び出し側が上に重ねる）。
    Best-effort（``[]``・never raises）— 意味の欠けは空欄であって障害ではない。
    """
    data = registry.load_dataset(registry_root, dataset_id) or {}
    text = str((data.get("artifacts") or {}).get("mapping.yaml") or "")
    if not text.strip():
        return []
    try:
        from asterism_step0.mapping_ir import parse_mapping_ir

        ir = parse_mapping_ir(text)
    except Exception:
        return []
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for tm in ir.maps:
        source = str(tm.source or "")
        if not source:
            continue
        for prop in tm.properties:
            column = str(prop.column or "")
            if not column or (source, column) in seen:
                continue
            row: dict = {"source": source, "column": column}
            if prop.label:
                row["label"] = str(prop.label)
            if getattr(prop, "unit", None):
                row["unit"] = str(prop.unit)
            if len(row) > 2:
                seen.add((source, column))
                out.append(row)
    return out


def _merge_column_meanings(existing: list[dict], incoming: list[dict]) -> list[dict]:
    """Upsert by physical source column; the latest statement about a field wins.

    A field the caller did not send is left as it was (a screen that only edits
    the unit must not erase the meaning); an EMPTY string clears it — the person
    saying "this was wrong and I have nothing better", the same convention
    ``apply_display_meta`` uses.
    """
    merged = {_column_meaning_key(m): dict(m) for m in existing}
    for meaning in incoming:
        key = _column_meaning_key(meaning)
        row = dict(merged.get(key) or {})
        row.update({"source": key[0], "column": key[1]})
        for field_name in ("label", "unit"):
            if field_name not in meaning:
                continue
            value = meaning.get(field_name)
            if value is None:
                continue
            text = str(value).strip()
            if text:
                row[field_name] = text
            else:
                row.pop(field_name, None)
        # 当てはめ（上位構造 ADR §2.5.3）: 送らなければそのまま、``None`` で外す。
        if "fit" in meaning:
            fit = meaning.get("fit")
            if isinstance(fit, dict) and fit.get("term"):
                row["fit"] = {
                    "term": str(fit["term"]),
                    "kind": str(fit.get("kind") or ""),
                    "matched_by": str(fit.get("matched_by") or ""),
                }
            else:
                row.pop("fit", None)
        merged[key] = row
    return [m for m in merged.values() if m.get("label") or m.get("unit") or m.get("fit")]


def _remember_column_meanings(registry_root: Path, dataset_id: str, meanings: list[dict]) -> None:
    """Persist the complete upserted meaning set after a successful edit."""
    path = _column_meanings_path(registry_root, dataset_id)
    if path is None:
        raise ValueError(f"dataset {dataset_id!r} not found")
    path.write_text(
        json.dumps({"meanings": meanings}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


_UNMAPPED_ADVISORY = re.compile(
    r"^source (?P<source>\S+) has (?P<count>\d+) column\(s\) the mapping never uses: "
    r"(?P<columns>.+?)\. If a column carries meaning"
)


def _columns_are_confirmed_excluded(shown: str, count: int, candidates: set[str]) -> bool:
    """Parse a comma-joined advisory against exact headers, including commas."""

    def match(offset: int, remaining: int, used: frozenset[str]) -> bool:
        if remaining == 0:
            return offset == len(shown)
        for column in candidates - used:
            token = column if remaining == 1 else f"{column}, "
            if shown.startswith(token, offset) and match(
                offset + len(token), remaining - 1, used | {column}
            ):
                return True
        return False

    return match(0, count, frozenset())


def _without_confirmed_exclusion_advisories(
    advisories: list[str], decisions: list[dict]
) -> list[str]:
    """Drop only fully identified, fully excluded unmapped-column notices.

    The source validator deliberately reports at most ten column names.  Do not
    hide a notice with an ellipsis, a count mismatch, or an unfamiliar shape:
    any of those might contain a newly unreviewed column.
    """
    excluded = {
        (str(d.get("source")), str(d.get("column")))
        for d in decisions
        if d.get("action") == "exclude"
    }
    kept: list[str] = []
    for advisory in advisories:
        match = _UNMAPPED_ADVISORY.match(advisory)
        if match is None:
            kept.append(advisory)
            continue
        shown = match.group("columns")
        source = match.group("source")
        count = int(match.group("count"))
        candidates = {column for candidate_source, column in excluded if candidate_source == source}
        if "…" in shown or not _columns_are_confirmed_excluded(shown, count, candidates):
            kept.append(advisory)
    return kept


def _artifacts_from_document(
    document_md: str, dataset_name: str, source_dir: Path | None
) -> tuple[dict[str, str | None], list[str]]:
    """Re-project the stored artifacts from a design document (no LLM, no writes).

    The same deterministic split ``/api/materialize`` performs; used by the
    display-meta edit, where the §9 change is display-only and the compiled RML
    is expected to come back byte-identical.
    """
    mat = materialize_schema(
        document_md,
        ".",
        dataset_name,
        write=False,
        source_dir=source_dir if source_dir is not None and source_dir.is_dir() else None,
    )
    artifacts: dict[str, str | None] = {
        "diagram.md": mat.diagram_md,
        "model.yaml": mat.rdf_config_model,
        "mie.yaml": mat.mie_yaml,
        "mapping.rml.ttl": mat.rml_ttl,
        "mapping.yaml": mat.mapping_ir_yaml,
    }
    return artifacts, list(mat.warnings)


#: Fixed phrase of the advisory a minting save leaves for an exclusion the
#: design could not honor. The UI classifies advisories by such phrases
#: (``ui/src/advisoryPlain.ts``) — change both or neither.
_KEPT_EXCLUSION_MARKER = "stays in the design although it was marked do-not-take-in"


def _kept_exclusion_advisory(decision: Mapping[str, object], reason: str) -> str:
    """The sentence for ONE exclusion the design kept (``_settle_on_minted_design``).

    Same shape as the validators' review notes: column and source first, the
    fixed phrase, then the reason as the mapping-spec patcher gave it (which
    names the map and says whether the column mints the id or is the only thing
    its kind records).
    """
    return (
        f"column {decision.get('column')} of source {decision.get('source')} "
        f"{_KEPT_EXCLUSION_MARKER}: {reason}"
    )


def _settle_on_minted_design(
    document_md: str, decisions: list[dict], meanings: list[dict]
) -> tuple[str, list[dict], list[str]]:
    """Assert what was settled before the design on the document a NEW dataset
    is about to be saved with. Returns ``(document, decisions to file, advisories)``.

    Same contract as the design loop's own overlay
    (``design_loop._overlay_column_decisions``): the save that mints the dataset
    must not fail over a statement the design cannot place. That save went
    through before these lists existed here, and it still has to.

    * No §9 to assert onto (absent, or unreadable — a truncated design): the
      document is saved as it is and everything is still filed; the next round,
      with a readable design, restores from the stores.
    * An exclusion the design cannot honor (the column mints an id, or it is the
      only thing its kind records — the loop left it in for the same reason) is
      NOT filed: the column is taken in, and a stored statement to the contrary
      would make every later save of this dataset fail on it. It is SAID
      instead — one advisory per such column, on the same list the other
      design notes ride — because nothing else ever would: the store does not
      hold it, so the meaning screen shows the column as taken in, and the
      person who unticked it never learned why it is in the data (live
      2026-10-05; kantan K-series, ADR meaning-before-identity §6).
    """
    if not decisions and not meanings:
        return document_md, [], []
    try:
        apply_column_decisions_to_document(document_md, [])
    except ValueError:
        return document_md, decisions, []
    placed: list[dict] = []
    kept: list[str] = []
    for decision in decisions:
        try:
            document_md, _changed = apply_column_decisions_to_document(document_md, [decision])
        except ValueError as exc:
            logger.warning(
                "column %r of %r stays in the new design, so its exclusion is not filed: %s",
                decision.get("column"),
                decision.get("source"),
                exc,
            )
            kept.append(_kept_exclusion_advisory(decision, str(exc)))
            continue
        placed.append(decision)
    if meanings:
        with contextlib.suppress(ValueError):
            document_md, _changed = apply_column_meanings_to_document(document_md, meanings)
    return document_md, placed, kept


def _refine_oracle(registry_root: Path, dataset_id: str | None, staging_id: str | None) -> str:
    """The closed-menu appendix for a MANUAL refine round, or "" when no source
    is known. Best-effort: any failure means an ungrounded round (today's
    behaviour), never a failed request. Dialects are re-detected from the files
    the same way the loop does, so the column list matches what ingest reads."""
    try:
        paths: list[Path] = []
        if dataset_id:
            with contextlib.suppress(Exception):
                paths = registry.list_source_files(registry_root, dataset_id)
        if not paths and staging_id:
            with contextlib.suppress(staging.StagingNotFound, ValueError):
                _sdir, paths = staging.load(registry_root, staging_id)
        if not paths:
            return ""
        base = paths[0].parent
        return design_loop.build_oracle(
            base, paths, dialects=design_loop._detect_source_dialects(paths)
        )
    except Exception:
        return ""


def _design_checks_at_materialize(
    registry_root: Path,
    dataset_id: str | None,
    rml_ttl: str | None,
    *,
    source_dir: Path | None = None,
    column_decisions: list[dict] | None = None,
) -> tuple[list[str], list[str], list[dict]]:
    """Design checks for the materialize response (NEVER raises).

    Returns ``(issues, advisories, duplicate_columns)`` — the first two are lists
    with DIFFERENT strengths, kept apart because the caller must treat them
    differently:

    ``issues`` — the design is wrong and will not do what it says: a column the
    source does not have, a Tier-0 function called with the wrong parameters.
    Same :func:`validate_rml_design` the ingest gate runs, but its
    :class:`RmlValidationError` is caught and returned so the problem surfaces at
    materialize (where the one-click "ask AI to fix" lives) without failing the
    save. NEEDS the dataset's persisted source CSVs, so it is empty until a
    source is attached.

    ``advisories`` — the design is valid but weak: entities that never link to
    each other (a measurement that cannot be traced to its material answers no
    cross-entity question), columns left unmapped. These need NO source — they
    are read from the mapping alone — which is exactly why they must not sit
    behind the source/``dataset_id`` guard. They did, until 2026-07-24: the
    wizard mints its dataset IN the first materialize call, so that call had no
    ``dataset_id``, the whole function returned early, and a real dogfood
    dataset (ZEM) reached publication with its two entities disconnected and
    the user never saw a word about it. When a source IS available the
    connectivity advisory additionally names the join-key candidates, turning a
    diagnosis into a work order.

    ``duplicate_columns`` — the machine-readable half of ONE of those advisories.
    "Which of these two kinds should keep this column" is a design judgement the
    rows could not settle, so it is a person's to make (ADR
    column-ownership-and-growth G1, ADR kantan K2) — and a person needs the
    candidates, not an English paragraph. Same pass as the sentence
    (:func:`asterism.rml_validate.duplicate_column_findings`), so the choice on
    screen can never disagree with the advisory beside it.

    ``source_dir`` is the design-time source when the dataset has none attached
    yet (the wizard's staged copy, ADR source-staging.md); the dataset's own
    persisted source wins when it exists.

    Every list is best-effort: any unexpected error degrades to "no advice",
    never a 500.
    """
    if not (rml_ttl or "").strip():
        return [], [], []
    prepared = substrate.substitute_run_id(rml_ttl)
    source_paths: list[Path] = []
    if dataset_id:
        try:
            source_paths = registry.list_source_files(registry_root, dataset_id)
        except Exception:
            source_paths = []
    if source_paths:
        source_dir = source_paths[0].parent
    duplicate_columns: list[dict] = []
    try:
        # Review notes (unmapped columns) are human-judgement items: shown so the
        # person can weigh them / include them in a fix request, but NOT fed to
        # the automatic corrective loop (which would over-fix noise columns).
        advisories = substrate.design_advisories(
            prepared, source_dir
        ) + substrate.design_review_notes(prepared, source_dir)
        duplicate_columns = substrate.duplicate_column_findings(prepared, source_dir)
    except Exception:  # advisory only
        logger.exception("design advisories at materialize failed (continuing)")
        advisories = []
    decisions = (
        column_decisions
        if column_decisions is not None
        else _load_column_decisions(registry_root, dataset_id)
    )
    advisories = _without_confirmed_exclusion_advisories(advisories, decisions)
    if source_dir is None:
        return [], advisories, duplicate_columns
    try:
        # Validate the run-id-substituted form so the runtime-only {__run_id__}
        # placeholder is never flagged (matches the ingest gate exactly).
        substrate.validate_rml_design(prepared, source_dir)
        return [], advisories, duplicate_columns
    except substrate.RmlValidationError as exc:
        return list(exc.issues), advisories, duplicate_columns
    except Exception:  # a check failure must never break materialize
        logger.exception("advisory design validation at materialize failed (continuing)")
        return [], advisories, duplicate_columns


async def _record_shape_findings(
    registry_root: Path,
    client: OxigraphClient,
    dataset_id: str,
    graph_iri: str,
    rml_ttl: str,
) -> list[str]:
    """Check the INGESTED graph against the shapes its own RML declares, and
    persist the findings on the dataset (ADR ``data-shape-checks.md``).

    Runs once per ingest — not per page view — because the answer only changes
    when the data does, and a browse of the catalog must stay instant. The
    findings ride the existing ``advisories`` channel, so no new UI surface
    exists to keep in sync.

    Best-effort in every direction: no RML (a document dataset), an unparseable
    mapping, a store hiccup — all degrade to "no findings". A shape check must
    never be the reason an otherwise-successful ingest reports failure.
    """
    if not (rml_ttl or "").strip():
        return []
    try:
        compiled = await asyncio.to_thread(shapes.compile_shapes, rml_ttl)
        if not compiled:
            return []
        findings = await shapes.run_shape_checks(compiled, graph_iri, client.sparql_select)
        messages = [f.message for f in findings]
        registry.record_shape_findings(registry_root, dataset_id, messages)
        return messages
    except Exception:
        logger.exception("shape checks after ingest failed (continuing)")
        return []


# ----------------------------------------------------------------------------
# App builder
# ----------------------------------------------------------------------------


def build_app(
    settings: Settings | None = None,
    *,
    oxigraph_client: OxigraphClient | None = None,
    start_watcher: bool = True,
    llm_factory: Callable[[str | None], LLMClient] | None = None,
    llm_resolver: Callable[..., LLMClient] | None = None,
    outer_door: OuterDoor | None = None,
) -> FastAPI:
    """Build the FastAPI app.

    LLM client construction goes through ``_resolve_llm(provider, model, api_base,
    key, max_tokens=None)``, built once here:

    * ``llm_resolver`` — provider-aware injection (new tests use this to exercise
      multi-provider routing without a network). Must accept the keyword
      ``max_tokens`` (the parsed ``X-LLM-Max-Tokens`` header, None when absent).
    * ``llm_factory`` — legacy 1-arg (key → client) injection; kept so existing
      tests that inject a mock keep working. Only the key is honored; provider /
      model / api_base / max_tokens are ignored (those tests never send provider
      headers).
    * default — :func:`asterism_step0.llm.make_llm`, which returns the Anthropic
      default when no provider is selected (byte-for-byte the historical path) and
      an OpenAI-compatible client otherwise (Sakura AI Engine via a custom base_url,
      etc.).
    """
    cfg = settings or Settings()
    if llm_resolver is not None:
        _resolve_llm = llm_resolver
    elif llm_factory is not None:

        def _resolve_llm(
            provider: str,
            model: str | None,
            api_base: str | None,
            api_key: str | None,
            max_tokens: int | None = None,
        ) -> LLMClient:
            return llm_factory(api_key)
    else:

        def _resolve_llm(
            provider: str,
            model: str | None,
            api_base: str | None,
            api_key: str | None,
            max_tokens: int | None = None,
        ) -> LLMClient:
            return build_llm_client(
                provider,
                model=model,
                api_base=api_base,
                api_key=api_key,
                max_tokens=max_tokens,
            )

    # Copilot サブスクは単一ユーザー（デスクトップ）専用。共有サーバでは LLM を作る前に 400。
    # 全ルート（converse_routes 等に渡す resolver も含む）がこの 1 か所を通る。
    _resolve_llm_inner = _resolve_llm

    def _resolve_llm(  # type: ignore[no-redef]
        provider: str,
        model: str | None,
        api_base: str | None,
        api_key: str | None,
        max_tokens: int | None = None,
    ) -> LLMClient:
        if _is_copilot(provider) and not cfg.single_user:
            raise _copilot_unavailable()
        if provider.strip().lower() in ("gemini", "google") and not (api_key or "").strip():
            # openai SDK の環境変数 OPENAI_API_KEY フォールバックを Google に送らせない。
            raise HTTPException(400, "Gemini needs an API key — set one in Settings")
        return _resolve_llm_inner(provider, model, api_base, api_key, max_tokens=max_tokens)

    _outer_hub_builder = make_outer_hub_builder(cfg.registry_root)

    watcher_cfg = WatcherConfig(
        drop_root=cfg.drop_root,
        rdf_root=cfg.rdf_root,
        error_root=cfg.error_root,
        jobs_log=cfg.jobs_log,
        graph_prefix=cfg.graph_prefix,
        use_default_graph=cfg.use_default_graph,
        settle_s=cfg.settle_s,
        ingest_config=IngestConfig(
            ontology_iri=cfg.ontology_iri,
            resource_iri=cfg.resource_iri,
        ),
    )

    #: 起動時に直した物（ストアの旗に合わせて meta.json を直した物）。``/health`` に件数を出す。
    startup_fixes: list[dict[str, Any]] = []

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        """サーバの形の本物の起動は、同じデータの根で 1 つのプロセスだけ（ADR §17.13）。
        握れなければ起動を失敗にする。デスクトップ（単一ユーザー）は、製品の入口
        （``asterism-local`` の ``main``）が同じ印を握るので、ここでは握らない
        （二重に握ると自分で断る）。"""
        plock = None
        if (
            oxigraph_client is None
            and not cfg.single_user
            and cfg.data_root is not None
            # ``asterism-api`` の入口（``_main``）が起動の前に握っている（二重に握らない）。
            and os.environ.get(process_lock_mod.HELD_BY_ENTRY_ENV) != str(os.getpid())
        ):
            plock = process_lock_mod.acquire(cfg.data_root)
        try:
            async with _lifespan_body(app):
                yield
        finally:
            if plock is not None:
                plock.release()

    @asynccontextmanager
    async def _lifespan_body(app: FastAPI) -> AsyncIterator[None]:
        startup_fixes.clear()
        # 本物の起動（URL からストアのクライアントを作る形）で、サーバの形なのに鍵が未設定なら、
        # 起動を失敗にする（P0 Step 4c・C16）。`asterism-api` を通らない起こし方
        # （uvicorn の factory 指定）も同じ。決まった文だけ（パス・秘密を出さない）。
        # 差し込まれたクライアント（テスト・埋め込み）は対象外。
        if oxigraph_client is None:
            read_keys_mod.ensure_server_key(
                cfg.api_token, single_user=cfg.single_user, allow_dev_key=cfg.allow_dev_key
            )
            outer_netcheck.ensure_policy_allowed(
                warn_requested=cfg.outer_net_policy_warn_requested,
                single_user=cfg.single_user,
                allow_dev=cfg.allow_dev_key,
            )
        watcher_cfg.ensure_dirs()
        # つないだ先の印（内側／外側）は、URL からクライアントを作ったときだけ確かめる。
        # 差し込まれたクライアント（テスト）は内側として包むだけ。本番の起動は必ず URL から作る。
        # 失敗は握りつぶさず、起動を失敗にする（取り違えたまま動かさない）。
        if oxigraph_client is None:
            await verify_stores(
                cfg.oxigraph_url, cfg.outer_store_url, wait_s=cfg.store_wait_s
            )
        client = oxigraph_client or OxigraphClient(OxigraphConfig(base_url=cfg.oxigraph_url))
        outer_writer: OuterStoreWriter | None = None
        outer_mirror: OuterMirror | None = None
        outer_reader_client: OxigraphClient | None = None
        outer_guard: outer_netcheck.OuterNetGuard | None = None
        if cfg.outer_store_url:
            # 外側が外へつなげない物かの確かめ（写す役の側）。戸口には答えだけを渡す。
            outer_guard = outer_netcheck.OuterNetGuard(
                cfg.outer_store_url, cfg.outer_net_policy, sink_host=cfg.outer_net_sink_host
            )
            app.state.outer_door.set_gate(outer_guard)
            outer_writer = OuterStoreWriter.wrap(
                OxigraphClient(OxigraphConfig(base_url=cfg.outer_store_url))
            )
            # 外側を内側から作る・保つ「写す役」（外側へ書くのはこの役だけ）。内側は ``client``。
            outer_reader_client = OxigraphClient(OxigraphConfig(base_url=cfg.outer_store_url))
            outer_mirror = OuterMirror(
                client,
                OuterIO(OuterStore.wrap(outer_reader_client), outer_writer),
                hub_builder=_outer_hub_builder,
            )
            # 消えた ID の控えの書き手（置き換え・取り外し）。秘密と内側の書き手を api が渡す
            outer_mirror.retire_job_factory = lambda kind, at: _retire_job(kind, at)
            outer_mirror.lock_wait_s = cfg.outer_lock_wait_s
            outer_mirror.on_unrecorded = lambda: _note_unrecorded()
        # 記録（置いた記録）: 最初の写し。**どの札よりも先**に、前から在る線・用語・版・目録の
        # 項目の全部に「置かれた・pre-model」を足す（印が無いときだけ・途中で止めても続きから）。
        # 失敗しても起動は止めない（あとの写しが差を拾う）。
        try:
            await record_store_mod.first_copy(client)
        except Exception:
            logger.warning("record first copy failed (continuing)", exc_info=True)
        # 旗の立て直し（機械の札）。置かれているかの写しは、この札を閉じるときに行う。
        _flag_cm = record_store_mod.machine_ticket(client, record_ticket_mod.ENTRY_STARTUP)
        startup_ticket = await _flag_cm.__aenter__()
        # #20 FROM-merge: Ask reads a cross-dataset FROM-merge over the canonical
        # graphs, which excludes the raw default graph. Relocate any pre-existing
        # default-graph data (legacy / seed loaded before this change) into
        # canonical/legacy once, so it stays visible. Idempotent + merge-safe
        # (ADD then CLEAR DEFAULT), so running on every startup is harmless.
        try:
            legacy_iri = substrate.canonical_graph_iri(substrate.LEGACY_DATASET_ID)
            moved = await substrate.migrate_default_to_canonical(client, legacy_iri)
            if moved:
                logger.info(
                    "migrated %d default-graph triples into %s (FROM-merge scope)",
                    moved,
                    legacy_iri,
                )
            # Memory-bounded promote: citability is now gated on a control-graph
            # "promoted" flag (no MOVE). Flag the legacy bulk graph (watcher / seed /
            # migration all land there) when it holds data, and backfill the flag for
            # every registry dataset already promoted under the old MOVE scheme so it
            # stays citable after this upgrade. Idempotent — safe on every startup; it
            # never flags a not-yet-promoted draft (registry ``promoted`` is set only
            # after the human gate), and it leaves retracted datasets retracted.
            if moved or await substrate.graph_has_triples(client, legacy_iri):
                await substrate.mark_graph_promoted(client, legacy_iri, ticket=startup_ticket)
            # 取り下げの正は、内側のストアの旗（契約 §8.6 D6）。meta.json は写し。
            # ストアの旗に取り下げ・削除の印が在るデータセットは、meta.json が公開でも公開へ戻さず、
            # meta.json を旗に合わせる。ストアに旗が無い（ストアを作り直した）ときだけ、
            # 今までどおり meta.json から立て直す。直した物は黙って直さず、置いた記録
            # （理由つき）と /health の件数に出す。
            fixes = flag_reconcile_mod.plan(
                registry.list_datasets(cfg.registry_root),
                await flag_reconcile_mod.read_flags(client),
            )
            for fx in fixes:
                try:
                    now_iso = datetime.now(UTC).isoformat()
                    if fx.action == flag_reconcile_mod.ACTION_RESTORE:
                        # part5: restore the live version pointer too (a dataset promoted
                        # before part5 has no live_graph -> falls back to the key graph).
                        await substrate.mark_graph_promoted(
                            client, fx.key, live_graph=fx.live_graph, ticket=startup_ticket
                        )
                    elif fx.action == flag_reconcile_mod.ACTION_META_RETRACTED:
                        registry.mark_retracted(
                            cfg.registry_root, fx.dataset_id, retracted_at=now_iso
                        )
                        startup_ticket.note_removed(
                            record_ticket_mod.design_fact(fx.dataset_id, fx.key), fx.reason
                        )
                    elif fx.action == flag_reconcile_mod.ACTION_META_PROMOTED:
                        registry.mark_reinstated(
                            cfg.registry_root, fx.dataset_id, reinstated_at=now_iso
                        )
                        startup_ticket.note_placed(
                            record_ticket_mod.design_fact(fx.dataset_id, fx.key), fx.reason
                        )
                    elif fx.action == flag_reconcile_mod.ACTION_DELETE_UNFINISHED:
                        # 登録簿は消さない（meta.json もファイルも書き換えない）。出すだけ
                        startup_ticket.note_removed(
                            record_ticket_mod.design_fact(fx.dataset_id, fx.key), fx.reason
                        )
                    if fx.action != flag_reconcile_mod.ACTION_RESTORE:
                        startup_fixes.append(fx.as_dict())
                        logger.warning(
                            "startup: %s %s — %s", fx.action, fx.dataset_id, fx.reason
                        )
                except Exception:
                    logger.warning(
                        "startup flag reconcile failed for %s", fx.dataset_id, exc_info=True
                    )
            # part5 storage reclaim: enqueue any orphaned version graph — a
            # `canonical/{id}/v{n}` that neither a liveGraph nor a stagedGraph pointer
            # names. A re-ingest that overwrote its staged pointer, a crash partial left
            # before the staged pointer was written, a deleted dataset's leftover
            # version, or an orphan that predates this reclamation all end up here. It is
            # sound only because startup has no ingest in flight (an in-flight target has
            # no pointer yet); it runs before the server accepts requests. Idempotent;
            # the sweeper drops the enqueued graphs off the request path.
            orphans = await substrate.reconcile_orphan_versions(client)
            if orphans:
                logger.info("enqueued %d orphaned version graph(s) for reclaim", len(orphans))
        except Exception:  # never block startup on the migration / backfill
            logger.exception(
                "default->canonical/legacy migration or promote-flag backfill failed (continuing)"
            )
        await _flag_cm.__aexit__(None, None, None)
        # 関係の目録（組み込み）をストアの正本へ 1 回置く（R0d・relation-catalog.md）。冪等＝
        # 同じなら何も書かない。ストアが無い・書けない起動でも止めない（ログだけ）。
        try:
            from asterism import relation_store

            async with record_store_mod.machine_ticket(
                client, record_ticket_mod.ENTRY_SEED, origin=records_mod.ORIGIN_BUILT_IN
            ) as seed_ticket:
                if await relation_store.seed_builtin(
                    client, at=datetime.now(UTC).isoformat(), ticket=seed_ticket
                ):
                    logger.info("relation catalog: seeded the built-in entries into the store")
        except Exception:
            logger.warning("relation catalog seeding failed (continuing)", exc_info=True)
        # 操作の目録（外の MCP を呼ぶ 4 つの道の説明）も同じように置く（O0・operation-catalog.md）。
        # 説明だけで、呼び口はこの目録を読まない。失敗しても止めない。
        try:
            from asterism import operation_store

            if await operation_store.seed_builtin(client, at=datetime.now(UTC).isoformat()):
                logger.info("operation catalog: seeded the built-in entries into the store")
        except Exception:
            logger.warning("operation catalog seeding failed (continuing)", exc_info=True)
        # 取り込み元の目録（設定の説明の部分・起動コマンドは含まない）をストアへ写す
        # （S0・source-catalog.md）。単一ユーザーモードだけ。失敗しても止めない。
        if cfg.single_user and cfg.appdata_root is not None:
            from asterism_api import source_catalog

            if await source_catalog.project(
                client, cfg.appdata_root, at=datetime.now(UTC).isoformat()
            ):
                logger.info("source catalog: projected the settings into the store")
        # 人が足した関係をストアから読んで、重ねた目録に入れる（R3a）。失敗しても止めない
        # （足した関係 0 件として動く）。
        try:
            from asterism import relation_store

            await relation_store.refresh_human(client, startup=True)
        except Exception:
            logger.warning("human relations load failed (continuing)", exc_info=True)
        # 記録: 書きかけの片づけ（この段では枠だけ）→ 4 種類の置かれているかの写し。
        try:
            sweepers = getattr(app.state, "record_sweepers", None)
            # 再送の前の片づけ（①の前に同じ事実の古い書きかけを片づける）が使う決まり
            with contextlib.suppress(AttributeError):
                client.record_sweepers = sweepers
            app.state.record_sweep_reasons = {}
            swept = await record_store_mod.sweep_pending(
                client, sweepers, reasons=app.state.record_sweep_reasons
            )
            if swept.get("undecidable"):
                logger.warning("record sweep: left pending: %s", swept["undecidable"])
            await record_store_mod.sync_placements(client)
        except Exception:
            logger.warning("record sync at startup failed (continuing)", exc_info=True)
        # 外側を合わせる（出来た印が無ければ全部を作る）。4a では、外側に届かなくても警告して続ける
        # （外側は、まだ誰も読まない）。時間が掛かりうるので裏で走らせる（内側の口は先に開く）。
        outer_task: asyncio.Task[None] | None = None
        # 口を開く前・外側の同期の前に、内側に残った「書いている途中」の印を落ち着いた印に置き換える
        # （そのグラフは外側の控えと必ず違い、写し直される）
        try:
            stale_marks = await outer_marks.settle_stale_writing(client)
            if stale_marks:
                logger.warning("startup: settled %d stale write marks", len(stale_marks))
        except Exception:
            logger.warning("startup: settling write marks failed (continuing)", exc_info=True)
        # 消えた ID の控えの秘密（順は、秘密 → 内側の控え → 孤児の片付け・掃除・外側の合わせ）。
        # 控えが在るのにファイルが無ければ、新しい秘密を黙って作らず、
        # この仕組みだけ止める（アプリは起きる）。
        try:
            app.state.retired_secret = await retired_secret_mod.resolve(
                cfg.data_root,
                {retired_secret_mod.ENV_NAME: cfg.retired_secret_env}
                if cfg.retired_secret_env is not None
                else {},
                lambda: retired_ids_mod.runs_exist(client),
            )
        except Exception:
            logger.warning("retired ids: secret resolution failed (feature stopped)", exc_info=True)
            app.state.retired_secret = retired_secret_mod.SecretState(retired_secret_mod.INVALID)
        app.state.retired_unrecorded = retired_secret_mod.load_unrecorded(cfg.data_root)
        # 取り下げ済みの物に、控えを作る（内側に本体が在る。掃除・外側の合わせより前）
        _sec = app.state.retired_secret
        if _sec.usable and _sec.secret is not None:
            try:
                # 書きかけの回を内側の正と突き合わせる（公開のまま→消す・取り下げ済み→作り直す）
                _fixed = await retired_ids_mod.resolve_pending(client)
                if any(_fixed.values()):
                    logger.warning(
                        "retired ids: resolved leftover pending runs: %s",
                        {k: len(v) for k, v in _fixed.items()},
                    )
            except Exception:
                logger.warning("retired ids: pending-run cleanup failed", exc_info=True)
            try:
                _secret = _sec.secret
                _made = await retired_ids_mod.migrate_withdrawn(
                    client,
                    lambda at: retired_ids_mod.RetireJob(
                        client=client,
                        key_of=lambda iri: retired_ids_mod.key_of(_secret, iri),
                        fingerprint=retired_ids_mod.fingerprint_of(_secret),
                        kind=retired_ids_mod.KIND_WITHDRAWN,
                        at=at,
                    ),
                )
                if _made:
                    logger.info("retired ids: made runs for %d withdrawn datasets", len(_made))
            except Exception:
                logger.warning("retired ids: startup migration failed (continuing)", exc_info=True)
        if outer_mirror is not None:
            outer_marks.attach_mirror(client, outer_mirror)
            # 書きかけの置き換え・取り外しの回の絞りは、合わせが成功するたびに写す役が行う
            # （``OuterMirror._sweep_pending``。起動の合わせが失敗しても、次の成功で片付く。
            # 失敗・ハブの誤り・遅れの在る半端な合わせでは絞らない＝書きかけのまま 503）
            # 外側の口は、この起動の最初の合わせが済むまで「準備中」（口を開く前に待ちにする。
            # 出来た印は落ちる前から立っているので、これが無いと落ちる前の途中の姿で答える）
            app.state.outer_door.expect_startup_sync()
            outer_task = asyncio.create_task(
                _outer_startup_sync(
                    outer_mirror,
                    outer_guard,
                    app.state.outer_door,
                    retry_first_s=cfg.outer_sync_retry_first_s,
                    retry_max_s=cfg.outer_sync_retry_max_s,
                ),
                name="asterism-outer-startup",
            )
        stop = asyncio.Event()
        task: asyncio.Task[None] | None = None
        if start_watcher:
            task = asyncio.create_task(
                watch(watcher_cfg, client, stop_event=stop), name="asterism-watcher"
            )
        # part5: a background sweeper drops superseded / deleted version graphs off
        # the request path (an initial sweep also recovers any orphans left by a
        # crash mid-drop). Gated on start_watcher so unit tests opt out cleanly.
        sweeper: asyncio.Task[None] | None = None
        if start_watcher:
            sweeper = asyncio.create_task(
                _pending_drop_sweeper(client, stop), name="asterism-drop-sweeper"
            )
        # crosswalk-hub.md ②: a debounced rebuilder self-heals the hub after appends
        # to a participating dataset (gated on start_watcher so unit tests opt out).
        crosswalk_rebuilder = (
            CrosswalkRebuilder(client, cfg.registry_root) if start_watcher else None
        )
        # Per-dataset append watcher (ADR incremental-ingest.md §6): a CSV/JSON dropped
        # at <append_drop_root>/<id>/ grows that dataset's live feed. Gated on
        # start_watcher (unit tests opt out) and ASTERISM_APPEND_WATCHER. It shares the
        # crosswalk rebuilder so unattended appends self-heal the hub too.
        append_watcher: asyncio.Task[None] | None = None
        if start_watcher and cfg.append_watcher:
            cfg.append_drop_root.mkdir(parents=True, exist_ok=True)
            append_watcher = asyncio.create_task(
                _append_watch_loop(cfg, client, stop, crosswalk_rebuilder=crosswalk_rebuilder),
                name="asterism-append-watcher",
            )
        app.state.client = client
        app.state.dataset_locks = locks_of(client)  # 同じデータセットを変える操作は同時に 1 つ
        app.state.inner = InnerStore.wrap(client)
        app.state.outer_writer = outer_writer
        app.state.outer_mirror = outer_mirror
        # 消えた ID の控えを引く、外側の直の読み手（``/describe`` だけが使う。内側は読まない）
        app.state.outer_direct_reader = (
            OuterStore.wrap(outer_reader_client) if outer_reader_client is not None else None
        )
        app.state.outer_guard = outer_guard
        app.state.outer_task = outer_task
        app.state.startup_fixes = startup_fixes
        app.state.watcher_cfg = watcher_cfg
        app.state.watcher_task = task
        app.state.sweeper_task = sweeper
        app.state.append_watcher_task = append_watcher
        app.state.crosswalk_rebuilder = crosswalk_rebuilder
        app.state.jobs = JobManager(job_timeout_seconds=cfg.job_timeout_seconds)
        try:
            yield
        finally:
            stop.set()
            if crosswalk_rebuilder is not None:
                await crosswalk_rebuilder.aclose()
            for bg in (task, sweeper, append_watcher):
                if bg is not None:
                    try:
                        await asyncio.wait_for(bg, timeout=2.0)
                    except (TimeoutError, asyncio.CancelledError):
                        bg.cancel()
            if outer_task is not None:
                app.state.outer_door.stop_startup_sync()
                outer_task.cancel()
                # 取り消しを待つのは上限つき（終了を止めない）。応じなければ 1 行ログに出して先へ
                done, _pending = await asyncio.wait({outer_task}, timeout=_OUTER_TASK_STOP_S)
                if not done:
                    logger.warning(
                        "outer store: startup sync task did not stop within %.0fs (continuing)",
                        _OUTER_TASK_STOP_S,
                    )
                else:
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        outer_task.result()
            if outer_mirror is not None:
                outer_marks.attach_mirror(client, None)
                # 写す役の裏の仕事を止めて待ってから、クライアントを閉じる
                await outer_mirror.aclose()
            if outer_reader_client is not None:
                await outer_reader_client.aclose()
            if outer_writer is not None:
                await outer_writer.aclose()
            await app.state.outer_door.aclose()
            if oxigraph_client is None:
                await client.aclose()

    # 読み口の門（P0 Step 4c）。アプリ全体の依存として 1 か所で掛ける（口ごとに付けない）。
    # 鍵なしで残る口は read_keys.KEYLESS_ROUTES の許可リストだけ。
    read_gate = read_keys_mod.make_read_gate(
        lambda: cfg.api_token,
        lambda authorization, x_asterism_token: _write_credential_ok(
            cfg, authorization, x_asterism_token
        ),
        lambda: app.routes,
    )
    # /docs・/redoc・/openapi.json は FastAPI 組み込みをやめ、下で同じ名前の普通のルートとして
    # 付ける（口の一覧と欄の定義を鍵なしで配らない・門が掛かる）。
    app = FastAPI(
        title="Asterism upload API",
        version="0.1.0",
        lifespan=lifespan,
        dependencies=[Depends(read_gate)],
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.get("/openapi.json", include_in_schema=False)
    async def _openapi_json() -> JSONResponse:
        return JSONResponse(get_openapi(title=app.title, version=app.version, routes=app.routes))

    @app.get("/docs", include_in_schema=False)
    async def _swagger_ui() -> HTMLResponse:
        return get_swagger_ui_html(openapi_url="/openapi.json", title=f"{app.title} - Swagger UI")

    @app.get("/redoc", include_in_schema=False)
    async def _redoc() -> HTMLResponse:
        return get_redoc_html(openapi_url="/openapi.json", title=f"{app.title} - ReDoc")
    # 外側の読むだけの戸口（Step 4b）。外側の口（/outer/query・/api/sparql・/describe・
    # アプリ内 /mcp）は、この戸口越しにだけ外側を読む。内側へは読みに行かない。
    app.state.outer_door = outer_door or OuterDoor(DoorSettings.from_env(cfg.outer_store_url))
    register_outer_door(app)
    # デモ（Ask）の中継。鍵は上の門が入口で確かめる。demo-agent へは鍵を渡さず、
    # demo-agent のポートへ直に届く形は残さない（C17）。
    # Ask の使用量は、この中継が demo-agent の返事のヘッダから読んで、api の中で台帳へ記録する
    # （demo-agent は鍵を持たず、api を呼ばない・P0 Step 4c）。デスクトップの中継も同じ関数を使う。
    async def _record_ask_usage(event: dict[str, Any]) -> None:
        await asyncio.to_thread(
            usage_ledger.record_usage,
            cfg.registry_root,
            "ask",
            event["provider"],
            event["model_id"],
            input_tokens=event["input_tokens"],
            output_tokens=event["output_tokens"],
            cache_read_tokens=event["cache_read_tokens"],
            cache_write_tokens=event["cache_write_tokens"],
        )

    app.state.record_ask_usage = _record_ask_usage
    if cfg.demo_relay_url:
        app.include_router(create_demo_relay(cfg.demo_relay_url, on_usage=_record_ask_usage))
        app.state.demo_relay_attached = True

    @app.exception_handler(DatasetBusy)
    async def _dataset_busy(request: Request, exc: Exception) -> JSONResponse:
        """同じデータセットを変える別の操作が進んでいる。何も変えていない（409）。"""
        return JSONResponse(
            {"detail": {"code": BUSY_CODE, "message": BUSY_MESSAGE}},
            status_code=409,
            headers={"Retry-After": "5"},
        )

    @app.exception_handler(OuterWithdrawError)
    async def _outer_withdraw_failed(request: Request, exc: Exception) -> JSONResponse:
        """外側のストアから外せなかった（C20）。操作は失敗にする（内側は変えない）。"""
        return JSONResponse(
            {
                "detail": {
                    "code": "outer_store.withdraw_failed",
                    "message": str(exc),
                }
            },
            status_code=503,
        )

    @app.exception_handler(record_ticket_mod.TicketClosed)
    async def _ticket_closed(request: Request, exc: Exception) -> JSONResponse:
        """合言葉の合う記録の札が、もう閉じている。閉じた札には乗れない（新しい札も開かない）。"""
        return JSONResponse({"detail": str(exc)}, status_code=409)

    def require_write_auth(
        authorization: str | None = Header(default=None),
        x_asterism_token: str | None = Header(default=None),
    ) -> None:
        """Fail-closed gate for the write / design / raw-SPARQL routes.

        When ``ASTERISM_API_TOKEN`` is unset these routes are *disabled* (503) —
        the opposite of an anonymously-open default — so a sensitive store is
        never mutated or root-read without a credential. When it is set, the
        caller must present it as ``Authorization: Bearer <token>`` or
        ``X-Asterism-Token: <token>`` (constant-time compared). Reads need the key
        too (app-wide gate, ``read_keys``); only the allowlisted routes stay open.
        """
        token = cfg.api_token
        if not token:
            # The detail reaches a human verbatim (the catalog shows the raw
            # server message), so it says what the person can do about it. The
            # operational reason — env var name, fail-closed posture — is a log
            # line for whoever runs the box, not a sentence for the scientist
            # who just pressed 公開する.
            logger.warning(
                "write route refused: ASTERISM_API_TOKEN is unset "
                "(fail-closed against anonymous writes / raw SPARQL)"
            )
            raise HTTPException(
                503,
                "利用許可コード (管理者が設定する API token) が未設定のため、この操作はできません",
            )
        if not _write_credential_ok(cfg, authorization, x_asterism_token):
            raise HTTPException(401, "利用許可コードが違います")

    # The set of routes that mutate the store/registry or expose raw SPARQL.
    _write_auth = [Depends(require_write_auth)]

    def _person_ticket(request: Request, entry: str, **kw: Any):
        """人の操作の記録の札（合言葉つきの札を運ぶ内部の呼びなら、その札に乗る）。"""
        return record_tickets.person(
            request, entry, single_user=cfg.single_user, auto_decide=True, **kw
        )

    async def _decide_design(
        ticket: record_ticket_mod.RecordTicket,
        verb: str,
        dataset_id: str,
        meta: dict[str, Any],
        at: str,
        *,
        version: str | None = None,
        basis: str = records_mod.BASIS_NO_SCREEN,
        outcome: str = "",
    ) -> None:
        """版の事実への「人が決めた」確かめ（①）。自分で開いた札だけ。運ばれた札には書かない。"""
        await record_tickets.decide(
            app.state.client,
            ticket,
            await record_tickets.design_decision(
                app.state.client,
                verb,
                dataset_id,
                meta,
                at,
                single_user=cfg.single_user,
                version=version,
                basis=basis,
                outcome=outcome,
            ),
        )

    def _flag_written(ticket: record_ticket_mod.RecordTicket) -> None:
        """公開・取り下げ・戻す・削除で、ストアの旗を書いた直後に呼ぶ。ここから成功で返るまでの
        失敗（``meta.json``・投影・そのあとの処理を問わず）は、確かめを書きかけ（``pending``）のまま
        残す（契約 §3.1）。置かれているかの写しは札を閉じるときに行われ、片づけが起動時に決める。"""
        ticket.leave_pending = True

    def _flag_settled(ticket: record_ticket_mod.RecordTicket) -> None:
        """旗を書いたあとの区間を、失敗なく終えた（成功で返る直前）。札は ``settle`` で閉じる。"""
        ticket.leave_pending = False

    def _machine_ticket(request: Request, entry: str, **kw: Any):
        """機械の処理の記録の札（合言葉つきの札を運ぶ内部の呼びなら、その札に乗る）。"""
        return record_tickets.machine(request, entry, **kw)

    # 起動時の片づけの決まり（線・用語・版の入口は、ストアが確かめの言葉のとおりかで決める）
    if not hasattr(app.state, "record_sweepers"):
        app.state.record_sweepers = {}
    for _entry in (
        records_mod.ENTRY_TABLE,
        records_mod.ENTRY_MANUAL_LINE,
        records_mod.ENTRY_VOCAB,
        records_mod.ENTRY_SUGGESTED_LINES,
        records_mod.ENTRY_CONSULT,
    ):
        app.state.record_sweepers.setdefault(_entry, record_store_mod.store_state_sweep)

    # ------------------------------------------------------------------
    # 外側のストア（内側から作る・保つ）の検査と道具。鍵が要る（内側の物を読むため）。
    # ------------------------------------------------------------------

    def _outer_mirror_or_404() -> OuterMirror:
        mirror: OuterMirror | None = getattr(app.state, "outer_mirror", None)
        if mirror is None:
            raise HTTPException(404, "公開データが設定されていません")
        return mirror

    def _outer_unreachable(exc: Exception) -> HTTPException:
        """外側に届かない／失敗した。決まった形の 503（例外の文字列・パスは返さない）。"""
        logger.warning("outer store operation failed", exc_info=exc)
        return HTTPException(
            503,
            {
                "code": "outer_store.unreachable",
                "message": "公開データに届きません。届くようになってから、もう一度お試しください",
            },
        )

    async def _retired_ids_detail() -> dict[str, Any]:
        """鍵つきの check 用の内訳（回ごとの種類・状態・件数）。ID・ハッシュは出さない。"""
        sec: retired_secret_mod.SecretState | None = getattr(app.state, "retired_secret", None)
        fp = sec.fingerprint if sec is not None and sec.usable else None
        runs = await retired_ids_mod.list_runs(app.state.client)
        return {
            "secret": sec.public() if sec is not None else None,
            "runs": [
                {
                    "kind": r.kind,
                    "state": r.state,
                    "at": r.at,
                    "held": r.held,
                    "pointed": r.pointed,
                    "fingerprint_matches": (r.fingerprint == fp) if fp is not None else None,
                }
                for r in runs
            ],
            "pending": sum(1 for r in runs if r.state == retired_ids_mod.STATE_PENDING),
            "other_fingerprint": sum(1 for r in runs if fp is not None and r.fingerprint != fp),
        }

    @app.get("/api/outer/check", dependencies=_write_auth)
    async def outer_check(deep: bool = True) -> JSONResponse:
        """グラフごとに、在るべきか・在るか・文の数（内側と外側）・印の差を返す。

        食い違い（``mismatch``。0 でなければならない）と遅れ（``lag``）を数える。外側に内側の物が
        漏れていないか（``leaks``・``probe_hits``）と、知っている違反 W2（外側に在る版の中の、
        未確認の印つきの主語）の件数 ``w2_unconfirmed_subjects`` も返す。"""
        mirror = _outer_mirror_or_404()
        try:
            rep = await mirror.check(deep=deep)
            rep["sync_error_detail"] = mirror.last_error  # 鍵つきの口だけに出す詳しい文
            rep["retired_ids"] = await _retired_ids_detail()
            rep["startup_sync"] = app.state.outer_door.startup_status()  # 試行の回数・次の試行
            guard: outer_netcheck.OuterNetGuard | None = getattr(app.state, "outer_guard", None)
            if guard is not None:
                # 外側が外へつなげない物かの確かめ（鍵つきの口だけに詳しい文を出す）
                await guard.check()
                rep["net_check"] = guard.describe()
            return JSONResponse(rep)
        except Exception as exc:
            raise _outer_unreachable(exc) from exc

    @app.post("/api/outer/sync", dependencies=_write_auth)
    async def outer_sync() -> JSONResponse:
        """遅れている分だけ外側へ合わせる。"""
        mirror = _outer_mirror_or_404()
        try:
            res = await mirror.sync(deep=True)
        except Exception as exc:
            raise _outer_unreachable(exc) from exc
        if not res.failed:
            # 起動の合わせが失敗していても、手で合わせて済めば開く
            app.state.outer_door.startup_synced()
        return JSONResponse(res.as_dict())

    @app.post("/api/outer/rebuild", dependencies=_write_auth)
    async def outer_rebuild() -> JSONResponse:
        """外側を、在るべき姿へ全部合わせ直す（外側を空にしてからではなく、違う所を直す）。"""
        mirror = _outer_mirror_or_404()
        try:
            res = await mirror.rebuild()
        except Exception as exc:
            raise _outer_unreachable(exc) from exc
        else:
            if not res.failed:
                app.state.outer_door.startup_synced()
        finally:
            # 作り直しのあとも確かめを効かせる（覚えた結果を捨てて、次の口の確認で取り直す）
            guard: outer_netcheck.OuterNetGuard | None = getattr(app.state, "outer_guard", None)
            if guard is not None:
                guard.reset()
        return JSONResponse(res.as_dict())

    async def _retired_ids_health(inner_ok: bool) -> dict[str, Any]:
        """消えた ID の控えの状態（欄の語と件数だけ。秘密・指紋・パス・ID は出さない）。"""
        sec: retired_secret_mod.SecretState | None = getattr(app.state, "retired_secret", None)
        out: dict[str, Any] = (
            sec.public()
            if sec is not None
            else {"status": "unset", "stopped": True, "loose_permissions": False}
        )
        # 秘密が使えず、控えなしで外した操作の数（この起動のあいだ）。取り下げは秘密が戻った
        # あとの起動で控えを作り直す。削除は二度と作れない
        out["unrecorded_operations"] = getattr(app.state, "retired_unrecorded", 0)
        out["pending_runs"] = None
        out["other_fingerprint_runs"] = None
        if inner_ok:
            try:
                c = await retired_ids_mod.counts(
                    app.state.client, sec.fingerprint if sec is not None else None
                )
                out["pending_runs"] = c["pending"]
                usable = sec is not None and sec.usable
                out["other_fingerprint_runs"] = c["other_fingerprint"] if usable else None
            except Exception:
                logger.debug("health: retired ids counts failed", exc_info=True)
        return out

    @app.get("/health")
    async def health() -> JSONResponse:
        client: OxigraphClient = app.state.client
        ok = await client.ping()
        # 外側のストアは別の鍵で足す（unset／ok／down）。状態コードには効かせない
        # （"oxigraph" の鍵と 200／503 は内側の生き死にだけで決める。
        # デスクトップの殻と CI が見る）。
        # ok＝出来た印が在り読める／building＝届くが出来ていない（準備中）／down＝届かない・
        # つないだ先の印が違う／unset＝外側の URL が無い。外側の口（戸口など）が答えるかの状態。
        outer_view = await app.state.outer_door.view()
        outer = outer_view.state
        body: dict[str, Any] = {
            "status": "ok" if ok else "degraded",
            "oxigraph": ok,
            "outer_store": outer,
            # 公開データを読む部品の状態（ok／rebuilt＝作り直して戻った／
            # broken＝作り直しても読めない）。
            # 語だけ（例外の文字列は出さない）。broken のあいだ、読む問いはすべて断られる
            "sparql_reader": reader_state(),
            # 消し残り: 旗が無いのに外側に残る版の本体の数（読み範囲の外・次の合わせが消す）
            "outer_leftover": outer_view.leftover,
            # 起動時にストアの旗に合わせて直した物（取り下げが黙って戻らないように直した物）の件数
            "startup_fixes": len(getattr(app.state, "startup_fixes", []) or []),
        }
        mirror: OuterMirror | None = getattr(app.state, "outer_mirror", None)
        if mirror is not None:
            # 鍵なしの口: 区分の語だけ（URL・例外の文字列は出さない）。詳しくは鍵つきの check
            body["outer_sync_error"] = mirror.last_error_kind
            # 準備中の間だけ、次の試行までの秒数（語と数だけ）
            nxt = app.state.outer_door.startup_status()["next_retry_s"]
            if nxt is not None:
                body["outer_sync_next_retry_s"] = nxt
            # 確かめのグラフの遅れ（裏で作る物）: 状態の語・世代の差・遅れの秒だけ
            try:
                body["outer_verification"] = await mirror.verification_status()
            except Exception:
                body["outer_verification"] = {"state": "unknown"}
        body["retired_ids"] = await _retired_ids_health(ok)
        return JSONResponse(body, status_code=200 if ok else 503)

    # 外側の口（/describe・/api/sparql）は outer_routes.py（外側のストアを戸口と同じ読み手で読む）
    register_outer_routes(app, cfg, write_auth=_write_auth)
    # 提案を届ける口（MCP の書き込みが呼ぶ。鍵なしで開くのは単一ユーザーの loopback だけ）
    register_inbox(app, cfg)

    @app.get("/api/instance")
    async def instance_info(
        authorization: str | None = Header(default=None),
        x_asterism_token: str | None = Header(default=None),
    ) -> dict[str, object]:
        """Public identity of this install (ADR instance-iri-base.md): where new
        designs mint their namespaces. Not a secret — the base is embedded in
        every minted IRI — so it is readable without the write token; the UI
        settings surface shows it and flags the unconfigured default."""
        # Where this caller stands with the write gate, so the settings UI can
        # ask for a token ONLY when pasting one would actually change something:
        #   closed         — no server-side token: writes are off for everyone
        #   authorized     — this request already carries it (desktop injects it
        #                    on loopback; production caddy injects it after the
        #                    session gate — in both, a pasted token is discarded)
        #   token_required — protected, and this caller has no valid token yet
        if cfg.api_token is None:
            write_gate = "closed"
        elif _write_credential_ok(cfg, authorization, x_asterism_token):
            write_gate = "authorized"
        else:
            write_gate = "token_required"
        # Which document formats THIS install can convert right now, so the UI
        # says so before a file is dropped instead of after a 4xx. Decided by
        # what is actually there — not by `desktop`: the desktop bundle ships
        # neither converter, a dev compose has pandoc and no Docling, and a
        # laptop `asterism-local` has whatever its PATH has. JATS XML needs no
        # converter, so it is not listed. pandoc is a PATH lookup per request
        # (no subprocess — this route is public and asked often); Docling is
        # "configured", not "reachable". Either way the existing 4xx stays as
        # the backstop for a converter that is there but fails.
        return {
            "iri_base": cfg.iri_base,
            "iri_base_configured": cfg.iri_base != DEFAULT_IRI_BASE,
            # Which build is running, when the desktop shell started this backend
            # (null on a server/web install — see Settings.app_version).
            "app_version": cfg.app_version,
            "desktop": cfg.app_version is not None,
            "write_gate": write_gate,
            "can_convert_docx": can_convert_docx(),
            "can_convert_pdf": can_convert_pdf(cfg),
        }

    @app.get("/api/desktop/update-check")
    async def desktop_update_check() -> dict[str, object]:
        """Desktop only: is a newer release out? Reads the same updater manifest
        the shell installs from and compares versions — it never downloads or
        installs anything (that stays with the native updater: auto at startup
        and the "アップデートを確認…" menu item). 404 on a server/web install,
        where there is no bundle to update."""
        if cfg.app_version is None:
            raise HTTPException(404, "not a desktop install")
        try:
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as http:
                res = await http.get(cfg.updater_feed)
                res.raise_for_status()
                feed = res.json()
        except (httpx.HTTPError, ValueError) as exc:
            # Offline / rate-limited / malformed feed: the caller shows "check
            # failed", never a wrong "you are up to date".
            raise HTTPException(502, "update feed unreachable") from exc
        latest = str(feed.get("version") or "").strip().lstrip("v")
        if not latest:
            raise HTTPException(502, "update feed has no version")
        return {
            "current": cfg.app_version,
            "latest": latest,
            "update_available": _version_tuple(latest) > _version_tuple(cfg.app_version),
        }

    @app.post("/upload/{kind}", dependencies=_write_auth)
    async def upload(
        file: UploadFile,
        kind: str = PathParam(..., description="papers | samples | curves"),
    ) -> dict[str, object]:
        _validate_kind(kind)
        if file.filename is None:
            raise HTTPException(400, "missing filename")
        name = _validate_name(file.filename)
        dest = cfg.drop_root / kind / name
        size = await _save_upload(file, dest)
        return {
            "kind": kind,
            "saved_to": str(dest),
            "bytes": size,
            "queued": True,
        }

    @app.get("/jobs")
    async def jobs(limit: int = 50) -> dict[str, object]:
        if not 1 <= limit <= 500:
            raise HTTPException(400, "limit must be in [1, 500]")
        entries = _tail_jsonl(cfg.jobs_log, limit)
        # The log keeps saved names; add ``file_label`` (the names the user dropped)
        # where the dataset remembers them. One meta read per dataset per request.
        names_by_dataset: dict[str, dict[str, str]] = {}
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            ds_id = entry.get("dataset_id")
            file = entry.get("file")
            if not isinstance(ds_id, str) or not ds_id or not isinstance(file, str):
                continue
            if ds_id not in names_by_dataset:
                loaded = registry.load_meta(cfg.registry_root, ds_id)
                names_by_dataset[ds_id] = _dataset_source_names(loaded) if loaded else {}
            source_names = names_by_dataset[ds_id]
            if not source_names:
                continue
            parts = file.split(", ")
            if any(p in source_names for p in parts):
                # A workbook and its tables share one name — say it once.
                shown = dict.fromkeys(source_names.get(p, p) for p in parts)
                entry["file_label"] = ", ".join(shown)
        return {"count": len(entries), "jobs": entries}

    @app.post("/api/staging", dependencies=_write_auth)
    async def create_staging(
        files: list[UploadFile] = File(..., description="Source file(s) to stage for design"),
        source_homes: str = Form(
            default="",
            description=(
                "JSON {dropped file name: {server, id, name}} — where each upload came "
                "from when it was fetched from an MCP source (ADR source-switch-mcp-client.md)."
            ),
        ),
    ) -> dict[str, object]:
        """Give the design-time source a server-side home the moment it is
        dropped (ADR source-staging.md). Returns ``staging_id`` + the canonical
        source names; every later design call takes the id instead of the files,
        and S5's attach copies from here. Write-gated like every other write to
        the registry; a bare instance with the gate closed answers 503 and the
        client keeps its own copy (the legacy path is unchanged)."""
        if not files:
            raise HTTPException(400, "no files uploaded")
        homes_by_dropped = _parse_source_homes(source_homes)
        staging.sweep(cfg.registry_root)
        sid = staging.new_id()
        sdir = staging.dir_for(cfg.registry_root, sid, create=True)
        try:
            # raw/ = as received (attach converts it like a fresh upload);
            # root = the canonical design files (xlsx expanded, names slugged).
            dropped_as: dict[str, str] = {}  # raw/ name -> what the human called it
            for upload in files:
                if upload.filename is None:
                    raise HTTPException(400, "missing filename")
                raw_name = _sanitize_tabular_name(upload.filename)
                await _save_upload(upload, sdir / "raw" / raw_name)
                dropped_as[raw_name] = Path(upload.filename).name
            replay = _uploads_from_dir(sdir / "raw")
            sheets: dict[str, dict[str, str]] = {}
            origins: dict[str, str] = {}
            try:
                paths = await _save_tabular_uploads(replay, sdir, sheets, origins)
            finally:
                for u in replay:
                    await u.close()
            # Only the pairs that differ; a workbook's tables answer to the
            # workbook's name (whoever consumes the record sees only the tables).
            placed_names = {raw: name for raw, name in dropped_as.items() if name != raw}
            placed_names.update(
                {csv: dropped_as[book] for csv, book in origins.items() if book in dropped_as}
            )
            # The uploads' identity (sha256 of the bytes on disk + where they came
            # from). Local 📎 too — that is what makes "already the source of
            # dataset X" work for a plain drop. NOTE: a different key from the
            # local ``origins`` above (workbook provenance) and from ``sources``.
            source_origins = staging.compute_origins(
                sdir, {raw: homes_by_dropped[name] for raw, name in dropped_as.items()
                       if name in homes_by_dropped}
            )
            meta = staging.write_meta(
                sdir, [p.name for p in paths], names=placed_names, origins=source_origins
            )
            if sheets:
                # Which derived table came from which worksheet — the record has
                # to remember it, because everything downstream sees only the
                # slugged CSV names (K6). Kept on the record, not recomputed:
                # re-opening the workbook to answer would read it a second time.
                meta["sheets"] = sheets
                _write_staging_meta(sdir, meta)
        except Exception:
            shutil.rmtree(sdir, ignore_errors=True)
            raise
        return {
            "staging_id": sid,
            "sources": meta["sources"],
            "sheets": meta.get("sheets") or {},
            "origins": meta.get("origins") or [],
            # Same bytes already attached to a dataset → tell, do not stop (§6).
            "duplicates": await asyncio.to_thread(
                _origin_duplicates, cfg.registry_root, meta.get("origins") or []
            ),
            "expires_at": staging.expires_at(sdir),
        }

    @app.get("/api/staging/{staging_id}")
    async def get_staging(staging_id: str) -> dict[str, object]:
        """Is this record still live, and what does it hold? The client asks on
        reload before trusting a remembered id."""
        try:
            sdir, paths = staging.load(cfg.registry_root, staging_id)
        except staging.StagingNotFound as exc:
            raise HTTPException(404, "staging not found") from exc
        return {
            "staging_id": staging_id,
            "sources": [p.name for p in paths],
            "sheets": _staging_meta(sdir).get("sheets") or {},
            "expires_at": staging.expires_at(sdir),
        }

    @app.post("/api/staging/{staging_id}/sources", dependencies=_write_auth)
    async def select_staging_sources(
        staging_id: str, body: StagingSourcesBody
    ) -> dict[str, object]:
        """Narrow a staged record to the tables the human actually meant (K6).

        One Excel workbook becomes one table per sheet, and a real workbook
        routinely carries a chart sheet, a notes sheet and a legend — all of which
        were handed to the AI as data. This is the answer to "which sheet do you
        want to use?": the chosen names become the record's sources, so every
        later design call (inspect / skeleton / continue) reads only those, and
        the attach persists only those. Nothing is deleted — an unchosen table
        stays on disk and can be chosen again until the record expires.
        """
        try:
            sdir, _paths = staging.load(cfg.registry_root, staging_id)
        except staging.StagingNotFound as exc:
            raise HTTPException(404, "staging not found") from exc
        meta = _staging_meta(sdir)
        # The full set is what the record was created with; "sources" may already
        # be a narrowed selection, so a re-pick must widen back from disk.
        known = {p.name for p in sdir.iterdir() if p.is_file() and p.name != "meta.json"}
        chosen = [n for n in dict.fromkeys(body.sources) if n in known]
        if not chosen:
            raise HTTPException(422, "none of the requested sources belong to this staged record")
        meta["sources"] = chosen
        _write_staging_meta(sdir, meta)
        return {"staging_id": staging_id, "sources": chosen}

    @app.delete("/api/staging/{staging_id}", dependencies=_write_auth)
    async def delete_staging(staging_id: str) -> dict[str, object]:
        """Forget a record (a fresh start). Idempotent."""
        return {"deleted": staging.delete(cfg.registry_root, staging_id)}

    @app.get("/api/staging/{staging_id}/reshape")
    async def get_staging_reshape(staging_id: str) -> dict[str, object]:
        """The "表の形" screen's data (ADR source-reshape.md R4/R12): every
        source's detections, plus a spec — the human's already-applied one
        (with ``tables``/``counts``, R11) when this staging round has one,
        the machine's default judged proposal otherwise. detect()/propose()
        are deterministic but can be slow (R4) — cached on the record after
        the first call, so a second GET is instant.
        """
        try:
            sdir, paths = staging.load(cfg.registry_root, staging_id)
        except staging.StagingNotFound as exc:
            raise HTTPException(404, "staging not found") from exc
        meta = _staging_meta(sdir)
        sources = [p.name for p in paths]
        proposal = await _reshape_proposal_for_staging(sdir, meta, sources)
        reshape_meta = meta.get("reshape") if isinstance(meta.get("reshape"), dict) else {}
        applied = reshape_meta.get("spec") if isinstance(reshape_meta, dict) else None
        spec = applied if isinstance(applied, dict) else proposal["spec"]
        # R8: carry ピッカーの候補は生ソース（派生表を除く）だけ — applied 済みなら
        # meta['sources'] にその派生表名が混ざっているので取り除く。
        applied_derived = (
            set(reshape.derived_tables(applied)) if isinstance(applied, dict) else set()
        )
        raw_sources = [s for s in sources if s not in applied_derived]
        source_columns = await asyncio.to_thread(_reshape_source_columns, sdir, spec, raw_sources)
        return {
            "staging_id": staging_id,
            "detections": proposal["detections"],
            "spec": spec,
            "applied": bool(applied),
            "tables": (spec.get("tables") if applied else None) or {},
            "counts": (spec.get("counts") if applied else None) or {},
            "source_columns": source_columns,
        }

    @app.post("/api/staging/{staging_id}/reshape", dependencies=_write_auth)
    async def apply_staging_reshape(
        staging_id: str, body: ReshapeSpecBody
    ) -> dict[str, object]:
        """"ととのえて進む" (R12): validate the judged spec (R6), apply it, and
        make the derived tables ordinary staged sources (R7: raw ∪ derived, raw
        first). A re-POST (the human edited the 判断表 and re-applied) drops the
        PRIOR round's derived files first, so a group they just disabled does
        not leave its old file lying around as a phantom source.
        """
        try:
            sdir, _paths = staging.load(cfg.registry_root, staging_id)
        except staging.StagingNotFound as exc:
            raise HTTPException(404, "staging not found") from exc
        errors = reshape.validate_spec(body.spec)
        if errors:
            raise _coded_error(422, "reshape.invalid_spec", "; ".join(errors))
        # R19 (GET→edit→POST re-apply loop): drop the request's own echoed
        # tables/counts before this round's apply() — otherwise a table this
        # round no longer produces (a disabled pivot group) seeds tables_out/
        # counts_out from the stale entry and survives as a phantom, even
        # though prior_derived below just deleted its file.
        spec = {**body.spec}
        spec.pop("tables", None)
        spec.pop("counts", None)
        meta = _staging_meta(sdir)
        reshape_meta = meta.get("reshape") if isinstance(meta.get("reshape"), dict) else {}
        prior_spec = reshape_meta.get("spec") if isinstance(reshape_meta, dict) else None
        prior_derived = (
            set(reshape.derived_tables(prior_spec)) if isinstance(prior_spec, dict) else set()
        )
        # R3/R7/R9/R10: table names must be bare filenames and must never collide
        # with a RAW source already staged here (the prior round's OWN derived
        # output doesn't count — this re-apply is about to replace it) — checked
        # BEFORE anything is deleted, so a rejected spec leaves the record untouched.
        raw_sources = [s for s in (meta.get("sources") or []) if s not in prior_derived]
        safety_errors = _reshape_spec_safety_errors(spec, raw_sources)
        if safety_errors:
            raise _coded_error(422, "reshape.invalid_spec", "; ".join(safety_errors))
        # R14 の staging 版: 人が編集した spec が、いま持っている生ソースのヘッダに
        # 対してまだ通るかを apply() の前に確かめる — 例えば carry に別ソースの
        # 列を紛れ込ませた op は自分のソースのヘッダに無い列を参照していて失効
        # している。ここで拒めば、何も削除・書き込みしないまま 422 で返せる。
        for idx, op in enumerate(spec.get("ops") or []):
            source_name = op.get("source")
            header = (
                await asyncio.to_thread(_reshape_header, sdir / str(source_name), op)
                if source_name
                else None
            )
            if header is None:
                raise _coded_error(
                    422,
                    "reshape.op_stale",
                    f"reshape.op_stale: source {source_name!r} missing (ops[{idx}])",
                )
            reason = reshape.check_op_against_header(op, header)
            if reason:
                raise _coded_error(422, "reshape.op_stale", reason)
        for name in prior_derived:
            (sdir / name).unlink(missing_ok=True)
        try:
            applied = await asyncio.to_thread(reshape.apply, spec, sdir, sdir)
        except _RESHAPE_APPLY_ERRORS as exc:
            raise _coded_error(422, "reshape.conservation", str(exc)) from exc
        reshape_meta = dict(reshape_meta) if isinstance(reshape_meta, dict) else {}
        reshape_meta["spec"] = applied
        reshape_meta["applied_at"] = datetime.now(UTC).isoformat()
        meta["reshape"] = reshape_meta
        meta["sources"] = list(dict.fromkeys([*raw_sources, *reshape.derived_tables(applied)]))
        _write_staging_meta(sdir, meta)
        source_columns = await asyncio.to_thread(
            _reshape_source_columns, sdir, applied, raw_sources
        )
        return {
            "staging_id": staging_id,
            "spec": applied,
            "applied": True,
            "tables": applied.get("tables", {}),
            "counts": applied.get("counts", {}),
            "sources": meta["sources"],
            "source_columns": source_columns,
        }

    @app.delete("/api/staging/{staging_id}/reshape", dependencies=_write_auth)
    async def delete_staging_reshape(staging_id: str) -> dict[str, object]:
        """"このまま進む": drop the applied spec + its derived tables; the raw
        tables stay exactly as staged before reshape ran. The cached detection
        proposal is kept (the raw files it describes are unchanged) so a later
        re-entry to the screen does not re-pay the detect() cost.
        """
        try:
            sdir, _paths = staging.load(cfg.registry_root, staging_id)
        except staging.StagingNotFound as exc:
            raise HTTPException(404, "staging not found") from exc
        meta = _staging_meta(sdir)
        reshape_meta = meta.get("reshape") if isinstance(meta.get("reshape"), dict) else None
        applied_spec = reshape_meta.get("spec") if isinstance(reshape_meta, dict) else None
        removed: list[str] = []
        if isinstance(applied_spec, dict):
            derived = reshape.derived_tables(applied_spec)
            for name in derived:
                (sdir / name).unlink(missing_ok=True)
            removed = derived
            derived_set = set(derived)
            meta["sources"] = [s for s in (meta.get("sources") or []) if s not in derived_set]
        if isinstance(reshape_meta, dict) and "spec" in reshape_meta:
            reshape_meta = dict(reshape_meta)
            reshape_meta.pop("spec", None)
            reshape_meta.pop("applied_at", None)
            if reshape_meta:
                meta["reshape"] = reshape_meta
            else:
                meta.pop("reshape", None)
        _write_staging_meta(sdir, meta)
        return {"staging_id": staging_id, "removed": removed, "sources": meta.get("sources") or []}

    # ------------------------------------------------------------------
    # Single-user on-disk appdata (ADR app-data-on-disk.md): Ask
    # chat threads + app settings, for asterism-local only. Everything but
    # GET /api/appdata/info 404s in the shared/hosted api (cfg.single_user
    # is False there, and appdata_root is None), so this is a strict
    # addition — the info probe is what lets the SPA branch on it.

    def _reject_if_content_length_exceeds(request: Request, limit: int) -> None:
        """Cheap pre-check before reading the body into memory: when the
        client sends ``Content-Length`` and it already exceeds the limit,
        413 immediately instead of buffering megabytes just to throw them
        away. Missing/unparsable header falls through — the caller still
        enforces the limit on the serialized body afterwards."""
        raw = request.headers.get("content-length")
        if raw is None:
            return
        try:
            declared = int(raw)
        except ValueError:
            return
        if declared > limit:
            raise HTTPException(413, f"body is {declared} bytes, over the {limit} limit")

    @app.get("/api/appdata/info")
    async def appdata_info() -> dict[str, object]:
        """Always 200 — the UI's only signal for "do I have a disk home?".
        ``home`` is the appdata root's parent (the data home), not the
        appdata dir itself, to match what a human recognizes from the app.
        ``mcp_url`` is the endpoint to register in an external AI client, or
        null when this process serves none (``--no-mcp``, or a shared api)."""
        if not cfg.single_user or cfg.appdata_root is None:
            return {"single_user": False, "home": None, "mcp_url": None}
        return {
            "single_user": True,
            "home": str(cfg.appdata_root.parent),
            "mcp_url": cfg.mcp_url,
        }

    def _appdata_root_or_404() -> Path:
        if not cfg.single_user or cfg.appdata_root is None:
            raise HTTPException(404, "appdata is only available in single-user mode")
        return cfg.appdata_root

    @app.get("/api/appdata/ask/threads")
    async def appdata_list_threads() -> dict[str, object]:
        root = _appdata_root_or_404()
        return {"threads": appdata.read_threads(root)}

    @app.put("/api/appdata/ask/threads/{thread_id}", dependencies=_write_auth)
    async def appdata_put_thread(thread_id: str, request: Request) -> dict[str, object]:
        root = _appdata_root_or_404()
        _reject_if_content_length_exceeds(request, appdata.MAX_THREAD_BYTES)
        try:
            payload = await request.json()
        except ValueError as exc:
            raise HTTPException(400, "body must be JSON") from exc
        if not isinstance(payload, dict):
            raise HTTPException(400, "thread body must be a JSON object")
        try:
            appdata.write_thread(root, thread_id, payload)
        except appdata.InvalidThreadId as exc:
            raise HTTPException(400, str(exc)) from exc
        except (appdata.ThreadTooLarge, appdata.TooManyThreads) as exc:
            raise HTTPException(413, str(exc)) from exc
        return {"saved": True}

    @app.delete("/api/appdata/ask/threads/{thread_id}", dependencies=_write_auth)
    async def appdata_delete_thread(thread_id: str) -> dict[str, object]:
        root = _appdata_root_or_404()
        try:
            deleted = appdata.delete_thread(root, thread_id)
        except appdata.InvalidThreadId as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"deleted": deleted}

    # design-consult-chat.md D2: the same mechanism as the Ask threads above,
    # under the `consult` namespace, so a design-consult conversation persists
    # to disk in single-user mode exactly like an Ask thread does.
    @app.get("/api/appdata/consult/threads")
    async def appdata_list_consult_threads() -> dict[str, object]:
        root = _appdata_root_or_404()
        return {"threads": appdata.read_threads(root, namespace=appdata.CONSULT_DIRNAME)}

    @app.put("/api/appdata/consult/threads/{thread_id}", dependencies=_write_auth)
    async def appdata_put_consult_thread(thread_id: str, request: Request) -> dict[str, object]:
        root = _appdata_root_or_404()
        _reject_if_content_length_exceeds(request, appdata.MAX_THREAD_BYTES)
        try:
            payload = await request.json()
        except ValueError as exc:
            raise HTTPException(400, "body must be JSON") from exc
        if not isinstance(payload, dict):
            raise HTTPException(400, "thread body must be a JSON object")
        try:
            appdata.write_thread(root, thread_id, payload, namespace=appdata.CONSULT_DIRNAME)
        except appdata.InvalidThreadId as exc:
            raise HTTPException(400, str(exc)) from exc
        except (appdata.ThreadTooLarge, appdata.TooManyThreads) as exc:
            raise HTTPException(413, str(exc)) from exc
        return {"saved": True}

    @app.delete("/api/appdata/consult/threads/{thread_id}", dependencies=_write_auth)
    async def appdata_delete_consult_thread(thread_id: str) -> dict[str, object]:
        root = _appdata_root_or_404()
        try:
            deleted = appdata.delete_thread(root, thread_id, namespace=appdata.CONSULT_DIRNAME)
        except appdata.InvalidThreadId as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"deleted": deleted}

    @app.get("/api/appdata/settings")
    async def appdata_get_settings() -> dict[str, object]:
        root = _appdata_root_or_404()
        return {"settings": appdata.read_settings(root)}

    @app.put("/api/appdata/settings", dependencies=_write_auth)
    async def appdata_put_settings(request: Request) -> dict[str, object]:
        root = _appdata_root_or_404()
        _reject_if_content_length_exceeds(request, appdata.MAX_SETTINGS_BYTES)
        try:
            payload = await request.json()
        except ValueError as exc:
            raise HTTPException(400, "body must be JSON") from exc
        if not isinstance(payload, dict):
            raise HTTPException(400, "settings body must be a JSON object")
        # 適性検査の結果（aptitude）は検査のジョブだけが書く。PUT の中身は捨て、今のを保つ
        payload.pop("aptitude", None)
        kept = appdata.read_settings(root).get("aptitude")
        if isinstance(kept, dict):
            payload["aptitude"] = kept
        try:
            appdata.write_settings(root, payload)
        except appdata.SettingsTooLarge as exc:
            raise HTTPException(413, str(exc)) from exc
        # 取り込み元の目録（ストアの写し）を今の設定に合わせる。失敗しても保存は成功のまま。
        from asterism_api import source_catalog

        await source_catalog.project(
            getattr(request.app.state, "client", None), root, at=datetime.now(UTC).isoformat()
        )
        return {"saved": True}

    @app.get("/api/source-catalog", dependencies=_write_auth)
    async def source_catalog_list() -> dict[str, object]:
        """取り込み元の目録（設定の説明の部分だけ・起動コマンドは含まない）。設定から今の行を
        作って返す。単一ユーザーモードだけ。"""
        from asterism_api import source_catalog

        rows = source_catalog.describe_root(_appdata_root_or_404())
        return {"sources": rows, "count": len(rows)}

    @app.post("/api/inspect")
    async def inspect_csvs(
        files: list[UploadFile] = File(
            default=[], description="Source file(s) to inspect (CSV or JSON)"
        ),
        staging_id: str = Form(
            default="",
            description="A staged source (POST /api/staging) to read INSTEAD of files.",
        ),
        fk: list[str] = Query(
            default=[], description="Foreign-key hint column (repeatable, e.g. SID)"
        ),
    ) -> Response:
        """Phase 4 (M0): run step0's structure inspection and return its Markdown.

        No LLM and no API key — step0's inspect path is dependency-free. The
        uploads are written to a throwaway temp dir, inspected, then discarded;
        nothing is persisted (dataset persistence arrives in M1). CSV and JSON
        sources are dispatched per file by extension (#19). Filenames are
        canonicalized (:func:`_sanitize_tabular_name`) and echoed back in the
        ``X-Asterism-Source-Names`` header so the client knows the names the
        design's ``rml:source`` must use. The ``X-Asterism-Dialects`` header carries
        the structured detected dialect of every NON-default source (encoding /
        delimiter / collapse / skip_rows / origin) for the wizard "read settings"
        panel — a clean-CSV set yields ``{}`` and the panel stays hidden (ADR
        source-dialect.md). A file the inspector cannot decode or parse is a 422 (a
        readable message, not a traceback) — dialect detection normally prevents this.
        """
        sheets: dict[str, dict[str, str]] = {}
        work, paths, owned = await _design_sources(
            cfg.registry_root,
            files,
            staging_id or None,
            prefix="asterism-inspect-",
            sheets_out=sheets,
        )
        # R22: derived tables (this staging round's reshape output) get a
        # row cap — they are machine-generated, so a head sample decides
        # their type as well as a full scan does. Raw sources (no reshape,
        # or files-only with no staging_id) keep no cap.
        derived_names = _reshape_derived_names_for_staging(work) if staging_id else set()
        try:
            try:
                inspections, fks = inspect_source_set(
                    paths,
                    fk_hint_columns=fk or None,
                    max_rows_by_name=_reshape_inspect_max_rows_by_name(derived_names),
                )
            except UnicodeDecodeError as exc:
                raise HTTPException(
                    422,
                    f"ソースをテキストとして読み取れませんでした ({exc.encoding} として"
                    f"デコード不能)。エンコーディングが異なる可能性があります: {exc}",
                ) from exc
            except csv.Error as exc:
                raise HTTPException(422, f"ソースを表として解析できませんでした: {exc}") from exc
            markdown = render_markdown(inspections, fks)
            # {source: [{name, line, text, named}]} for a source with a
            # still-dropped preamble the wizard's "record it" answer would
            # broadcast — only what a per-line rename screen (S2) needs, empty
            # for a clean source and absent entirely when no source has one.
            # Computed here (inside the try, before the temp dir is removed
            # below) because it re-reads each source's own preamble lines.
            preamble_header = _preamble_header_json(inspections, paths)
            # {source: [detection, …]} for the "表の形" screen's entry point
            # (ADR source-reshape.md R4/R12/R19) — detections only, small;
            # the default judged spec is its own call (GET
            # /api/staging/{id}/reshape). A staged source set reuses the SAME
            # cache that screen fills — a 155MB source's detect() takes ~40s,
            # so this call must not pay it a second time. A files= (legacy, no
            # staging_id) call has nowhere to cache it and recomputes every time.
            if staging_id:
                reshape_staging_meta = _staging_meta(work)
                reshape_proposal = await _reshape_proposal_for_staging(
                    work, reshape_staging_meta, [p.name for p in paths]
                )
                reshape_detections = reshape_proposal["detections"]
            else:
                reshape_detections = await asyncio.to_thread(_compute_reshape_detections, paths)
        finally:
            if owned:
                shutil.rmtree(work, ignore_errors=True)
        headers = {
            "X-Asterism-Source-Names": ",".join(p.name for p in paths),
            # Structured detected dialects for the wizard "read settings" panel
            # (ADR source-dialect.md); non-default sources only, clean set → {}.
            "X-Asterism-Dialects": _dialects_header_json(inspections),
            # Real example values per column, so the "read check" screen has
            # something to check for the formats the browser cannot parse
            # (.xlsx / .json) — KZ-A-08.
            "X-Asterism-Samples": _samples_header_json(inspections),
            "X-Asterism-Preamble": preamble_header,
            # {source: {column: base}} — columns holding full IRIs with a shared base.
            "X-Asterism-Iri-Bases": _iri_bases_header_json(inspections),
        }
        reshape_encoded = json.dumps(reshape_detections, separators=(",", ":"))
        if len(reshape_encoded) <= _SAMPLES_HEADER_BUDGET:
            headers["X-Asterism-Reshape"] = reshape_encoded
        if sheets:
            # {derived csv: {from, sheet}} — only for workbooks that produced more
            # than one table, i.e. exactly when K6 says to ask which one to use.
            # Same budget as the samples header, and for the same reason: a
            # workbook with dozens of long (escaped, so 6x) sheet titles must
            # degrade to "no sheet chooser", never to a response the server
            # cannot send at all.
            encoded = json.dumps(sheets, separators=(",", ":"))
            if len(encoded) <= _SAMPLES_HEADER_BUDGET:
                headers["X-Asterism-Sheets"] = encoded
        return Response(content=markdown, media_type="text/markdown", headers=headers)

    @app.post("/api/models/available")
    def models_available(body: ModelsAvailableBody) -> JSONResponse:
        """List the models a user-brought key can use (model picker #②).

        ``anthropic`` → Anthropic ``models.list()``; openai-compatible →
        ``client.models.list()``. The key is used only for this call and never
        stored (D7). Falls back to the operator's server-side key when the body
        omits one (so the picker works without typing a key on an instance that
        opted in). Sync ``def`` so FastAPI runs the blocking SDK call in a
        threadpool. No write-auth — same trust model as propose (the caller's own
        key). ``api_base`` is SSRF-guarded for openai-compatible providers.
        """
        provider = (body.provider or "anthropic").strip().lower()
        api_key = body.api_key
        api_base = body.api_base
        if _is_copilot(provider):
            # キー無し・base 無し。単一ユーザー限定。CLI 不在・未ログインは detail.code。
            if not cfg.single_user:
                raise _copilot_unavailable()
            try:
                return JSONResponse(
                    {"models": list_available_models(provider)}
                )
            except CopilotUnavailableError as exc:
                raise _copilot_error(exc) from exc
            except Exception as exc:
                raise HTTPException(
                    502,
                    {"code": "copilot_error", "message": f"could not list models: {exc}"},
                ) from exc
        if provider in _FIXED_BASE_PROVIDERS:
            api_base = None  # gemini: base は固定（利用者指定は無視）
        if not api_key:
            # Fall back to the operator's shared key. For openai-compatible the
            # shared key is PINNED to one endpoint, so it must never be sent to a
            # different api_base. When the request explicitly names another
            # endpoint (e.g. a local LM Studio / Ollama at localhost), keep the
            # user's endpoint and DON'T borrow the shared key — otherwise we would
            # silently query the pinned provider (Sakura etc.) and return the
            # wrong model list. When the request omits api_base, adopt the pinned
            # one so the picker still works key-lessly against the shared endpoint.
            resolved_key, pinned = server_keys.resolve(provider, cfg.registry_root)
            request_base = (api_base or "").strip()
            if pinned and request_base and request_base.rstrip("/") != pinned.rstrip("/"):
                pass  # user named a different endpoint → use it as-is, no shared key
            else:
                api_key = resolved_key
                if pinned:
                    api_base = pinned
        if api_base and provider not in ("", "anthropic", "claude"):
            _validate_llm_api_base(api_base)
        try:
            models = list_available_models(provider, api_key=api_key, api_base=api_base)
        except HTTPException:
            raise
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:  # network / auth / provider-side failure
            raise HTTPException(502, f"could not list models: {exc}") from exc
        return JSONResponse({"models": models})

    @app.get("/api/llm/capabilities")
    def llm_capabilities() -> JSONResponse:
        """この api で使える LLM 経路の可否（認証不要・read-only）。

        ``copilot_subscription`` は単一ユーザー（``ASTERISM_SINGLE_USER=1``）のときだけ true。
        CLI の有無・ログイン状態はここでは調べない（``/api/models/available`` が返す）。"""
        return JSONResponse({"copilot_subscription": bool(cfg.single_user)})

    @app.get("/api/llm/server-keys")
    def llm_server_keys() -> JSONResponse:
        """Which providers have an operator-configured server-side key.

        Booleans only — never the key. Lets the UI let a user proceed (and fetch
        models / Ask / propose) without typing a key when the server already has
        one for that provider. Read-open (reveals no secret); all-false unless a
        key was set via env or ``POST /api/llm/server-keys`` (opt-in).

        ``default_models`` rides along (non-secret): with it a browser whose model
        registry is empty can use a shared key straight away, instead of being
        asked to pick a provider and type a model id before anything works."""
        return JSONResponse(
            {
                "providers": server_keys.configured_providers(cfg.registry_root),
                "default_models": _default_llm_models(),
            }
        )

    @app.post("/api/llm/server-keys", dependencies=_write_auth)
    def set_llm_server_key(body: ServerKeyBody) -> JSONResponse:
        """Set (blank key = clear) the shared server-side key for a provider.

        Write-gated (login + ``ASTERISM_API_TOKEN``) — same trust as the other
        write routes (on the deployed box the SPA sends the token for any
        logged-in user). Persisted server-side and never returned. For
        openai-compatible the ``api_base`` is required + SSRF-guarded and gets
        pinned to the key. Returns the updated booleans (never the key)."""
        provider = (body.provider or "").strip().lower()
        if provider not in server_keys.PROVIDERS:
            raise HTTPException(400, f"unknown provider: {body.provider!r}")
        key = (body.api_key or "").strip()
        base = (body.api_base or "").strip() or None
        if key and provider == "openai-compatible":
            if not base:
                raise HTTPException(
                    400, "openai-compatible の共有キーには endpoint (api_base) が必要です"
                )
            _validate_llm_api_base(base)
        try:
            server_keys.set_server_key(cfg.registry_root, provider, key, base)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse({"providers": server_keys.configured_providers(cfg.registry_root)})

    @app.post("/api/propose")
    async def propose(
        files: list[UploadFile] = File(
            default=[], description="Source file(s) to model (CSV or JSON)"
        ),
        staging_id: str = Form(
            default="",
            description="A staged source (POST /api/staging) to read INSTEAD of files.",
        ),
        domain: str = Form(
            default="",
            description="Domain hint (Markdown). Optional — improves quality but not required.",
        ),
        language: str = Form(
            default="",
            description=(
                "Output language for the proposal's human-readable prose (e.g. 'ja'). "
                "Empty → English. Headings / identifiers / code stay English."
            ),
        ),
        dialects: str = Form(
            default="",
            description=(
                "Optional JSON of per-source read-dialect overrides (ADR source-"
                "dialect.md) — {source: {encoding?, delimiter?, collapse?, skip_rows?}}. "
                "Empty → auto-detected dialects only (byte-identical to today)."
            ),
        ),
        fk: list[str] = Query(default=[], description="FK hint column (repeatable)"),
        autocorrect: int | None = Query(
            default=None,
            description=(
                "Self-correction rounds (TODO ④): propose auto-fixes the design against "
                "the real source + Tier-0 signatures for up to N refine rounds. Absent → "
                "server default (ASTERISM_AUTOCORRECT_ROUNDS); 0 = plain propose."
            ),
        ),
        x_api_key: str | None = Header(
            default=None,
            description="User-brought API key (D7: used for this run only, never stored)",
        ),
        x_llm_provider: str | None = Header(
            default=None,
            description="LLM provider (anthropic | openai | openai-compatible); absent → anthropic",
        ),
        x_llm_model: str | None = Header(default=None, description="Model id override"),
        x_llm_api_base: str | None = Header(
            default=None, description="Custom base URL (OpenAI-compatible, e.g. Sakura AI Engine)"
        ),
        x_llm_max_tokens: str | None = Header(
            default=None,
            description="Output-token cap override (positive integer); absent → provider default",
        ),
    ) -> JSONResponse:
        """Phase 4 (M1a): start an async schema-proposal job; return its job_id.

        The proposal call takes minutes, so we return immediately and stream
        lifecycle events from ``GET /api/jobs/{job_id}/stream`` (SSE). The CSVs
        are copied into a temp dir whose lifetime spans the job. The API key
        (header ``X-API-Key``) is used only to build the LLM client for this run
        and is never persisted (D7).
        """
        # Parse (and 400/422 on) the cap header + dialect overrides BEFORE the upload
        # dir exists so a bad value cannot leak a temp dir.
        max_tokens = _llm_max_tokens(x_llm_max_tokens)
        dialect_overrides = _parse_dialect_overrides(dialects)

        work, paths, owned = await _design_sources(
            cfg.registry_root, files, staging_id or None, prefix="asterism-propose-"
        )
        tmpdir = str(work)

        provider, model, api_base, key = _llm_coords(
            x_api_key, x_llm_provider, x_llm_model, x_llm_api_base, cfg.registry_root
        )
        llm = _resolve_llm(provider, model, api_base, key, max_tokens=max_tokens)
        fk_cols = fk or None
        rounds = cfg.autocorrect_rounds if autocorrect is None else max(0, autocorrect)

        async def propose_job(
            emit: Callable[..., None], should_cancel: Callable[[], bool]
        ) -> dict[str, object]:
            # The self-correction loop (TODO ④) is a blocking, synchronous orchestrator;
            # run it in ONE worker thread and bridge its per-round progress back onto the
            # event loop via call_soon_threadsafe (emit is ONLY safe from the loop, never
            # from the worker thread — jobs.py). Usage is recorded per LLM call inside the
            # thread (best-effort file append, safe off-loop). The temp source dir the
            # loop validates against is cleaned up here, AFTER the loop returns.
            loop = asyncio.get_running_loop()

            def on_progress(data: dict[str, object]) -> None:
                loop.call_soon_threadsafe(lambda: emit(**data))

            def on_llm_call(feature: str) -> None:
                _record_llm_usage(cfg.registry_root, feature, provider, llm, model)

            # In-call progress from the LLM client itself (multi-generation
            # continuations / auto-downgrade notes), bridged thread→loop like
            # on_progress. Message style matches design_loop's Japanese frames.
            def on_generation(current: int, total: int) -> None:
                loop.call_soon_threadsafe(
                    lambda: emit(phase="llm", message=f"モデル生成中 (パート {current}/{total})")
                )

            def on_note(note: str) -> None:
                loop.call_soon_threadsafe(lambda: emit(phase="llm", message=note))

            _arm_llm_callbacks(
                llm,
                should_cancel=should_cancel,
                on_generation=on_generation,
                on_note=on_note,
            )

            try:
                result = await asyncio.to_thread(
                    design_loop.run_design_loop,
                    list(paths),
                    domain,
                    Path(tmpdir),
                    fk_hint_columns=fk_cols,
                    llm=llm,
                    max_rounds=rounds,
                    on_progress=on_progress,
                    on_llm_call=on_llm_call,
                    language=language or None,
                    should_cancel=should_cancel,
                    dialect_overrides=dialect_overrides,
                    iri_base=cfg.iri_base,
                )
            finally:
                if owned:
                    shutil.rmtree(tmpdir, ignore_errors=True)
            return {
                "proposal_md": result.proposal_md,
                "inspection_md": result.csv_inspection_md,
                "metadata": result.metadata,
                # The canonicalized upload names (== the rml:source names the design
                # references — non-ASCII instrument filenames are slugged on save).
                "source_files": [p.name for p in paths],
                # Additive self-correction summary (TODO ④). Absent fields keep the
                # response backward-compatible with clients that only read proposal_md.
                "autocorrect": {
                    "enabled": rounds > 0,
                    "converged": result.converged,
                    "terminal_reason": result.terminal_reason,
                    "initial_issue_count": result.initial_issue_count,
                    "final_issue_count": len(result.remaining_issues),
                    "rounds": [
                        {"n": r.n, "issue_count": r.issue_count, "categories": r.categories}
                        for r in result.rounds
                    ],
                    "remaining_issues": result.remaining_issues,
                    "tabular_only": result.tabular_only,
                    "coverage_dropped": result.coverage_dropped,
                },
            }

        jobs: JobManager = app.state.jobs
        job_id = jobs.start_coro(propose_job)
        return JSONResponse({"job_id": job_id}, status_code=202)

    @app.post("/api/design/column-meanings")
    async def design_column_meanings(
        files: list[UploadFile] = File(
            default=[], description="Source file(s) to read (CSV or JSON)"
        ),
        staging_id: str = Form(
            default="",
            description="A staged source (POST /api/staging) to read INSTEAD of files.",
        ),
        domain: str = Form(default="", description="Domain hint (Markdown). Optional."),
        language: str = Form(
            default="", description="Output language for the meanings (e.g. 'ja')."
        ),
        dialects: str = Form(
            default="",
            description="Per-source read-dialect overrides as JSON (ADR source-dialect.md).",
        ),
        x_api_key: str | None = Header(default=None),
        x_llm_provider: str | None = Header(default=None),
        x_llm_model: str | None = Header(default=None),
        x_llm_api_base: str | None = Header(default=None),
        x_llm_max_tokens: str | None = Header(default=None),
    ) -> JSONResponse:
        """Stage 0 of a staged design: what does each COLUMN mean?

        ADR meaning-before-identity. Runs BEFORE the skeleton and needs none of
        it: the meaning and the unit of a column are decided by the data, and
        they are the same whatever design is later built on them. Returns a
        job_id immediately; the SSE done payload carries
        ``{meanings: [{source, column, label?, unit?}]}``. The person corrects
        those, and they ride /api/propose/continue as ``column_meanings`` (and
        are stored per dataset once one exists).

        No dataset is read or written, so no write-auth gate — the same posture
        as /api/propose and /api/design/consult. The API key is used only for
        this run and never persisted (D7).
        """
        max_tokens = _llm_max_tokens(x_llm_max_tokens)
        dialect_overrides = _parse_dialect_overrides(dialects)

        work, paths, owned = await _design_sources(
            cfg.registry_root, files, staging_id or None, prefix="asterism-meanings-"
        )
        tmpdir = str(work)

        provider, model, api_base, key = _llm_coords(
            x_api_key, x_llm_provider, x_llm_model, x_llm_api_base, cfg.registry_root
        )
        llm = _resolve_llm(provider, model, api_base, key, max_tokens=max_tokens)

        async def meanings_job(
            emit: Callable[..., None], should_cancel: Callable[[], bool]
        ) -> dict[str, object]:
            loop = asyncio.get_running_loop()

            def on_generation(current: int, total: int) -> None:
                loop.call_soon_threadsafe(
                    lambda: emit(phase="llm", message=f"モデル生成中 (パート {current}/{total})")
                )

            def on_note(note: str) -> None:
                loop.call_soon_threadsafe(lambda: emit(phase="llm", message=note))

            _arm_llm_callbacks(
                llm, should_cancel=should_cancel, on_generation=on_generation, on_note=on_note
            )
            effective = await asyncio.to_thread(_effective_dialects, list(paths), dialect_overrides)
            emit(phase="meanings", message="項目の意味を読み取り中")
            try:
                result = await asyncio.to_thread(
                    propose_column_meanings,
                    list(paths),
                    domain,
                    llm=llm,
                    language=language or None,
                    dialects=effective,
                )
                _record_llm_usage(cfg.registry_root, "propose.meanings", provider, llm, model)
            finally:
                if owned:
                    shutil.rmtree(tmpdir, ignore_errors=True)
            return {
                "meanings": result.meanings,
                "rejected": result.rejected,
                "source_files": [p.name for p in paths],
            }

        jobs: JobManager = app.state.jobs
        job_id = jobs.start_coro(meanings_job)
        return JSONResponse({"job_id": job_id}, status_code=202)

    @app.post("/api/propose/skeleton")
    async def propose_skeleton_endpoint(
        files: list[UploadFile] = File(
            default=[], description="Source file(s) to model (CSV or JSON)"
        ),
        staging_id: str = Form(
            default="",
            description="A staged source (POST /api/staging) to read INSTEAD of files.",
        ),
        domain: str = Form(default="", description="Domain hint (Markdown). Optional."),
        language: str = Form(
            default="",
            description="Output language for prose (e.g. 'ja'); headings/identifiers stay English.",
        ),
        dialects: str = Form(
            default="",
            description="Per-source read-dialect overrides as JSON (ADR source-dialect.md).",
        ),
        skeleton: str = Form(
            default="",
            description="Rethink: the design now on the gate screen, as a JSON object. "
            "Given, this call REPAIRS that design instead of writing a new one.",
        ),
        baseline_skeleton: str = Form(
            default="",
            description="Rethink: what the AI last returned, as a JSON object. The "
            "difference from `skeleton` is what a person typed, and is pinned.",
        ),
        rethink: str = Form(
            default="",
            description="Rethink: the change the person asked for, in their own words.",
        ),
        fk: list[str] = Query(default=[], description="FK hint column (repeatable)"),
        x_api_key: str | None = Header(default=None),
        x_llm_provider: str | None = Header(default=None),
        x_llm_model: str | None = Header(default=None),
        x_llm_api_base: str | None = Header(default=None),
        x_llm_max_tokens: str | None = Header(default=None),
    ) -> JSONResponse:
        """Phase 2b (job 1 of 2): generate the mapping SKELETON for human review —
        which source becomes which class, keyed by which column(s) — WITHOUT any
        property or prose. Returns a job_id immediately; the SSE done payload carries
        ``{skeleton, inspection_md, metadata}``. The human confirms/edits the
        skeleton, then re-attaches the source and POSTs it to /api/propose/continue.
        The API key is used only for this run and never persisted (D7)."""
        max_tokens = _llm_max_tokens(x_llm_max_tokens)
        dialect_overrides = _parse_dialect_overrides(dialects)
        # 「AI にもう一度考えさせる」(S4)。骨格が来ていれば、これは作り直しでは
        # なく修理の依頼 — いま画面にある設計を出発点に、注文の箇所だけ直させる。
        current_skeleton = _optional_json_object(skeleton, "skeleton")
        baseline = _optional_json_object(baseline_skeleton, "baseline_skeleton")
        pinned = human_pinned_edits(baseline, current_skeleton)

        work, paths, owned = await _design_sources(
            cfg.registry_root, files, staging_id or None, prefix="asterism-skeleton-"
        )
        tmpdir = str(work)

        provider, model, api_base, key = _llm_coords(
            x_api_key, x_llm_provider, x_llm_model, x_llm_api_base, cfg.registry_root
        )
        llm = _resolve_llm(provider, model, api_base, key, max_tokens=max_tokens)
        fk_cols = fk or None

        async def skeleton_job(
            emit: Callable[..., None], should_cancel: Callable[[], bool]
        ) -> dict[str, object]:
            loop = asyncio.get_running_loop()

            def on_generation(current: int, total: int) -> None:
                loop.call_soon_threadsafe(
                    lambda: emit(phase="llm", message=f"モデル生成中 (パート {current}/{total})")
                )

            def on_note(note: str) -> None:
                loop.call_soon_threadsafe(lambda: emit(phase="llm", message=note))

            _arm_llm_callbacks(
                llm, should_cancel=should_cancel, on_generation=on_generation, on_note=on_note
            )
            # Detection + the human's corrections, field by field. The overrides alone
            # are NOT the read rules: they carry only what the person edited, so
            # passing them raw made this stage read a cp932 source as utf-8-sig.
            effective = await asyncio.to_thread(_effective_dialects, list(paths), dialect_overrides)
            emit(phase="skeleton", message="骨格を生成中")
            try:
                result = await asyncio.to_thread(
                    propose_skeleton,
                    list(paths),
                    domain,
                    llm=llm,
                    language=language or None,
                    fk_hint_columns=fk_cols,
                    dialects=effective,
                    iri_base=cfg.iri_base,
                    current_skeleton=current_skeleton,
                    baseline_skeleton=baseline,
                    request=rethink or None,
                )
                _record_llm_usage(cfg.registry_root, "propose", provider, llm, model)
                # Deterministic evidence for the human gate (LLM-free): key
                # uniqueness / collisions / real ID previews / fix candidates,
                # computed against the SAME dialect-read sources. Best-effort —
                # a failure here must never cost the (paid) skeleton itself.
                skeleton = result.skeleton
                # 機械の下書きの中の「名前が違うだけの同じ受け口」[同じ鍵・
                # owns なしの組] は、人に見せる前に先頭の 1 つへ畳む。人の編集や
                # 宣言つきの種類には触らない — ゲートの双子警告はそちらのために
                # 残る [利用者問い 2026-08-31]。
                skeleton, folded = fold_twin_kinds(skeleton)
                if folded:
                    emit(
                        phase="skeleton",
                        message=f"同じ鍵の重複した種類を畳みました: {', '.join(folded)}",
                    )
                try:
                    annotations = await asyncio.to_thread(
                        annotate_skeleton,
                        skeleton,
                        list(paths),
                        dialects=effective,
                        iri_base=cfg.iri_base,
                    )
                    # Before the human ever sees a "measurement-only key"
                    # caution: the same evidence that would raise it already
                    # proves a safe alternative when one exists — swap it in
                    # deterministically and re-annotate so uniqueness / ID
                    # previews / candidates all reflect the NEW key. Never
                    # applied to a human-edited skeleton (that only happens on
                    # /api/propose/skeleton/validate, which never calls this).
                    # 人が自分で書いた ID には触らない — 「判断は残っていない」
                    # という前提が、その map だけ成り立たない(N6)。
                    skeleton, key_fixes = await asyncio.to_thread(
                        partial(apply_key_safety_fix, keep=set(pinned)),
                        skeleton,
                        annotations,
                    )
                    if key_fixes:
                        annotations = await asyncio.to_thread(
                            annotate_skeleton,
                            skeleton,
                            list(paths),
                            dialects=effective,
                            iri_base=cfg.iri_base,
                        )
                        for name, record in key_fixes.items():
                            map_ann = annotations.get("maps", {}).get(name)
                            if isinstance(map_ann, dict):
                                map_ann["applied_key_fix"] = record
                except Exception as exc:  # pragma: no cover — defensive
                    logger.warning("skeleton annotation failed: %s", exc)
                    # A key swap with no evidence to show for it is worse than
                    # no swap: if re-annotation (pass 2) failed, `skeleton` may
                    # already hold the SWAPPED key while `annotations` (and the
                    # `applied_key_fix` record inside it) is about to be
                    # dropped below. Never ship an unexplained key change —
                    # fall back to the AI's original (twin-folded) skeleton.
                    skeleton, _refolded = fold_twin_kinds(result.skeleton)
                    annotations = None
            finally:
                if owned:
                    shutil.rmtree(tmpdir, ignore_errors=True)
            return {
                "skeleton": skeleton,
                "inspection_md": result.csv_inspection_md,
                "metadata": result.metadata,
                "source_files": [p.name for p in paths],
                "annotations": annotations,
            }

        jobs: JobManager = app.state.jobs
        job_id = jobs.start_coro(skeleton_job)
        return JSONResponse({"job_id": job_id}, status_code=202)

    @app.post("/api/propose/skeleton/assemble")
    async def assemble_skeleton_endpoint(
        files: list[UploadFile] = File(
            default=[], description="Source file(s) — the same set the wizard read"
        ),
        staging_id: str = Form(
            default="",
            description="A staged source (POST /api/staging) to read INSTEAD of files.",
        ),
        linkable: str = Form(
            default="[]",
            description="④「他のデータにも出てくる?」の ☑ as JSON [{source, column}]",
        ),
        card_keys: str = Form(
            default="{}",
            description="④末尾の名指し as JSON {source: column}. 無ければ機械が仮置き。",
        ),
        subject_bases: str = Form(
            default="{}",
            description=(
                "④「ID をこのデータの IRI に合わせる」の答え as JSON {source: column}。"
                "無ければ既定の ID。"
            ),
        ),
        excluded: str = Form(
            default="[]",
            description="③で取り込まないと決めた列 as JSON [{source, column}]",
        ),
        dataset_name: str = Form(default="", description="データセット名 [IRI の slug 用]"),
        dialects: str = Form(
            default="",
            description="Per-source read-dialect overrides as JSON (ADR source-dialect.md).",
        ),
        labels: str = Form(
            default="[]",
            description=(
                "☑ した列の種類につける表示名 as JSON [{source, column, label}]"
                " (契約メモ a・R2)。省略時は列名がそのまま既定になる。"
            ),
        ),
        row_labels: str = Form(
            default="{}",
            description=(
                "行の種類につける表示名 as JSON {source: label} (ADR kantan K64)。"
                "省略時は表示名なし [仮の公開名 Record のまま]。"
            ),
        ),
    ) -> dict[str, object]:
        """③④の答えから骨格を組み立てる [決定論・LLM 0・ジョブなし]。

        ADR skeleton-from-easy-judgments D5: かんたんモードの骨格は LLM の提案で
        はなく、人の判断 2 つ [☑ と名指し] + 検査の事実からの組み立てになる。
        /validate と同じ形の同期エンドポイント — 数秒で返り、annotation も同じ
        計算で同梱する。"""

        def _parse_json(raw: str, name: str, expect: type) -> object:
            try:
                obj = json.loads(raw or ("{}" if expect is dict else "[]"))
            except json.JSONDecodeError as exc:
                raise HTTPException(400, f"{name} is not valid JSON: {exc}") from exc
            if not isinstance(obj, expect):
                raise HTTPException(400, f"{name} must be a JSON {expect.__name__}")
            return obj

        linkable_obj = _parse_json(linkable, "linkable", list)
        card_keys_obj = _parse_json(card_keys, "card_keys", dict)
        subject_bases_obj = _parse_json(subject_bases, "subject_bases", dict)
        excluded_obj = _parse_json(excluded, "excluded", list)
        labels_obj = _parse_json(labels, "labels", list)
        row_labels_obj = _parse_json(row_labels, "row_labels", dict)
        # キーは画面の元のファイル名。設計が参照する名前 [英数字に直した名前] へ
        # 同じ規則で直して突き合わせる [既に安全な名前はそのまま]。
        row_labels_map: dict[str, str] = {}
        for key, value in row_labels_obj.items():
            if not isinstance(value, str) or not value.strip():
                continue
            try:
                row_labels_map[_sanitize_tabular_name(str(key))] = value.strip()
            except HTTPException:
                continue
        dialect_overrides = _parse_dialect_overrides(dialects)

        labels_map: dict[tuple[str, str], str] = {}
        for entry in labels_obj:
            if not isinstance(entry, dict):
                continue
            source = entry.get("source")
            column = entry.get("column")
            label = entry.get("label")
            if not isinstance(source, str) or not isinstance(column, str):
                continue
            if not isinstance(label, str) or not label.strip():
                continue
            labels_map[(source, column)] = label.strip()

        work, paths, owned = await _design_sources(
            cfg.registry_root, files, staging_id or None, prefix="asterism-assemble-"
        )
        try:
            effective = await asyncio.to_thread(_effective_dialects, list(paths), dialect_overrides)
            result = await asyncio.to_thread(
                partial(
                    assemble_skeleton_from_judgments,
                    linkable=[e for e in linkable_obj if isinstance(e, dict)],
                    card_keys={str(k): str(v) for k, v in card_keys_obj.items()},
                    subject_bases={str(k): str(v) for k, v in subject_bases_obj.items()},
                    excluded=[e for e in excluded_obj if isinstance(e, dict)],
                    dataset_name=dataset_name or None,
                    dialects=effective,
                    iri_base=cfg.iri_base,
                    labels=labels_map or None,
                    row_labels=row_labels_map or None,
                ),
                list(paths),
            )
            annotations = await asyncio.to_thread(
                annotate_skeleton,
                result["skeleton"],
                list(paths),
                dialects=effective,
                iri_base=cfg.iri_base,
            )
        finally:
            if owned:
                shutil.rmtree(work, ignore_errors=True)
        return {
            "skeleton": result["skeleton"],
            "annotations": annotations,
            "metadata": result["metadata"],
        }

    @app.post("/api/propose/skeleton/validate")
    async def validate_skeleton_endpoint(
        files: list[UploadFile] = File(
            default=[], description="The same source file(s) the skeleton was generated from"
        ),
        staging_id: str = Form(
            default="",
            description="A staged source (POST /api/staging) to read INSTEAD of files.",
        ),
        skeleton: str = Form(..., description="The (possibly edited) skeleton as a JSON object"),
        dialects: str = Form(
            default="",
            description="Per-source read-dialect overrides as JSON (ADR source-dialect.md).",
        ),
    ) -> dict[str, object]:
        """Deterministic gate evidence for an EDITED skeleton — no LLM, no job.

        The skeleton gate calls this after a human edits a subject key or class,
        so a typo'd column or a key that collapses rows is caught in
        milliseconds, not after the (minutes-long, paid) continue run. Same
        computation the initial skeleton response ships in ``annotations``;
        stateless like /api/propose/continue (the source rides the request)."""
        try:
            skeleton_obj = json.loads(skeleton)
        except json.JSONDecodeError as exc:
            raise HTTPException(400, f"skeleton is not valid JSON: {exc}") from exc
        if not isinstance(skeleton_obj, dict):
            raise HTTPException(400, "skeleton must be a JSON object")
        dialect_overrides = _parse_dialect_overrides(dialects)

        work, paths, owned = await _design_sources(
            cfg.registry_root, files, staging_id or None, prefix="asterism-skelcheck-"
        )
        try:
            effective = await asyncio.to_thread(_effective_dialects, list(paths), dialect_overrides)
            annotations = await asyncio.to_thread(
                annotate_skeleton,
                skeleton_obj,
                paths,
                dialects=effective,
                iri_base=cfg.iri_base,
            )
        finally:
            if owned:
                shutil.rmtree(work, ignore_errors=True)
        return {"annotations": annotations}

    @app.post("/api/propose/continue")
    async def propose_continue_endpoint(
        files: list[UploadFile] = File(
            default=[], description="Source file(s) — re-attach the same source the skeleton used"
        ),
        staging_id: str = Form(
            default="",
            description="A staged source (POST /api/staging) to read INSTEAD of files.",
        ),
        skeleton: str = Form(..., description="The confirmed skeleton IR as a JSON object"),
        domain: str = Form(default="", description="Domain hint (Markdown). Optional."),
        language: str = Form(default=""),
        dialects: str = Form(
            default="",
            description="Per-source read-dialect overrides as JSON (ADR source-dialect.md).",
        ),
        column_meanings: str = Form(
            default="",
            description=(
                "Settled (source, column) meanings as JSON "
                "[{source, column, label?, unit?}] (ADR meaning-before-identity). "
                "Projected onto §9 deterministically after every round."
            ),
        ),
        column_decisions: str = Form(
            default="",
            description=(
                "Columns the reader decided not to take in, as JSON "
                "[{source, column, action: 'exclude'}]. Re-asserted every round."
            ),
        ),
        deterministic_rules: str = Form(
            default="",
            description=(
                "'1'/'true' = assemble the §9 property rules and the document "
                "deterministically from the settled judgments (kantan tier, ADR "
                "deterministic-design-assembly); the LLM is used only by the "
                "refine rounds when validation finds issues."
            ),
        ),
        fk: list[str] = Query(default=[], description="FK hint column (repeatable)"),
        autocorrect: int | None = Query(
            default=None,
            description="Self-correction rounds; absent → server default; 0 = no autocorrect.",
        ),
        x_api_key: str | None = Header(default=None),
        x_llm_provider: str | None = Header(default=None),
        x_llm_model: str | None = Header(default=None),
        x_llm_api_base: str | None = Header(default=None),
        x_llm_max_tokens: str | None = Header(default=None),
    ) -> JSONResponse:
        """Phase 2b (job 2 of 2): from the confirmed skeleton + the re-attached source,
        generate each map's property table, the §1-8 document, splice §9 in
        deterministically, then run the SAME self-correction loop. The done payload is
        identical to /api/propose — materialize and everything downstream is unchanged."""
        try:
            skeleton_obj = json.loads(skeleton)
        except (ValueError, TypeError) as exc:
            raise HTTPException(400, f"skeleton is not valid JSON: {exc}") from exc
        if not isinstance(skeleton_obj, dict):
            raise HTTPException(400, "skeleton must be a JSON object")
        max_tokens = _llm_max_tokens(x_llm_max_tokens)
        dialect_overrides = _parse_dialect_overrides(dialects)
        settled_meanings = _parse_column_meanings(column_meanings)
        settled_decisions = _parse_design_column_decisions(column_decisions)

        work, paths, owned = await _design_sources(
            cfg.registry_root, files, staging_id or None, prefix="asterism-continue-"
        )
        tmpdir = str(work)

        provider, model, api_base, key = _llm_coords(
            x_api_key, x_llm_provider, x_llm_model, x_llm_api_base, cfg.registry_root
        )
        llm = _resolve_llm(provider, model, api_base, key, max_tokens=max_tokens)
        fk_cols = fk or None
        rounds = cfg.autocorrect_rounds if autocorrect is None else max(0, autocorrect)

        async def continue_job(
            emit: Callable[..., None], should_cancel: Callable[[], bool]
        ) -> dict[str, object]:
            loop = asyncio.get_running_loop()

            def on_progress(data: dict[str, object]) -> None:
                loop.call_soon_threadsafe(lambda: emit(**data))

            def on_llm_call(feature: str) -> None:
                _record_llm_usage(cfg.registry_root, feature, provider, llm, model)

            def on_generation(current: int, total: int) -> None:
                loop.call_soon_threadsafe(
                    lambda: emit(phase="llm", message=f"モデル生成中 (パート {current}/{total})")
                )

            def on_note(note: str) -> None:
                loop.call_soon_threadsafe(lambda: emit(phase="llm", message=note))

            _arm_llm_callbacks(
                llm, should_cancel=should_cancel, on_generation=on_generation, on_note=on_note
            )

            try:
                result = await asyncio.to_thread(
                    design_loop.run_design_loop,
                    list(paths),
                    domain,
                    Path(tmpdir),
                    fk_hint_columns=fk_cols,
                    llm=llm,
                    max_rounds=rounds,
                    on_progress=on_progress,
                    on_llm_call=on_llm_call,
                    language=language or None,
                    should_cancel=should_cancel,
                    skeleton=skeleton_obj,
                    dialect_overrides=dialect_overrides,
                    iri_base=cfg.iri_base,
                    column_meanings=settled_meanings,
                    column_decisions=settled_decisions,
                    deterministic_rules=deterministic_rules.strip().lower() in ("1", "true", "yes"),
                )
            finally:
                if owned:
                    shutil.rmtree(tmpdir, ignore_errors=True)
            return {
                "proposal_md": result.proposal_md,
                "inspection_md": result.csv_inspection_md,
                "metadata": result.metadata,
                "source_files": [p.name for p in paths],
                "autocorrect": {
                    "enabled": rounds > 0,
                    "converged": result.converged,
                    "terminal_reason": result.terminal_reason,
                    "initial_issue_count": result.initial_issue_count,
                    "final_issue_count": len(result.remaining_issues),
                    "rounds": [
                        {"n": r.n, "issue_count": r.issue_count, "categories": r.categories}
                        for r in result.rounds
                    ],
                    "remaining_issues": result.remaining_issues,
                    "tabular_only": result.tabular_only,
                    "coverage_dropped": result.coverage_dropped,
                },
            }

        jobs = app.state.jobs
        job_id = jobs.start_coro(continue_job)
        return JSONResponse({"job_id": job_id}, status_code=202)

    @app.post("/api/refine")
    async def refine(
        body: RefineRequest,
        x_api_key: str | None = Header(default=None),
        x_llm_provider: str | None = Header(default=None),
        x_llm_model: str | None = Header(default=None),
        x_llm_api_base: str | None = Header(default=None),
        x_llm_max_tokens: str | None = Header(
            default=None,
            description="Output-token cap override (positive integer); absent → provider default",
        ),
    ) -> JSONResponse:
        """Phase 4 (M1c): start an async refine job; return its job_id.

        Applies review comments to the current schema Markdown via the LLM and
        streams lifecycle events from ``/api/jobs/{job_id}/stream``. Like
        propose, the API key is used only for this run and never persisted (D7).

        With ``dataset_id`` / ``staging_id`` set, the round is GROUNDED: the
        closed-menu appendix the automatic loop appends to every refine (exact
        filenames, the real columns, the Tier-0 menu) rides the last comment, so
        the model cannot invent column names it never saw.

        With ``dataset_id`` set (and a source attached to it) the refined
        document then goes through the SAME bounded self-correction round 0
        uses — validate, deterministic repair, at most two §9-only rounds — and
        the response carries an ``autocorrect`` block of the same shape. Without
        either the behaviour is byte-identical to before: one LLM call, no menu
        and no backstop.
        """
        comments = [c for c in (body.comments or []) if c.strip()]
        if not body.schema_md.strip():
            raise HTTPException(400, "schema_md is required")
        if not comments:
            raise HTTPException(400, "at least one non-empty comment is required")

        provider, model, api_base, key = _llm_coords(
            x_api_key, x_llm_provider, x_llm_model, x_llm_api_base, cfg.registry_root
        )
        llm = _resolve_llm(
            provider, model, api_base, key, max_tokens=_llm_max_tokens(x_llm_max_tokens)
        )

        oracle = _refine_oracle(cfg.registry_root, body.dataset_id, body.staging_id)
        if oracle:
            # Same shape the loop uses: the menu rides the LAST comment's tail
            # (one cohesive block — a weak model follows that better than a
            # separately numbered directive).
            comments = [*comments[:-1], f"{comments[-1]}\n\n{oracle}"]

        def work(should_cancel: Callable[[], bool]) -> dict[str, object]:
            # 決定論プレパス (2026-09-02): 受け口ラベル・接続線の保証だけで
            # 指摘が全部消えるなら、LLM を呼ばずに直して返す。旧サーバで保存
            # された「空の入れ物」残存が典型 — 機械で書ける直しに 1 ラウンド分の
            # 課金と待ち時間を使わない。検証まで通ることを確認できたときだけ
            # 採用し、それ以外は従来どおり LLM に渡す。
            if body.dataset_id:
                pre_md = design_loop._overlay_catalog_guarantees(body.schema_md, None)
                if pre_md != body.schema_md:
                    pre_sources = _design_source_files(cfg.registry_root, body.dataset_id)
                    if pre_sources:
                        try:
                            pre_ir, pre_rml = design_loop._extract_design(pre_md)
                            pre_issues = design_loop.collect_issues(
                                pre_ir, pre_rml, pre_sources[0].parent
                            )
                        except Exception:
                            pre_issues = None
                        if pre_issues is not None and not pre_issues:
                            return {
                                "refined_md": pre_md,
                                "effective_schema_md": pre_md,
                                "complete": True,
                                "missing_artifacts": [],
                                "warnings": [],
                                "metadata": {"deterministic_prepass": True},
                                "autocorrect": {
                                    "enabled": True,
                                    "converged": True,
                                    "terminal_reason": "deterministic_prepass",
                                    "initial_issue_count": 0,
                                    "final_issue_count": 0,
                                    "rounds": [],
                                    "remaining_issues": [],
                                },
                            }
            # Cooperative cancel only (jobs.start has no emit to bridge progress
            # through): the client checks it before each generation.
            _arm_llm_callbacks(llm, should_cancel=should_cancel)
            result = refine_schema(body.schema_md, comments, llm=llm, language=body.language)
            _record_llm_usage(cfg.registry_root, "refine", provider, llm, model)
            effective_md = result.effective_schema_md
            autocorrect: dict[str, object] | None = None
            # Only a COMPLETE refine is worth repairing: a truncated one already
            # fell back to the previous schema, which round 0 had validated.
            if body.dataset_id and result.complete:
                sources = _design_source_files(cfg.registry_root, body.dataset_id)
                if sources:
                    effective_md, autocorrect = design_loop.repair_after_refine(
                        effective_md,
                        list(sources),
                        sources[0].parent,
                        llm=llm,
                        on_llm_call=lambda feature: _record_llm_usage(
                            cfg.registry_root, feature, provider, llm, model
                        ),
                        should_cancel=should_cancel,
                    )
            # A meaning or a unit the HUMAN typed at S6 is not the model's to
            # forget: re-assert it on whatever document this round produced,
            # deterministically and last (ADR data-facts-invariant N6). Without
            # this, "fix the wording of that one column" quietly reverted every
            # correction the person had already made.
            # Mapping decisions are durable across AI rewrites: restore omitted
            # includes and remove any newly introduced use of excluded columns.
            human_decisions = _load_column_decisions(cfg.registry_root, body.dataset_id)
            if human_decisions:
                effective_md, _restored = apply_column_decisions_to_document(
                    effective_md, human_decisions
                )
            # Apply the latest meaning/unit after restoring an included row. Its
            # original column decision carries the first label the person entered;
            # a later display-meta edit is the newer human statement and must win.
            human_meta = _load_display_meta(cfg.registry_root, body.dataset_id)
            if human_meta:
                # ValueError = a legacy design with no §9 to re-assert onto.
                with contextlib.suppress(ValueError):
                    effective_md, _restored = apply_display_meta_to_document(
                        effective_md, human_meta
                    )
            # …and the input layer LAST: `(source, column)` is the truth source
            # for what a column means (ADR meaning-before-identity §6), so it
            # wins over the predicate-keyed projection of the same statement.
            settled_meanings = _load_column_meanings(cfg.registry_root, body.dataset_id)
            if settled_meanings:
                with contextlib.suppress(ValueError):
                    effective_md, _restored = apply_column_meanings_to_document(
                        effective_md, settled_meanings
                    )
            # Surface the truncation guard: `refined_md` stays the raw output for
            # transparency; `effective_schema_md` is what's safe to materialize
            # next (the previous complete schema when the refine was truncated,
            # or the self-corrected document when the backstop ran).
            return {
                "refined_md": result.refined_md,
                "effective_schema_md": effective_md,
                "complete": result.complete,
                "missing_artifacts": result.missing_artifacts,
                "warnings": result.warnings,
                "metadata": result.metadata,
                "autocorrect": autocorrect,
            }

        jobs: JobManager = app.state.jobs
        job_id = jobs.start(work)
        return JSONResponse({"job_id": job_id}, status_code=202)

    @app.post("/api/design/consult")
    async def design_consult(
        body: ConsultBody,
        x_api_key: str | None = Header(default=None),
        x_llm_provider: str | None = Header(default=None),
        x_llm_model: str | None = Header(default=None),
        x_llm_api_base: str | None = Header(default=None),
        x_llm_max_tokens: str | None = Header(
            default=None,
            description="Output-token cap override (positive integer); absent → provider default",
        ),
    ) -> dict[str, str]:
        """Design-consult chat (ADR design-consult-chat.md): a stateless, tool-free,
        non-streaming LLM turn for "what does this column mean" / "how do I use this
        screen" questions asked mid-design. Like ``/api/propose`` and ``/api/refine``,
        this is a plain generation call — no dataset is read or written, so it carries
        no write-auth gate. The API key is used only for this call and never
        persisted (D7, same as every other propose-family route).
        """
        messages = [m for m in body.messages if m.content.strip()]
        if not messages:
            raise HTTPException(400, "messages must contain at least one non-empty turn")
        for m in messages:
            if len(m.content) > CONSULT_MAX_CONTENT_CHARS:
                raise HTTPException(
                    400, f"message content exceeds {CONSULT_MAX_CONTENT_CHARS} characters"
                )
        # Only the most recent CONSULT_MAX_MESSAGES turns ride the call — older
        # history is dropped (oldest first), not rejected: a long-running
        # relationship with the drawer should degrade gracefully, not error.
        if len(messages) > CONSULT_MAX_MESSAGES:
            messages = messages[-CONSULT_MAX_MESSAGES:]

        provider, model, api_base, key = _llm_coords(
            x_api_key, x_llm_provider, x_llm_model, x_llm_api_base, cfg.registry_root
        )
        llm = _resolve_llm(
            provider, model, api_base, key, max_tokens=_llm_max_tokens(x_llm_max_tokens)
        )
        user_message = _render_consult_prompt(messages, body.context)

        def run() -> str:
            return as_completion(llm.complete(CONSULT_SYSTEM_PROMPT, user_message)).text

        try:
            reply = await asyncio.to_thread(run)
        except Exception as exc:  # LLM unreachable / provider error -> 502
            raise HTTPException(502, f"AI consult failed: {exc}") from exc
        await asyncio.to_thread(
            _record_llm_usage, cfg.registry_root, "design.consult", provider, llm, model
        )
        return {"reply": reply}

    @app.get("/api/usage")
    async def usage_get(
        since: str | None = Query(default=None, description="ISO-8601 lower bound on ts"),
        until: str | None = Query(default=None, description="ISO-8601 upper bound on ts"),
    ) -> JSONResponse:
        """The LLM-usage ledger: raw events + monthly rollups (token counts only).

        Read-only — the UI joins these with its user-editable per-model rate table
        to compute cost at display time, so cost lives in the browser, not here."""
        events = await asyncio.to_thread(
            usage_ledger.read_usage, cfg.registry_root, since=since, until=until
        )
        monthly = usage_ledger.summarize_monthly(events)
        return JSONResponse({"events": events, "monthly": monthly})

    @app.post("/api/usage", dependencies=_write_auth)
    async def usage_post(body: UsageEventBody) -> JSONResponse:
        """Append one usage event (write-gated). The receiver for the demo-agent's
        agentic Ask, which runs out-of-process and POSTs its accumulated tokens so
        all LLM spend lands in one ledger."""
        event = await asyncio.to_thread(
            usage_ledger.record_usage,
            cfg.registry_root,
            body.feature,
            body.provider,
            body.model_id,
            input_tokens=body.input_tokens,
            output_tokens=body.output_tokens,
            cache_read_tokens=body.cache_read_tokens,
            cache_write_tokens=body.cache_write_tokens,
        )
        return JSONResponse({"recorded": event})

    @app.post("/api/materialize", dependencies=_write_auth)
    async def materialize(body: MaterializeRequest) -> JSONResponse:
        """Phase 4 (M1d): split a proposal into the 3 artifacts and validate.

        Synchronous (no LLM): extracts diagram / rdf-config model / MIE
        from the Markdown, then runs the trap validator on the extracted
        bundle. When the dataset's source files are readable (a staging area or
        an existing dataset), the ones the §9 spec names are passed too, so T2
        reads each header the way the ingest will; without them T2 reports
        ``skip``. Returns the artifact contents (for client-side download) plus the
        trap report. The temp dir is removed before returning.
        """
        if not body.proposal_md.strip():
            raise HTTPException(400, "proposal_md is required")
        # What the wizard settled before the design — read only when this call
        # mints the dataset (see MaterializeRequest). On an existing dataset the
        # stores are the truth and the body's copies are not even looked at.
        minted_meanings: list[dict] = []
        minted_decisions: list[dict] = []
        if not body.dataset_id:
            minted_meanings = _merge_column_meanings(
                [], _settled_column_meanings(body.column_meanings or [])
            )
            minted_decisions = _merge_column_decisions(
                [], _settled_design_column_decisions(body.column_decisions or [])
            )

        def run() -> dict[str, object]:
            tmpdir = tempfile.mkdtemp(prefix="asterism-materialize-")
            try:
                # Re-pin source dialects on a redesign (`dataset_id` set): a refine
                # round / hand edit can drop the §9 `dialects:` section, and the
                # compiled RML would silently lose its annotations. The dataset's
                # persisted source dir lets materialize_schema re-detect and
                # overlay deterministically (explicit spec values still win).
                src_dir = (
                    registry.source_dir(cfg.registry_root, body.dataset_id)
                    if body.dataset_id
                    else None
                )
                if src_dir is None or not src_dir.is_dir():
                    # Not attached yet — the staged copy is the design-time source.
                    # An expired/unknown staging id is not an error HERE (the save
                    # must go through); the chain's attach step 404s and re-uploads.
                    src_dir = None
                    if body.staging_id:
                        with contextlib.suppress(staging.StagingNotFound, ValueError):
                            src_dir, _paths = staging.load(cfg.registry_root, body.staging_id)
                # Deterministic repair + data-fact re-assertion BEFORE the split.
                # Every path reaches materialize — the loop's own chain and the
                # wizard's manual "AI に直してもらう" / S6 "AI に反映して作り直す"
                # click — but only the loop re-asserted what the rows proved and
                # ran the machine-known repairs. So each manual round could
                # silently un-type a numeric column, and a dropped
                # `datatype: xsd:double` makes SPARQL compare numbers lexically:
                # a range question then answers WRONGLY instead of failing, the
                # one failure mode the citable-facts invariant cannot tolerate.
                # It also came back as an advisory, which invited the next click
                # (live 2026-08-18). Doing it here covers both paths with one
                # call — deterministic, idempotent, zero LLM calls, and a no-op
                # without a readable source (a brand-new design the loop covered).
                proposal_md = body.proposal_md
                if src_dir is not None and src_dir.is_dir():
                    # (already inside asyncio.to_thread(run) — call directly)
                    proposal_md = design_loop.repair_design(proposal_md, src_dir)
                human_decisions = _load_column_decisions(cfg.registry_root, body.dataset_id)
                if human_decisions:
                    proposal_md, _restored = apply_column_decisions_to_document(
                        proposal_md, human_decisions
                    )
                human_meta = _load_display_meta(cfg.registry_root, body.dataset_id)
                if human_meta:
                    proposal_md, _restored = apply_display_meta_to_document(proposal_md, human_meta)
                settled_meanings = _load_column_meanings(cfg.registry_root, body.dataset_id)
                if settled_meanings:
                    proposal_md, _restored = apply_column_meanings_to_document(
                        proposal_md, settled_meanings
                    )
                # The dataset is being minted: what its stores are about to hold
                # is what the wizard settled before the design (the loads above
                # found nothing — there is no dataset yet). Assert it on the
                # document as a later round would from the stores: the design
                # usually carries it already (/api/propose/continue projected
                # it), but an AI fix round run before there was a dataset had
                # nothing to restore from.
                filed_decisions: list[dict] = []
                kept_exclusions: list[str] = []
                if not body.dataset_id:
                    proposal_md, filed_decisions, kept_exclusions = _settle_on_minted_design(
                        proposal_md, minted_decisions, minted_meanings
                    )
                mat = materialize_schema(
                    proposal_md,
                    tmpdir,
                    body.dataset_name,
                    write=True,
                    source_dir=src_dir if src_dir is not None and src_dir.is_dir() else None,
                )
                paths = {k: Path(v) for k, v in mat.written_paths.items()}
                report = validate_schema(
                    SchemaBundle(
                        diagram_md=paths.get("mermaid") or paths.get("diagram"),
                        mie_yaml=paths.get("mie_yaml") or paths.get("mie"),
                        # Pass the RML so trap T9 (closed-set) actually runs and
                        # surfaces a non-Tier-0 function to the reviewer at design
                        # time. The hard gate is at ingest (substrate.assert_rml_safe);
                        # this makes the violation visible before persistence.
                        rml_ttl=paths.get("rml_ttl"),
                        # Pass the §9 mapping spec so T4's fix recipe can derive
                        # keyword candidates from the design's own map/class/column
                        # names — present even when the spec failed to compile to
                        # RML (the very case where the one-click AI fix runs).
                        mapping_ir_yaml=paths.get("mapping_ir"),
                        # 設計が名指しした元データ（あれば）。T2 が、取り込みと同じ読み方で
                        # 見出しを読んで BOM が列名に残っていないかを確かめる。
                        source_csvs=spec_source_files(
                            paths.get("mapping_ir"),
                            src_dir if src_dir is not None and src_dir.is_dir() else None,
                        ),
                    )
                )
                artifacts = {
                    # The whole diagram DOCUMENT (title + fenced Mermaid + the
                    # property ↔ column table), byte-identical to what the CLI
                    # writes / regenerates — storing `mat.mermaid` here dropped the
                    # provenance table on the api path (observed live on ZEM). The
                    # fence is what every reader already extracts (UI
                    # `extractMermaid`, `registry.mermaid_of`), so the diagram
                    # renders unchanged.
                    "diagram.md": mat.diagram_md,
                    "model.yaml": mat.rdf_config_model,
                    "mie.yaml": mat.mie_yaml,
                    # Phase 5: the declarative RML mapping — compiled from the §9
                    # mapping spec on new proposals, or the raw legacy block on
                    # older ones (may be None — persisted so the human-gated
                    # ingest can run it).
                    "mapping.rml.ttl": mat.rml_ttl,
                    # The reviewed §9 mapping spec itself (ADR mapping-ir-compiler):
                    # persisted for re-edit/re-compile; absent on legacy proposals.
                    "mapping.yaml": mat.mapping_ir_yaml,
                }
                traps = [
                    {
                        "id": r.trap_id,
                        "name": r.name,
                        "status": r.status,
                        "detail": r.detail,
                        # Deterministic repair recipe (where + what + paste-ready
                        # example) — the UI's one-click AI fix forwards it so weak
                        # models stop looping on symptom-only descriptions.
                        "fix": r.fix,
                    }
                    for r in report.results
                ]
                exit_code = report.exit_code()
                # Advisory design validation AT MATERIALIZE: run the SAME check the
                # ingest gate runs (validate_rml_design — column references + Tier 0
                # function parameters against the REAL source CSVs), so a typo'd
                # column or a wrong/missing function parameter surfaces here, at the
                # review/save step where the one-click "ask AI to fix" lives, not only
                # later at ingest. It is advisory: materialize still saves the design;
                # the issues are returned so the user fixes them before ingest. The
                # hard 422 ingest gate (below in /ingest) is unchanged.
                #
                # The check needs the dataset's persisted source CSVs. A brand-new
                # design has none yet (the workbench attaches source AFTER materialize),
                # so validation runs only when source is available — a redesign /
                # re-materialize in place (`dataset_id` set), whose registry already
                # holds the source from the prior round. With no readable source the
                # field is simply absent (no false issues); the ingest gate still
                # catches it once a source is attached.
                (
                    validation_issues,
                    design_advisories,
                    duplicate_columns,
                ) = _design_checks_at_materialize(
                    cfg.registry_root,
                    body.dataset_id,
                    artifacts.get("mapping.rml.ttl"),
                    source_dir=src_dir if src_dir is not None and src_dir.is_dir() else None,
                    # A dataset being minted has no store to read yet — the
                    # exclusions it is about to be given already answer the
                    # "never uses" notice for those columns.
                    column_decisions=None if body.dataset_id else filed_decisions,
                )
                # An exclusion the minting save could not honor is said here,
                # beside the other design notes (persisted with the dataset and
                # returned to the wizard, which shows it on ためす). A later
                # save of this dataset recomputes the list without it — the
                # column is simply taken in from then on, as the store says.
                design_advisories = [*design_advisories, *kept_exclusions]
                # Mapping-spec parse/compile problems are the same class of
                # advisory, readable design issue — surface them first (when the
                # spec does not compile there IS no RML for the check above).
                validation_issues = [*mat.mapping_ir_issues, *validation_issues]
                result: dict[str, object] = {
                    "artifacts": artifacts,
                    "complete": mat.complete,
                    "warnings": mat.warnings,
                    "traps": traps,
                    "exit_code": exit_code,
                    # Design DEFECTS (one readable message each) — empty when the
                    # design is clean OR no source was available to check against.
                    "validation_issues": validation_issues,
                    # Design WEAKNESSES (disconnected entities, unmapped columns).
                    # Separate field, not merged into the line above, because the
                    # two carry different force: a defect must be fixed, a weakness
                    # is a judgement call the human is offered ("fix it" vs
                    # "continue anyway"). Needs no source, so it is populated even
                    # on a brand-new design.
                    "advisories": design_advisories,
                    # The one weakness whose resolution is a CHOICE, handed over
                    # in the shape a chooser needs: the column, both candidate
                    # kinds with how many entities each mints, and the owner the
                    # rows recommend. The English sentence for the same finding
                    # is in `advisories` (ADR kantan K42).
                    "duplicate_columns": duplicate_columns,
                }
                if proposal_md != body.proposal_md:
                    # The deterministic repair edited the design (datatypes
                    # re-asserted, machine-known fixes applied — no LLM).
                    # Hand it back so the client's in-memory copy matches what
                    # was saved — otherwise the next refine would start from the
                    # stale document and re-introduce the same drop.
                    result["proposal_md"] = proposal_md
                # Persist so the bundle appears in the Gallery (authoring→catalog).
                if body.persist:
                    # S4's ☑ handles (契約メモ contract_pr_f15.md §1.1): when the
                    # client sends them, they win outright. When it sends nothing
                    # (None) on a REDESIGN, carry the dataset's existing
                    # handles.json forward — a re-materialize must not silently
                    # erase a ☑ the human already made in an earlier round.
                    if body.handles is not None:
                        artifacts["handles.json"] = json.dumps(
                            {"version": 1, "handles": body.handles}, ensure_ascii=False
                        )
                    elif body.dataset_id:
                        _existing_for_handles = registry.load_dataset(
                            cfg.registry_root, body.dataset_id
                        )
                        _existing_handles_json = (
                            (_existing_for_handles or {}).get("artifacts", {}).get("handles.json")
                        )
                        if _existing_handles_json:
                            artifacts["handles.json"] = _existing_handles_json
                    # 上位構造 ADR §2.3 / §2.5.3: ``questions.json`` / ``upper.json`` も
                    # ``handles`` と同じ運び方（送れば置換・省略なら既存を保つ — 省略した
                    # キーは update_dataset_artifacts が触らない）。``upper`` は消費済みの
                    # ``applied_at`` を引き継ぐ（送り直しで消費済みの線が復活しない）。
                    if body.questions is not None:
                        artifacts["questions.json"] = dump_questions(
                            clean_questions(body.questions)
                        )
                    if body.upper is not None:
                        _existing_for_upper = (
                            registry.load_dataset(cfg.registry_root, body.dataset_id)
                            if body.dataset_id
                            else None
                        )
                        artifacts["upper.json"] = dump_upper(
                            merge_upper(
                                load_upper((_existing_for_upper or {}).get("artifacts") or {}),
                                clean_upper(body.upper),
                            )
                        )
                    if body.dataset_id:
                        # Redesign: re-materialize the SAME dataset in place (keep its
                        # id / graphs / lifecycle / source). Re-design changes only the
                        # mapping; the user re-applies data via the re-ingest controls.
                        # Last moment at which the STORED design is still the PUBLISHED
                        # one — record how its ids are made before overwriting, or a
                        # dataset published before this existed could never be moved
                        # (ADR id-move-after-publish.md).
                        _remember_published_subjects_before_redesign(
                            cfg.registry_root, body.dataset_id
                        )
                        meta = registry.update_dataset_artifacts(
                            cfg.registry_root,
                            body.dataset_id,
                            artifacts,
                            complete=mat.complete,
                            warnings=mat.warnings,
                            traps=traps,
                            exit_code=exit_code,
                            proposal_md=proposal_md,
                            advisories=design_advisories,
                        )
                        if meta is None:
                            raise HTTPException(404, f"dataset {body.dataset_id!r} not found")
                    else:
                        meta = registry.save_dataset(
                            cfg.registry_root,
                            body.dataset_name,
                            artifacts,
                            complete=mat.complete,
                            warnings=mat.warnings,
                            traps=traps,
                            exit_code=exit_code,
                            created_at=datetime.now(UTC).isoformat(),
                            proposal_md=proposal_md,
                            advisories=design_advisories,
                        )
                        # File what was settled before the design in the new
                        # dataset's own stores, in the same step that mints it.
                        # The wizard used to copy these over from a screen that
                        # was later folded away (ADR meaning-before-identity
                        # §7-4), and nothing did it since: a first run's
                        # 「取り込まない」 existed only in that browser's state.
                        # Best-effort, like the display-meta memo: the dataset
                        # is saved by now, and failing the request here would
                        # make the wizard mint a second one on its retry.
                        try:
                            if filed_decisions:
                                _remember_column_decisions(
                                    cfg.registry_root, str(meta["id"]), filed_decisions
                                )
                            if minted_meanings:
                                _remember_column_meanings(
                                    cfg.registry_root, str(meta["id"]), minted_meanings
                                )
                        except OSError:
                            logger.exception(
                                "could not file what was settled before the design for %s "
                                "(continuing)",
                                meta["id"],
                            )
                    result["dataset"] = meta
                return result
            finally:
                shutil.rmtree(tmpdir, ignore_errors=True)

        try:
            result = await asyncio.to_thread(run)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return JSONResponse(result)

    @app.get("/api/datasets")
    async def list_datasets() -> dict[str, object]:
        """List materialized datasets (newest first) for the Gallery.

        Each item also carries ``origin``/``stage``/``is_demo``
        (契約メモ contract_pr_f2.md §3.4) via
        :func:`asterism.dataset_summary.list_entry_extras` — existing fields
        are never dropped.
        """
        # 共有の言葉（vocab-shared）はデータセットではないので一覧に出さない。ハブは従来どおり出る。
        items = [
            m for m in registry.list_datasets(cfg.registry_root) if not m.get("is_shared_vocab")
        ]
        return {
            "count": len(items),
            "datasets": [{**item, **dataset_summary_mod.list_entry_extras(item)} for item in items],
        }

    @app.get("/api/datasets/{dataset_id}")
    async def get_dataset(dataset_id: str) -> dict[str, object]:
        """Return one dataset's meta + artifact contents (for detail + download)."""
        data = registry.load_dataset(cfg.registry_root, dataset_id)
        if data is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        return data

    @app.get(
        "/api/datasets/{dataset_id}/snapshot",
        dependencies=_write_auth,
        response_class=Response,
    )
    async def export_snapshot(dataset_id: str) -> Response:
        """Snapshot export (ADR local-first-distribution.md §5, exchange 軸).

        Token-gated like /api/sparql: the archive carries the full registry
        dir including accumulated source data, which is a sensitive read.
        """
        payload, filename = await exchange.build_snapshot(cfg, app.state.client, dataset_id)
        return Response(
            content=payload,
            media_type="application/gzip",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.post("/api/datasets/import", dependencies=_write_auth)
    async def import_snapshot(file: UploadFile) -> dict[str, object]:
        """Snapshot import — lands as ingested (unpublished); publish via the
        existing promote gate, which runs alignment/ontology/crosswalk/togomcp."""
        payload = await _read_upload_bounded(file, _MAX_UPLOAD_BYTES)
        return await exchange.import_snapshot(
            cfg, app.state.client, payload, max_extracted_bytes=_MAX_UPLOAD_BYTES
        )

    @app.get("/api/datasets/{dataset_id}/validate-design")
    async def validate_dataset_design(dataset_id: str) -> dict[str, object]:
        """Advisory design validation against the dataset's persisted source (read-only).

        Same check as the materialize response (``validate_rml_design`` — missing
        source files, column references, Tier 0 function parameters against the REAL
        persisted CSVs), but callable AFTER the source is attached. This closes the
        brand-new-design gap: at materialize a fresh design has no persisted source
        yet (the workbench attaches it right after), so the inline advisory returns
        nothing; the workbench calls this once the attach lands to surface the same
        issues before ingest — where the one-click "ask AI to fix" lives. Never
        raises on a bad design (returns its ``issues``); 404 only when the dataset is
        absent. ``validation_issues`` is ``[]`` when the design is clean OR nothing
        could be checked (no RML, no readable source). ``advisories`` (weaknesses —
        disconnected entities, unmapped columns) comes back alongside it, and with
        the source now attached it carries the join-key candidates."""
        data = registry.load_dataset(cfg.registry_root, dataset_id)
        if data is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        rml_ttl = (data.get("artifacts") or {}).get("mapping.rml.ttl")
        # The chooser's structured half is materialize's channel (that is where
        # the wizard builds its card); this endpoint keeps its two lists.
        issues, advisories, _dups = await asyncio.to_thread(
            _design_checks_at_materialize, cfg.registry_root, dataset_id, rml_ttl
        )
        # The data shape findings recorded at ingest (ADR data-shape-checks.md)
        # ride the SAME advisories list — they are the same kind of thing to the
        # reader ("something about this dataset is worth knowing"), and merging
        # them here means no new UI surface, no second fetch, no second empty
        # state. Design advisories come first: they are about the design the user
        # can still edit, while a shape finding describes data already ingested.
        shape_findings = [str(f) for f in ((data.get("meta") or {}).get("shape_findings") or [])]
        return {
            "dataset_id": dataset_id,
            "validation_issues": issues,
            "advisories": advisories + shape_findings,
        }

    @app.get("/api/datasets/{dataset_id}/shapes.ttl")
    async def get_dataset_shapes(dataset_id: str) -> Response:
        """This dataset's constraints as standard SHACL (ADR data-shape-checks.md §D3).

        Compiled deterministically from the dataset's own RML — the same shapes
        Asterism checks with SPARQL, in the form the rest of the world runs
        (pySHACL, TopBraid, any SHACL-aware semantic layer). Read-only, and
        offered for export rather than as the checking engine: an in-process
        SHACL run cannot hold a graph this size, but a shapes FILE travels.

        Empty (a valid, shape-less Turtle document) for a dataset with no RML —
        a document dataset, or a design whose §9 spec never compiled.
        """
        data = registry.load_dataset(cfg.registry_root, dataset_id)
        if data is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        rml_ttl = str((data.get("artifacts") or {}).get("mapping.rml.ttl") or "")
        compiled = await asyncio.to_thread(shapes.compile_shapes, rml_ttl)
        return Response(
            content=shapes.shapes_to_shacl(compiled),
            media_type="text/turtle",
            headers={"Content-Disposition": f'attachment; filename="{dataset_id}-shapes.ttl"'},
        )

    @app.get("/api/datasets/{dataset_id}/proposal")
    async def get_dataset_proposal(dataset_id: str) -> dict[str, object]:
        """Return a dataset's stored design (propose/refine Markdown) for re-design.

        The "見直す" (redesign) flow reopens this in the workbench so the user can
        refine/edit it and re-materialize the SAME dataset. Read-only. 404 when the
        dataset is absent; ``proposal_md`` is empty (and ``has_proposal`` false) for
        datasets materialized before the design was persisted — the UI then steers
        the user to recreate rather than re-open."""
        data = registry.load_dataset(cfg.registry_root, dataset_id)
        if data is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        proposal_md = registry.load_proposal(cfg.registry_root, dataset_id) or ""
        return {
            "dataset_id": dataset_id,
            "dataset_name": data["meta"].get("name", dataset_id),
            "proposal_md": proposal_md,
            "has_proposal": bool(proposal_md.strip()),
        }

    @app.get("/api/datasets/{dataset_id}/rules")
    async def get_dataset_rules(dataset_id: str) -> dict[str, object]:
        """A human-readable projection of the dataset's ingest rules (read-only).

        Deterministic and LLM-free: parses the persisted ``mapping.rml.ttl``
        (:func:`asterism.rml_summary.summarize_rml`) into "this column → this
        property (via this function)" rows the catalog renders, and enriches
        term IRIs with the ``model.yaml`` labels (the same rdf-config projection
        promote uses). This closes the transparency gap: the rules that produce
        the citable facts are themselves reviewable, not a black box. Datasets
        without RML return ``maps: []`` (the UI keeps its empty state); an
        unparseable mapping returns a ``warnings`` entry rather than a 500.
        """
        data = registry.load_dataset(cfg.registry_root, dataset_id)
        if data is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        artifacts = data.get("artifacts") or {}
        rml_ttl = str(artifacts.get("mapping.rml.ttl") or "")
        model_yaml = str(artifacts.get("model.yaml") or "")
        mie_yaml = str(artifacts.get("mie.yaml") or "")
        mapping_ir_yaml = str(artifacts.get("mapping.yaml") or "")

        def run() -> tuple[dict, dict[str, str]]:
            summary = summarize_rml(rml_ttl)
            labels = _model_yaml_labels(model_yaml, rml_ttl, mie_yaml)
            ir_meta: dict[str, dict[str, str]] = {}
            by_column: dict[tuple[str, str], dict[str, str]] = {}
            if mapping_ir_yaml.strip():
                ir_meta = _merge_ir_display_metadata(mapping_ir_yaml, summary)
                # Best-effort like the merge: an unparsable IR already added
                # its warning there; ③ then simply has no per-column entries.
                with contextlib.suppress(Exception):
                    by_column = _ir_display_by_column(mapping_ir_yaml)
            # Deterministic last resorts (source column, then the term IRI read
            # as words) so a design that skipped K8's labels still reads.
            _fill_missing_labels(summary, labels, ir_meta, by_column)
            return summary, labels

        summary, labels = await asyncio.to_thread(run)
        # 種類の名前は、ワークスペースと同じ読み手で引く（:func:`_kind_labels`）。
        labels.update(
            await _kind_labels(
                app.state.client, cfg.registry_root, mapping_ir_yaml, _rule_class_iris(summary)
            )
        )
        return {"dataset_id": dataset_id, **summary, "labels": labels}

    @app.get("/api/datasets/{dataset_id}/source-samples")
    async def get_dataset_source_samples(dataset_id: str) -> dict[str, object]:
        """Real example values per column, read from the dataset's OWN persisted source.

        The kantan tier's column-meaning screen (S6) asks "is this what this column
        means?" and answers it with three real values from the file. Those used to
        come from a preview the BROWSER parsed at drop time — so re-opening the
        design from the catalog, resuming after a reload, or dropping an ``.xlsx``
        (which no browser can parse) left the evidence column blank on the one
        screen that exists to check the design against the data (KZ-B-25).

        Deterministic and LLM-free: the same inspector the design entrance uses,
        run over ``<id>/source/`` with the dialects the mapping pinned, so an
        instrument export with a preamble is read the way the design reads it. An
        ``.xlsx`` was already converted to CSV at attach, so it is covered.
        Best-effort by contract — a missing/unreadable source answers ``{}``
        rather than failing the screen.

        ``origins`` answers a narrower question the meaning screen must not
        blur: for a column BROADCAST from a dropped preamble (``dialects:
        …preamble: lines/keyvalue/keyvalue_cells``), was that column's NAME
        written by the person who made the file, or invented by asterism
        (``preamble_1``)? ``{resolved column name: {source, line, text,
        named}}`` — only preamble-origin columns appear; a column that came
        from the file's own header is not in ``origins`` at all, because its
        name needs no provenance note.
        """
        data = registry.load_dataset(cfg.registry_root, dataset_id)
        if data is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        rml_ttl = str((data.get("artifacts") or {}).get("mapping.rml.ttl") or "")
        paths = _design_source_files(cfg.registry_root, dataset_id)
        # R22: cap the derived tables this dataset's reshape ledger produced.
        derived_names = _reshape_derived_names_for_dataset(cfg.registry_root, dataset_id)
        max_rows_by_name = _reshape_inspect_max_rows_by_name(derived_names)

        def run() -> dict[str, object]:
            if not paths:
                return {"dataset_id": dataset_id, "sources": {}, "columns": {}, "origins": {}}
            try:
                dialects = _dialected_sources(rml_ttl)
            except _DialectReadError:
                dialects = {}
            per_source: dict[str, dict[str, list[str]]] = {}
            # Broadcast preamble columns only (K? — "the item name your file
            # didn't write"): {resolved column name: {source, line, text, named}}.
            # First file wins on a name clash, matching ``flat`` below.
            origins: dict[str, dict[str, object]] = {}
            for path in paths:
                # One file at a time, and only files that HAVE columns: the source
                # directory also holds the original .xlsx a design was converted
                # from (kept for provenance) and, for a document dataset, a PDF.
                # Inspecting those as tables raises — and one raise used to take
                # the whole answer with it, which is exactly the .xlsx case this
                # endpoint exists for.
                if path.suffix.lower() not in _SAMPLEABLE_SUFFIXES:
                    continue
                try:
                    inspections, _fks = inspect_source_set(
                        [path], dialects=dialects or None, max_rows_by_name=max_rows_by_name
                    )
                except Exception:
                    logger.warning("source samples: %s could not be read", path.name)
                    continue
                per_source.update(_column_samples(inspections))
                dialect = dialects.get(path.name)
                if dialect is not None:
                    for ins in inspections:
                        cols = [c.name for c in getattr(ins, "columns", []) or []]
                        try:
                            found = _preamble_column_origins(path, dialect, cols)
                        except Exception:
                            logger.warning("source origins: %s could not be attributed", path.name)
                            continue
                        for name, info in found.items():
                            origins.setdefault(name, info)
            # Flat view for the common single-source design; first file wins on a
            # name clash, matching what the client-side preview did.
            flat: dict[str, list[str]] = {}
            for cols in per_source.values():
                for name, values in cols.items():
                    if values and name not in flat:
                        flat[name] = values
            return {
                "dataset_id": dataset_id,
                "sources": per_source,
                "columns": flat,
                "origins": origins,
            }

        return await asyncio.to_thread(run)

    @app.post("/api/datasets/{dataset_id}/display-meta", dependencies=_write_auth)
    async def set_dataset_display_meta(dataset_id: str, body: DisplayMetaBody) -> dict[str, object]:
        """Correct a column's MEANING / UNIT in place — deterministic, no LLM (K8).

        The meaning of a column and the unit it is in are the two things only the
        person who took the measurements knows, and until now the only way to fix
        them was a free-text note → a full LLM refine → a rewrite of the whole
        design → a re-ingest. That is minutes of waiting to fix "K", and weak
        models were observed ignoring the note or breaking something else while
        obeying it (KZ-B-05 / WEAK-MODEL-20).

        ``label`` and ``unit`` are DISPLAY metadata on the mapping spec: no triple
        and no value changes, so the correction is a splice of the §9 block plus a
        re-projection of the artifacts (:func:`materialize_schema`) — the same
        deterministic path the unit auto-fill uses. The edits are also recorded
        beside the dataset as HUMAN-owned, so a later AI round cannot silently
        revert them (re-asserted on /api/refine).

        Returns the rows it actually changed. 409 when the dataset has no stored
        design to splice (nothing to be the single source of truth).
        """
        data = registry.load_dataset(cfg.registry_root, dataset_id)
        if data is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        edits = [e for e in body.edits if e.predicate.strip()]
        if not edits:
            raise HTTPException(422, "at least one edit is required")
        proposal_md = registry.load_proposal(cfg.registry_root, dataset_id) or ""
        if not proposal_md.strip():
            raise HTTPException(409, f"dataset {dataset_id!r} has no stored design to edit")
        source_dir = registry.source_dir(cfg.registry_root, dataset_id)
        # /rules exposes the compiled TriplesMap id (e.g. ``PatternMap``), while
        # §9 stores the authored map name (``pattern``) that `_display_meta_matches`
        # compares against. Same boundary the column-decisions endpoint already
        # normalizes (see its own ``canonical_maps`` comment) — without this, a
        # client-sent ``map`` built from /rules either never matches (silent no-op)
        # or, when omitted, matches every map sharing the predicate (a single edit
        # bleeding into an unrelated map's row — real-user incident 2026-08-25).
        # Best-effort: an unparseable/legacy IR just means edits go through
        # unnormalized (today's behavior), never a hard failure on this path.
        canonical_maps: dict[str, str] = {}
        mapping_ir_yaml = str((data.get("artifacts") or {}).get("mapping.yaml") or "")
        if mapping_ir_yaml.strip():
            try:
                from asterism_step0.mapping_ir import parse_mapping_ir
                from asterism_step0.rml_compile import _map_node_name

                for m in parse_mapping_ir(mapping_ir_yaml).maps:
                    canonical_maps[m.name] = m.name
                    canonical_maps[_map_node_name(m.name)] = m.name
            except Exception:
                canonical_maps = {}

        def run() -> dict[str, object]:
            spec = [e.model_dump() for e in edits]
            for edit in spec:
                requested_map = str(edit.get("map") or "")
                if requested_map and requested_map in canonical_maps:
                    edit["map"] = canonical_maps[requested_map]
            try:
                new_md, changed = apply_display_meta_to_document(proposal_md, spec)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            if not changed:
                return {"dataset_id": dataset_id, "changed": [], "stored": False}
            projected, warnings = _artifacts_from_document(new_md, dataset_id, source_dir)
            artifacts = {k: v or "" for k, v in projected.items()}
            # A meaning is display metadata: the compiled mapping must come back
            # unchanged. If it did not, something else is wrong with the document
            # and overwriting a working mapping over a label edit would be the
            # worst possible trade — refuse and leave the dataset as it was.
            stored_rml = str((data.get("artifacts") or {}).get("mapping.rml.ttl") or "")
            if stored_rml.strip() and not artifacts["mapping.rml.ttl"].strip():
                raise HTTPException(
                    409,
                    "the stored design no longer compiles, so the meaning could not "
                    "be saved without losing the mapping",
                )
            meta = registry.update_dataset_artifacts(
                cfg.registry_root,
                dataset_id,
                artifacts,
                complete=bool(data["meta"].get("complete")),
                warnings=warnings,
                traps=list(data["meta"].get("traps") or []),
                exit_code=int(data["meta"].get("exit_code") or 0),
                proposal_md=new_md,
                advisories=list(data["meta"].get("advisories") or []),
            )
            _remember_display_meta(cfg.registry_root, dataset_id, spec)
            return {"dataset_id": dataset_id, "changed": changed, "stored": meta is not None}

        return await asyncio.to_thread(run)

    @app.get("/api/datasets/{dataset_id}/column-decisions")
    async def get_dataset_column_decisions(dataset_id: str) -> dict[str, object]:
        """Return the human's durable include/exclude calls for source columns."""
        if registry.load_dataset(cfg.registry_root, dataset_id) is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        return {
            "dataset_id": dataset_id,
            "decisions": _load_column_decisions(cfg.registry_root, dataset_id),
        }

    @app.post("/api/datasets/{dataset_id}/column-decisions", dependencies=_write_auth)
    async def set_dataset_column_decisions(
        dataset_id: str, body: ColumnDecisionsBody
    ) -> dict[str, object]:
        """Apply human source-column decisions without an AI or generated code.

        An include adds one raw-passthrough direct property to §9, compiles it
        through the normal materialize gate, and saves the reprojected artifacts
        in place. An exclude leaves an already-unused column alone, and removes a
        later rewrite's attempt to map it. An ``own`` keeps a column two kinds
        both record on the ONE the human picked, and deletes it from the others —
        the ownership tie the rows could not break, which is why eight AI rounds
        never cleared it (ADR kantan K42).
        """
        data = registry.load_dataset(cfg.registry_root, dataset_id)
        if data is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        incoming = [decision.model_dump(exclude_none=True) for decision in body.decisions]
        withdrawn = {
            (ref.source.strip(), ref.column.strip()) for ref in body.withdrawn_exclusions
        }
        if any(not source or not column for source, column in withdrawn):
            raise HTTPException(422, "a withdrawn exclusion requires a source and a column")
        if not incoming and not withdrawn:
            raise HTTPException(422, "at least one column decision is required")
        for decision in incoming:
            if not str(decision.get("source") or "").strip():
                raise HTTPException(422, "a column decision requires a source")
            if not str(decision.get("column") or "").strip():
                raise HTTPException(422, "a column decision requires a column")
            if (
                decision["action"] in {"include", "own"}
                and not str(decision.get("map") or "").strip()
            ):
                raise HTTPException(422, "a column decision requires a map")
            if decision["action"] == "include" and not str(decision.get("label") or "").strip():
                raise HTTPException(422, "an include decision requires a label")
        proposal_md = registry.load_proposal(cfg.registry_root, dataset_id) or ""
        if not proposal_md.strip():
            raise HTTPException(409, f"dataset {dataset_id!r} has no stored design to edit")
        source_dir = registry.source_dir(cfg.registry_root, dataset_id)
        staged_paths: list[Path] = []
        if source_dir is None or not source_dir.is_dir():
            # The wizard settles a duplicated column at S5, one step BEFORE the
            # chain persists the source — the staged copy is the design-time
            # source there (ADR source-staging.md), same as for /api/materialize.
            source_dir = None
            if body.staging_id:
                with contextlib.suppress(staging.StagingNotFound, ValueError):
                    source_dir, staged_paths = staging.load(cfg.registry_root, body.staging_id)
        if source_dir is None or not source_dir.is_dir():
            raise HTTPException(409, f"dataset {dataset_id!r} has no persisted source to inspect")
        mapping_ir_yaml = str((data.get("artifacts") or {}).get("mapping.yaml") or "")
        try:
            from asterism_step0.mapping_ir import MappingIRParseError, parse_mapping_ir
            from asterism_step0.rml_compile import _map_node_name

            mapping_ir = parse_mapping_ir(mapping_ir_yaml)
        except MappingIRParseError as exc:
            raise HTTPException(409, "the stored mapping spec could not be read") from exc
        # A withdrawn exclusion simply stops being part of the stored set; the
        # rest of this request then runs as if it had never been said (the
        # notices are recomputed below, so "this column is not used" comes back
        # for it — which is now true again).
        existing_decisions = [
            decision
            for decision in _load_column_decisions(cfg.registry_root, dataset_id)
            if not (
                decision.get("action") == "exclude"
                and _column_decision_key(decision) in withdrawn
            )
        ]
        existing_by_key = {
            _column_decision_key(decision): decision for decision in existing_decisions
        }
        # /rules exposes the compiled TriplesMap id (``ReadingMap``), while §9
        # stores the authored map name (``reading``). Accept either at this API
        # boundary and persist only the §9 name used by the deterministic patch.
        canonical_maps = {mapping.name: mapping.name for mapping in mapping_ir.maps}
        canonical_maps.update(
            {_map_node_name(mapping.name): mapping.name for mapping in mapping_ir.maps}
        )
        mappings_by_name = {mapping.name: mapping for mapping in mapping_ir.maps}
        prefixes = dict(mapping_ir.prefixes)

        def expanded_class(term: str) -> str:
            head, separator, tail = term.partition(":")
            namespace = prefixes.get(head) if separator else None
            return f"{namespace}{tail}" if namespace is not None else term

        for decision in incoming:
            if decision["action"] == "exclude":
                # Exclusion belongs to the physical source column, not an RDF
                # entity. It remains valid even when no map reads the source or a
                # later structural rewrite renames every map.
                decision.pop("map", None)
                decision.pop("map_class", None)
                decision.pop("datatype", None)
                continue
            if decision["action"] == "own":
                # No label to restore and no fallback row to re-point: an owner
                # verdict is only "this map keeps it", so the plain canonical
                # lookup is the whole resolution. The class is stamped for the
                # same reason an include stamps it — a later AI round may rename
                # the map, and the verdict has to survive that.
                requested_map = str(decision["map"])
                canonical_map = canonical_maps.get(requested_map)
                if canonical_map is None:
                    raise HTTPException(422, f"column decision names unknown map {requested_map!r}")
                selected_map = mappings_by_name[canonical_map]
                if selected_map.source != str(decision["source"]):
                    raise HTTPException(
                        422,
                        f"column decision source {decision['source']!r} does not match "
                        f"map {canonical_map!r}",
                    )
                decision["map"] = canonical_map
                if selected_map.subject.classes:
                    decision["map_class"] = expanded_class(selected_map.subject.classes[0])
                else:
                    decision.pop("map_class", None)
                decision.pop("label", None)
                decision.pop("unit", None)
                decision.pop("datatype", None)
                continue
            requested_map = str(decision["map"])
            previous = existing_by_key.get(_column_decision_key(decision))
            previous_class = (
                str(previous.get("map_class") or "").strip()
                if previous and previous.get("action") == "include"
                else ""
            )
            previous_map = str(previous.get("map") or "") if previous else ""
            source_maps = [
                mapping for mapping in mapping_ir.maps if mapping.source == str(decision["source"])
            ]
            class_maps = []
            if previous_class and requested_map == previous_map:
                wanted_class = expanded_class(previous_class)
                class_maps = [
                    mapping
                    for mapping in source_maps
                    if wanted_class in {expanded_class(value) for value in mapping.subject.classes}
                ]
            restoring_owner = bool(previous_class and requested_map == previous_map)
            if restoring_owner and len(class_maps) == 1:
                canonical_map = class_maps[0].name
            elif restoring_owner and len(source_maps) == 1:
                canonical_map = source_maps[0].name
            elif restoring_owner:
                canonical_map = None
            else:
                canonical_map = canonical_maps.get(requested_map)
            if canonical_map is None:
                raise HTTPException(422, f"column decision names unknown map {requested_map!r}")
            decision["map"] = canonical_map
            selected_map = mappings_by_name[canonical_map]
            if selected_map.source != str(decision["source"]):
                raise HTTPException(
                    422,
                    f"column decision source {decision['source']!r} does not match "
                    f"map {canonical_map!r}",
                )
            if selected_map.subject.classes:
                decision["map_class"] = expanded_class(selected_map.subject.classes[0])
            else:
                decision.pop("map_class", None)
            # Datatypes are established from the persisted source below, never
            # accepted as a browser assertion.
            decision.pop("datatype", None)

        # R22: the derived tables in play here — the dataset's own reshape
        # ledger (persisted source), plus the staged round's applied spec
        # when this call is reading a staged copy instead (see ``source_paths``
        # below: persisted wins, staged is the fallback).
        derived_names = _reshape_derived_names_for_dataset(cfg.registry_root, dataset_id)
        if body.staging_id:
            derived_names |= _reshape_derived_names_for_staging(source_dir)
        max_rows_by_name = _reshape_inspect_max_rows_by_name(derived_names)

        def run() -> dict[str, object]:
            merged_decisions = _merge_column_decisions(existing_decisions, incoming)
            persisted = registry.list_source_files(cfg.registry_root, dataset_id)
            source_paths = {path.name: path for path in (persisted or staged_paths)}
            incoming_sources = {str(d["source"]) for d in incoming}
            missing_sources = sorted(incoming_sources - set(source_paths))
            if missing_sources:
                raise HTTPException(422, f"dataset source does not contain {missing_sources[0]!r}")
            current_decisions = [
                decision for decision in merged_decisions if str(decision["source"]) in source_paths
            ]
            requested_sources = {str(d["source"]) for d in current_decisions}
            inspections = []
            # Nothing left to check against the source when the request only
            # withdrew the last stored decision.
            if requested_sources:
                try:
                    inspections, _ = inspect_source_set(
                        [source_paths[name] for name in sorted(requested_sources)],
                        dialects=mapping_ir.dialects or None,
                        max_rows_by_name=max_rows_by_name,
                    )
                except (OSError, UnicodeError, ValueError) as exc:
                    raise HTTPException(
                        422, f"could not inspect dataset source: {exc}"
                    ) from exc
            # ColumnSummary.inferred_type is intentionally sample-based and is
            # unsafe for emitting datatypes. Reuse the full-column scan that the
            # normal design repair path uses; every other value remains a string.
            strict_types = design_loop._numeric_types_by_source(source_dir, mapping_ir)
            source_columns = {
                inspection.name: {
                    column.name: strict_types.get(inspection.name, {}).get(
                        column.name, "xsd:string"
                    )
                    for column in inspection.columns
                }
                for inspection in inspections
            }
            incoming_keys = {_column_decision_key(decision) for decision in incoming}
            for decision in current_decisions:
                source = str(decision["source"])
                column = str(decision["column"])
                if _column_decision_key(
                    decision
                ) in incoming_keys and column not in source_columns.get(source, {}):
                    raise HTTPException(422, f"source {source!r} has no column {column!r}")
            decisions = [
                decision
                for decision in current_decisions
                if str(decision["column"]) in source_columns.get(str(decision["source"]), {})
            ]
            for decision in decisions:
                if decision.get("action") != "include":
                    decision.pop("datatype", None)
                    continue
                source_types = source_columns.get(str(decision["source"]), {})
                datatype = source_types.get(str(decision["column"]))
                if datatype:
                    decision["datatype"] = datatype
            try:
                new_md, changed = apply_column_decisions_to_document(
                    proposal_md, decisions, source_columns=source_columns
                )
                human_meta = _load_display_meta(cfg.registry_root, dataset_id)
                if human_meta:
                    new_md, _restored = apply_display_meta_to_document(new_md, human_meta)
                settled_meanings = _load_column_meanings(cfg.registry_root, dataset_id)
                if settled_meanings:
                    new_md, _restored = apply_column_meanings_to_document(new_md, settled_meanings)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            requires_reingest = False
            if changed:
                mat = materialize_schema(
                    new_md, ".", dataset_id, write=False, source_dir=source_dir
                )
                if mat.mapping_ir_issues:
                    raise HTTPException(422, {"mapping_ir_issues": mat.mapping_ir_issues})
                if not (mat.rml_ttl or "").strip():
                    raise HTTPException(409, "the edited mapping spec could not generate RML")
                try:
                    substrate.validate_rml_design(
                        substrate.substitute_run_id(mat.rml_ttl), source_dir
                    )
                except substrate.RmlValidationError as exc:
                    raise HTTPException(422, {"validation_issues": list(exc.issues)}) from exc
                artifacts = {
                    "diagram.md": mat.diagram_md or "",
                    "model.yaml": mat.rdf_config_model or "",
                    "mie.yaml": mat.mie_yaml or "",
                    "mapping.rml.ttl": mat.rml_ttl or "",
                    "mapping.yaml": mat.mapping_ir_yaml or "",
                }
                _issues, advisories, _dups = _design_checks_at_materialize(
                    cfg.registry_root,
                    dataset_id,
                    artifacts["mapping.rml.ttl"],
                    source_dir=source_dir,
                    column_decisions=decisions,
                )
                meta = registry.update_dataset_artifacts(
                    cfg.registry_root,
                    dataset_id,
                    artifacts,
                    complete=mat.complete,
                    warnings=mat.warnings,
                    traps=list(data["meta"].get("traps") or []),
                    exit_code=int(data["meta"].get("exit_code") or 0),
                    proposal_md=new_md,
                    advisories=advisories,
                )
                if meta is None:
                    raise HTTPException(404, f"dataset {dataset_id!r} not found")
                requires_reingest = artifacts["mapping.rml.ttl"] != str(
                    (data.get("artifacts") or {}).get("mapping.rml.ttl") or ""
                )
            else:
                # A decision that changes no mapping artifact can still resolve a
                # human-review advisory. Re-save the unchanged bundle so the
                # dataset's persisted meta stops repeating only that confirmed
                # notice (the filter is fail-closed for any unlisted column).
                artifacts = {
                    key: str(value or "") for key, value in (data.get("artifacts") or {}).items()
                }
                _issues, advisories, _dups = _design_checks_at_materialize(
                    cfg.registry_root,
                    dataset_id,
                    artifacts.get("mapping.rml.ttl", ""),
                    source_dir=source_dir,
                    column_decisions=decisions,
                )
                meta = registry.update_dataset_artifacts(
                    cfg.registry_root,
                    dataset_id,
                    artifacts,
                    complete=bool(data["meta"].get("complete")),
                    warnings=list(data["meta"].get("warnings") or []),
                    traps=list(data["meta"].get("traps") or []),
                    exit_code=int(data["meta"].get("exit_code") or 0),
                    proposal_md=proposal_md,
                    advisories=advisories,
                )
                if meta is None:
                    raise HTTPException(404, f"dataset {dataset_id!r} not found")
            _remember_column_decisions(cfg.registry_root, dataset_id, decisions)
            return {
                "dataset_id": dataset_id,
                "changed": changed,
                "proposal_md": new_md,
                "requires_reingest": requires_reingest,
            }

        return await asyncio.to_thread(run)

    @app.get("/api/datasets/{dataset_id}/reshape")
    async def get_dataset_reshape(dataset_id: str) -> dict[str, object]:
        """The dataset's reshape ledger (ADR source-reshape.md R13/R19) — the
        Workbench "見直す" entry point. 404 when the dataset never went through
        reshape (most datasets)."""
        if registry.load_dataset(cfg.registry_root, dataset_id) is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        ledger = _load_reshape_ledger(cfg.registry_root, dataset_id)
        if ledger is None:
            raise HTTPException(404, f"dataset {dataset_id!r} has no reshape ledger")
        return {
            "dataset_id": dataset_id,
            "spec": ledger.get("spec") or {},
            "stale": ledger.get("stale") or [],
            "counts": (ledger.get("spec") or {}).get("counts") or {},
        }

    @app.put("/api/datasets/{dataset_id}/reshape", dependencies=_write_auth)
    async def put_dataset_reshape(
        dataset_id: str, body: ReshapeSpecBody
    ) -> dict[str, object]:
        """Edit the judged 判断表 after publish (R18/R19/R21): validate (R6),
        re-check every op against the CURRENTLY persisted raw (R14), and
        regenerate the derived tables in place. Disabling a group here removes
        its file — the PRIOR ledger's derived tables are dropped before the new
        ones are written, exactly like the staging POST.
        """
        if registry.load_dataset(cfg.registry_root, dataset_id) is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        errors = reshape.validate_spec(body.spec)
        if errors:
            raise _coded_error(422, "reshape.invalid_spec", "; ".join(errors))
        source_dir = registry.source_dir(cfg.registry_root, dataset_id)
        if source_dir is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        prior = _load_reshape_ledger(cfg.registry_root, dataset_id)
        prior_spec = prior.get("spec") if prior else None
        if isinstance(prior_spec, dict):
            for name in reshape.derived_tables(prior_spec):
                (source_dir / name).unlink(missing_ok=True)
        ledger, _reasons = await _reshape_regenerate(cfg.registry_root, dataset_id, body.spec)
        if ledger is None:  # unreachable (body.spec is always given) — defensive
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        _write_reshape_ledger(cfg.registry_root, dataset_id, ledger)
        return {
            "dataset_id": dataset_id,
            "spec": ledger["spec"],
            "stale": ledger["stale"],
            "counts": ledger["spec"].get("counts") or {},
        }

    @app.get("/api/datasets/{dataset_id}/column-meanings")
    async def get_dataset_column_meanings(dataset_id: str) -> dict[str, object]:
        """Return the settled ``(source, column)`` meanings for this dataset.

        設計（mapping.yaml）に写っている label/unit を既定層に、明示 store を
        上に重ねる — POST は store→設計へ投影するので、設計は常に store を含む
        上位集合。store だけを返すと、明示保存を経ていないデータセットの
        やり直しが③を空欄で開く（``_column_meanings_from_design``）。
        """
        if registry.load_dataset(cfg.registry_root, dataset_id) is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        return {
            "dataset_id": dataset_id,
            "meanings": _merge_column_meanings(
                _column_meanings_from_design(cfg.registry_root, dataset_id),
                _load_column_meanings(cfg.registry_root, dataset_id),
            ),
        }

    @app.post("/api/datasets/{dataset_id}/column-meanings", dependencies=_write_auth)
    async def set_dataset_column_meanings(
        dataset_id: str, body: ColumnMeaningsBody
    ) -> dict[str, object]:
        """Record what source columns MEAN, and project that onto the design.

        ADR ``meaning-before-identity.md``. The store is keyed by
        ``(source, column)`` because that is what a meaning is ABOUT — it holds
        whether or not a design maps the column today, and it survives a redesign
        that re-mints every predicate. The projection onto §9 is the same
        deterministic splice the predicate-keyed display-meta edit does: display
        metadata only (K8), no triple and no value changes.

        A meaning for a column the current design does not map is stored and
        reported as unmapped rather than refused: the person answered a question
        about their data, and the answer is not wrong just because the design has
        not caught up.
        """
        data = registry.load_dataset(cfg.registry_root, dataset_id)
        if data is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        # exclude_unset: a field the client did not send is "leave it alone",
        # while an empty string is "clear it" (_merge_column_meanings).
        incoming = [
            {
                **meaning.model_dump(exclude_unset=True),
                "source": meaning.source,
                "column": meaning.column,
            }
            for meaning in body.meanings
        ]
        for meaning in incoming:
            if not str(meaning.get("source") or "").strip():
                raise HTTPException(422, "a column meaning requires a source")
            if not str(meaning.get("column") or "").strip():
                raise HTTPException(422, "a column meaning requires a column")
        if not incoming:
            raise HTTPException(422, "at least one column meaning is required")
        proposal_md = registry.load_proposal(cfg.registry_root, dataset_id) or ""
        if not proposal_md.strip():
            raise HTTPException(409, f"dataset {dataset_id!r} has no stored design to edit")
        source_dir = registry.source_dir(cfg.registry_root, dataset_id)

        def run() -> dict[str, object]:
            meanings = _merge_column_meanings(
                _load_column_meanings(cfg.registry_root, dataset_id), incoming
            )
            # The store holds the merged STATE, where a cleared field is simply
            # gone. Downstream an absent field means "leave it alone", so a
            # deliberate clear rides along as the empty string it was sent as.
            cleared = [
                meaning
                for meaning in incoming
                if any(
                    field in meaning and not str(meaning[field] or "").strip()
                    for field in ("label", "unit")
                )
            ]
            try:
                new_md, changed = apply_column_meanings_to_document(
                    proposal_md, [*meanings, *cleared]
                )
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            if changed:
                projected, warnings = _artifacts_from_document(new_md, dataset_id, source_dir)
                artifacts = {k: v or "" for k, v in projected.items()}
                # A meaning is display metadata: the compiled mapping must come
                # back unchanged. If it did not, something else is wrong with the
                # document, and overwriting a working mapping over a label edit
                # would be the worst possible trade.
                stored_rml = str((data.get("artifacts") or {}).get("mapping.rml.ttl") or "")
                if stored_rml.strip() and not artifacts["mapping.rml.ttl"].strip():
                    raise HTTPException(
                        409,
                        "the stored design no longer compiles, so the meaning could not "
                        "be saved without losing the mapping",
                    )
                registry.update_dataset_artifacts(
                    cfg.registry_root,
                    dataset_id,
                    artifacts,
                    complete=bool(data["meta"].get("complete")),
                    warnings=warnings,
                    traps=list(data["meta"].get("traps") or []),
                    exit_code=int(data["meta"].get("exit_code") or 0),
                    proposal_md=new_md,
                    advisories=list(data["meta"].get("advisories") or []),
                )
            _remember_column_meanings(cfg.registry_root, dataset_id, meanings)
            return {"dataset_id": dataset_id, "changed": changed, "stored": True}

        return await asyncio.to_thread(run)

    @app.get("/api/datasets/{dataset_id}/draft-stats")
    async def dataset_draft_stats(dataset_id: str) -> dict[str, object]:
        """Per-class entity counts of the dataset's draft graph + source data rows.

        Backs the kantan tier's correspondence card (ADR kantan-mode-two-tier-ux.md
        K12): "source file N rows → M entities per kind (still an unpublished
        draft)". Counts DISTINCT subjects per class in the staged version graph
        recorded at ingest — the same "current draft" resolution ``/alignment``
        and ``/promote`` use (``meta.graph_iri``, falling back to the dataset key
        graph for pre-part5 records) — and pairs them with the per-file data-row
        counts of the persisted tabular source. The row↔entity correspondence is
        how a domain expert spots a collapsed key with their own eyes; no triple
        counts here by design (K12).

        Read-only and forgiving: a dataset that was never ingested, or an
        unreachable Oxigraph, returns 200 with ``classes: []`` (the UI hides the
        card) — only an unknown dataset 404s.
        """
        data = registry.load_dataset(cfg.registry_root, dataset_id)
        if data is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        meta = data.get("meta") or {}
        artifacts = data.get("artifacts") or {}

        classes: list[dict[str, object]] = []
        # Before promote the data sits in the staged draft (``graph_iri``);
        # promote clears ``ingested``/``graph_iri`` and records the SAME version
        # graph as ``live_graph`` (an O(1) pointer flip — nothing moves). Reading
        # only ``ingested`` therefore made the correspondence card vanish exactly
        # when it matters most: 見直す on an already-published dataset, where the
        # question is "does the published version still say what I meant?".
        # /trial-queries already resolves it this way; this is the same rule.
        if meta.get("ingested") or meta.get("promoted"):
            staged_iri = (
                meta.get("graph_iri")  # the staged draft (pre-promote)
                or meta.get("live_graph")  # the live version graph (post-promote)
                or substrate.canonical_graph_iri(dataset_id)  # pre-part5 records
            )
            q = (
                f"SELECT ?class (COUNT(DISTINCT ?s) AS ?n) WHERE {{ "
                f"GRAPH <{staged_iri}> {{ ?s a ?class }} }} "
                f"GROUP BY ?class ORDER BY DESC(?n)"
            )
            client: OxigraphClient = app.state.client
            res: dict | None
            try:
                res = await client.sparql_select(q)
            except Exception:  # store unreachable → empty card, never a 500
                res = None
            bindings = []
            if isinstance(res, dict):
                results = res.get("results")
                if isinstance(results, dict):
                    bindings = results.get("bindings", [])
            # CURIEs resolve against THIS dataset's declared prefixes (same
            # extraction the ontology projection uses) — display enrichment only.
            prefixes = STANDARD_PREFIXES | extract_prefixes(
                str(artifacts.get("mapping.rml.ttl") or ""),
                str(artifacts.get("mie.yaml") or ""),
            )
            for b in bindings:
                cls = b.get("class") or {}
                n_raw = (b.get("n") or {}).get("value")
                if cls.get("type") != "uri" or n_raw is None:
                    continue
                try:
                    n = int(n_raw)
                except (TypeError, ValueError):
                    continue
                entry: dict[str, object] = {"iri": cls["value"], "n": n}
                curie = _curie_of(str(cls["value"]), prefixes)
                if curie:
                    entry["curie"] = curie
                classes.append(entry)

        def _rows_by_source() -> dict[str, int]:
            # Off the event loop: parsing the mapping's dialect annotations (rdflib)
            # and reading every source file are both blocking.
            try:
                pinned = _dialected_sources(str(artifacts.get("mapping.rml.ttl") or ""))
            except _DialectReadError:
                pinned = {}  # enrichment only: an unreadable annotation just loses the count
            return _count_source_rows(cfg.registry_root, dataset_id, pinned)

        source_rows = await asyncio.to_thread(_rows_by_source)
        # `counted` separates "nothing has been taken in yet" from "the count
        # failed": without it the UI said the latter for both, which reads as an
        # error on a screen where nothing is wrong (2026-08-19 review).
        return {
            "dataset_id": dataset_id,
            "classes": classes,
            "source_rows": source_rows,
            "counted": bool(meta.get("ingested") or meta.get("promoted")),
        }

    @app.post("/api/datasets/{dataset_id}/recount", dependencies=_write_auth)
    async def recount_dataset(dataset_id: str) -> JSONResponse:
        """Hand back everything needed to re-open「データの数えかた」on an
        ALREADY-SAVED design (ADR id-move-after-publish.md §9).

        A catalog review starts at S6 and deliberately drops the browser's copy of
        the source ("it is persisted server-side"). That is fine for reviewing
        meanings, but the counting gate needs two things the review does not
        carry: the SKELETON (subject-only view of the stored design) and a source
        the design endpoints can read. Both exist on the server already —

        * skeleton: ``skeleton_from_full_ir`` over the stored Mapping IR;
        * source: the persisted design-time files, re-staged (ADR
          source-staging.md) so every later design call takes a ``staging_id``
          exactly as it would for a freshly dropped file.

        Nothing is designed, changed or re-ingested here; this only re-opens a
        door with the materials the server was already holding.
        """
        data = registry.load_dataset(cfg.registry_root, dataset_id)
        if data is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        text = ((data.get("artifacts") or {}).get("mapping.yaml") or "").strip()
        if not text:
            # A legacy raw-Turtle design has no spec to take a skeleton from; the
            # structural rework for those stays in the detail tier.
            raise _coded_error(
                422,
                "dataset.no_mapping_spec",
                "this dataset has no mapping spec to re-open the counting gate from",
            )
        try:
            from asterism_step0.spec_yaml import load_spec_yaml
            from asterism_step0.staged_propose import skeleton_from_full_ir

            skeleton, _ = skeleton_from_full_ir(load_spec_yaml(text) or {})
        except Exception as exc:
            raise _coded_error(
                422,
                "dataset.no_mapping_spec",
                "the stored mapping spec could not be read",
            ) from exc

        source_paths = registry.list_source_files(cfg.registry_root, dataset_id)
        if not source_paths:
            raise _coded_error(
                422,
                "dataset.no_source",
                "this dataset has no persisted source to re-check the counting against",
            )
        staging.sweep(cfg.registry_root)
        sid = staging.new_id()
        sdir = staging.dir_for(cfg.registry_root, sid, create=True)
        try:
            # The persisted files are ALREADY canonical (slugged, workbooks
            # expanded at attach), so they are copied to both places verbatim —
            # re-running the upload conversion would rename them a second time
            # and the design's own ``source:`` values would stop matching.
            (sdir / "raw").mkdir(parents=True, exist_ok=True)
            for path in source_paths:
                await asyncio.to_thread(shutil.copy2, path, sdir / "raw" / path.name)
                await asyncio.to_thread(shutil.copy2, path, sdir / path.name)
            recount_names = {
                k: v
                for k, v in _dataset_source_names(data["meta"]).items()
                if k in {p.name for p in source_paths}
            }
            # The origins of the files still on disk ride along, so a re-attach
            # after the counting gate keeps the dataset's ``source_origins``
            # (ADR source-switch §6) instead of forgetting where they came from.
            kept = {p.name for p in source_paths}
            recount_origins = [
                o
                for o in (data["meta"].get("source_origins") or [])
                if isinstance(o, dict) and o.get("name") in kept
            ]
            staging.write_meta(
                sdir,
                [p.name for p in source_paths],
                names=recount_names,
                origins=recount_origins,
            )
        except Exception:
            shutil.rmtree(sdir, ignore_errors=True)
            raise
        return JSONResponse(
            {
                "dataset_id": dataset_id,
                "skeleton": skeleton,
                "staging_id": sid,
                # name + size, the shape the wizard already keeps for a dropped
                # file — so "is this the same source?" compares like with like.
                "sources": [{"name": p.name, "size": p.stat().st_size} for p in source_paths],
                "expires_at": staging.expires_at(sdir),
            }
        )

    @app.get("/api/datasets/{dataset_id}/id-move")
    async def dataset_id_move(dataset_id: str) -> JSONResponse:
        """What the pending re-ingest does to this dataset's PUBLISHED addresses.

        Read by the publish screen before the human presses 公開 (ADR
        id-move-after-publish.md; K10's "see the consequence first"). Recorded at
        ingest, so it survives a reload — the answer must not live only in the
        job result the wizard happened to receive.

        ``changes_ids: false`` is the answer for everything that does not move an
        address: a first publication, a meaning-only edit, a dataset that was
        never published.
        """
        data = registry.load_dataset(cfg.registry_root, dataset_id)
        if data is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        record = data["meta"].get("id_move")
        if not isinstance(record, dict):
            return JSONResponse({"dataset_id": dataset_id, "changes_ids": False})
        # Read-time only: the stored record keeps the saved names; the names the
        # user dropped (meta.source_names) are added as ``source_label``.
        source_names = _dataset_source_names(data["meta"])
        if source_names:
            record = dict(record)
            for key in ("moved", "blocked"):
                entries = record.get(key)
                if isinstance(entries, list):
                    record[key] = [
                        {**e, "source_label": source_names[e["source"]]}
                        if isinstance(e, dict) and e.get("source") in source_names
                        else e
                        for e in entries
                    ]
        return JSONResponse({"dataset_id": dataset_id, **record})

    @app.get("/api/datasets/{dataset_id}/trial-queries")
    async def dataset_trial_queries(dataset_id: str) -> dict[str, object]:
        """Deterministic "try it" queries over the dataset's staged draft graph.

        Backs the kantan tier's S7 ためす screen (ADR kantan-mode-two-tier-ux.md
        K9): right after the draft ingest the wizard auto-runs a fixed set of
        read-only aggregates — per-kind entity counts, the busiest numeric
        field's range, and the entity holding its maximum (its subject IRI is
        the citation) — so the user experiences "citable facts" on their own
        data before publishing. LLM-free by design: the question sentences are
        assembled client-side from the returned labels; this endpoint reports
        numbers, IRIs and the exact SPARQL it ran (the UI folds it as 技術情報).
        Labels/units come from the Mapping IR (K8) + the model.yaml projection —
        never re-derived by an AI. Works before AND after promote: the staged
        version graph a promote points ``liveGraph`` at is the same graph.
        ``read_from`` says which of the two answered — ``"draft"`` (staged, not
        yet published) or ``"published"`` (the version a promote made live;
        ``"retracted"`` while that version is withdrawn) — and stays null when
        nothing was read.

        Read-only and forgiving like /draft-stats: a never-ingested dataset or
        an unreachable store returns 200 with ``available: false`` (the UI
        offers a retry; S7 must stay passable — the human gates are S4/S6/S8).
        When no numeric field exists, ``samples`` carries real entity IRIs of
        the biggest kind instead (the ADR's fallback) and ``range``/``top``
        are null. Only an unknown dataset 404s.
        """
        data = registry.load_dataset(cfg.registry_root, dataset_id)
        if data is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        meta = data.get("meta") or {}
        artifacts = data.get("artifacts") or {}
        out: dict[str, object] = {
            "dataset_id": dataset_id,
            "available": False,
            "read_from": None,
            "classes": [],
            "count_sparql": None,
            "entities": None,
            "range": None,
            "top": None,
            "samples": None,
        }
        # Before promote the data sits in the staged draft (``graph_iri``);
        # promote clears ``ingested``/``graph_iri`` and records the SAME version
        # graph as ``live_graph`` (O(1) pointer flip, nothing moves) — so the S9
        # done screen can re-fetch its question chips after a reload too.
        if not (meta.get("ingested") or meta.get("promoted")):
            return out

        # Display enrichment (:func:`_trial_display`); for the kinds the shared
        # reader (:func:`_kind_labels`, below). All deterministic; all optional.
        label_of, unit_of = await asyncio.to_thread(_trial_display, artifacts)

        def decorate(entry: dict[str, object], iri: str) -> dict[str, object]:
            got = label_of(iri)
            if got:
                entry["label"] = got
            unit = unit_of(iri)
            if unit:
                entry["unit"] = unit
            return entry

        # どちらのデータに問い合わせたか — 画面はこれを見て言い分ける（理由は
        # :func:`_trial_graph`。公開済みを見直しで開いた実機 2026-10-05 の件を含む）。
        staged_iri, read_from = _trial_graph(dataset_id, meta)
        client: OxigraphClient = app.state.client

        async def select(q: str) -> list[dict] | None:
            """Bindings, or None when the store call failed (degrade, never 500)."""
            try:
                res = await client.sparql_select(q)
            except Exception:
                return None
            if isinstance(res, dict):
                results = res.get("results")
                if isinstance(results, dict):
                    bindings = results.get("bindings", [])
                    if isinstance(bindings, list):
                        return bindings
            return []

        # 1) Per-kind counts — the same aggregation the S6 correspondence card
        #    shows, restated here as the first answered question.
        count_q = (
            f"SELECT ?class (COUNT(DISTINCT ?s) AS ?n) WHERE {{ "
            f"GRAPH <{staged_iri}> {{ ?s a ?class }} }} "
            f"GROUP BY ?class ORDER BY DESC(?n) ?class"
        )
        rows = await select(count_q)
        if rows is None:
            return out  # store down → available: false, the UI offers retry
        kind_names = await _kind_labels(
            client,
            cfg.registry_root,
            str(artifacts.get("mapping.yaml") or ""),
            [
                str((b.get("class") or {}).get("value") or "")
                for b in rows
                if (b.get("class") or {}).get("type") == "uri"
            ],
        )
        classes: list[dict[str, object]] = []
        for b in rows:
            cls = b.get("class") or {}
            n_raw = (b.get("n") or {}).get("value")
            if cls.get("type") != "uri" or n_raw is None:
                continue
            try:
                n = int(n_raw)
            except (TypeError, ValueError):
                continue
            entry: dict[str, object] = {"iri": cls["value"], "n": n}
            got = kind_names.get(str(cls["value"])) or label_of(str(cls["value"]))
            if got:
                entry["label"] = got
            classes.append(entry)
        out["available"] = True
        out["read_from"] = read_from
        out["classes"] = classes
        out["count_sparql"] = count_q

        # 1b) No typed classes at all — a legal shape (real weak-model designs
        #     often declare no rr:class): the first question falls back to the
        #     plain entity count so the screen never opens empty-handed.
        if not classes:
            ent_q = (
                f"SELECT (COUNT(DISTINCT ?s) AS ?n) WHERE {{ GRAPH <{staged_iri}> {{ ?s ?p ?o }} }}"
            )
            ent_rows = await select(ent_q) or []
            ent_raw = (ent_rows[0].get("n") or {}).get("value") if ent_rows else None
            try:
                ent_n = int(ent_raw) if ent_raw is not None else 0
            except (TypeError, ValueError):
                ent_n = 0
            if ent_n > 0:
                out["entities"] = {"n": ent_n, "sparql": ent_q}

        # 2) Numeric fields by usage. The busiest one with an actual spread
        #    (min < max) becomes the range question; the next such field (or the
        #    same when it is the only one) the top-value question. Deterministic
        #    tie-break by predicate IRI. Numbers are recognised by a cast
        #    attempt (xsd:double(str(?v)) — an un-castable literal leaves ?num
        #    unbound), NOT by isNumeric(): real ingests routinely carry numbers
        #    as plain string literals, which isNumeric() would hide entirely.
        num_q = (
            f"PREFIX xsd: <http://www.w3.org/2001/XMLSchema#> "
            f"SELECT ?p (COUNT(?num) AS ?n) (MIN(?num) AS ?min) (MAX(?num) AS ?max) WHERE {{ "
            f"GRAPH <{staged_iri}> {{ ?s ?p ?v FILTER(isLiteral(?v)) "
            f"BIND(xsd:double(str(?v)) AS ?num) FILTER(BOUND(?num)) }} }} "
            f"GROUP BY ?p ORDER BY DESC(?n) ?p LIMIT 12"
        )
        num_rows = await select(num_q) or []
        spread: list[dict[str, object]] = []
        for b in num_rows:
            p = b.get("p") or {}
            vmin = (b.get("min") or {}).get("value")
            vmax = (b.get("max") or {}).get("value")
            if p.get("type") != "uri" or vmin is None or vmax is None:
                continue
            try:
                has_spread = float(vmin) < float(vmax)
                n = int((b.get("n") or {}).get("value") or 0)
            except (TypeError, ValueError):
                continue
            if has_spread:
                spread.append({"iri": p["value"], "n": n, "min": vmin, "max": vmax})
        if spread:
            pick = spread[0]
            out["range"] = decorate(
                {
                    "predicate_iri": pick["iri"],
                    "n": pick["n"],
                    "min": pick["min"],
                    "max": pick["max"],
                    "sparql": num_q,
                },
                str(pick["iri"]),
            )

        # 3) The entity holding the maximum of the top-question field, with its
        #    other literal values as context ("1.42 — 試料: BiTe-04, 温度: 500")
        #    and its IRI as the citation the whole screen exists to show.
        top_pick = spread[1] if len(spread) > 1 else (spread[0] if spread else None)
        if top_pick:
            top_iri = str(top_pick["iri"])
            top_q = (
                f"PREFIX xsd: <http://www.w3.org/2001/XMLSchema#> "
                f"SELECT ?s ?v WHERE {{ GRAPH <{staged_iri}> {{ "
                f"?s <{top_iri}> ?v FILTER(isLiteral(?v)) "
                f"BIND(xsd:double(str(?v)) AS ?num) FILTER(BOUND(?num)) }} }} "
                f"ORDER BY DESC(?num) ?s LIMIT 1"
            )
            top_rows = await select(top_q) or []
            subj = (top_rows[0].get("s") or {}) if top_rows else {}
            top_v = (top_rows[0].get("v") or {}).get("value") if top_rows else None
            if subj.get("type") == "uri" and top_v is not None:
                subject_iri = str(subj["value"])
                detail_q = (
                    f"SELECT ?p ?v WHERE {{ GRAPH <{staged_iri}> {{ "
                    f"<{subject_iri}> ?p ?v FILTER(isLiteral(?v)) }} }} ORDER BY ?p LIMIT 12"
                )
                details: list[dict[str, object]] = []
                for db in await select(detail_q) or []:
                    dp = db.get("p") or {}
                    dv = (db.get("v") or {}).get("value")
                    if dp.get("type") != "uri" or dv is None:
                        continue
                    if dp["value"] == top_iri:
                        continue  # the answer value itself is not context
                    details.append(
                        decorate(
                            {"predicate_iri": dp["value"], "value": dv},
                            str(dp["value"]),
                        )
                    )
                out["top"] = decorate(
                    {
                        "predicate_iri": top_iri,
                        "value": top_v,
                        "subject_iri": subject_iri,
                        "subject_details": details,
                        "sparql": top_q,
                    },
                    top_iri,
                )

        # 4) ADR fallback for shapes with no numeric field at all: real entity
        #    IRIs — of the biggest kind when classes exist, of any subject
        #    otherwise — so the "every fact has a permanent ID" promise is
        #    still demonstrated with the user's own data.
        if out["range"] is None and out["top"] is None:
            biggest = classes[0] if classes else None
            if biggest:
                sample_q = (
                    f"SELECT ?s WHERE {{ GRAPH <{staged_iri}> {{ "
                    f"?s a <{biggest['iri']}> }} }} ORDER BY ?s LIMIT 3"
                )
            else:
                sample_q = (
                    f"SELECT DISTINCT ?s WHERE {{ GRAPH <{staged_iri}> {{ "
                    f"?s ?p ?o FILTER(isIRI(?s)) }} }} ORDER BY ?s LIMIT 3"
                )
            iris = [
                str((b.get("s") or {}).get("value"))
                for b in await select(sample_q) or []
                if (b.get("s") or {}).get("type") == "uri"
            ]
            if iris:
                samples: dict[str, object] = {
                    "class_iri": biggest["iri"] if biggest else None,
                    "iris": iris,
                    "sparql": sample_q,
                }
                if biggest and biggest.get("label"):
                    samples["label"] = biggest["label"]
                out["samples"] = samples
        return out

    @app.post("/api/datasets/{dataset_id}/trial-queries/run")
    async def dataset_trial_query_run(
        dataset_id: str, body: TrialQueryRunBody
    ) -> dict[str, object]:
        """⑥「自分の問い」を、/trial-queries と同じ graph（staged の下書き。公開後は公開した版）で
        1 回走らせる。決定論のテンプレート（LLM なし・自由記述の SPARQL なし）。

        ``op`` = ``count``（種類の件数・``kind_iri`` 必須）/ ``range``（項目の数値の範囲・
        ``property_iri`` 必須・``kind_iri`` で絞れる）/ ``top``（項目の上位の値 1 件と、その記録の
        IRI を引用として）。IRI は埋め込む前に検査する（http(s) の IRI 以外・区切り文字入りは
        422）。
        答えは /trial-queries と同じ形 — ``classes`` / ``range`` / ``top`` のうち問いに当たる 1 つが
        入り、ほかは ``null``。``sparql`` に流した SPARQL がそのまま付く。公開後は同じ問いが
        公開済みのデータ（canonical）で答える ``q_`` ツールになる。

        読むだけで、ストアが読めないときは 200 の ``available: false``（画面を止めない）。
        知らないデータセットだけ 404。
        """
        data = registry.load_dataset(cfg.registry_root, dataset_id)
        if data is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        problem = selection_error(body.op, body.kind_iri or None, body.property_iri or None)
        if problem:
            raise HTTPException(422, problem)
        meta = data.get("meta") or {}
        out: dict[str, object] = {
            "dataset_id": dataset_id,
            "op": body.op,
            "available": False,
            "read_from": None,
            "classes": [],
            "count_sparql": None,
            "entities": None,
            "range": None,
            "top": None,
            "samples": None,
        }
        if not (meta.get("ingested") or meta.get("promoted")):
            return out
        label_of, unit_of = await asyncio.to_thread(_trial_display, data.get("artifacts") or {})

        def decorate(entry: dict[str, object], iri: str) -> dict[str, object]:
            if got := label_of(iri):
                entry["label"] = got
            if unit := unit_of(iri):
                entry["unit"] = unit
            return entry

        graph, read_from = _trial_graph(dataset_id, meta)
        question = {"op": body.op, "kind_iri": body.kind_iri, "property_iri": body.property_iri}
        sparql = build_question_sparql(question, graph=graph)
        client: OxigraphClient = app.state.client

        async def select(q: str) -> list[dict] | None:
            try:
                res = await client.sparql_select(q)
            except Exception:
                return None
            bindings = (res.get("results") or {}).get("bindings") if isinstance(res, dict) else None
            return bindings if isinstance(bindings, list) else []

        rows = await select(sparql)
        if rows is None:
            return out  # store down → available: false, the UI offers retry
        out["available"] = True
        out["read_from"] = read_from

        def val(b: dict, name: str) -> str | None:
            v = (b.get(name) or {}).get("value")
            return str(v) if v is not None else None

        if body.op == "count":
            kind = str(body.kind_iri)
            n = 0
            for b in rows:
                try:
                    n = int(val(b, "n") or 0)
                except ValueError:
                    n = 0
            entry_c: dict[str, object] = {"iri": kind, "n": n}
            # 種類の表示名は /trial-queries と同じ読み手（:func:`_kind_labels`）。
            kind_names = await _kind_labels(
                client,
                cfg.registry_root,
                str((data.get("artifacts") or {}).get("mapping.yaml") or ""),
                [kind],
            )
            if got := kind_names.get(kind) or label_of(kind):
                entry_c["label"] = got
            out["classes"] = [entry_c]
            out["count_sparql"] = sparql
        elif body.op == "range":
            prop = str(body.property_iri)
            b = rows[0] if rows else {}
            try:
                n = int(val(b, "n") or 0)
            except ValueError:
                n = 0
            entry: dict[str, object] = {
                "predicate_iri": prop,
                "n": n,
                "min": val(b, "min") if n else None,
                "max": val(b, "max") if n else None,
                "sparql": sparql,
            }
            for src, dst in (("minSubject", "min_subject_iri"), ("maxSubject", "max_subject_iri")):
                if n and val(b, src):
                    entry[dst] = val(b, src)
            out["range"] = decorate(entry, prop)
        else:  # top
            prop = str(body.property_iri)
            subj = (rows[0].get("s") or {}) if rows else {}
            subject_iri = str(subj["value"]) if subj.get("type") == "uri" else None
            top_v = val(rows[0], "v") if rows else None
            if subject_iri is not None and top_v is not None:
                # 主語の IRI はストアが返した uri 型の値（利用者の入力ではない）。念のため
                # 区切り文字が入っていれば付随の値は引かない。
                detail_q = (
                    None
                    if any(c in subject_iri for c in '<>" \n')
                    else f"SELECT ?p ?v WHERE {{ GRAPH <{graph}> {{ "
                    f"<{subject_iri}> ?p ?v FILTER(isLiteral(?v)) }} }} ORDER BY ?p LIMIT 12"
                )
                details: list[dict[str, object]] = []
                for db in (await select(detail_q) if detail_q else None) or []:
                    dp, dv = val(db, "p"), val(db, "v")
                    if dp is None or dv is None or dp == prop:
                        continue  # the answer value itself is not context
                    details.append(decorate({"predicate_iri": dp, "value": dv}, dp))
                out["top"] = decorate(
                    {
                        "predicate_iri": prop,
                        "value": top_v,
                        "subject_iri": subject_iri,
                        "subject_details": details,
                        "sparql": sparql,
                    },
                    prop,
                )
        return out

    @app.get("/api/datasets/{dataset_id}/history")
    async def get_dataset_history(dataset_id: str) -> dict[str, object]:
        """Redesign snapshots (newest first) — metadata only, contents by id below."""
        data = registry.load_dataset(cfg.registry_root, dataset_id)
        if data is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        snapshots = registry.list_dataset_history(cfg.registry_root, dataset_id)
        return {"dataset_id": dataset_id, "count": len(snapshots), "snapshots": snapshots}

    @app.get("/api/datasets/{dataset_id}/history/{snapshot_id}")
    async def get_dataset_history_snapshot(dataset_id: str, snapshot_id: str) -> dict[str, object]:
        """One redesign snapshot's stored artifacts + unified diffs vs the CURRENT set.

        The diff answers the reviewer's actual question — "what did this redesign
        change?" — without shipping a diff engine to the browser. Direction is
        snapshot → current (the snapshot is the ``---`` side). Unchanged files are
        omitted from ``diffs``; files that exist on only one side diff against
        empty — EXCEPT a file that is no longer a design artifact at all. An
        older snapshot still carries the retired ``ingester.py``, and diffing it
        against nothing would put a whole-file deletion at the top of every
        historical redesign — a change the person never made, about a file the
        product no longer has. Restricting the comparison to today's artifact
        set drops it from the view instead (the bytes stay on disk untouched).
        """
        data = registry.load_dataset(cfg.registry_root, dataset_id)
        if data is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        snapshot = registry.load_dataset_history(cfg.registry_root, dataset_id, snapshot_id)
        if snapshot is None:
            raise HTTPException(404, f"snapshot {snapshot_id!r} not found")

        current: dict[str, str] = {
            name: str(text or "") for name, text in (data.get("artifacts") or {}).items()
        }
        proposal_md = registry.load_proposal(cfg.registry_root, dataset_id)
        if proposal_md is not None:
            current["proposal.md"] = proposal_md

        comparable = set(registry.artifact_names()) | {"proposal.md"}

        def run() -> dict[str, str]:
            diffs: dict[str, str] = {}
            old_files: dict[str, str] = snapshot["artifacts"]
            for name in sorted((set(old_files) | set(current)) & comparable):
                old = old_files.get(name, "")
                new = current.get(name, "")
                if old == new:
                    continue
                diff = "\n".join(
                    difflib.unified_diff(
                        old.splitlines(),
                        new.splitlines(),
                        fromfile=f"{name} ({snapshot_id})",
                        tofile=f"{name} (current)",
                        lineterm="",
                    )
                )
                if diff:
                    diffs[name] = diff
            return diffs

        diffs = await asyncio.to_thread(run)
        return {"dataset_id": dataset_id, "snapshot": snapshot, "diffs": diffs}

    @app.get("/api/datasets/{dataset_id}/tools")
    async def list_dataset_tools(dataset_id: str) -> dict[str, object]:
        """List a dataset's declared query tools (the "grow verified tools" store).

        Tools live at ``registry/<id>/query_tools.yaml`` and are loaded by the
        same engine the repo example datasets use, so a saved tool becomes a
        verified, deterministic Ask tool for this dataset (no repo PR needed)."""
        if registry.load_dataset(cfg.registry_root, dataset_id) is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        tools = registry.list_query_tools(cfg.registry_root, dataset_id)
        return {"dataset_id": dataset_id, "tools": [annotate_output_kind(t) for t in tools]}

    @app.get("/api/datasets/{dataset_id}/tools/{tool_name}")
    async def get_dataset_tool(dataset_id: str, tool_name: str) -> dict[str, object]:
        """One declared query tool, in the same annotated shape as the list route
        (§3: a renderer picking a single tool should not have to re-fetch the
        whole list to learn its ``output_kind``)."""
        if registry.load_dataset(cfg.registry_root, dataset_id) is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        tools = registry.list_query_tools(cfg.registry_root, dataset_id)
        tool = next((t for t in tools if str(t.get("name")) == tool_name), None)
        if tool is None:
            raise HTTPException(404, f"tool {tool_name!r} not found")
        return {"dataset_id": dataset_id, "tool": annotate_output_kind(tool)}

    @app.post("/api/datasets/{dataset_id}/tools", dependencies=_write_auth)
    async def save_dataset_tool(dataset_id: str, body: QueryToolBody) -> dict[str, object]:
        """Add/replace one query tool on a dataset (upsert by name).

        The submitted tool is validated with ``parse_query_tools`` (read-only
        SELECT/ASK + safe ``{{placeholder}}`` binding) AND ``lint_query_tool``
        (rendered-template parse with the store's own parser, undeclared-prefix
        and filter-only-variable checks) before it is persisted — a tool that
        would fail at execution time is 400 with the actionable reason, never
        saved. Saving IS the human-vet gate: a person deliberately submits a
        tool they have reviewed (same trust model as the Tier 0 function
        library; nothing is generated at runtime). Lint *warnings* do not block
        the save; they are returned for the reviewer.

        Dry run (best-effort, advisory): a tool that parses and lints clean can
        still be a 0-row tool — a pattern stricter than the data (observed
        live: required triples not every row carries, or a version-lag between
        the template and the live graph). When every required parameter has a
        default, the saved template is executed once with default arguments
        against the canonical scope; 0 rows adds a warning and the row count is
        returned as ``dry_run``. Never blocks the save (store down / no
        canonical data yet → ``dry_run: null``)."""
        if registry.load_dataset(cfg.registry_root, dataset_id) is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        # 予約名: 自動の 3 本（公開のたびに置き換わる）と、⑥「自分の問い」が公開で使う ``q_``
        # 接頭辞（公開のたびに questions.json から作り直され、無いものは消える）。人の保存が
        # この名前を取ると、次の公開で黙って上書き・削除される。
        if is_reserved_tool_name(body.name):
            raise HTTPException(
                422,
                f"tool name {body.name!r} is reserved (自動のツールと、自分の問いが公開で使う "
                "'q_' で始まる名前は、保存するツールには使えません)",
            )
        tool = body.model_dump()
        if tool.get("output_kind") is None:
            tool.pop("output_kind", None)
        try:
            parsed = parse_query_tools({"tools": [tool]})
        except QueryToolError as exc:
            raise HTTPException(400, f"invalid query tool: {exc}") from exc
        lint = lint_query_tool(parsed[0])
        if lint.errors:
            raise HTTPException(400, "invalid query tool: " + "; ".join(lint.errors))
        try:
            registry.save_query_tool(cfg.registry_root, dataset_id, tool)
        except registry.QueryToolsUnreadable as exc:
            # 読めない query_tools.yaml を空として上書きすると人のツールが消える
            raise HTTPException(409, f"保存を中止しました: {exc}") from exc
        warnings = list(lint.warnings)
        dry_run: dict[str, object] | None = None
        client = getattr(app.state, "client", None)
        runnable = all(not p.required or p.default is not None for p in parsed[0].params)
        if client is not None and runnable:
            try:
                out = await run_query_tool(client, parsed[0], {}, max_rows=1)
                dry_run = {"rows": out["count"], "truncated": out["truncated"]}
                if out["count"] == 0:
                    warnings.append(
                        "dry run with default arguments returned 0 rows against the "
                        "current canonical data — the pattern may be stricter than the "
                        "data (required triples not every row carries; consider "
                        "OPTIONAL), a term may not match, or the dataset is not "
                        "promoted/re-ingested yet. Saved anyway; verify on the live "
                        "graph."
                    )
            except Exception:  # advisory only — a dry-run failure never blocks a save
                dry_run = None
        return {
            "dataset_id": dataset_id,
            "saved": parsed[0].name,
            "warnings": warnings,
            "dry_run": dry_run,
            "tools": registry.list_query_tools(cfg.registry_root, dataset_id),
        }

    @app.delete("/api/datasets/{dataset_id}/tools/{tool_name}", dependencies=_write_auth)
    async def delete_dataset_tool(dataset_id: str, tool_name: str) -> dict[str, object]:
        """Remove one declared query tool from a dataset."""
        if registry.load_dataset(cfg.registry_root, dataset_id) is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        try:
            removed = registry.delete_query_tool(cfg.registry_root, dataset_id, tool_name)
        except registry.QueryToolsUnreadable as exc:
            raise HTTPException(409, f"削除を中止しました: {exc}") from exc
        if not removed:
            raise HTTPException(404, f"tool {tool_name!r} not found")
        return {
            "dataset_id": dataset_id,
            "deleted": tool_name,
            "tools": registry.list_query_tools(cfg.registry_root, dataset_id),
        }

    @app.post("/api/datasets/{dataset_id}/tools/propose", dependencies=_write_auth)
    async def propose_dataset_tool(
        dataset_id: str,
        body: ToolProposeBody,
        x_api_key: str | None = Header(default=None),
        x_llm_provider: str | None = Header(default=None),
        x_llm_model: str | None = Header(default=None),
        x_llm_api_base: str | None = Header(default=None),
        x_llm_max_tokens: str | None = Header(
            default=None,
            description="Output-token cap override (positive integer); absent → provider default",
        ),
    ) -> dict[str, object]:
        """P2: AI-draft ONE query tool from a natural-language intent.

        The LLM (user-brought key, never stored) drafts a parameterized read-only
        SPARQL tool grounded in this dataset's vocabulary, then SELF-CORRECTS
        against deterministic validation (parse + lint with the store's parser +
        the RML-mapped closed vocabulary; ``asterism_api.tool_loop``) — up to 3
        rounds, targeted defects + a closed-menu oracle fed back each time.
        ``body.autocorrect=false`` limits it to a single shot (vet still runs).
        The best draft is RETURNED FOR HUMAN REVIEW with its ``valid`` flag,
        remaining ``warnings`` and per-round ``rounds`` record — it is NOT
        saved; the person reviews/edits it and saves via ``POST .../tools``
        (the human-vet gate). The API key is required (LLM call)."""
        data = registry.load_dataset(cfg.registry_root, dataset_id)
        if data is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        if not body.intent.strip():
            raise HTTPException(400, "intent is required")
        arts = data["artifacts"]
        provider, model, api_base, key = _llm_coords(
            x_api_key, x_llm_provider, x_llm_model, x_llm_api_base, cfg.registry_root
        )
        if not key and not _is_copilot(provider):
            raise HTTPException(
                400,
                "AI draft needs an API key — set one in Settings, or have the "
                "operator configure a server-side key (ASTERISM_LLM_KEY_<PROVIDER>)",
            )
        llm = _resolve_llm(
            provider, model, api_base, key, max_tokens=_llm_max_tokens(x_llm_max_tokens)
        )

        def run() -> ToolLoopResult:
            return propose_tool_with_correction(
                llm,
                intent=body.intent,
                model_yaml=arts.get("model.yaml", "") or "",
                mie_yaml=arts.get("mie.yaml", "") or "",
                # The RML is the ground truth for the dataset's real namespaces +
                # predicate/class IRIs — the vocabulary oracle and the closed-set
                # vet both derive from it.
                rml_ttl=arts.get("mapping.rml.ttl", "") or "",
                language=body.language,
                max_rounds=3 if body.autocorrect else 1,
            )

        try:
            res = await asyncio.to_thread(run)
        except Exception as exc:  # LLM failure with no draft -> 502 with the reason
            raise HTTPException(502, f"AI draft failed: {exc}") from exc
        await asyncio.to_thread(
            _record_llm_usage, cfg.registry_root, "tool.propose", provider, llm, model
        )
        warnings = list(res.warnings)
        dry_run: dict[str, object] | None = None
        client = getattr(app.state, "client", None)
        if res.valid and client is not None:
            # Same advisory dry run as the save endpoint: tell the reviewer NOW
            # if the (clean) draft returns 0 rows with default arguments.
            try:
                draft_tool = parse_query_tools({"tools": [res.draft]})[0]
                if all(not p.required or p.default is not None for p in draft_tool.params):
                    out = await run_query_tool(client, draft_tool, {}, max_rows=1)
                    dry_run = {"rows": out["count"], "truncated": out["truncated"]}
                    if out["count"] == 0:
                        warnings.append(
                            "dry run with default arguments returned 0 rows against "
                            "the current canonical data — the pattern may be stricter "
                            "than the data, a term may not match, or the dataset is "
                            "not promoted/re-ingested yet."
                        )
            except Exception:
                dry_run = None
        return {
            "dataset_id": dataset_id,
            "draft": res.draft,
            "valid": res.valid,
            "error": res.error,
            "warnings": warnings,
            "dry_run": dry_run,
            "rounds": res.rounds,
        }

    @app.post("/api/datasets/{dataset_id}/tools/{tool_name}/run")
    async def run_dataset_tool(
        dataset_id: str, tool_name: str, body: ToolRunBody
    ) -> dict[str, object]:
        """Run ONE saved query tool deterministically — typed, read-only, key-free.

        This is the verified-tool *execution* path (product_direction: 決定論・型付
        きを主役, no LLM). The template was vetted by a human at save time; here we
        only bind the caller's typed arguments safely (type-checked + escaped, never
        string-concatenated) and run the result over the canonical FROM-merge — the
        same deterministic path the MCP surface exposes. Needs no API key. Allowed
        even in a typed-only exposure profile: it is NOT the raw-SPARQL escape, it is
        the typed path that profile is meant to keep (so it stays unauthenticated —
        no graph mutation, no arbitrary SPARQL). Returns
        ``{tool, count, items, truncated, sparql}``."""
        if registry.load_dataset(cfg.registry_root, dataset_id) is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        match = next(
            (
                t
                for t in registry.list_query_tools(cfg.registry_root, dataset_id)
                if t.get("name") == tool_name
            ),
            None,
        )
        if match is None:
            raise HTTPException(404, f"tool {tool_name!r} not found")
        try:
            tool = parse_query_tools({"tools": [match]})[0]
        except QueryToolError as exc:  # a saved tool should already be valid
            raise HTTPException(400, f"invalid query tool: {exc}") from exc
        client: OxigraphClient = app.state.client
        try:
            return await run_query_tool(client, tool, dict(body.args or {}))
        except QueryToolError as exc:
            # A caller-actionable problem: bad/missing/typed-wrong argument, or
            # a broken saved template (run_query_tool translates the store's
            # parse failure into the lint detail). The message already names
            # the tool and the cause.
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:  # a real store/transport failure stays a 5xx
            raise HTTPException(502, f"tool run failed: {exc}") from exc

    @app.post("/api/datasets/{dataset_id}/source", dependencies=_write_auth)
    async def attach_source(
        dataset_id: str,
        files: list[UploadFile] = File(
            default=[], description="Design-time source file(s) (CSV or JSON)"
        ),
        staging_id: str = Form(
            default="",
            description="A staged source (POST /api/staging) to attach INSTEAD of files.",
        ),
    ) -> JSONResponse:
        """Persist the sources a dataset was designed from (reproducibility, Task E).

        Saved alongside the registry bundle (``<id>/source/``) so a *design*-stage
        dataset can later be ingested from the catalog with no re-attach. The
        workbench calls this right after materialize (step 3 保存). CSV and JSON
        sources are both accepted (#19). Overwrites any previously attached source.

        ``staging_id`` (ADR source-staging.md): attach what was staged at drop
        time — its RAW uploads replay through the very same converter as a fresh
        upload (an ``.xlsx`` keeps its original alongside, exactly as before),
        and the staging record is consumed.

        The response also carries ``validation_issues`` / ``advisories``
        RECOMPUTED against the source that was just attached. The kantan flow
        runs materialize → attach → ingest, so the first materialize mints the
        dataset and therefore has no source: "column X of your file is not used
        by this design" — the one thing that tells a user a weak model dropped
        17 of their 20 columns — could not be computed even once, and the value
        stored on the dataset at that moment was the source-less (empty) one.
        Answering it here means the caller learns it at the first moment it is
        knowable, with no extra round-trip and no LLM call.
        """
        existing = registry.load_dataset(cfg.registry_root, dataset_id)
        if existing is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        staged_reshape_spec: dict | None = None
        if staging_id:
            try:
                sdir, _paths = staging.load(cfg.registry_root, staging_id)
            except staging.StagingNotFound as exc:
                raise HTTPException(404, f"staging {staging_id!r} not found (expired?)") from exc
            raw = staging.raw_paths(sdir)
            if not raw:
                raise HTTPException(404, f"staging {staging_id!r} holds no sources")
            smeta = _staging_meta(sdir)
            # The judged spec from the "表の形" screen (R13), read BEFORE the
            # record below is consumed — this round's spec wins outright over
            # whatever the dataset's own reshape.json ledger already held.
            smeta_reshape = smeta.get("reshape")
            if isinstance(smeta_reshape, dict) and isinstance(smeta_reshape.get("spec"), dict):
                staged_reshape_spec = smeta_reshape["spec"]
            uploads = _uploads_from_dir(sdir / "raw")
            # The raw workbook is re-converted here, so the sheet choice made at
            # S2 has to be re-applied — otherwise the design maps three sheets
            # and the dataset persists all seven (K6 / KZ-A-09).
            keep = {str(n) for n in (smeta.get("sources") or [])} or None
            staged_names = smeta.get("names")
            try:
                saved, meta = await _persist_source_uploads(
                    cfg.registry_root,
                    dataset_id,
                    uploads,
                    keep,
                    names=staged_names if isinstance(staged_names, dict) else None,
                )
            finally:
                for u in uploads:
                    await u.close()
            # The uploads' identity travels with them (ADR source-switch §6): the
            # rows whose raw file was persisted (a narrowed sheet choice keeps the
            # workbook, which is what the hash is of). Replaced wholesale, like
            # source/ itself is.
            # NOTE: match against the files actually in source/, not ``saved`` —
            # a workbook's original is kept alongside its derived CSVs but is
            # not listed in ``saved`` (review 2026-10-23: xlsx origins vanished).
            persisted_dir = registry.source_dir(cfg.registry_root, dataset_id)
            staged_origins = [
                o
                for o in (smeta.get("origins") or [])
                if isinstance(o, dict)
                and isinstance(o.get("name"), str)
                and persisted_dir is not None
                and (persisted_dir / o["name"]).is_file()
            ]
            registry.update_meta_atomic(
                cfg.registry_root, dataset_id, {"source_origins": staged_origins}
            )
            # Consumed: the dataset's source/ is now the durable home.
            staging.delete(cfg.registry_root, staging_id)
        else:
            if not files:
                raise HTTPException(400, "no source files uploaded")
            saved, meta = await _persist_source_uploads(cfg.registry_root, dataset_id, files)
            # A direct upload replaced source/ — whatever origins were recorded no
            # longer describe the files on disk.
            registry.update_meta_atomic(cfg.registry_root, dataset_id, {"source_origins": []})
        # Reshape (R13/R14/R21): raw was just (re)persisted above — regenerate
        # its derived tables from THIS raw, never trust whatever the old ones
        # said. The staged spec (a fresh design round) wins outright; otherwise
        # fall back to whatever this dataset's own ledger already held (a
        # redesign / re-attach with no reshape screen this round, R21).
        reshape_spec_to_apply = staged_reshape_spec
        if reshape_spec_to_apply is None:
            existing_reshape_ledger = _load_reshape_ledger(cfg.registry_root, dataset_id)
            if existing_reshape_ledger is not None:
                reshape_spec_to_apply = existing_reshape_ledger.get("spec")
        reshape_advisories: list[str] = []
        if reshape_spec_to_apply is not None:
            reshape_ledger, reshape_advisories = await _reshape_regenerate(
                cfg.registry_root, dataset_id, reshape_spec_to_apply
            )
            if reshape_ledger is not None:
                _write_reshape_ledger(cfg.registry_root, dataset_id, reshape_ledger)
                # F: the derived tables just written are ordinary source files
                # too (registry.list_source_files already sees them — it scans
                # the directory) — refresh the persisted ``source_files`` list
                # the same way append already does, so the catalog/detail view
                # shows them from this attach on, not only after the first
                # append. The prior conversion sidecar record is preserved.
                refreshed = await asyncio.to_thread(
                    registry.list_source_files, cfg.registry_root, dataset_id
                )
                meta = (
                    registry.mark_source_saved(
                        cfg.registry_root,
                        dataset_id,
                        [p.name for p in refreshed],
                        conversion=meta.get("conversion"),
                    )
                    or meta
                )
        current = registry.load_dataset(cfg.registry_root, dataset_id) or existing
        rml_ttl = str((current.get("artifacts") or {}).get("mapping.rml.ttl") or "")
        decisions = _load_column_decisions(cfg.registry_root, dataset_id)
        if decisions:
            paths = registry.list_source_files(cfg.registry_root, dataset_id)
            source_names = {path.name for path in paths}
            # R22: this attach just (re)generated the derived tables above —
            # cap their column profile the same as every other design entrance.
            derived_names = _reshape_derived_names_for_dataset(cfg.registry_root, dataset_id)
            source_columns = await asyncio.to_thread(
                _source_column_names,
                paths,
                rml_ttl,
                _reshape_inspect_max_rows_by_name(derived_names),
            )
            kept_decisions = [
                decision
                for decision in decisions
                if str(decision["source"]) in source_names
                and (
                    str(decision["source"]) not in source_columns
                    or str(decision["column"]) in source_columns[str(decision["source"])]
                )
            ]
            stale_decisions = [decision for decision in decisions if decision not in kept_decisions]
            stale_includes = [
                decision for decision in stale_decisions if decision.get("action") == "include"
            ]
            if stale_includes:
                proposal_md = registry.load_proposal(cfg.registry_root, dataset_id) or ""
                try:
                    new_md, changed = remove_stale_column_includes_from_document(
                        proposal_md, stale_includes
                    )
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from exc
                if changed:
                    artifacts_raw, warnings = await asyncio.to_thread(
                        _artifacts_from_document,
                        new_md,
                        dataset_id,
                        registry.source_dir(cfg.registry_root, dataset_id),
                    )
                    artifacts = {key: value or "" for key, value in artifacts_raw.items()}
                    updated = registry.update_dataset_artifacts(
                        cfg.registry_root,
                        dataset_id,
                        artifacts,
                        complete=bool(current["meta"].get("complete")),
                        warnings=warnings,
                        traps=list(current["meta"].get("traps") or []),
                        exit_code=int(current["meta"].get("exit_code") or 0),
                        proposal_md=new_md,
                        advisories=list(current["meta"].get("advisories") or []),
                    )
                    if updated is None:
                        raise HTTPException(404, f"dataset {dataset_id!r} not found")
                    meta = updated
                    rml_ttl = artifacts["mapping.rml.ttl"]
            if stale_decisions:
                _remember_column_decisions(cfg.registry_root, dataset_id, kept_decisions)
        try:
            issues, advisories, _dups = await asyncio.to_thread(
                _design_checks_at_materialize, cfg.registry_root, dataset_id, rml_ttl
            )
        except Exception:  # advice must never fail an otherwise-successful attach
            logger.exception("design checks after source attach failed (continuing)")
            issues, advisories = [], []
        # R14: an invalidated reshape op is exactly the kind of thing a human
        # attaching a source needs to see — folded into the same advisories
        # list the design checks already answer here.
        advisories = [*advisories, *reshape_advisories]
        return JSONResponse(
            {
                "dataset_id": dataset_id,
                "source_files": saved,
                "dataset": meta,
                "validation_issues": issues,
                "advisories": advisories,
            }
        )

    @app.post("/api/documents", dependencies=_write_auth)
    async def create_document_dataset(
        name: str = Form("document"),
        files: list[UploadFile] = File(
            ..., description="One or more JATS .xml, Word .docx, or .pdf documents"
        ),
    ) -> JSONResponse:
        """Create a DOCUMENT dataset from one or MORE uploaded JATS/Word/PDF files.

        Unlike CSV/JSON — which go through the LLM design → materialize flow — a
        structured document needs no schema. This creates the registry record,
        persists the source(s) (a ``.docx`` is converted to JATS by pandoc; a ``.pdf`` is
        persisted RAW and converted by the Docling sidecar at *ingest* — the slow ML step
        lives in the async ingest job; both set ``source_kind=xml``), and auto-attaches
        the reusable document recall tools (``search_text`` / ``quote_with_citation`` /
        ``fetch_passage``). Multiple documents land in ONE dataset (the accumulating
        "定例ミーティング" model — ingest structures every source). Ingest + promote remain
        explicit human gates.
        """
        uploads = [f for f in files if f.filename]
        if not uploads:
            raise HTTPException(400, "no document uploaded")
        # A document accepts ANY filename (sanitized in _persist_source_uploads); only
        # the extension must be a document kind. CSV/JSON keep strict name validation.
        for f in uploads:
            if Path(f.filename).suffix.lower() not in _DOCUMENT_SOURCE_SUFFIXES:
                raise HTTPException(
                    400, "a document must be a JATS .xml, a Word .docx, or a .pdf file"
                )
        meta = registry.save_dataset(
            cfg.registry_root,
            name or "document",
            {"diagram.md": "classDiagram\n  class Document"},
            complete=True,
            warnings=[],
            traps=[],
            exit_code=0,
            created_at=datetime.now(UTC).isoformat(),
        )
        dataset_id = meta["id"]
        # Roll back the just-created (still empty) record unless creation FULLY
        # succeeds — not only on HTTPException. A client disconnect mid-upload
        # (starlette ClientDisconnect) or an OSError (disk full, permission) raises a
        # non-HTTPException that the old `except HTTPException` let escape, leaving a
        # source-less orphan dataset for a re-upload to duplicate. A `finally` guard
        # also covers cancellation; the delete is best-effort so it never masks the
        # original error.
        created_ok = False
        try:
            saved, meta = await _persist_source_uploads(cfg.registry_root, dataset_id, uploads)
            for tool in _document_tool_specs():
                registry.save_query_tool(cfg.registry_root, dataset_id, tool)
            created_ok = True
            return JSONResponse(
                {"dataset_id": dataset_id, "source_files": saved, "dataset": meta},
                status_code=201,
            )
        finally:
            if not created_ok:
                with contextlib.suppress(Exception):
                    registry.delete_dataset(cfg.registry_root, dataset_id)

    @app.post("/api/datasets/{dataset_id}/documents", dependencies=_write_auth)
    async def append_document(
        dataset_id: str,
        file: UploadFile = File(..., description="A JATS .xml, .docx, or .pdf document to add"),
    ) -> JSONResponse:
        """Add another document to an existing, promoted document dataset (incremental).

        The document analogue of ``POST /api/datasets/{id}/append``: structure just
        this document and POST-merge it into the live graph, so a dataset grows
        document by document (e.g. a running "定例ミーティング" of meeting minutes) and
        ``search_text`` / ``quote_with_citation`` span every document added. Synchronous —
        a JATS/Word document structures in milliseconds; a ``.pdf`` blocks for the Docling
        sidecar conversion (one document; full async append is a follow-up).
        """
        doc_name = str(file.filename or "document")
        try:
            result = await _append_document_to_dataset(
                cfg.registry_root, app.state.client, dataset_id, file, docling_url=cfg.docling_url
            )
        except AppendError as exc:
            _log_job(
                cfg,
                {
                    "kind": "append",
                    "dataset_id": dataset_id,
                    "file": doc_name,
                    "status": "error",
                    "error": exc.detail,
                    "ended_at": datetime.now(UTC).isoformat(),
                },
            )
            if exc.code == BUSY_CODE:  # ほかの操作と同じ形（409・code・Retry-After）で返す
                raise DatasetBusy from exc
            raise HTTPException(exc.status, exc.detail) from exc
        _log_job(
            cfg,
            {
                "kind": "append",
                "dataset_id": dataset_id,
                "file": doc_name,
                "status": "ok",
                "triples_in_batch": result["triples_in_batch"],
                "append_seq": result["append_seq"],
                "ended_at": datetime.now(UTC).isoformat(),
            },
        )
        return JSONResponse(result, status_code=200)

    @app.post("/api/datasets/{dataset_id}/ingest", dependencies=_write_auth)
    async def ingest_dataset(
        dataset_id: str,
        files: list[UploadFile] = File(
            default=[],
            description="Source file(s) the RML maps (CSV or JSON). Optional — when "
            "omitted, the dataset's persisted design-time source is used (Task E).",
        ),
    ) -> JSONResponse:
        """Phase 5 (#15): human-gated ingest of a dataset's approved RML mapping.

        Runs the dataset's persisted ``mapping.rml.ttl`` through the Morph-KGC
        substrate (NO generated code — only the closed Tier 0 functions) and streams
        the result straight into the dataset's **per-dataset canonical graph**. That
        graph is excluded from the Ask scope until promote flips its control-graph
        flag, so the data is not a citable fact until separately promoted (the flag,
        not graph existence, gates citability — memory-bounded promote needs no
        later MOVE). This is the explicit second gate after ``materialize`` (which
        only saves the RML draft).

        Source CSVs are either uploaded here (and persisted as the dataset's
        design-time source) or — when omitted — taken from that persisted source,
        so a *design*-stage dataset can be ingested straight from the catalog with
        no re-attach (Task E).

        **Scalable / background (ADR scalable-declarative-ingestion.md)**: validation
        is synchronous (4xx below), then the heavy work runs as a background job —
        Morph-KGC writes N-Triples to a file, which is streamed into the draft graph
        in row-chunked POSTs. Returns ``202 {job_id}``; progress + completion stream
        over ``GET /api/jobs/{job_id}/stream`` (SSE). This lets a large dataset
        (millions of triples) load with live progress instead of a blocking request
        that times out.
        """
        data = registry.load_dataset(cfg.registry_root, dataset_id)
        if data is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        # A document (JATS/XML) dataset takes the DOCUMENT path: a closed, vetted
        # deterministic structurer (asterism.documents) — NO RML, NO Morph-KGC, NO
        # generated code (CLAUDE.md「生成コードを実行しない」). A CSV/JSON dataset
        # takes the declarative RML path.
        is_document = str((data.get("meta") or {}).get("source_kind") or "csv") == "xml"

        # Uploaded sources (if any) refresh + persist the design-time source; an
        # ingest with no upload reuses whatever source was persisted. (Synchronous
        # so the file is on disk before the background job reads it.)
        uploaded = [f for f in files if f.filename]
        if uploaded:
            await _persist_source_uploads(cfg.registry_root, dataset_id, uploaded)
        source_paths = registry.list_source_files(cfg.registry_root, dataset_id)
        if not source_paths:
            raise HTTPException(
                400,
                "取り込むには元のファイル (CSV / JSON / XML) が必要です。"
                "設計時に置いたファイルをもう一度追加してください",
            )
        source_dir = source_paths[0].parent

        rml_ttl = ""
        # Each item: (xml_text, paper_iri, conversion|None). A document dataset can hold
        # MORE THAN ONE document (a "定例ミーティング" of accumulated minutes); ingest
        # structures every .xml source so a snapshot re-ingest reproduces the whole feed
        # from the source set (A7), staying consistent with incremental document append.
        docs_to_structure: list[tuple[str, str, dict | None]] = []
        pdfs_to_convert: list[Path] = []
        if is_document:
            xml_paths = [p for p in source_paths if p.suffix.lower() == ".xml"]
            pdfs_to_convert = [p for p in source_paths if p.suffix.lower() == ".pdf"]
            if not xml_paths and not pdfs_to_convert:
                raise HTTPException(400, "document ingest needs a .xml (JATS) or .pdf source")
            # A .pdf needs the Docling sidecar; fail fast with a clear 422 (before the
            # job) when it is not configured — same graceful degrade as absent pandoc.
            if pdfs_to_convert and not cfg.docling_url:
                raise HTTPException(
                    422,
                    "PDF ingestion requires the Docling sidecar, which is not configured. "
                    "Set ASTERISM_DOCLING_URL to its URL, or convert the PDF to JATS/Word first.",
                )
            meta_conv = (data.get("meta") or {}).get("conversion") or None
            for p in xml_paths:
                txt = p.read_text(encoding="utf-8")
                doc_id = documents.derive_doc_id(txt, fallback=p.stem)
                piri = f"{_DOCUMENT_RESOURCE_BASE}/{dataset_id}/{doc_id}"
                # Per-doc conversion from the sidecar; fall back to the meta hint only
                # when there is a single document (preserves the original behaviour).
                conv = _doc_conversion_for(p) or (meta_conv if len(xml_paths) == 1 else None)
                docs_to_structure.append((txt, piri, conv))
        else:
            rml_ttl = str(data["artifacts"].get("mapping.rml.ttl", "") or "")
            if not rml_ttl.strip():
                # An empty RML usually means the §9 mapping spec did not compile
                # at materialize time (the design was still saved, with the
                # compile problems in its warnings). Return the SAME structured
                # 422 shape as design validation below, so every ingest surface
                # renders a readable bullet list with a fix path instead of the
                # opaque "no declarative RML mapping" string (the ZEM x gpt-oss
                # live dead-end, 2026-07-23) — the wizard additionally stops
                # this state at the design step now, making this the fallback
                # gate for older registries / direct API calls.
                meta_warnings = [str(w) for w in ((data.get("meta") or {}).get("warnings") or [])]
                raise HTTPException(
                    422,
                    detail={
                        "error": "no declarative RML mapping",
                        "issues": [
                            "this dataset has no compiled RML mapping to ingest — "
                            "the mapping spec (§9) did not compile to RML; re-run "
                            "the design (見直す) so the self-correction loop can "
                            "repair the spec",
                            *meta_warnings,
                        ],
                    },
                )
            # Trust boundary (CLAUDE.md「生成コードを実行しない」): refuse a mapping that
            # would execute non-Tier-0 code or read outside this dataset's source dir.
            # Fail-closed and synchronous, so a malicious RML is rejected with a clear
            # 422 before any background job runs (the substrate re-checks before
            # Morph-KGC as defense in depth).
            try:
                substrate.assert_rml_safe(rml_ttl, source_dir)
            except substrate.RmlSafetyError as exc:
                raise HTTPException(422, f"unsafe RML mapping: {exc}") from exc
            # Design validation (also synchronous, before any job): catch a column
            # reference to a non-existent column or a wrong/missing Tier 0 function
            # parameter, returning a structured 422 whose `issues` list the UI renders
            # as a readable bullet list — instead of letting it surface as an opaque
            # Morph-KGC crash deep inside the background job. Validate the run-id-
            # substituted form so the runtime-only `{__run_id__}` placeholder (not a
            # CSV column) is never flagged. The substrate re-validates the prepared RML
            # before Morph-KGC as defense in depth.
            try:
                substrate.validate_rml_design(substrate.substitute_run_id(rml_ttl), source_dir)
            except substrate.RmlValidationError as exc:
                raise HTTPException(
                    422,
                    detail={
                        "error": "RML design validation failed",
                        "issues": exc.issues,
                    },
                ) from exc
        # part5: stream into a FRESH per-ingest version graph `canonical/{id}/v{n}`
        # — never touching the currently live graph. So a re-ingest needs no
        # un-publish and no DROP on the request path (the old version stays citable
        # until promote swaps the live pointer; it is dropped in the background
        # afterwards). The version graph stays out of the Ask scope until promote
        # points the dataset's liveGraph at it (draft isolation, flag-based).
        #
        # `reserve_data_seq` (not `next_data_seq`) *persists* the number now, so every
        # attempt — even one whose predecessor was killed / cancelled before its
        # cleanup ran — gets a fresh, empty version graph. A retry therefore never
        # streams into a partial left by a prior attempt (no stale-row / duplicate-
        # activity merge); the abandoned version is reclaimed by the failure-path drop
        # below or by startup reconciliation.
        dataset_key = substrate.canonical_graph_iri(dataset_id)
        data_seq = registry.reserve_data_seq(cfg.registry_root, dataset_id)
        staged_iri = substrate.versioned_graph_iri(dataset_id, data_seq)
        client: OxigraphClient = app.state.client

        dataset_name = str((data.get("meta") or {}).get("name") or dataset_id)
        source_names = ", ".join(p.name for p in source_paths)

        # Cooperative cancel (the start_coro contract): the job polls
        # ``should_cancel`` at its phase boundaries — per document, per PDF,
        # inside the Morph-KGC subprocess poll loop, and at every upload chunk.
        # A pending cancel (user POST /api/jobs/{id}/cancel, or the job timeout,
        # whose expiry sets the same event) raises IngestCancelledError — a plain
        # Exception, so a cancel mid-upload reuses the failure path's
        # chunked_drop_graph and no partial version graph outlives the job.
        async def ingest_job(
            emit: Callable[..., None], should_cancel: Callable[[], bool]
        ) -> dict[str, object]:
            started_at = datetime.now(UTC).isoformat()

            def check_cancel() -> None:
                if should_cancel():
                    raise substrate.IngestCancelledError("ingest cancelled")

            def log_outcome(status: str, **extra: object) -> None:
                # One activity-ledger line (GET /jobs) per outcome, so Workbench
                # ingests show up alongside watcher/append activity (audit ⑦).
                _log_job(
                    cfg,
                    {
                        "kind": "ingest",
                        "dataset_id": dataset_id,
                        "dataset_name": dataset_name,
                        "file": source_names,
                        "status": status,
                        "started_at": started_at,
                        "ended_at": datetime.now(UTC).isoformat(),
                        **extra,
                    },
                )

            async def run_pipeline() -> dict[str, object]:
                # None = the addresses question does not apply (never published /
                # nothing recorded / a document dataset, which mints no row ids).
                id_move: dict | None = None
                work = Path(tempfile.mkdtemp(prefix="asterism-ingest-"))
                try:
                    # ``dataset_id`` rides on the first frame so a resumed
                    # subscriber can verify its saved job id still refers to THIS
                    # dataset (job ids restart at job-1 when the api restarts).
                    emit(phase="materialize", message="RDF を生成中", dataset_id=dataset_id)
                    check_cancel()
                    nt_paths: list[Path] = []
                    if is_document:
                        # Document path: the vetted deterministic structurer writes each
                        # document's doco/nif graph as N-Triples (no morph-kgc). Blocking →
                        # off-loop. One sub-dir per doc so the .nt files do not collide.
                        for i, (txt, piri, conv) in enumerate(docs_to_structure):
                            check_cancel()
                            sub = work / f"doc_{i}"
                            sub.mkdir()
                            nt_paths.append(
                                await asyncio.to_thread(
                                    documents.document_to_nt_file,
                                    txt,
                                    paper_iri=piri,
                                    work_dir=str(sub),
                                    conversion=conv,
                                )
                            )
                        # PDF sources: the slow ML conversion (Docling sidecar) lives HERE,
                        # inside the async job, so the request returned 202 immediately and the
                        # UI follows SSE progress (ADR pdf-docling-conversion.md). Each PDF is
                        # converted to JATS, structured identically, and its conversion is
                        # disclosed (lit:DocumentConversionActivity) + recorded for A7 re-ingest.
                        # One Docling HTTP call is not interruptible; the cancel
                        # boundary is per PDF (same as propose's in-flight call).
                        for j, pdf_path in enumerate(pdfs_to_convert):
                            check_cancel()
                            emit(phase="converting", message=f"PDF を変換中 ({pdf_path.name})")
                            pdf_bytes = await asyncio.to_thread(pdf_path.read_bytes)
                            jats, converter = await asyncio.to_thread(
                                documents.convert_pdf_to_jats,
                                pdf_bytes,
                                sidecar_url=cfg.docling_url,
                            )
                            conv = {
                                "converter": converter,
                                "sourceFormat": "pdf",
                                "original": pdf_path.name,
                            }
                            await asyncio.to_thread(
                                (pdf_path.parent / f"{pdf_path.name}.conversion").write_text,
                                json.dumps(conv, ensure_ascii=False),
                                "utf-8",
                            )
                            # 変換結果（JATS）を控える — 「この論文から問いを提案」が要旨と結論を
                            # 読むため（Docling を呼び直さない・source の接尾辞でない）
                            await asyncio.to_thread(
                                (pdf_path.parent / f"{pdf_path.name}.jats").write_text,
                                jats,
                                "utf-8",
                            )
                            doc_id = documents.derive_doc_id(jats, fallback=pdf_path.stem)
                            piri = f"{_DOCUMENT_RESOURCE_BASE}/{dataset_id}/{doc_id}"
                            sub = work / f"pdf_{j}"
                            sub.mkdir()
                            nt_paths.append(
                                await asyncio.to_thread(
                                    documents.document_to_nt_file,
                                    jats,
                                    paper_iri=piri,
                                    work_dir=str(sub),
                                    conversion=conv,
                                )
                            )
                    else:
                        # Morph-KGC writes N-Triples to a file (memory-bounded); the
                        # subprocess CLI is blocking, so run it off the event loop.
                        # ``should_cancel`` reaches the subprocess poll loop, so a
                        # cancel interrupts even a minutes-long materialization.
                        nt_paths.append(
                            await asyncio.to_thread(
                                substrate.materialize_to_nt_file,
                                rml_ttl,
                                source_dir,
                                work_dir=work,
                                should_cancel=should_cancel,
                            )
                        )
                    total = sum(substrate.count_nt_lines(p) for p in nt_paths)
                    emit(phase="materialized", total=total)
                    # The target is a fresh, empty version graph — no clean-slate DROP
                    # needed (and the live graph is untouched, so Ask keeps serving the
                    # current version throughout the re-stream).
                    emit(phase="preparing", message="取り込み先グラフを準備中")
                    try:
                        triple_count = 0
                        for nt in nt_paths:
                            base = triple_count
                            triple_count += await substrate.stream_nt_file_to_oxigraph(
                                nt,
                                client,
                                staged_iri,
                                on_progress=lambda done, tot, base=base: emit(
                                    phase="upload", done=base + done, total=total
                                ),
                                should_cancel=should_cancel,
                            )
                        # Final gate: a cancel that lands after the last chunk must
                        # still drop the (complete but unwanted) version graph and
                        # skip the staged-pointer + mark_ingested commit below.
                        check_cancel()
                    except (Exception, asyncio.CancelledError):
                        # D6: never leave a partial version graph behind on failure (it
                        # was never live, so reclaiming it cannot affect a reader). Use a
                        # chunked delete — a partial can be large, and a single DROP of a
                        # multi-million-triple graph OOMs Oxigraph. CancelledError (the
                        # job-timeout path injects it at an await point) is included so
                        # a timed-out upload is reclaimed NOW, not at the next restart.
                        await substrate.chunked_drop_graph(client, staged_iri)
                        raise
                    # ADR id-move-after-publish.md: if this re-design changed HOW ids
                    # are made, the addresses already handed out are about to stop
                    # being the ones the data carries. Record where each one went,
                    # from the same rows, before the old version graph is superseded.
                    id_move = await _write_id_move_ledger(
                        client,
                        dataset_id,
                        data.get("meta") or {},
                        data.get("artifacts") or {},
                        source_dir,
                        source_paths,
                        work,
                        emit=emit,
                        should_cancel=should_cancel,
                    )
                finally:
                    shutil.rmtree(work, ignore_errors=True)  # the .nt can be GBs

                # ADR dataset-description-in-the-store.md §4: an ingest writes the
                # meta graph too — a design-stage dataset needs a description in
                # the catalog before it is ever promoted. But `data["meta"]` (read
                # at the START of this request, BEFORE this ingest ran) is the
                # publication state this re-ingest is layering ON TOP of: if the
                # dataset was already citable, the street's description must stay
                # whatever the last promote said until the NEXT promote — a
                # re-ingest alone must never swap it out from under a live
                # citation (the exact "見直し中に公開中の説明が化ける" failure §1
                # names). `data` itself, though, can have gone stale by now: this
                # is the tail of a background job that may have run for minutes,
                # and a concurrent POST /promote could have flipped
                # promoted=False -> True while it ran — relying on the
                # request-start snapshot here would replay the exact same failure
                # the paragraph above guards against, just via a race instead of
                # a stale request snapshot. Re-read the flag fresh, right before
                # `mark_ingested` below (whose OWN write unconditionally resets
                # promoted=False on disk — see its docstring — so this is the
                # last point at which the on-disk flag still answers "was this
                # promoted before THIS job's own ingest superseded it", and the
                # read must happen before that write, not after it).
                current = registry.load_dataset(cfg.registry_root, dataset_id)
                already_promoted = bool(((current or {}).get("meta") or {}).get("promoted"))
                # Record the staged version graph as the dataset's pending ingest.
                await substrate.set_staged_graph(client, dataset_key, staged_iri)
                meta = registry.mark_ingested(
                    cfg.registry_root,
                    dataset_id,
                    graph_iri=staged_iri,
                    triple_count=triple_count,
                    ingested_at=datetime.now(UTC).isoformat(),
                    data_seq=data_seq,
                )
                # The id-move record describes the draft that was JUST staged, so it
                # is written here and nowhere earlier: set when this draft moves
                # published ids, cleared when it does not. One left over from an
                # earlier ingest — a blocked move the human went back and undid —
                # would keep announcing itself on every screen that reads it before
                # publishing; one cleared before this commit could erase a warning
                # about a draft that is still the staged one.
                if id_move is not None or (meta or {}).get("id_move") is not None:
                    meta = registry.record_id_move(cfg.registry_root, dataset_id, id_move) or meta
                if not already_promoted:
                    # Same freshness argument for the artifacts: a redesign saved
                    # while this job ran must be what the catalog describes.
                    fresh = (current or data).get("artifacts") or {}
                    await _project_meta_graph(
                        client, dataset_id, fresh, registry_root=cfg.registry_root
                    )
                # Does the graph we just built say what the design said it would?
                # (ADR data-shape-checks.md) The existing gates stop at the design
                # boundary — columns exist, functions type-check — so a predicate
                # that materialized ZERO times, or a link whose target was never
                # minted, reaches the catalog looking healthy and answers every
                # question with silence. Advisory: the findings are persisted and
                # surfaced next to the design advisories; nothing is blocked. A
                # document dataset has no RML and is skipped inside the helper.
                if not is_document:
                    await _record_shape_findings(
                        cfg.registry_root, client, dataset_id, staged_iri, rml_ttl
                    )
                out: dict[str, object] = {
                    "dataset_id": dataset_id,
                    "graph_iri": staged_iri,
                    # Staged in a version graph but not yet citable (awaits promote).
                    "graph_kind": "staged",
                    "triple_count": triple_count,
                    "dataset": meta,
                }
                # Present only when published addresses move — the publish screen
                # shows it before the human presses 公開 (K10's "see it first").
                if id_move is not None:
                    out["id_move"] = id_move
                return out

            try:
                result = await run_pipeline()
            except substrate.IngestCancelledError:
                log_outcome("cancelled")
                raise
            except asyncio.CancelledError:
                # The job timeout (or a shutdown) — record it, then re-raise
                # (asyncio requires cancellation to propagate).
                log_outcome("error", error="job cancelled (timeout or shutdown)")
                raise
            except Exception as exc:
                log_outcome("error", error=str(exc) or type(exc).__name__)
                raise
            log_outcome(
                "ok",
                triples=result["triple_count"],
                graph_iri=staged_iri,
                data_seq=data_seq,
            )
            return result

        jobs: JobManager = app.state.jobs
        job_id = jobs.start_coro(ingest_job)
        return JSONResponse({"job_id": job_id}, status_code=202)

    @app.post("/api/datasets/{dataset_id}/append", dependencies=_write_auth)
    async def append_dataset(
        dataset_id: str,
        files: list[UploadFile] = File(
            ...,
            description="New batch source file(s) (CSV or JSON) to append to the live "
            "feed. Each name must match an rml:source in the mapping.",
        ),
    ) -> JSONResponse:
        """Incremental append (ADR incremental-ingest.md): grow a promoted dataset's
        live canonical graph with a new batch — the device-feed path.

        Materializes ONLY this batch (O(new rows)) and POST-merges it into the
        dataset's already-live canonical graph, so the new triples are immediately
        citable while existing triples/IRIs are untouched (re-emitted rows dedupe by
        their deterministic IRIs). No new version graph, no pointer swap, no DROP —
        unlike snapshot ``ingest`` which re-materializes the whole source set.

        Preconditions (4xx): the dataset exists, has an RML mapping, is *promoted* (a
        live graph to grow) and active (not retracted/deleted). A batch file is
        required (append always carries the new rows) and each must match an
        ``rml:source`` name, else it would silently materialize 0 triples. The batch is
        also accumulated into the dataset's source set so a later snapshot re-ingest
        reproduces the whole feed (A7).

        Trust model unchanged: same Morph-KGC + Tier 0 substrate (no generated code);
        the append is a Graph Store POST (the ingest write path), not a SPARQL UPDATE,
        so ``/api/sparql`` stays read-only. Append is idempotent — safe to retry. The
        same logic runs unattended via the per-dataset append watcher (§6).
        """
        uploaded = [f for f in files if f.filename]
        if not uploaded:
            raise HTTPException(400, "append requires at least one batch source file")
        batch = [(str(f.filename), await f.read()) for f in uploaded]
        batch_names = ", ".join(name for name, _ in batch)
        # Same activity-ledger record the append watcher writes — a manual append
        # from the catalog is the same operation, so it must not be invisible in
        # the activity view while the unattended path is recorded.
        try:
            result = await _append_batch_to_dataset(
                cfg.registry_root,
                app.state.client,
                dataset_id,
                batch,
                rebuilder=getattr(app.state, "crosswalk_rebuilder", None),
            )
        except AppendError as exc:
            _log_job(
                cfg,
                {
                    "kind": "append",
                    "dataset_id": dataset_id,
                    "file": batch_names,
                    "status": "error",
                    "error": exc.detail,
                    "ended_at": datetime.now(UTC).isoformat(),
                },
            )
            if exc.code == BUSY_CODE:  # ほかの操作と同じ形（409・code・Retry-After）で返す
                raise DatasetBusy from exc
            raise HTTPException(exc.status, exc.detail) from exc
        # 記録: 人の追記のまとまり（確かめは作らない。行が足された事実だけ）
        await record_store_mod.try_record_batch(
            app.state.client,
            entry=records_mod.ENTRY_TABLE,
            batch_key=f"append:{dataset_id}:{result.get('append_seq')}",
            sender=record_tickets.confirmer(cfg.single_user),
            round_kind=records_mod.ROUND_APPEND,
            count=result.get("triples_in_batch"),
        )
        _log_job(
            cfg,
            {
                "kind": "append",
                "dataset_id": dataset_id,
                "file": batch_names,
                "status": "ok",
                "triples_in_batch": result["triples_in_batch"],
                "append_seq": result["append_seq"],
                "ended_at": datetime.now(UTC).isoformat(),
            },
        )
        return JSONResponse(result)

    @app.get("/api/datasets/{dataset_id}/alignment")
    async def dataset_alignment(dataset_id: str) -> JSONResponse:
        """Preview the Reuse/New alignment of a dataset's staged graph vs canonical.

        What the human reviews *before* promoting (#15 S4): which predicates and
        classes the staged (ingested, not-yet-promoted) graph uses are already in
        the citable canonical scope (Reuse) vs not yet (New). The staged graph is
        the dataset's canonical graph before its promoted flag is set, so it is not
        in the canonical scope it is compared against. Read-only.
        """
        data = registry.load_dataset(cfg.registry_root, dataset_id)
        if data is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        if not data["meta"].get("ingested"):
            raise HTTPException(400, "まだ公開前の下書きに取り込まれていません。")
        client: OxigraphClient = app.state.client
        # part5: align the *staged version graph* (recorded at ingest) against the
        # citable corpus — it is not promoted yet, so it is not part of that scope.
        staged_iri = data["meta"].get("graph_iri") or substrate.canonical_graph_iri(dataset_id)
        report = await substrate.alignment_report(client, staged_iri)
        return JSONResponse({"dataset_id": dataset_id, "alignment": report})

    async def _register_trial_query_tools(dataset_id: str) -> None:
        """Register the dataset's trial queries as typed query tools (best-effort).

        The tools carry the item names in their titles, so every publication of
        names writes them again: a promote, and a names-only publish.
        """
        try:
            trial = await dataset_trial_queries(dataset_id)
            tools = synthesize_query_tools_from_trial_queries(trial)
            if tools:
                await asyncio.to_thread(
                    write_registry_query_tools,
                    cfg.registry_root,
                    dataset_id,
                    tools,
                )
        except Exception:  # never block a publication on tool synthesis
            logger.exception("query tool synthesis failed for %s (continuing)", dataset_id)

    async def _apply_upper_and_questions(
        dataset_id: str, client: OxigraphClient, ticket: record_ticket_mod.RecordTicket
    ) -> dict[str, object]:
        """公開が書く 2 つ — ``upper.json`` の線と ``questions.json`` の ``q_`` ツール。

        ``promote_dataset`` と名前だけの公開（``publish_dataset_names``）が**同じこの関数**を呼ぶ
        （上位構造 ADR §2.3）。(a) ``applied_at`` が空の線だけを書き、書いたら ``applied_at`` を
        記録する（1 回だけ消費 — 取り消した線は再公開で戻らない）。(b) 問いを ``q_<hash8>`` の
        宣言ツールにして名前で upsert／削除する。どちらも失敗は ``warnings`` に載せるだけで公開は
        止めない。線が書けたら ``wired.json`` の数え直しは呼ぶ側の ``_refresh_wired``
        （従来どおり）。
        """
        data = registry.load_dataset(cfg.registry_root, dataset_id) or {}
        _, unit_of = await asyncio.to_thread(_trial_display, data.get("artifacts") or {})
        upper = await apply_upper(client, cfg.registry_root, dataset_id, ticket=ticket)
        questions = await asyncio.to_thread(
            apply_questions, cfg.registry_root, dataset_id, unit_of=unit_of
        )
        return {
            "upper": {"applied": upper["applied"], "skipped": upper["skipped"]},
            "questions": {
                "written": questions["written"],
                "lint_errors": questions["lint_errors"],
            },
            "warnings": [*upper["warnings"], *questions["warnings"]],
        }

    async def _suggest_lines(dataset_id: str, client: OxigraphClient) -> int:
        """公開のあとの後処理（ui-redesign PR 7c・契約 B1）— そのデータセットの種類・項目と、
        共有の用語（全テーマの概念）の**名前の完全一致**を機械が数えて ``suggested_lines.json`` に
        置く。AI は呼ばない・値は読まない。失敗しても公開は止めない（警告だけ・0 件を返す）。
        線にするのは人の「まとめて確定」だけ（``/api/sky/suggestions/apply``）。"""
        from asterism import suggested_lines

        try:
            meta = (registry.load_dataset(cfg.registry_root, dataset_id) or {}).get("meta") or {}
            at = datetime.now(UTC).isoformat()
            # 計算に時間の上限（超えたら警告だけ・公開は止めない）
            rows = await asyncio.wait_for(
                suggested_lines.compute_for_dataset(
                    client,
                    dataset_id,
                    version=suggested_lines.version_of(meta),
                    at=at,
                    registry_root=cfg.registry_root,
                ),
                10,
            )
            # 旧版の行は置き換える（0 件でも旧い行を消す）
            return await asyncio.to_thread(
                partial(
                    suggested_lines.record_for_dataset,
                    cfg.registry_root,
                    rows,
                    dataset_id=dataset_id,
                )
            )
        except TimeoutError:
            logger.warning("結べそうな線の計算が 10 秒を超えたので見送りました (%s)", dataset_id)
            return 0
        except Exception:
            logger.warning("結べそうな線の計算に失敗しました (%s)", dataset_id, exc_info=True)
            return 0

    @app.post("/api/datasets/{dataset_id}/promote", dependencies=_write_auth)
    async def promote_dataset(dataset_id: str, request: Request) -> JSONResponse:
        """Phase 5 (#15 S4): human-gated promotion of a staged version graph to citable.

        記録の札: 人の操作の札を開く。内部の呼び（知識の束の写し・上げ直し・話の表の ✓）は、
        開いている札をプロセスの中だけの合言葉つきで運ぶので、その札に乗る。
        """
        async with _person_ticket(request, records_mod.ENTRY_TABLE) as ticket:
            return await _promote_dataset_impl(dataset_id, ticket)

    async def _promote_dataset_impl(
        dataset_id: str, ticket: record_ticket_mod.RecordTicket
    ) -> JSONResponse:
        """同じデータセットを変える操作は同時に 1 つ（ADR §17.13）。錠を取ってから本体へ。"""
        async with locks_of(app.state.client).hold(dataset_id):
            return await _promote_dataset_impl_locked(dataset_id, ticket)

    async def _promote_dataset_impl_locked(
        dataset_id: str, ticket: record_ticket_mod.RecordTicket
    ) -> JSONResponse:
        """Phase 5 (#15 S4): human-gated promotion of a staged version graph to citable.

        Memory-bounded + off-critical-path: the triples were already streamed into a
        version graph at ingest, so promotion just points the dataset's ``liveGraph``
        at it and flips ``promoted`` — O(1) control writes, no MOVE/DROP. A re-promote
        supersedes the prior version, which is dropped in the background (part5). The
        alignment report (Reuse vs New) is recorded on the dataset's meta.
        """
        data = registry.load_dataset(cfg.registry_root, dataset_id)
        if data is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        if not data["meta"].get("ingested"):
            # kantan S8 can reach this (publish pressed before the draft ingest
            # finished). The plain sentence and the "「確かめる」に戻る" button live
            # in the UI's error dictionary keyed by this code; the English
            # message stays for the folded technical view.
            raise _coded_error(
                400,
                "dataset.not_ingested",
                "dataset has no staged graph to promote (not ingested)",
            )
        client: OxigraphClient = app.state.client
        dataset_key = substrate.canonical_graph_iri(dataset_id)
        # The staged version graph (recorded at ingest) holds the new data. Aligning
        # it against the citable corpus is valid: it is not promoted yet, so it is not
        # part of the scope it is compared against.
        staged_iri = data["meta"].get("graph_iri") or dataset_key
        alignment = await substrate.alignment_report(client, staged_iri)
        # O(1): point liveGraph at the staged version + flag promoted. Any prior live
        # version is enqueued for a background drop (reclaimed off the request path).
        promoted_at = datetime.now(UTC).isoformat()  # 確かめた時刻＝公開の時刻（1 度だけ作る）
        await _decide_design(
            ticket, records_mod.VERB_CONFIRM, dataset_id, data["meta"], promoted_at,
            version=staged_iri, basis=records_mod.BASIS_NO_FINGERPRINT,
        )  # fmt: skip
        await substrate.promote_to_canonical(client, dataset_key, staged_iri, ticket=ticket)
        _flag_written(ticket)  # 旗を書いたあとの失敗は、確かめを書きかけで残す
        # Triple count is recorded at ingest (mark_ingested) — read it rather than
        # COUNT the (possibly multi-million-triple) graph, keeping promote O(1).
        triples_promoted = int(data["meta"].get("triple_count") or 0)
        # #20 step5: project the TBox into the ontology graph (additive, best-effort).
        ontology_triples = 0
        try:
            ontology_triples = await _project_ontology_graph(
                client, dataset_id, data.get("artifacts", {})
            )
        except Exception:  # never block a promote on TBox projection
            logger.exception("ontology projection failed for %s (continuing)", dataset_id)
        # 上位構造 ADR §2.3 / §2.5.3: ontology graph が出来たあと・mark_promoted の前に、
        # 人が受けた当てはめの線（upper.json・1 回だけ消費）と自分の問い（questions.json →
        # q_ ツール）を書く。名前だけの公開と同じ関数。失敗しても公開は止めない。
        upper_questions = await _apply_upper_and_questions(dataset_id, client, ticket)
        # ADR dataset-description-in-the-store.md §4: promote is the ONE writer
        # that always (re-)writes the meta graph — the street's description is
        # confirmed at the moment of publication, same as published_subjects
        # below. Best-effort, same as the ontology projection above.
        meta_triples = await _project_meta_graph(
            client, dataset_id, data.get("artifacts", {}), registry_root=cfg.registry_root
        )
        meta = registry.mark_promoted(
            cfg.registry_root,
            dataset_id,
            triples_promoted=triples_promoted,
            alignment=alignment,
            promoted_at=promoted_at,
            canonical_graph=dataset_key,
            live_graph=staged_iri,
            # What "how ids are made" this publication put on the street. The next
            # re-design compares against THIS, not against whatever is stored by
            # then (ADR id-move-after-publish.md).
            published_subjects=_subjects_of_design(data.get("artifacts", {})),
        )
        # 共有の言葉の「答えるデータセット数」（wired.json）は公開で変わる。失敗しても
        # 公開は止めない（warning は _refresh_wired が出す）。
        await _refresh_wired(client)
        await _suggest_lines(dataset_id, client)  # 完全一致の候補（AI なし・失敗は無視）
        # 契約メモ contract_pr_f15.md §1.4: before rebuilding whatever hub this
        # dataset already participates in, see whether its ☑ handles newly join
        # ANOTHER promoted dataset's ☑ handles and, if so, join the hub
        # automatically ("取り込むだけでつながります" made real). Best-effort —
        # never raises.
        autolink_report = await autolink.maybe_autolink_handles(
            client,
            cfg.registry_root,
            dataset_id,
            # 契約メモ contract_b2_hub_names.md B2-3: 自動で作る／育てるハブも
            # R2 の表示名を rdfs:label に書く（main.py からしか渡せない —
            # autolink.py のモジュール docstring 参照）。
            label_resolvers=_crosswalk_label_resolvers,
        )
        # crosswalk-hub.md ②: if this dataset participates in the crosswalk, rebuild
        # the hub now (inline best-effort) so its newly-citable values are joined.
        await _maybe_rebuild_crosswalk(client, cfg.registry_root, dataset_id)
        # ADR ask-quality-and-generality.md: register this dataset's deterministic
        # trial queries as typed query tools, so Ask answers "how many / what range
        # / which is largest" from the verified path instead of asking a weak model
        # to compose SPARQL. Best-effort: a failure here must not undo the promote.
        await _register_trial_query_tools(dataset_id)
        # ADR togomcp-auto-publish.md: project the vetted MIE into the togomcp
        # catalog (best-effort, opt-in via ASTERISM_TOGOMCP_DIR). Only promoted
        # data is ever published; the projection pins the CURRENT live graph.
        togomcp: dict[str, object] | None = None
        if cfg.togomcp_dir is not None:
            mie_text = await _mie_text_for_publish(client, dataset_id, data.get("artifacts", {}))
            togomcp = await asyncio.to_thread(
                togomcp_sync.publish_dataset,
                cfg.togomcp_dir,
                dataset_id,
                mie_text,
                staged_iri,
                endpoint_url=cfg.togomcp_endpoint_url,
                endpoint_name=cfg.togomcp_endpoint_name,
            )
        payload: dict[str, object] = {
            "dataset_id": dataset_id,
            "promoted": True,
            "canonical_graph": dataset_key,
            # part5: the version graph now holding the citable data.
            "live_graph": staged_iri,
            "triples_promoted": triples_promoted,
            # #20 step5: TBox triples projected into the ontology graph.
            "ontology_graph": substrate.ontology_graph_iri(dataset_id),
            "ontology_triples": ontology_triples,
            # ADR dataset-description-in-the-store.md §4: the description graph
            # this promote (re-)confirmed as the street's current say-so.
            "meta_graph": substrate.meta_graph_iri(dataset_id),
            "meta_triples": meta_triples,
            "alignment": alignment,
            # #20 P3: monotonic dataset version (bumped on each re-promote).
            "version": meta.get("version") if meta else None,
            "dataset": meta,
            # 契約メモ contract_pr_f15.md §1.4: the ☑ handles auto-link report
            # (which perspectives were created/joined, or why none were).
            "autolink": autolink_report,
            # 上位構造 ADR: 公開が書いた線（applied/skipped）と問いのツール（written/lint_errors）、
            # 書けなかった理由（warnings）。
            "upper_questions": upper_questions,
        }
        if togomcp is not None:
            payload["togomcp"] = togomcp
        _flag_settled(ticket)
        return JSONResponse(payload)

    # 置き場からの公開（place_routes）が、ASGI を経由せず同じ札で公開を呼ぶための口
    app.state.promote_dataset_impl = _promote_dataset_impl

    @app.get("/api/datasets/{dataset_id}/published-names")
    async def dataset_published_names(dataset_id: str) -> dict[str, object]:
        """公開されている名前と、いまの設計の名前の違い。

        項目の意味を直して保存すると、書き換わるのは保存済みの設計だけで、
        ストアの名前（オントロジーの graph の ``rdfs:label``）は公開のときにしか
        変わらない（``_project_ontology_graph``）。意味だけを直したときは下書きが
        できないので、その「公開」が来ない — 公開済みの ID を開いたページは前の
        名前のまま残る（実機 2026-10-05）。ここはその違いを読むだけで、書くのは
        ``POST …/publish-names``（ADR ontology-canonical-lifecycle.md §3.2）。

        ``available: false`` = 見くらべるものが無い: 公開した版が無い／下書きが
        残っている（名前はその公開で一緒に出る）／公開をやめている／ストアを
        読めない。読むだけで、失敗しても 200（「ためす」の画面を止めない）。
        知らないデータセットだけ 404。
        """
        data = registry.load_dataset(cfg.registry_root, dataset_id)
        if data is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        out: dict[str, object] = {"dataset_id": dataset_id, "available": False, "changes": []}
        if not _names_are_published(data.get("meta") or {}):
            return out
        changes = await _published_name_changes(
            app.state.client, dataset_id, data.get("artifacts") or {}
        )
        if changes is None:
            return out
        out["available"] = True
        out["changes"] = changes
        return out

    @app.post("/api/datasets/{dataset_id}/publish-names", dependencies=_write_auth)
    async def publish_dataset_names(dataset_id: str, request: Request) -> dict[str, object]:
        """公開済みの用語の名前だけを、いまの設計の名前に書き換える。

        人が押す公開のひとつ（kantan K10 の人間ゲート）で、取り込み直さない。
        書くのは ``GET …/published-names`` が返す違いそのもの — すでに公開されて
        いる種類・項目の ``rdfs:label`` — だけ。設計にしか無い用語・つながり・
        データには触れない（オントロジーの graph を作り直さない）ので、構造の
        変更がこの入口から公開されることは無い。名前を題に持つ型つきツールも
        登録し直す。
        """
        async with _person_ticket(request, records_mod.ENTRY_TABLE) as ticket:
            return await _publish_dataset_names_impl(dataset_id, ticket)

    async def _publish_dataset_names_impl(
        dataset_id: str, ticket: record_ticket_mod.RecordTicket
    ) -> dict[str, object]:
        """同じデータセットを変える操作は同時に 1 つ（ADR §17.13）。錠を取ってから本体へ。"""
        async with locks_of(app.state.client).hold(dataset_id):
            return await _publish_dataset_names_impl_locked(dataset_id, ticket)

    async def _publish_dataset_names_impl_locked(
        dataset_id: str, ticket: record_ticket_mod.RecordTicket
    ) -> dict[str, object]:
        data = registry.load_dataset(cfg.registry_root, dataset_id)
        if data is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        if not _names_are_published(data.get("meta") or {}):
            raise _coded_error(
                409,
                "dataset.names_not_published",
                "dataset has no published version whose names could be updated",
            )
        client: OxigraphClient = app.state.client
        changes = await _published_name_changes(client, dataset_id, data.get("artifacts") or {})
        if changes is None:
            raise _coded_error(
                503,
                "dataset.names_unreadable",
                "the published names could not be read from the store",
            )
        if changes:
            graph = f"GRAPH <{substrate.ontology_graph_iri(dataset_id)}>"
            operations: list[str] = []
            for change in changes:
                names = f"<{change['iri']}> <{_RDFS_LABEL_IRI}>"
                name = _sparql_string(change["design"])
                operations.append(f"DELETE WHERE {{ {graph} {{ {names} ?l }} }}")
                operations.append(f"INSERT DATA {{ {graph} {{ {names} {name} }} }}")
            # 項目ごとに分けて送らず、1 回の更新要求にまとめる（文法で断られた
            # 要求は 1 行も書かれない — 実物の Oxigraph で確認・2026-10-05）。
            try:
                # 名前だけの公開し直し: 外側へ写す ontology を書くので、印で挟んで外側を合わせる
                await outer_marks.write_update(
                    client,
                    " ;\n".join(operations),
                    [substrate.ontology_graph_iri(dataset_id)],
                    sync=True,
                )
            except Exception as exc:
                logger.exception("publishing names failed for %s", dataset_id)
                raise _coded_error(
                    502,
                    "dataset.names_write_failed",
                    "the store did not accept the name update",
                ) from exc
            await _register_trial_query_tools(dataset_id)
            await asyncio.to_thread(
                registry.update_meta_atomic,
                cfg.registry_root,
                dataset_id,
                {"names_published_at": datetime.now(UTC).isoformat()},
            )
            if ticket.auto_decide:  # 人が自分で押した公開だけ。版は変わらないのでまとまりだけ
                names_at = datetime.now(UTC).isoformat()
                await record_store_mod.try_record_batch(
                    client,
                    entry=records_mod.ENTRY_TABLE,
                    batch_key=f"publish-names:{dataset_id}:{names_at}",
                    sender=record_tickets.confirmer(cfg.single_user),
                    round_kind="",
                    count=len(changes),
                )
        # 上位構造 ADR §2.3 / §2.5.3: 名前だけの公開でも、人が受けた当てはめの線（1 回だけ消費）と
        # 自分の問い（q_ ツール）は書く — promote と同じ関数。名前の違いが無くても走る。
        upper_questions = await _apply_upper_and_questions(dataset_id, client, ticket)
        await _refresh_wired(client)
        await _suggest_lines(dataset_id, client)
        return {
            "dataset_id": dataset_id,
            "updated": len(changes),
            "changes": changes,
            "upper_questions": upper_questions,
        }

    @app.post("/api/datasets/{dataset_id}/retract", dependencies=_write_auth)
    async def retract_dataset(dataset_id: str, request: Request) -> JSONResponse:
        """#20 P3 step3: withdraw a promoted dataset from the citable corpus.

        Tombstone, not delete: the canonical graph's data + IRIs stay (so existing
        citations keep resolving) but a control-graph marker makes the canonical
        scope exclude it from every Ask read. Reversible via /reinstate.
        """
        async with _person_ticket(request, records_mod.ENTRY_TABLE) as ticket:
            return await _retract_dataset_impl(dataset_id, ticket)

    def _note_unrecorded() -> None:
        """秘密が使えず、控えなしで外した操作を数える（``/health``）。外側が無い形は数えない。"""
        if outer_marks.mirror_of(app.state.client) is not None:
            n = getattr(app.state, "retired_unrecorded", 0) + 1
            app.state.retired_unrecorded = n
            retired_secret_mod.save_unrecorded(cfg.data_root, n)  # 再起動で 0 に戻さない

    def _retire_job(kind: str, at: str) -> retired_ids_mod.RetireJob | None:
        """消えた ID の控えの書き手。外側が無い・秘密が使えない（止めている）ときは ``None``
        （今までどおり、控えなしで外す）。"""
        sec: retired_secret_mod.SecretState | None = getattr(app.state, "retired_secret", None)
        mirror = outer_marks.mirror_of(app.state.client)
        if mirror is None or sec is None or not sec.usable or sec.secret is None:
            return None
        secret = sec.secret
        return retired_ids_mod.RetireJob(
            client=app.state.client,
            key_of=lambda iri: retired_ids_mod.key_of(secret, iri),
            fingerprint=retired_ids_mod.fingerprint_of(secret),
            kind=kind,
            at=at,
        )

    async def _retract_dataset_impl(
        dataset_id: str, ticket: record_ticket_mod.RecordTicket
    ) -> JSONResponse:
        """同じデータセットを変える操作は同時に 1 つ（ADR §17.13）。錠を取ってから本体へ。"""
        async with locks_of(app.state.client).hold(dataset_id):
            return await _retract_dataset_impl_locked(dataset_id, ticket)

    async def _retract_dataset_impl_locked(
        dataset_id: str, ticket: record_ticket_mod.RecordTicket
    ) -> JSONResponse:
        data = registry.load_dataset(cfg.registry_root, dataset_id)
        if data is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        if not data["meta"].get("promoted"):
            # S8 promises "間違いに気づいたら、いつでも引用対象から外せます" — the
            # sentence that promise fails with is read by the same person, so it
            # says what happened in their words, not the store's.
            raise HTTPException(
                400, "このデータはまだ公開されていないため、引用対象から外す操作はできません。"
            )
        canonical_iri = substrate.canonical_graph_iri(dataset_id)
        client: OxigraphClient = app.state.client
        now = datetime.now(UTC).isoformat()
        job = _retire_job(retired_ids_mod.KIND_WITHDRAWN, now)
        if job is None:
            _note_unrecorded()
            await _withdraw_from_outer(client, dataset_id)  # 外す向き: 外側が先
            await _decide_design(ticket, records_mod.VERB_RETRACT, dataset_id, data["meta"], now)
            await substrate.retract_canonical(
                client, canonical_iri, invalidated_at=now, ticket=ticket
            )
        else:
            mirror = outer_marks.mirror_of(client)
            try:
                # 外側を外し、消える ID の控え（書きかけ）を置く → 内側の正を書く
                # → 控えを成り立たせる
                async with mirror.retiring(dataset_id, job):
                    await _decide_design(
                        ticket, records_mod.VERB_RETRACT, dataset_id, data["meta"], now
                    )
                    await substrate.retract_canonical(
                        client, canonical_iri, invalidated_at=now, ticket=ticket
                    )
            except OuterWithdrawError as exc:
                raise _coded_error(503, "outer_store.withdraw_failed", str(exc)) from exc
        _flag_written(ticket)  # 旗を書いたあとの失敗は、確かめを書きかけで残す
        meta = registry.mark_retracted(cfg.registry_root, dataset_id, retracted_at=now)
        # 引用対象から外れた分、共有の言葉の「答えるデータセット数」も減る。
        await _refresh_wired(client)
        # A retracted dataset leaves the Ask scope — unlist it from the togomcp
        # catalog too (best-effort; reversed by /reinstate).
        if cfg.togomcp_dir is not None:
            await asyncio.to_thread(togomcp_sync.unpublish_dataset, cfg.togomcp_dir, dataset_id)
        _flag_settled(ticket)
        return JSONResponse({"dataset_id": dataset_id, "status": "retracted", "dataset": meta})

    @app.post("/api/datasets/{dataset_id}/reinstate", dependencies=_write_auth)
    async def reinstate_dataset(dataset_id: str, request: Request) -> JSONResponse:
        """#20 P3 step3: undo a retract — bring the dataset back into the Ask scope."""
        async with _person_ticket(request, records_mod.ENTRY_TABLE) as ticket:
            return await _reinstate_dataset_impl(dataset_id, ticket)

    async def _reinstate_dataset_impl(
        dataset_id: str, ticket: record_ticket_mod.RecordTicket
    ) -> JSONResponse:
        """同じデータセットを変える操作は同時に 1 つ（ADR §17.13）。錠を取ってから本体へ。"""
        async with locks_of(app.state.client).hold(dataset_id):
            return await _reinstate_dataset_impl_locked(dataset_id, ticket)

    async def _reinstate_dataset_impl_locked(
        dataset_id: str, ticket: record_ticket_mod.RecordTicket
    ) -> JSONResponse:
        data = registry.load_dataset(cfg.registry_root, dataset_id)
        if data is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        canonical_iri = substrate.canonical_graph_iri(dataset_id)
        client: OxigraphClient = app.state.client
        reinstated_at = datetime.now(UTC).isoformat()
        job = _retire_job(retired_ids_mod.KIND_WITHDRAWN, reinstated_at)
        if job is None:
            await _decide_design(
                ticket, records_mod.VERB_REINSTATE, dataset_id, data["meta"], reinstated_at
            )
            await substrate.reinstate_canonical(client, canonical_iri, ticket=ticket)
        else:
            # 最初に控えを書きかけへ戻し、外側の旗が切り替わったあとで控えを外す
            async with outer_marks.mirror_of(client).restoring(dataset_id, job):
                await _decide_design(
                    ticket, records_mod.VERB_REINSTATE, dataset_id, data["meta"], reinstated_at
                )
                await substrate.reinstate_canonical(client, canonical_iri, ticket=ticket)
        _flag_written(ticket)  # 旗を書いたあとの失敗は、確かめを書きかけで残す
        meta = registry.mark_reinstated(cfg.registry_root, dataset_id, reinstated_at=reinstated_at)
        await _refresh_wired(client)  # 引用対象に戻った分、数え直す
        # Reverse the retract-time unlisting: republish the MIE against the live
        # graph that just came back into scope (best-effort).
        if cfg.togomcp_dir is not None:
            live = await substrate.live_graph_of(client, canonical_iri) or canonical_iri
            mie_text = await _mie_text_for_publish(client, dataset_id, data.get("artifacts", {}))
            await asyncio.to_thread(
                togomcp_sync.publish_dataset,
                cfg.togomcp_dir,
                dataset_id,
                mie_text,
                live,
                endpoint_url=cfg.togomcp_endpoint_url,
                endpoint_name=cfg.togomcp_endpoint_name,
            )
        _flag_settled(ticket)
        return JSONResponse({"dataset_id": dataset_id, "status": "active", "dataset": meta})

    @app.post("/api/datasets/{dataset_id}/rename", dependencies=_write_auth)
    async def rename_dataset_endpoint(dataset_id: str, body: RenameRequest) -> JSONResponse:
        """Change a dataset's DISPLAY name. The ``id`` is the IRI seed (data identity) and
        is immutable, so this updates only the human label — graphs, IRIs and existing
        citations are untouched."""
        if registry.load_dataset(cfg.registry_root, dataset_id) is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        name = body.name.strip()
        if not name:
            raise HTTPException(400, "name must not be empty")
        if len(name) > 200:
            raise HTTPException(400, "name is too long (max 200 chars)")
        # 同じデータセットの別の操作（公開・取り下げ・削除…）が進んでいる間は断る（409）。
        # 画面は「名前の変更 → 公開」の順に送るので、公開が断られる形でも名前だけは変わらない。
        async with locks_of(app.state.client).hold(dataset_id):
            meta = registry.rename_dataset(cfg.registry_root, dataset_id, name)
        return JSONResponse({"dataset_id": dataset_id, "dataset": meta})

    @app.delete("/api/datasets/{dataset_id}", dependencies=_write_auth)
    async def delete_dataset_endpoint(
        dataset_id: str, request: Request, force: bool = Query(False)
    ) -> JSONResponse:
        """#20 P3 step4: hard-delete a dataset (registry + its graphs).

        A *promoted* dataset has citable canonical data, so deleting it can break
        existing citations — that requires explicit ``?force=true``; the safe
        default for those is ``retract``. A design / staged-only dataset (never
        promoted) is removed freely.

        part5: the dataset's data graphs (live version + any pending staged version)
        are **enqueued for a background drop** and the endpoint returns immediately —
        delete never blocks on a large DROP. A promoted delete also leaves a
        ``deleted`` tombstone in the control graph so dangling citations get a clear
        answer.
        """
        async with _person_ticket(request, records_mod.ENTRY_TABLE) as ticket:
            return await _delete_dataset_impl(dataset_id, force, ticket)

    async def _delete_dataset_impl(
        dataset_id: str, force: bool, ticket: record_ticket_mod.RecordTicket
    ) -> JSONResponse:
        """同じデータセットを変える操作は同時に 1 つ（ADR §17.13）。錠を取ってから本体へ。"""
        async with locks_of(app.state.client).hold(dataset_id):
            return await _delete_dataset_impl_locked(dataset_id, force, ticket)

    async def _delete_dataset_impl_locked(
        dataset_id: str, force: bool, ticket: record_ticket_mod.RecordTicket
    ) -> JSONResponse:
        data = registry.load_dataset(cfg.registry_root, dataset_id)
        if data is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        meta = data["meta"]
        promoted = bool(meta.get("promoted"))
        if promoted and not force:
            raise HTTPException(
                409,
                "promoted dataset has citable canonical data; retract it instead, "
                "or pass ?force=true to hard-delete (breaks existing citations).",
            )
        client: OxigraphClient = app.state.client
        dataset_key = substrate.canonical_graph_iri(dataset_id)
        # Gather the data graphs to reclaim: the live version (or the key graph for a
        # pre-part5 dataset) and any pending staged version.
        to_drop: set[str] = set()
        if promoted:
            to_drop.add(await substrate.live_graph_of(client, dataset_key) or dataset_key)
        staged = meta.get("graph_iri")
        if meta.get("ingested") and staged:
            to_drop.add(staged)
        # part5: also reclaim EVERY version graph of this dataset — a re-ingest before
        # promotion leaves superseded `…/v{n}` versions that neither the live nor the
        # staged pointer names, so the two adds above would miss them. Enumerated by the
        # graph-name index (cheap), so delete stays complete without waiting for a
        # restart's reconciliation pass.
        deleted_at = datetime.now(UTC).isoformat()
        # 秘密が使えない間は、公開したことのあるデータセットの削除を止める（控えを二度と作れず、
        # 引用された ID が理由の分からない 404 になるため）。何も変えずに失敗。下書きは通す。
        if outer_marks.mirror_of(client) is not None:
            _published = promoted or (
                retired_ids_mod.STATUS_RETRACTED_WORD
                in await retired_ids_mod.dataset_status(client, dataset_key)
            )
            _sec = getattr(app.state, "retired_secret", None)
            if _published and (_sec is None or not _sec.usable or _sec.secret is None):
                _word = _sec.public()["status"] if _sec is not None else "unset"
                raise _coded_error(
                    503,
                    "retired_ids.delete_unavailable",
                    f"いまは削除できません。管理する人に、この語を伝えてください: {_word}",
                )

        async def _delete_inner_truth() -> None:
            """外側が外れたあとの、内側の正（版の事実・根拠の外し・旗＝墓標）。"""
            if promoted:  # 版の事実があるのは公開済みだけ
                await _decide_design(
                    ticket,
                    records_mod.VERB_RETRACT,
                    dataset_id,
                    meta,
                    deleted_at,
                    outcome="deleted",
                )
            to_drop.update(await substrate.all_version_graphs(client, dataset_id=dataset_id))
            # 13a: 論文の文を指す根拠（prov:wasDerivedFrom）を関係から外す（関係は残す）。
            # 版 graph が消える前に引く。外せなくても削除は止めない。
            try:
                await crosswalk_runtime.drop_evidence_in_graphs(
                    client, sorted(to_drop), ticket=ticket
                )
            except OuterWithdrawError:
                raise  # 外側から外せなかった: 握らず、削除も失敗にする（内側はまだ変えていない）
            except Exception:
                logger.warning("delete dataset: could not drop paper evidence", exc_info=True)
            for g in sorted(to_drop):
                await substrate.mark_pending_drop(client, g)
            if promoted:
                # Replaces the live pointer with a deleted tombstone (one control write).
                await substrate.tombstone_deleted(
                    client, dataset_key, deleted_at=deleted_at, ticket=ticket
                )
            else:
                # Never citable — just drop its staged pointer (no tombstone needed).
                await substrate.clear_staged_graph(client, dataset_key)
            _flag_written(ticket)  # 旗を書いたあとの失敗は、確かめを書きかけで残す

        job = _retire_job(retired_ids_mod.KIND_DELETED, deleted_at) if promoted else None
        if job is None:
            if promoted:
                _note_unrecorded()
                await _withdraw_from_outer(client, dataset_id)  # 外す向き: 外側が先
            await _delete_inner_truth()
        else:
            mirror = outer_marks.mirror_of(client)
            earlier = await job.index_get(dataset_key)
            if earlier is not None and mirror.is_run_active(earlier):
                # 錠を取っているので通常は起きない（念のため）。進行中の操作の回は、捨てずに断る
                raise DatasetBusy
            if earlier is not None:
                # 書き換えは、取り下げ済みで回が今の版の物のときだけ。違えば古い回を捨てる
                _live = await substrate.live_graph_of(client, dataset_key) or dataset_key
                _retracted = retired_ids_mod.STATUS_RETRACTED_WORD in (
                    await retired_ids_mod.dataset_status(client, dataset_key)
                )
                if not _retracted or await job.index_target(dataset_key) != job.target_hash(_live):
                    await job.drop_run(earlier)
                    await job.index_drop(dataset_key)
                    earlier = None
            try:
                if earlier is None:
                    # 外側を外し、消える ID の控え（書きかけ）→ 内側の正（墓標）
                    # → 控えを成り立たせる
                    async with mirror.retiring(dataset_id, job):
                        await _delete_inner_truth()
                else:
                    # 取り下げ → 戻さずに削除: 種類を「削除した」、「いつ」を削除の時刻に書き換える
                    await _withdraw_from_outer(client, dataset_id)
                    await _delete_inner_truth()
                    await mirror.rekind(earlier, job, retired_ids_mod.KIND_DELETED, deleted_at)
            except OuterWithdrawError as exc:
                raise _coded_error(503, "outer_store.withdraw_failed", str(exc)) from exc
        # ADR dataset-description-in-the-store.md §4: these two are small
        # control/enrichment graphs (a description, a projected TBox) — unlike
        # the (possibly huge) data graphs above, they are dropped directly
        # rather than riding the pendingDrop background sweep. The ontology
        # graph was NOT being dropped here before this change (a pre-existing
        # leak the ADR names and this closes alongside the new meta graph).
        # 削除したデータセットの語の一覧を、ontology を消す前に内側の墓標へ控える（外側へ載せる線を
        # 決めるのに要る。あとから標準の語と見分けられなくなるため）
        await substrate.retire_dataset_terms(client, dataset_id)
        meta_iri = substrate.meta_graph_iri(dataset_id)
        ontology_iri = substrate.ontology_graph_iri(dataset_id)
        async with outer_marks.writing(client, meta_iri, ontology_iri):
            await substrate.drop_graph(client, meta_iri)
            await substrate.drop_graph(client, ontology_iri)
        registry.delete_dataset(cfg.registry_root, dataset_id)
        await _refresh_wired(client)
        # A deleted dataset must not linger in the togomcp catalog (best-effort).
        if cfg.togomcp_dir is not None:
            await asyncio.to_thread(togomcp_sync.unpublish_dataset, cfg.togomcp_dir, dataset_id)
        # The data graphs are enqueued for a background drop; the periodic sweeper
        # reclaims them off the request path (so delete never blocks on a large DROP).
        _flag_settled(ticket)
        return JSONResponse({"dataset_id": dataset_id, "deleted": True, "was_promoted": promoted})

    # ----------------------------------------------------------------------
    # Crosswalk hub (crosswalk-hub.md productize ①④) — author / build / view
    # ----------------------------------------------------------------------

    def _validated_perspective_id(perspective_id: str) -> str:
        try:
            crosswalk_runtime.crosswalk_graph_iri(perspective_id)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return perspective_id

    def _enrich_crosswalk_config_dict(
        config_dict: dict | None, kind_rows: list[tuple[str, dict]]
    ) -> dict | None:
        """Read-time DISPLAY enrichment for a crosswalk config response
        (XW-01/XW-04/XW-06): each participant gets the dataset's CURRENT name
        and a ``predicate_label``, each concept gets a ``concept_label`` —
        resolved fresh on every read via :func:`_crosswalk_label_resolvers`.
        種類の名前は書かない — 種類のある参加者を ``kind_rows`` に積むだけで、
        呼ぶ側がまとめて引く（:func:`_name_crosswalk_kinds`）。
        The persisted config (ids + predicate IRIs) is never touched, only this
        response dict — a rename or a redesign is reflected without a migration.
        """
        if config_dict is None:
            return None
        names = {
            str(m.get("id")): str(m.get("name") or m.get("id"))
            for m in registry.list_datasets(cfg.registry_root)
        }
        label_of, field_label_of = _crosswalk_label_resolvers(cfg.registry_root)
        for concept in config_dict.get("concepts") or []:
            resolved: list[str] = []
            for p in concept.get("participants") or []:
                ds_id = str(p.get("dataset_id") or "")
                if ds_id in names:
                    p["name"] = names[ds_id]
                preds = (
                    [p["predicate"]]
                    if p.get("predicate")
                    else list((p.get("predicates") or {}).values())
                )
                # A kind-scoped participant gets ITS kind's word first — a shared
                # naming predicate has none of its own (crosswalk-kind-scoped-fields.md).
                kind = str(p.get("subject_class") or "") or None
                if kind:
                    kind_rows.append((ds_id, p))
                label = next(
                    (
                        got
                        for pred in preds
                        if (got := (field_label_of(ds_id, pred, kind) or label_of(ds_id, pred)))
                    ),
                    None,
                )
                if label:
                    p["predicate_label"] = label
                    if label not in resolved:
                        resolved.append(label)
            concept["concept_label"] = resolved[0] if len(resolved) == 1 else " / ".join(resolved)
        return config_dict

    def _perspective_display_name(
        perspective_id: str,
        meta: dict[str, Any],
        config: crosswalk_runtime.RuntimeCrosswalkConfig | None,
    ) -> str:
        """契約メモ contract_b2_hub_names.md B2-2 — R1（つながりの表示名）。
        ``_enrich_crosswalk_config_dict`` と同じ引き手（
        ``_crosswalk_label_resolvers``）を使うので、``concept_label`` と同じ
        突き合わせ順で同じ結果になる。"""
        predicate_label_of, field_label_of = _crosswalk_label_resolvers(cfg.registry_root)
        return crosswalk_names.perspective_display_name(
            meta, config, perspective_id, field_label_of, predicate_label_of
        )

    async def _crosswalk_view(perspective_id: str) -> dict:
        config = crosswalk_runtime.load_config(cfg.registry_root, perspective_id)
        data = registry.load_dataset(
            cfg.registry_root, crosswalk_runtime.crosswalk_registry_id(perspective_id)
        )
        meta = data["meta"] if data else {}
        kind_rows: list[tuple[str, dict]] = []
        enriched = _enrich_crosswalk_config_dict(
            crosswalk_runtime.config_to_dict(config) if config else None, kind_rows
        )
        await _name_crosswalk_kinds(app.state.client, cfg.registry_root, kind_rows)
        return {
            "perspective_id": perspective_id,
            "exists": config is not None,
            "config": enriched,
            "dataset": data["meta"] if data else None,
            # 契約メモ contract_b2_hub_names.md B2-2: R1 の結果をそのまま返す
            # （「名前のないつながり」もそのまま — ui 側 perspectiveDisplayName
            # がその文字列を undefined 扱いに畳む）。
            "display_name": _perspective_display_name(perspective_id, meta, config),
        }

    async def _do_crosswalk_build(perspective_id: str, body: CrosswalkBuildBody) -> JSONResponse:
        """Build (or rebuild) ONE perspective. ``config`` in the body (the authoring
        flow) is validated + persisted, then built; omit it to rebuild from the
        persisted config. Each perspective is its own graph; the FROM-merge unions
        them. Building the human-declared mapping IS the vet gate."""
        client: OxigraphClient = app.state.client
        if body.config is not None:
            try:
                config = crosswalk_runtime.parse_config(body.config)
            except ValueError as exc:
                raise HTTPException(400, f"invalid crosswalk config: {exc}") from exc
            crosswalk_runtime.save_config(cfg.registry_root, config, perspective_id)
        else:
            config = crosswalk_runtime.load_config(cfg.registry_root, perspective_id)
            if config is None:
                raise HTTPException(
                    400,
                    "no crosswalk config yet — POST a config (datasets + the "
                    "concept-bearing predicate of each) to create this perspective",
                )
        try:
            async with record_store_mod.machine_ticket(
                client, record_ticket_mod.ENTRY_HUB_REBUILD
            ) as t:
                outcome = await crosswalk_runtime.build_hub(
                    client,
                    config,
                    built_at=datetime.now(UTC).isoformat(),
                    perspective_id=perspective_id,
                    concept_labels=_concept_labels_for_config(cfg.registry_root, config),
                    ticket=t,
                )
        except Exception as exc:  # surface a build error to the UI
            raise HTTPException(502, f"crosswalk build failed: {exc}") from exc
        meta = crosswalk_runtime.write_registry_scaffold(
            cfg.registry_root, config, outcome, perspective_id=perspective_id, name=body.name or ""
        )
        if (body.name or "").strip():
            # 人が名前を付けた — 機械の名前の印が残っていれば外す（残すと、下の
            # 書き直しや次の作り直しで、人の名前が表示名に戻されてしまう）。
            if meta.get("name_auto"):
                registry.rename_dataset(cfg.registry_root, str(meta["id"]), str(meta["name"]))
        else:
            _refresh_crosswalk_auto_name(cfg.registry_root, perspective_id)
        meta = crosswalk_names.load_perspective_meta(cfg.registry_root, perspective_id) or meta
        return JSONResponse(
            {
                "perspective_id": perspective_id,
                "dataset_id": meta["id"],
                "hub_graph": outcome.hub_graph,
                "built_at": outcome.built_at,
                "triple_count": outcome.triple_count,
                "shared": outcome.shared,
                "shared_total": outcome.shared_total,
                "links": outcome.links,
                "participants_used": outcome.participants_used,
                "participants_skipped": outcome.participants_skipped,
                "dataset": meta,
            }
        )

    @app.get("/api/crosswalks")
    async def crosswalks_list() -> JSONResponse:
        """List every crosswalk PERSPECTIVE (id, name, stats, config) — the upper
        ontology is plural (multi-perspective ADR)."""
        out = []
        kind_rows: list[tuple[str, dict]] = []
        for meta in crosswalk_runtime.list_perspectives(cfg.registry_root):
            pid = meta.get("crosswalk_perspective_id") or crosswalk_runtime.DEFAULT_PERSPECTIVE_ID
            config = crosswalk_runtime.load_config(cfg.registry_root, pid)
            out.append(
                {
                    "perspective_id": pid,
                    "config": _enrich_crosswalk_config_dict(
                        crosswalk_runtime.config_to_dict(config) if config else None,
                        kind_rows,
                    ),
                    "dataset": meta,
                    # 契約メモ contract_pr_f15.md §1.4: whether this perspective was
                    # created/joined by the ☑ handles auto-link (vs a human-built one).
                    "auto_linked": bool(meta.get("auto_linked")),
                    "auto_linked_from": list(meta.get("auto_linked_from") or []),
                    # 契約メモ contract_b2_hub_names.md B2-2: R1 の結果。
                    "display_name": _perspective_display_name(pid, meta, config),
                }
            )
        # 種類の名前は 1 回の応答につき 1 回でまとめて引く。
        await _name_crosswalk_kinds(app.state.client, cfg.registry_root, kind_rows)
        return JSONResponse({"perspectives": out})

    @app.get("/api/crosswalk")
    async def crosswalk_get() -> JSONResponse:
        """The default (composition) perspective's config + stats (back-compat).
        ``exists:false`` when it has not been built yet."""
        return JSONResponse(await _crosswalk_view(crosswalk_runtime.DEFAULT_PERSPECTIVE_ID))

    @app.post("/api/crosswalk/build", dependencies=_write_auth)
    async def crosswalk_build(body: CrosswalkBuildBody) -> JSONResponse:
        """Build (or rebuild) the default (composition) perspective (back-compat)."""
        return await _do_crosswalk_build(crosswalk_runtime.DEFAULT_PERSPECTIVE_ID, body)

    @app.post("/api/crosswalk/discover", dependencies=_write_auth)
    async def crosswalk_discover_route(body: CrosswalkDiscoverBody) -> JSONResponse:
        """Find the crosswalks that COULD exist, from the data itself.

        Compares the promoted datasets' actual values under the closed normalizer set
        and returns ranked candidates — which datasets connect, on what, how many
        values match, and the real spellings as evidence. **No LLM and no API key**
        (kantan-mode ADR K5: the entrance must not be a key prompt), and no writes:
        every candidate carries a ``build_config`` the human can build as-is, so the
        only decision left is *which one* (K13).

        Runs as a JOB: the query count grows with datasets x predicates, so a large
        deployment would otherwise hang a request with no progress and no way out.
        Progress frames stream over ``/api/jobs/{id}/stream``; cancel is cooperative.
        """
        limits = crosswalk_discover.DiscoverLimits(
            max_datasets=body.max_datasets,
            max_predicates_per_dataset=body.max_predicates_per_dataset,
            max_values_per_predicate=body.max_values_per_predicate,
            min_datasets=body.min_datasets,
            min_shared_keys=body.min_shared_keys,
            max_candidates=body.max_candidates,
        )
        targets, skipped, truncated = _discover_targets(
            cfg.registry_root, body.dataset_ids, body.max_datasets
        )
        client: OxigraphClient = app.state.client

        label_of, field_label_of = _crosswalk_label_resolvers(cfg.registry_root)
        existing = crosswalk_existing.load_existing_concepts(cfg.registry_root)

        async def discover_job(emit, should_cancel):
            result = await crosswalk_discover.discover(
                client,
                targets,
                limits=limits,
                datasets_truncated=truncated,
                skipped_datasets=skipped,
                progress=lambda phase, payload: emit(phase=phase, **payload),
                should_cancel=should_cancel,
                predicate_label_of=label_of,
                field_label_of=field_label_of,
                kind_labels_of=lambda kinds: _crosswalk_kind_names(
                    client, cfg.registry_root, kinds
                ),
                existing=existing.concepts,
                reserved_ids=existing.perspective_ids,
            )
            # Building a candidate whose id already exists REPLACES that crosswalk —
            # the UI has to be able to warn before that happens.
            for cand in result["candidates"]:
                cand["perspective_exists"] = cand["perspective_id"] in existing.perspective_ids
            return result

        job_manager: JobManager = app.state.jobs
        return JSONResponse({"job_id": job_manager.start_coro(discover_job)}, status_code=202)

    @app.post("/api/crosswalk/propose", dependencies=_write_auth)
    async def crosswalk_propose(
        body: CrosswalkProposeBody,
        x_api_key: str | None = Header(default=None),
        x_llm_provider: str | None = Header(default=None),
        x_llm_model: str | None = Header(default=None),
        x_llm_api_base: str | None = Header(default=None),
        x_llm_max_tokens: str | None = Header(
            default=None,
            description="Output-token cap override (positive integer); absent → provider default",
        ),
    ) -> dict[str, object]:
        """AI-assist (手動選択の補助): suggest each dataset's concept-bearing predicate.

        Samples each selected dataset's literal-valued predicates from the store and
        asks the LLM (user-brought key, never stored) which one carries the concept.
        Returns a DRAFT (per-dataset predicate + why) for the human to confirm/edit in
        the authoring UI — nothing is built here (the human review is the vet gate)."""
        if not body.dataset_ids:
            raise HTTPException(400, "dataset_ids is required")
        provider, model, api_base, api_key_val = _llm_coords(
            x_api_key, x_llm_provider, x_llm_model, x_llm_api_base, cfg.registry_root
        )
        if not api_key_val and not _is_copilot(provider):
            raise HTTPException(
                400,
                "AI suggestion needs an API key — set one in Settings, or have the "
                "operator configure a server-side key (ASTERISM_LLM_KEY_<PROVIDER>)",
            )
        llm = _resolve_llm(
            provider,
            model,
            api_base,
            api_key_val,
            max_tokens=_llm_max_tokens(x_llm_max_tokens),
        )
        client: OxigraphClient = app.state.client
        datasets: list[dict] = []
        skipped: list[dict] = []
        for dsid in body.dataset_ids:
            data = registry.load_dataset(cfg.registry_root, dsid)
            if data is None:
                skipped.append({"dataset_id": dsid, "reason": "not found"})
                continue
            meta = data["meta"]
            if not meta.get("promoted"):
                skipped.append({"dataset_id": dsid, "reason": "not promoted (no live data)"})
                continue
            key = substrate.canonical_graph_iri(dsid)
            live = await substrate.live_graph_of(client, key) or key
            datasets.append(
                {
                    "dataset_id": dsid,
                    "label": meta.get("name") or dsid,
                    "predicates": await _literal_predicates(client, live),
                }
            )
        if not datasets:
            raise HTTPException(400, "none of dataset_ids is a promoted, sampleable dataset")
        # The design's words ride along with the samples, so the dropdown the
        # candidates populate can say the kind and the field, not a local name.
        await _label_crosswalk_fields(client, cfg.registry_root, datasets)

        def run() -> list[dict]:
            return propose_crosswalk_mapping(
                llm, concept=body.concept, datasets=datasets, language=body.language
            )

        try:
            participants = await asyncio.to_thread(run)
        except Exception as exc:  # LLM/parse failure -> 502 with the reason
            raise HTTPException(502, f"AI suggestion failed: {exc}") from exc
        await asyncio.to_thread(
            _record_llm_usage, cfg.registry_root, "crosswalk.propose", provider, llm, model
        )
        return {
            "concept": body.concept,
            "participants": participants,
            "candidates": datasets,
            "skipped": skipped,
        }

    @app.get("/api/crosswalk/fields/{dataset_id}")
    async def crosswalk_fields(dataset_id: str) -> dict[str, object]:
        """The fields one promoted dataset can connect on, per kind — what the
        authoring dropdown lists WITHOUT an AI (crosswalk-kind-scoped-fields.md).

        Each field is ``{iri, sample, subject_class, subject_class_label?, label?}``:
        the store-sampled (kind, predicate) pairs of the live graph, named with the
        design's own words where the reviewed Mapping IR has them. A dataset that is
        not promoted has no live data to sample and returns ``fields: []``.
        """
        data = registry.load_dataset(cfg.registry_root, dataset_id)
        if data is None:
            raise HTTPException(404, f"dataset {dataset_id!r} not found")
        if not data["meta"].get("promoted"):
            return {"dataset_id": dataset_id, "promoted": False, "fields": []}
        client: OxigraphClient = app.state.client
        key = substrate.canonical_graph_iri(dataset_id)
        live = await substrate.live_graph_of(client, key) or key
        entry = {"dataset_id": dataset_id, "predicates": await _literal_predicates(client, live)}
        await _label_crosswalk_fields(client, cfg.registry_root, [entry])
        return {"dataset_id": dataset_id, "promoted": True, "fields": entry["predicates"]}

    @app.get("/api/crosswalk/alignments")
    async def crosswalk_alignments(
        scope: str | None = Query(
            default=None,
            description='"perspective" | "standard" | "shared" | "dataset" (omit for all)',
        ),
    ) -> JSONResponse:
        """The asserted schema alignments + the closed set of relations a human may
        assert. Read-only. Each row carries ``source_kind`` / ``target_kind`` /
        ``source_dataset`` / ``target_dataset`` / ``cq`` / ``broken`` (computed at read
        time, so older rows get them too). ``scope`` narrows the list;
        ``scope=perspective`` is the set the perspective screen can author on (both ends
        are terms of a perspective that loads)."""
        client: OxigraphClient = app.state.client
        try:
            alignments = await crosswalk_runtime.list_alignments(
                client, scope=scope, registry_root=cfg.registry_root
            )
        except ValueError as exc:  # unknown scope
            raise HTTPException(422, str(exc)) from exc
        return JSONResponse(
            {
                "alignments": alignments,
                "relations": sorted(crosswalk_runtime.ALIGN_RELATIONS),
            }
        )

    @app.get("/api/kinds/counts")
    async def kinds_counts_route() -> dict[str, object]:
        """種類ごとの件数をデータセット（版 graph）単位で返す（shared-vocab-graph.md §5）。

        `schema_summary` のクラス件数は全データセットの合計で上位 50 で切られる。
        こちらは graph × 種類 × 件数をそのまま返し、行数の上限を超えたら
        `truncated: true`（黙って欠けさせない）。読むのは公開済みの graph だけで、
        公開 0 件なら SPARQL を投げずに空を返す。"""
        client: OxigraphClient = app.state.client
        return await kind_counts(client)

    @app.get("/api/vocabularies")
    async def grounding_vocabularies() -> JSONResponse:
        """The curated KNOWN external vocabularies (CMSO / QUDT / schema.org / PROV …)
        Asterism recognizes + can ground to (external-standard-alignment.md §8). The SoT
        for both recognition and grounding. Read-only."""
        return JSONResponse({"vocabularies": [v.to_dict() for v in grounding.vocabularies()]})

    @app.get("/api/ground")
    async def grounding_search(
        q: str = Query(description="class / predicate name or label to ground"),
        kind: str | None = Query(default=None, description='"class" | "property"'),
        domain: str | None = Query(default=None, description='e.g. "materials"'),
        limit: int = Query(default=8, ge=1, le=50),
    ) -> JSONResponse:
        """Candidate REAL external-standard terms for ``q``, best first — so a human (or
        AI-assisted propose) can REUSE / ALIGN to a standard instead of re-minting a
        private term. Closed-set + deterministic: every candidate is a real IRI from the
        curated catalog (never fabricated); the human still confirms the pick. Read-only."""
        try:
            cands = grounding.ground_terms(q, kind=kind, domain=domain, limit=limit)
        except ValueError as exc:  # bad kind
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse({"query": q, "candidates": [c.to_dict() for c in cands]})

    @app.post("/api/ground/terms")
    async def grounding_search_batch(body: GroundTermsBody) -> JSONResponse:
        """Ground MANY term names in one round trip（ことばの地図用）.

        Each entry is ``{"name": ..., "kind": "class"|"property"(optional)}``; the reply
        maps each name to its best candidates. ``iris`` (optional) are looked up by IRI
        instead and answered in ``names`` as ``{iri: catalog name}``.
        ``min_score``（既定 90 = exact 級）で
        弱い一致を落とす — 地図に自動で描く線は名前がほぼ一致する語だけにする。
        Closed-set + deterministic + read-only（GET /api/ground と同じカタログ）。"""
        limit = max(1, min(5, body.limit_per_term))
        out: dict[str, list[dict[str, object]]] = {}
        for entry in body.terms[:500]:
            name = (entry.get("name") or "").strip()
            if not name or name in out:
                continue
            kind = entry.get("kind") or None
            try:
                cands = grounding.ground_terms(name, kind=kind, limit=limit)
            except ValueError as exc:  # bad kind
                raise HTTPException(400, str(exc)) from exc
            kept = [c.to_dict() for c in cands if c.score >= body.min_score]
            if kept:
                out[name] = kept
        # IRI が先に分かっている語は、名前で探さずにカタログを直に引く。符号で語を
        # 作る語彙（``…#EMMO_<uuid>``）でも、箱に IRI の末尾ではなく名前を出せる。
        names: dict[str, str] = {}
        for iri in body.iris[:500]:
            iri = (iri or "").strip()
            if not iri or iri in names:
                continue
            human = grounding.term_display_name(iri)
            if human:
                names[iri] = human
        return JSONResponse({"terms": out, "names": names})

    @app.get("/api/units/resolve")
    async def units_resolve(
        q: str = Query(description="unit string as a person typed it, e.g. 'W/(m*K)'"),
        limit: int = Query(default=6, ge=1, le=20),
    ) -> JSONResponse:
        """Does this unit string land on a REAL standard unit? (units.py)

        A unit is not one attribute among many: "300" alone is not a citable fact, and
        no RDF datatype carries the unit. Until now a person could type any spelling in
        the かんたん column table and nothing said whether it reached a standard — the
        QUDT triple just quietly did not appear. This answers it: ``resolved`` (with the
        real IRI), ``ambiguous`` (the string means several units — a person picks), or
        ``unknown`` plus near-miss suggestions. Closed set, deterministic, read-only.
        """
        res = grounding.resolve_unit(q, limit=limit)
        return JSONResponse({**res.to_dict(), "catalog": grounding.catalog_meta()})

    @app.get("/api/quantitykinds/resolve")
    async def quantity_kinds_resolve(
        q: str = Query(default="", description="the column's name or label"),
        unit: str = Query(default="", description="QUDT unit local name, e.g. 'V-PER-K'"),
        limit: int = Query(default=8, ge=1, le=50),
    ) -> JSONResponse:
        """What quantity is this column measuring? (quantity_kinds.py)

        The other half of `/api/units/resolve`: that answers "in what", this answers
        "of what". A dataset whose units reach the standard but whose PROPERTIES do not
        is half-connected — the quantity is what other people search on ("who else
        measured thermal conductivity?").

        Pass the unit already resolved for the column: it ranks name matches higher and,
        on its own, offers the quantities that unit can express — which is how a column
        called `S` still reaches Seebeck coefficient. Closed set (every candidate is a
        real QUDT IRI, never fabricated), deterministic, read-only; a human confirms.
        """
        if not q.strip() and not unit.strip():
            raise HTTPException(400, "q or unit is required")
        cands = grounding.resolve_quantity_kind(q, unit=unit or None, limit=limit)
        return JSONResponse(
            {
                "query": q,
                "unit": unit,
                "candidates": [c.to_dict() for c in cands],
                "catalog": grounding.quantity_kind_catalog_meta(),
            }
        )

    @app.get("/api/prov/graph")
    async def prov_graph_route(
        iri: str = Query(description="a full http(s) IRI to trace provenance from"),
    ) -> dict[str, object]:
        """Generic PROV-O provenance graph for one IRI (object-cards-ui.md §4).

        Delegates to ``asterism.prov_graph.prov_graph`` — a renderer can draw the
        returned ``{iri, found, graph, materials}`` without knowing any dataset's
        own vocabulary. An IRI that is not ``http(s)://`` (or otherwise malformed)
        is a 400; an IRI that IS well-formed but absent from the citable scope
        still comes back 200 with ``found: false`` (not-yet-promoted data is a
        legitimate answer, not an error)."""
        client: OxigraphClient = app.state.client
        try:
            return await prov_graph(client, iri)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/ground/schema")
    async def grounding_for_schema(body: GroundSchemaBody) -> JSONResponse:
        """External-standard candidates for the MINTED class/predicate of a PROPOSED schema
        (the rdf-config model.yaml) — so AI-assisted design surfaces "your data could lean
        on cmso:/qudt:/…" (external-standard-alignment.md §8). Pass the propose markdown
        (its model.yaml block is extracted) or model.yaml directly. Deterministic +
        closed-set: candidates come only from the curated catalog, never from the LLM.
        Reused (known-namespace) terms are skipped. Read-only."""
        model_yaml = body.model_yaml
        if not model_yaml and body.proposal_md:
            model_yaml = (
                _pick_block(
                    extract_code_blocks(body.proposal_md),
                    header_keywords=_MODEL_HEADERS,
                    language_prefs=("yaml", "yml"),
                    allow_lang_only=False,
                )
                or ""
            )
        terms = grounding.ground_model_yaml(model_yaml) if model_yaml.strip() else []
        return JSONResponse({"terms": [t.to_dict() for t in terms]})

    async def _refresh_wired(client: OxigraphClient) -> bool:
        """線・語が変わったあとに ``wired.json`` を数え直す（ADR upper-structure-shared-terms
        §2.3 の契機）。共有の言葉がまだ 1 つも無い（vocab-shared の項目が無い）ときは何も
        しない。数え直しに失敗しても線そのものは書けているので、例外にはせず ``False`` を返す
        （呼ぶ側が ``wired_stale`` として応答に載せる — 黙って古いままにしない）。"""
        from asterism import shared_vocab

        if not (cfg.registry_root / shared_vocab.REGISTRY_ID / "meta.json").is_file():
            return True
        try:
            await shared_vocab.recompute_wired(client, cfg.registry_root)
        except OuterWithdrawError:
            raise  # 外側から外せなかった: 握らず上げる（503）
        except Exception:
            logger.warning("wired.json の数え直しに失敗しました", exc_info=True)
            return False
        return True

    @app.post("/api/crosswalk/align", dependencies=_write_auth)
    async def crosswalk_align(body: CrosswalkAlignBody, request: Request) -> JSONResponse:
        """Assert (or, with ``remove``, withdraw) a schema relationship between two
        terms — "視点をつなぐ" / 共有の言葉へ結ぶ. Additive, reversible, human-gated; stored
        in a promoted alignment graph the FROM-merge unions (a citable, declared fact).

        Errors: a cycle through ⊑/≡ is 409; a shared term that was never minted, or a
        class joined to a property, a relation whose role label does not fit
        (``role mismatch``) and a term joined to itself (``self relation``) are 422; a bad
        relation / IRI stays 400. Any absolute IRI (including one nothing knows) is still
        accepted."""
        async with _person_ticket(request, records_mod.ENTRY_MANUAL_LINE) as ticket:
            return await _crosswalk_align_impl(body, ticket)

    async def _crosswalk_align_impl(
        body: CrosswalkAlignBody, ticket: record_ticket_mod.RecordTicket
    ) -> JSONResponse:
        client: OxigraphClient = app.state.client
        at = datetime.now(UTC).isoformat()  # 確かめた時刻＝線に入れる時刻（1 度だけ作る）
        try:
            if body.remove or body.relation in relation_catalog.align_relations():
                s_, t_ = crosswalk_runtime.canonical_ends(body.relation, body.source, body.target)
                # 無い線を消す要求には、確かめ（取り消し）を宣言しない（返事は今のまま）
                declare = not body.remove or await crosswalk_runtime.alignment_exists(
                    client, s_, body.relation, t_
                )
                if declare:
                    await record_tickets.decide(
                        client,
                        ticket,
                        record_tickets.decision(
                            records_mod.VERB_UNCONFIRM if body.remove else records_mod.VERB_CONFIRM,
                            record_ticket_mod.line_fact(s_, body.relation, t_),
                            at,
                            single_user=cfg.single_user,
                            on="fact" if body.remove else "proposal",
                            says="" if body.remove else "relation",
                        ),
                    )
            if body.remove:
                await crosswalk_runtime.remove_alignment(
                    client, body.source, body.target, body.relation, ticket=ticket
                )
                stale = not await _refresh_wired(client)
                return JSONResponse(
                    {
                        "removed": True,
                        "source": body.source,
                        "target": body.target,
                        "relation": body.relation,
                        **({"wired_stale": True} if stale else {}),
                    }
                )
            res = await crosswalk_runtime.assert_alignment(
                client,
                body.source,
                body.target,
                body.relation,
                at=at,
                from_perspective=body.from_perspective,
                to_perspective=body.to_perspective,
                cq=body.cq,
                ticket=ticket,
            )
            if not await _refresh_wired(client):
                res = {**res, "wired_stale": True}
            return JSONResponse(res)
        except ValueError as exc:
            msg = str(exc)
            if msg == "cycle":
                raise HTTPException(
                    409, "循環になるので結べません。上位が下位の下に入ります"
                ) from exc
            if msg == "unminted shared term":
                raise HTTPException(422, "まだ作っていない共有の言葉には結べません") from exc
            if msg.startswith("kind mismatch"):
                raise HTTPException(422, f"種類と項目は結べません: {msg}") from exc
            if msg.startswith("role mismatch"):
                raise HTTPException(422, f"役割が合いません: {msg}") from exc
            if msg == "self relation":
                raise HTTPException(422, "自分自身には結べません") from exc
            raise HTTPException(400, msg) from exc  # bad relation / non-IRI term
        except OuterWithdrawError:
            raise  # 外側から外せなかった: 握らず上げる（503）
        except Exception as exc:  # surface a store error
            raise HTTPException(502, f"alignment failed: {exc}") from exc

    @app.get("/api/crosswalk/normalizer/primitives")
    async def normalizer_primitives() -> JSONResponse:
        """The CLOSED set of recipe primitive ids a human may compose into a normalizer
        (crosswalk-normalizer-recipes.md). Read-only; the UI supplies the labels."""
        return JSONResponse({"primitives": sorted(crosswalk.RECIPE_PRIMITIVES)})

    @app.post("/api/crosswalk/normalizer/preview")
    async def normalizer_preview(body: NormalizerPreviewBody) -> JSONResponse:
        """Apply a declarative recipe to sample values (the join keys it would produce),
        so a human can vet a normalizer before authoring it. Pure compute, no store."""
        try:
            results = [
                {"input": s, "output": crosswalk.apply_recipe(body.recipe, s)} for s in body.samples
            ]
        except ValueError as exc:  # unknown primitive (closed-set gate)
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse({"recipe": body.recipe, "results": results})

    # Parameterized perspective routes are declared AFTER the literal ones
    # (/crosswalk/build, /crosswalk/propose, /crosswalk/align[ments], /crosswalk/
    # normalizer/*) so those never bind ``perspective_id``.
    @app.get("/api/crosswalk/{perspective_id}")
    async def crosswalk_get_one(perspective_id: str) -> JSONResponse:
        """One perspective's config + stats (multi-perspective ADR)."""
        return JSONResponse(await _crosswalk_view(_validated_perspective_id(perspective_id)))

    @app.post("/api/crosswalk/{perspective_id}/build", dependencies=_write_auth)
    async def crosswalk_build_one(perspective_id: str, body: CrosswalkBuildBody) -> JSONResponse:
        """Build (or rebuild) a NAMED perspective — author a new lens or refresh one.
        Each perspective is its own crosswalk graph; the FROM-merge unions them."""
        return await _do_crosswalk_build(_validated_perspective_id(perspective_id), body)

    @app.delete("/api/crosswalk/{perspective_id}", dependencies=_write_auth)
    async def crosswalk_delete_one(perspective_id: str) -> JSONResponse:
        """つながり（perspective）を削除する（利用者要望 2026-09-02 — 従来は
        「作り直す」による上書きしか無かった）。

        消えるのは hub グラフ（参加データからの**投影**）と登録（config +
        scaffold）だけ。元のデータセットの三つ組には 1 バイトも触れないので、
        同じ設定でいつでも作り直せる（可逆）。視点間の対応（alignment）は
        別グラフの独立した・日付つきの事実なので**残す** — 削除したければ
        「視点をつなぐ」の解除がその場所。
        """
        pid = _validated_perspective_id(perspective_id)
        rid = crosswalk_runtime.crosswalk_registry_id(pid)
        if registry.load_dataset(cfg.registry_root, rid) is None:
            raise HTTPException(404, f"crosswalk perspective {pid!r} not found")
        client: OxigraphClient = app.state.client
        # ハブを外すと、参加しているデータセットの ID が引けなくなる事がある。関わる錠を
        # 鍵の文字列の順に全部取る（取り下げ・削除の途中と重ならない）。ADR §17.13
        try:
            _hub_cfg = await asyncio.to_thread(
                crosswalk_runtime.load_config, cfg.registry_root, pid
            )
        except Exception:
            _hub_cfg = None  # 読めない設定でも、外す操作自体は止めない（参加者の錠は取れない）
        _members = sorted(_hub_cfg.dataset_ids()) if _hub_cfg is not None else []
        async with locks_of(client).hold(*_members):
            await crosswalk_runtime.remove_hub(client, pid)
            await asyncio.to_thread(registry.delete_dataset, cfg.registry_root, rid)
        return JSONResponse({"deleted": True, "perspective_id": pid, "dataset_id": rid})

    @app.post("/api/crosswalks/{perspective_id}/join", dependencies=_write_auth)
    async def crosswalk_join(perspective_id: str, body: CrosswalkJoinBody) -> JSONResponse:
        """R6 (契約 contract_d_discover_existing.md): 既にある concept に、まだ
        参加していないデータセットを足す。合流先そのものの判定は discover 側
        （R2 ``match_existing``）が決めており、ここは「足す」だけ — 自動でつな
        ぐ側（``autolink._amend_concept``）と同じ手順
        （``autolink.join_participants``）を共有する。

        perspective か concept が無ければ 404。足すものが無ければ 200 で
        ``participants_added: []``（build も rebuild もしない）。返り値は
        ``/api/crosswalk/{id}/build`` と同じ形 + ``participants_added``（UI が
        同じ後処理を使えるように）。
        """
        pid = _validated_perspective_id(perspective_id)
        config = crosswalk_runtime.load_config(cfg.registry_root, pid)
        if config is None:
            raise HTTPException(404, f"crosswalk perspective {pid!r} not found")
        result = autolink.join_participants(
            config, body.concept, [p.model_dump() for p in body.participants]
        )
        if result is None:
            raise HTTPException(404, f"concept {body.concept!r} not found in perspective {pid!r}")
        new_config, added = result
        if not added:
            return JSONResponse({"perspective_id": pid, "participants_added": []})
        client: OxigraphClient = app.state.client
        crosswalk_runtime.save_config(cfg.registry_root, new_config, pid)
        try:
            async with record_store_mod.machine_ticket(
                client, record_ticket_mod.ENTRY_HUB_REBUILD
            ) as t:
                outcome = await crosswalk_runtime.build_hub(
                    client,
                    new_config,
                    built_at=datetime.now(UTC).isoformat(),
                    perspective_id=pid,
                    concept_labels=_concept_labels_for_config(cfg.registry_root, new_config),
                    ticket=t,
                )
        except Exception as exc:  # surface a build error to the UI
            raise HTTPException(502, f"crosswalk build failed: {exc}") from exc
        meta = crosswalk_runtime.write_registry_scaffold(
            cfg.registry_root, new_config, outcome, perspective_id=pid
        )
        # 足した参加者で表示名が変わりうる — 機械が付けた名前は書き直す（O64）。
        _refresh_crosswalk_auto_name(cfg.registry_root, pid)
        meta = crosswalk_names.load_perspective_meta(cfg.registry_root, pid) or meta
        return JSONResponse(
            {
                "perspective_id": pid,
                "dataset_id": meta["id"],
                "hub_graph": outcome.hub_graph,
                "built_at": outcome.built_at,
                "triple_count": outcome.triple_count,
                "shared": outcome.shared,
                "shared_total": outcome.shared_total,
                "links": outcome.links,
                "participants_used": outcome.participants_used,
                "participants_skipped": outcome.participants_skipped,
                "dataset": meta,
                "participants_added": added,
            }
        )

    @app.get("/api/jobs/{job_id}/stream")
    async def job_stream(job_id: str) -> StreamingResponse:
        """Server-Sent Events for one job: replay past events then follow live."""
        jobs: JobManager = app.state.jobs
        return StreamingResponse(
            jobs.stream(job_id),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",  # disable proxy buffering for SSE
            },
        )

    @app.post("/api/jobs/{job_id}/cancel")
    async def job_cancel(job_id: str) -> JSONResponse:
        """Cancel one background job (idempotent — cancelling a finished job is OK).

        Needs the api key like every route that is not on the keyless allowlist
        (``read_keys.KEYLESS_ROUTES``; P0 Step 4c) — the stream above needs it too.
        The SSE stream ends with a ``cancelled``
        event; the job's cooperative ``should_cancel`` stops the LLM work at its
        next checkpoint and its late result is discarded."""
        jobs: JobManager = app.state.jobs
        if not jobs.cancel(job_id):
            raise HTTPException(404, "unknown job_id")
        return JSONResponse({"status": "cancelled"})

    # ------------------------------------------------------------------
    # object-cards-ui.md（契約 contract_pr_c.md §0.1）— 並列段が
    # asterism_api/<name>_routes.py に register_<name>(app, cfg) の型で
    # 用意したルートを、統合段としてここでまとめて配線する。
    # ------------------------------------------------------------------
    # 契約メモ contract_pr_f15.md §1.1（担当 api-handles）
    from asterism_api.ai_routes import register_ai  # AI の適性検査（11q）
    from asterism_api.chat_routes import register_chat  # 話（チャット・ui-redesign PR 11a）
    from asterism_api.consult_graph_routes import register_consult_graph  # 話の図の文脈・差分
    from asterism_api.handles_routes import register_handles
    from asterism_api.license_routes import register_license  # 循環 import 回避（上の注記参照）
    from asterism_api.operations_routes import register_operations  # 操作の目録（O0）
    from asterism_api.place_routes import register_place  # 循環 import 回避（上の注記参照）
    from asterism_api.relations_routes import register_relations  # 関係の目録（R0a）
    from asterism_api.sky_suggestions_routes import register_sky_suggestions  # 結べそうな線
    from asterism_api.themes_routes import register_themes  # 知りたいことから作る（テーマ）
    from asterism_api.vocab_routes import register_vocab  # 共有の言葉（上位構造 ADR §2）

    register_class_schema(app, cfg)
    # label_resolvers=_crosswalk_label_resolvers: 契約メモ contract_b_hub_names.md
    # の R1/R3（ハブとつながりの表示名）が項目の表示名を引くのに使う。cards_routes /
    # classes_routes は main.py を import できない（循環）ので、ここで渡す。
    register_cards(
        app,
        cfg,
        label_resolvers=_crosswalk_label_resolvers,
        # GET /api/sky の proposed（鍵つきだけ）。main を import できない cards_routes へ渡す
        credential_ok=lambda authorization, token: _write_credential_ok(cfg, authorization, token),
    )
    register_place(app, cfg)
    register_license(app, cfg)
    register_vocab(app, cfg, write_auth=_write_auth)
    # テーマ（話の下書きと ✓ の記録。`GET /api/themes/drafts/sky` は外部向けに残す）
    register_themes(app, cfg, _resolve_llm, write_auth=_write_auth)
    # 差分の提案・適用・却下（11b の返事 1 枚が使う。作業場の画面は 11e で無くなった）
    register_consult_graph(app, cfg, _resolve_llm, write_auth=_write_auth)
    register_questions(app, cfg, write_auth=_write_auth)  # ⑥ 自分の問い（questions.json）
    register_upper(app, cfg, write_auth=_write_auth)  # ③⑤ の当てはめ（upper.json）
    register_sky_suggestions(app, cfg, write_auth=_write_auth)  # 公開のあとの「結べそうな線」
    register_chat(app, cfg, _resolve_llm, write_auth=_write_auth)  # 話（チャット）の API
    register_ai(app, cfg, _resolve_llm, write_auth=_write_auth)  # AI の適性検査
    register_relations(app, cfg, write_auth=_write_auth)  # 関係の目録（書きは write_auth）
    from asterism_api.records_routes import register_records  # 記録を引く口（内側・鍵が要る）

    register_records(app, cfg, write_auth=_write_auth)
    register_operations(app)  # 操作の目録（読むだけ・説明だけ）
    register_export(app, cfg)
    register_handles(app, cfg)  # 契約メモ contract_pr_f15.md §1.1（担当 api-handles）
    register_dataset_summary(app, cfg)  # 契約メモ contract_pr_f2.md §5（担当 api）
    register_sample_routes(app, cfg)  # 見本の手動の置き換え・控えから戻す（ADR kantan K62）
    register_appdata_cards(app, cfg)  # 契約メモ contract_pr_f4.md §1-5（担当 api）
    register_mcp_client_routes(app, cfg)  # 登録した MCP サーバの道具を呼ぶ側（ADR source-switch）
    register_knowledge_copy_routes(app, cfg)  # 知識の束を写す（ADR knowledge-copy）
    # 写した知識の語の組ごとに関係を選ぶ（PR 14c）
    register_knowledge_relations_routes(app, cfg, _resolve_llm, write_auth=_write_auth)
    # 台帳の関係を人が確認する・「違う」・候補に関係を付ける（PR 14e-1）
    register_knowledge_review_routes(app, cfg, write_auth=_write_auth)
    # 写す → 関係を選ぶ を 1 本にした取り込み・入れた物の一覧・外す（PR 14d-2a）
    register_knowledge_import_routes(app, cfg, _resolve_llm, write_auth=_write_auth)
    # 取り込み元の答えられる問いを読む（PR 問いの入口・/api/sky は変えない）
    register_knowledge_questions_routes(app, cfg, write_auth=_write_auth)
    register_classes(
        app, cfg, label_resolvers=_crosswalk_label_resolvers
    )  # 契約メモ contract_pr_f9.md §3（担当 api）
    # 契約メモ contract_pr_f12.md §1-3・§2（担当 api）: design_consult と同じ
    # `_resolve_llm` closure をそのまま渡す（converse_routes.py は
    # `asterism_api.main` を import しない — そちらのモジュール docstring 参照）。
    register_converse(app, cfg, _resolve_llm)

    return app


# ----------------------------------------------------------------------------
# CLI / uvicorn entry point
# ----------------------------------------------------------------------------


# Bind loopback by default: a bare `asterism-api` run is reachable only from the
# host unless the operator explicitly opts into a wider bind with --host. The
# container image passes --host 0.0.0.0 (Docker forwards a loopback-bound host
# port to it), so containerized deployments are unaffected.
_DEFAULT_HOST: Final[str] = "127.0.0.1"
_DEFAULT_PORT: Final[int] = 8080


def _main(argv: list[str] | None = None) -> int:
    import argparse

    import uvicorn

    p = argparse.ArgumentParser(prog="asterism-api")
    p.add_argument("--host", default=_DEFAULT_HOST)
    p.add_argument("--port", type=int, default=_DEFAULT_PORT)
    p.add_argument("--log-level", default="info")
    args = p.parse_args(argv)

    logging.basicConfig(level=args.log_level.upper(), format="%(asctime)s %(message)s")
    # サーバの形で鍵が未設定なら起動を失敗にする（P0 Step 4c・C16）。決まった文だけを出す
    # （パス・秘密は出さない）。デスクトップ（asterism-local）はこの入口を通らない。
    _boot = Settings()
    try:
        read_keys_mod.ensure_server_key(
            _boot.api_token, single_user=_boot.single_user, allow_dev_key=_boot.allow_dev_key
        )
    except read_keys_mod.ServerKeyMissing as exc:
        print(f"asterism-api: {exc}", file=sys.stderr)
        return 2
    try:
        outer_netcheck.ensure_policy_allowed(
            warn_requested=_boot.outer_net_policy_warn_requested,
            single_user=_boot.single_user,
            allow_dev=_boot.allow_dev_key,
        )
    except outer_netcheck.NetPolicyRefused as exc:
        print(f"asterism-api: {exc}", file=sys.stderr)
        return 2
    # Private-by-default at-rest: every durable artifact this process (and its
    # in-process watcher) creates — registry source CSVs, meta.json, materialized
    # bundles, *.ttl, jobs.jsonl — is made 0600 / dirs 0700, so a shared host or a
    # bind-mounted data volume does not expose unpublished research data.
    os.umask(0o077)
    # 同じデータの根で、アプリのプロセスは 1 つだけ（ADR §17.13）。uvicorn を起こす前に握る:
    # ``--workers`` で子が起動に失敗すると、親は 0 で終わり、起動失敗が外から分からない。
    # ここで握れなければ、決まった文と終了コード 75 で終わる。uvicorn の factory を直に使う形は
    # この入口を通らず、``lifespan`` が握る（終了コードは uvicorn が決める）。
    plock = None
    if not _boot.single_user and _boot.data_root is not None:
        try:
            plock = process_lock_mod.acquire(_boot.data_root, port=args.port)
        except process_lock_mod.AlreadyRunning as exc:
            print(f"asterism-api: {exc}", file=sys.stderr)
            return process_lock_mod.EXIT_ALREADY_RUNNING
        except process_lock_mod.LockUnavailable as exc:
            print(f"asterism-api: {exc} ({exc.__cause__})", file=sys.stderr)
            return 1
        os.environ[process_lock_mod.HELD_BY_ENTRY_ENV] = str(os.getpid())
    try:
        uvicorn.run(
            "asterism_api.main:build_app",
            host=args.host,
            port=args.port,
            log_level=args.log_level,
            factory=True,
        )
    finally:
        os.environ.pop(process_lock_mod.HELD_BY_ENTRY_ENV, None)
        if plock is not None:
            plock.release()
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
