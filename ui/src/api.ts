// Thin client for the asterism-api surface (inspect + propose/SSE).

import { authHeaders } from './authToken'
import { type LlmCredentials, llmHeaders } from './settings/store'

import { apiFetch } from './apiFetch'
import { openSse, type SseConnection } from './sseStream'
/**
 * How to READ one legacy source file (ADR source-dialect.md). `delimiter` is the
 * canonical token the server pins — `,` `\t` `;` `|` or the sentinel `whitespace`
 * (NOT a display label; the UI maps to/from labels). Absent/all-default = today's
 * clean-CSV read.
 */
export interface SourceDialect {
  encoding: string
  delimiter: string
  collapse: boolean
  skip_rows: number
  /** How to treat the preamble lines: `drop` (default), `keyvalue`, `lines` or
   *  `keyvalue_cells` (broadcast the parsed preamble metadata onto every row).
   *  ADR source-dialect.md. */
  preamble: string
  /** What the PERSON called each preamble column the reader had to name itself
   *  (`{preamble_1: '試料名'}`). A preamble line with no key of its own gets a
   *  machine name, and that name would otherwise ride all the way into the
   *  design, the IRIs and the published property name (ADR K20/K21). Absent or
   *  empty means "keep the machine name". */
  preamble_names?: Record<string, string>
}

/** A detected dialect, plus where it came from (auto-detected vs human-specified). */
export interface DetectedDialect extends SourceDialect {
  origin: string // 'detected' | 'specified'
  /** The preamble's detected SHAPE ('keyvalue' | 'keyvalue_cells' | 'lines') —
   *  identify-and-advise: what "keep the metadata" should pin as the parsing
   *  mode. Absent when the source has no preamble. */
  preamble_hint?: string
}

/** One column the reader would create from a preamble line, if the person keeps
 *  the preamble. `named` says whether the FILE gave it its name (a `key: value`
 *  line) or the reader had to invent one. */
export interface PreambleColumn {
  name: string
  /** 1-based line in the source file. */
  line: number
  /** The raw preamble text this column would carry. */
  text: string
  named: boolean
}

/** The structured result of /api/inspect: the Markdown body plus the sidecar
 *  headers (canonical source names + detected non-default dialects). */
export interface InspectResult {
  markdown: string
  /** Canonical (slugged) source names — the exact names rml:source must use. */
  sourceNames: string[]
  /** Detected NON-default dialects keyed by canonical name (clean sources absent). */
  dialects: Record<string, DetectedDialect>
  /** `{source: {column: [up to 3 real values]}}` as the SERVER read the file.
   *  The only preview there is for .xlsx / .json, which the browser cannot parse
   *  (KZ-A-08). Per column, never assembled into rows: the examples are picked
   *  per column, so a row of them would be a record nobody's file contains. */
  samples: Record<string, Record<string, string[]>>
  /** `{derived table: {from: workbook, sheet: worksheet title}}` — only for a
   *  workbook that produced MORE THAN ONE table, i.e. exactly when the user has
   *  to be asked which sheets to use (K6). */
  sheets: Record<string, SheetOrigin>
  /** `{source: [columns the preamble would create]}` — only sources that HAVE a
   *  preamble. Lets S2 ask for a name at the moment the column is created,
   *  instead of asking about a machine name after it has spread (K21). */
  preambleColumns: Record<string, PreambleColumn[]>
  /** `{source: {列名: base}}` — 列の値が全部完全 IRI で共通の先頭を持つときの base。
   *  ④で「ID をこのデータの IRI に合わせる」の提案に使う。 */
  iriBases: Record<string, Record<string, string>>
}

/** Where a derived table came from, in the words of the workbook (K6). */
export interface SheetOrigin {
  from: string
  sheet: string
}

/** Parse a JSON response header; an unreadable one degrades to `fallback`
 *  rather than breaking the call it rode along with. */
function jsonHeader<T>(res: Response, name: string, fallback: T): T {
  try {
    const raw = res.headers.get(name)
    return raw ? (JSON.parse(raw) as T) : fallback
  } catch {
    return fallback
  }
}

/**
 * POST the given source files to /api/inspect and return the inspection Markdown
 * plus the structured sidecar (canonical source names, detected dialects — ADR
 * source-dialect.md, for the wizard "read settings" panel). `fks` are optional
 * foreign-key hint columns (e.g. ["SID"]).
 */
export async function inspectCsvs(
  files: File[],
  fks: string[],
  stagingId?: string | null,
): Promise<InspectResult> {
  const form = new FormData()
  appendSources(form, files, stagingId)
  const params = new URLSearchParams()
  for (const fk of fks) {
    params.append('fk', fk)
  }
  const query = params.toString()
  const url = query ? `/api/inspect?${query}` : '/api/inspect'

  const res = await apiFetch(url, { method: 'POST', body: form })
  if (!res.ok) await throwApiError(res, 'inspect')
  const markdown = await res.text()
  const namesHeader = res.headers.get('X-Asterism-Source-Names') ?? ''
  const sourceNames = namesHeader ? namesHeader.split(',').filter(Boolean) : []
  // an unreadable header must not break inspect (byte-safe fallback)
  const dialects = jsonHeader<Record<string, DetectedDialect>>(res, 'X-Asterism-Dialects', {})
  const samples = jsonHeader<Record<string, Record<string, string[]>>>(
    res,
    'X-Asterism-Samples',
    {},
  )
  const sheets = jsonHeader<Record<string, SheetOrigin>>(res, 'X-Asterism-Sheets', {})
  const preambleColumns = jsonHeader<Record<string, PreambleColumn[]>>(
    res,
    'X-Asterism-Preamble',
    {},
  )
  const iriBases = jsonHeader<Record<string, Record<string, string>>>(
    res,
    'X-Asterism-Iri-Bases',
    {},
  )
  return { markdown, sourceNames, dialects, samples, sheets, preambleColumns, iriBases }
}

/**
 * Summary of the server-side self-correction loop (TODO ④): propose auto-fixes the
 * design against the real source + Tier-0 signatures across `rounds` refine rounds.
 * `converged` = zero remaining static issues; otherwise `remaining_issues` are the
 * messages for the RETURNED (best) schema. NOTE: convergence means "passed the static
 * gates", strictly weaker than "ingests cleanly" — the hard ingest gate is the real
 * gate. `tabular_only` false ⇒ JSON/XML field refs were NOT column-checked.
 */
export interface AutocorrectSummary {
  enabled: boolean
  converged: boolean
  terminal_reason: string
  initial_issue_count: number
  final_issue_count: number
  rounds: { n: number; issue_count: number; categories: Record<string, number> }[]
  remaining_issues: string[]
  tabular_only: boolean
  coverage_dropped: boolean
}

/** Result payload carried by the SSE `done` event for a propose job. */
export interface ProposeResult {
  proposal_md: string
  inspection_md: string
  metadata: Record<string, unknown>
  /** Present when the self-correction loop ran (TODO ④). */
  autocorrect?: AutocorrectSummary
}

/** Callbacks for the lifecycle events streamed while a propose job runs. */
export interface ProposeHandlers {
  /** Fired with the server job_id once the POST is accepted — persist it so the
   *  job can be resumed (replayed) after a reload/crash/disconnect. */
  onStart?: (jobId: string) => void
  onStatus?: (message: string) => void
  onDone: (result: ProposeResult) => void
  onError: (message: string) => void
  /** Fired on EVERY server-sent event (started/running/done/error/heartbeat/
   *  cancelled) — a pure liveness signal so the UI can show "server responded
   *  Ns ago" during a minutes-long LLM call. */
  onPulse?: () => void
  /** Fired on the terminal `cancelled` event (user-requested stop). When absent,
   *  the cancel falls back to onError('cancelled'). */
  onCancelled?: () => void
}

/**
 * Start a schema-proposal job and subscribe to its SSE stream.
 *
 * The active model's credentials (D7: user-brought, never persisted server-side)
 * are sent as `X-API-Key` + `X-LLM-*` headers on the POST only. Returns a
 * {@link JobHandle} — call `close()` on unmount or a new run, `cancel()` to stop
 * the job server-side.
 */
/**
 * Append the human's per-source dialect overrides (ADR source-dialect.md) as the
 * `dialects` JSON form field — ONLY when non-empty, so a clean-CSV design stays
 * byte-identical to today (empty ⇒ the server uses auto-detection).
 */
/**
 * The source of a design call: the files themselves, or — once they have been
 * staged (ADR source-staging.md) — the staging id, in which case nothing is
 * re-uploaded and the server reads its own copy. `stagingId` wins when set.
 */
function appendSources(form: FormData, files: File[], stagingId?: string | null): void {
  if (stagingId) {
    form.append('staging_id', stagingId)
    return
  }
  for (const file of files) form.append('files', file)
}

function appendDialects(form: FormData, dialects?: Record<string, SourceDialect>): void {
  if (dialects && Object.keys(dialects).length > 0) {
    form.append('dialects', JSON.stringify(dialects))
  }
}

export async function proposeCsvs(
  files: File[],
  domain: string,
  fks: string[],
  creds: LlmCredentials | null,
  handlers: ProposeHandlers,
  language?: string,
  dialects?: Record<string, SourceDialect>,
  stagingId?: string | null,
): Promise<JobHandle> {
  const form = new FormData()
  appendSources(form, files, stagingId)
  form.append('domain', domain)
  // Output language for the proposal's prose (i18next code, e.g. 'ja').
  // Headings / identifiers stay English server-side (materialize contract).
  if (language) form.append('language', language)
  appendDialects(form, dialects)
  const params = new URLSearchParams()
  for (const fk of fks) {
    params.append('fk', fk)
  }
  const query = params.toString()
  const url = query ? `/api/propose?${query}` : '/api/propose'

  const res = await apiFetch(url, {
    method: 'POST',
    body: form,
    headers: llmHeaders(creds),
  })
  if (!res.ok) await throwApiError(res, 'propose')
  const { job_id } = (await res.json()) as { job_id: string }
  handlers.onStart?.(job_id)
  return subscribeJob(job_id, handlers)
}

// ---------------------------------------------------------------------------
// Phase 2b: staged round-0 (skeleton → human gate → continue)
// ---------------------------------------------------------------------------

/** A skeleton map's subject: exactly one of template / constant. */
export interface SkeletonSubject {
  template?: string
  constant?: string
  classes?: string[]
  transform?: Record<string, string>
  /** 種類の表示名（契約メモ a・R2）。RML には入らない表示メタ。かんたん
   *  モードの「名前・ID を直す」欄はこれを読み書きする（R4）。 */
  label?: string
}

/** One skeleton map: which source becomes which class, keyed how (no properties). */
export interface SkeletonMap {
  name: string
  source: string
  iterator?: string
  subject: SkeletonSubject
  /** Free-text rationale for the subject-key choice (a hint for the human gate;
   *  dropped from the final IR at assembly). */
  note?: string
  /** Columns the HUMAN assigned to this map when splitting a shared concept
   *  out at the gate (ADR column-ownership G15). World knowledge the rows
   *  cannot hold; wins over the machine's ownership verdict. Dropped from the
   *  final IR at assembly — it steers per-map generation, it is not mapping. */
  owns?: string[]
}

/** The Mapping IR SKELETON — the early human-gate artifact. */
export interface MappingSkeleton {
  version: number
  prefixes: Record<string, string>
  maps: SkeletonMap[]
}

/** Deterministic gate evidence for ONE skeleton map (LLM-free, server-computed):
 *  does the chosen key really give every row its own ID, shown with real data. */
export interface SkeletonMapAnnotation {
  /** False when the key could not be tested (reason says why). */
  checkable: boolean
  reason?: string
  key_columns?: string[]
  missing_columns?: string[]
  undeclared_prefixes: string[]
  expanded_template?: string
  expanded_classes: { curie: string; iri: string }[]
  total_rows?: number
  rows_considered?: number
  distinct_ids?: number
  colliding_rows?: number
  is_unique?: boolean
  /** True when the adopted key is unique TODAY but built only from measurement-
   *  valued columns — an accidental identity that can collide as data grows
   *  (kantan-mode ADR K7). The gate shows an amber caution under the green band. */
  key_measurement_caution?: boolean
  /** Class names that look like a measured KEY column's name (the ZEM trap:
   *  row class `Temperature` over key `{Measurement temp.(C)}` — the row
   *  identity mislabeled as one of its measurements). Only populated when the
   *  key is measurement-only. */
  class_numeric_key_caution?: { class: string; column: string; token: string }[]
  collision_examples?: {
    key_values: Record<string, string>
    row_count: number
    line_numbers: number[]
  }[]
  /** Server verdict on what the key DOES to the rows: `unique` = every row its
   *  own ID; `singleton` = ALL rows merge into one file-scoped entity (the
   *  metadata-block pattern — merging is the point, not the accident);
   *  `partial` = some rows merge, some don't (the overwrite accident). */
  collapse_kind?: 'singleton' | 'unique' | 'partial'
  /** K33: この種類の ID は値そのもの（owns == キー列）。同じ値の行が 1 件に
   *  まとまるのは意図なので、ID 重複は事故として扱わない。 */
  value_catalog?: boolean
  /** K58: 受け口（値のカタログ）の列を元々持っていた種類の map 名。サーバの
   *  組み立てが辺を書くのと同じ規則（`skeleton_annotate.catalog_homes`）で、
   *  ファイルごとに決まる。⑤の図の点線の出どころ。 */
  catalog_home?: string
  /** K63: 別々のファイルの受け口が**同じ種類**（ID の頭と種類名が同じ）を共有して
   *  いるとき。`members` は同じ種類の受け口（骨格の順）、`distinct_ids` はまとまった
   *  あとの件数、`shared_values` は 2 つ以上のファイルに出てくる値の数。値の読めない
   *  ファイルがあると件数は付かない。 */
  shared_kind?: { members: string[]; distinct_ids?: number; shared_values?: number }
  /** Citation-consequence risks of this ID recipe (machine-readable kinds,
   *  copy lives in the UI): `measurement-id` — a corrected value mints a new
   *  ID and strands citations of the old one; `scope-missing` — unique in
   *  this file only, appended files can merge a different parent's rows. */
  reference_risks?: {
    kind: string
    columns?: string[]
    parent_map?: string
    parent_columns?: string[]
    parent_classes?: string[]
  }[]
  /** One representative entity rendered as the CARD the mapping would build —
   *  the consequence of the ID recipe shown with real values. Conflict
   *  properties carry the fighting values with file line numbers; on a
   *  singleton, per-row columns are named in varying_columns instead. */
  entity_preview?: {
    id: string
    row_count: number
    entity_count: number
    properties: {
      column: string
      value?: string
      conflict?: boolean
      values?: { value: string; line: number }[]
      more_values?: number
      /** Set when another map's key decides this value (ADR
       *  column-ownership-and-growth G2): the row physically carries it, but
       *  storing it here copies one fact onto every row. */
      owner_map?: string
    }[]
    varying_columns: string[]
    /** `varying_columns` のうち識別子型（測定値でない）＝「値の種類」に昇格
     *  できる候補（K33）。判断材料は値なので、実サンプルが並走する。 */
    varying_identity_columns?: string[]
    varying_samples?: { column: string; values: string[] }[]
    /** このカード自身が持つ列のうち、識別子型（キーでない）＝種類に昇格できる
     *  候補。1 件のカードが無い行データのファイルでは、ゾーンはこれを並べる。 */
    identity_columns?: string[]
    /** ゾーン①が並べる全列と代表行の値。カードの `properties` は読みやすさの
     *  ために打ち切るが、①は一覧そのものなので打ち切らない。 */
    all_values?: { column: string; value: string }[]
    omitted_columns: number
  } | null
  /** Columns this map would carry that another map OWNS (its key determines
   *  them and it mints fewer entities). The parent's key column is exempt —
   *  carrying it is how the join is declared. */
  borrowed_columns?: { column: string; owner_map: string }[]
  /** The mirror on the coarse side: columns this card CANNOT carry (they vary
   *  inside its group — `entity_preview.varying_columns`) and the map that
   *  owns them. Absent for a varying column nobody owns. */
  delegated_columns?: { column: string; owner_map: string }[]
  /** What the NEXT source file does to this design — only on a file-scoped
   *  (singleton) map, which by definition mints one entity per file.
   *  `shared_values` is measured, not forecast: columns that already repeat
   *  across sibling files are the ones worth splitting into their own class,
   *  since as-is each file mints its own copy instead of merging. */
  growth_preview?: {
    per_source_entities: number
    source_count: number
    row_maps: string[]
    described_columns: string[]
    /** `described_columns` with this file's own value for each — the human
     *  decides from `Al3 V`, not from the words "Chemical Formula". */
    described_values?: { column: string; value: string }[]
    shared_values?: { column: string; value: string; files: number }[]
    /** Pre-fill for the one-click split: the columns the sibling files already
     *  agree on (measured), and the identity-like one among them as the key.
     *  One file → nothing pre-checked, only the offer. */
    split_default?: { columns: string[]; key: string | null }
  }
  /** Per-row values with no map to live in: this source has a file-scoped
   *  (singleton) map but NO row-level one, so the columns that vary per row are
   *  silently dropped. Carries the one-click repair (name / key / template /
   *  resulting count) — round-0 returning a single map is the observed case. */
  missing_row_kind?: {
    columns: string[]
    suggested_name: string
    suggested_key: string[]
    suggested_template: string
    /** Starter class in the dataset's own vocabulary (the human renames it). */
    suggested_classes?: string[]
    entity_count: number
  }
  /** ``missing_row_kind`` の逆（実測・本番 v0.28.0）: 行の種類はあるが、ファイル
   *  全体のカードが無い。ヘッダ由来の放送列（全行同値）が全記録に写っている
   *  状態を、1 押しの修理つきで言う。 */
  missing_card_kind?: {
    columns: string[]
    suggested_name: string
    suggested_key: string[]
    suggested_template: string
    suggested_classes?: string[]
    entity_count: number
  }
  /** Real IDs minted from the first rows (prefix-expanded). */
  id_previews?: string[]
  /** Proven-unique column combinations (one-click fix candidates). `scoped`
   *  marks a parent-key-first rewrite that stays unique under appends. */
  key_candidates?: {
    columns: string[]
    rows_considered: number
    measurement_only: boolean
    scoped?: boolean
  }[]
  /** Set when the server already swapped a measurement-only key (K7) for its
   *  own proven-safe candidate before this response was ever sent — the "safe
   *  key before the gate" follow-up. Never present on a human-edited skeleton
   *  (never computed by /api/propose/skeleton/validate). */
  applied_key_fix?: {
    from: string[]
    to: string[]
    reason: string
    template_from?: string
    template_to?: string
  }
}

/** The skeleton's minted namespace pair as the server recognizes it (kantan
 *  ADR K13): which prefixes are THIS dataset's (vs reused vocabularies), the
 *  dataset slug inside the IRI — the ONE naming judgment that persists — and
 *  whether the instance base is operator-configured (base fixes belong to
 *  Settings, never to a raw-IRI textbox). */
export interface DatasetNamespaceInfo {
  slug: string
  base: string
  base_configured: boolean
  ontology_prefix: string | null
  resource_prefix: string | null
}

export interface SkeletonAnnotations {
  maps: Record<string, SkeletonMapAnnotation>
  /** Skeleton-level: declared prefixes minted on a placeholder domain
   *  (example.org & co, ADR instance-iri-base.md) — can never be published. */
  placeholder_prefixes?: { prefix: string; iri: string }[]
  /** Null when no …/datasets/<slug>/… mint is present (the gate then falls
   *  back to the raw prefix table). */
  dataset_namespace?: DatasetNamespaceInfo | null
}

/** Result payload carried by the SSE `done` event for a skeleton job. */
export interface SkeletonResult {
  skeleton: MappingSkeleton
  inspection_md: string
  metadata: Record<string, unknown>
  /** Best-effort: null when the server-side evidence pass failed. */
  annotations?: SkeletonAnnotations | null
}

export interface SkeletonHandlers {
  onStart?: (jobId: string) => void
  onStatus?: (message: string) => void
  onDone: (result: SkeletonResult) => void
  onError: (message: string) => void
  onPulse?: () => void
  onCancelled?: () => void
}

/** What ONE source column means — the input layer, keyed by the only identity a
 *  column has before a design exists (ADR meaning-before-identity). */
export interface ColumnMeaning {
  source: string
  column: string
  label?: string
  unit?: string
  /** 人が受けた当てはめ（③「同じ項目として結ぶ」）。無ければ null／省略。
   *  提案は表示のみで、これは人が押したときにだけ入る。 */
  fit?: ColumnFit | null
}

/** 項目の当てはめ先（`column-meanings.json` の `fit`）。 */
export interface ColumnFit {
  term: string
  kind: 'shared' | 'standard' | 'dataset'
  matched_by: 'label' | 'alias' | 'column'
}

/** Result payload carried by the SSE `done` event for a column-meanings job. */
export interface ColumnMeaningsResult {
  meanings: ColumnMeaning[]
  /** Diagnostics: what the answer said about columns that do not exist. */
  rejected: string[]
  source_files: string[]
}

export interface ColumnMeaningsHandlers {
  onStart?: (jobId: string) => void
  onStatus?: (message: string) => void
  onDone: (result: ColumnMeaningsResult) => void
  onError: (message: string) => void
  onPulse?: () => void
  onCancelled?: () => void
}

/** A column the reader decided not to take in. Before a design exists `exclude`
 *  is the only thing sayable — there is no map yet to include a column ONTO. */
export interface PreDesignColumnDecision {
  source: string
  column: string
  action: 'exclude'
}

/**
 * Stage 0 of a staged design: what does each COLUMN mean (ADR
 * meaning-before-identity). Runs BEFORE the skeleton and needs none of it — the
 * meaning and unit of a column are decided by the data, so they are the same
 * whatever design is later built on them. Same SSE machinery as propose.
 */
export async function generateColumnMeanings(
  files: File[],
  domain: string,
  creds: LlmCredentials | null,
  handlers: ColumnMeaningsHandlers,
  language?: string,
  dialects?: Record<string, SourceDialect>,
  stagingId?: string | null,
): Promise<JobHandle> {
  const form = new FormData()
  appendSources(form, files, stagingId)
  form.append('domain', domain)
  if (language) form.append('language', language)
  appendDialects(form, dialects)

  const res = await apiFetch('/api/design/column-meanings', {
    method: 'POST',
    body: form,
    headers: llmHeaders(creds),
  })
  if (!res.ok) await throwApiError(res, 'meanings')
  const { job_id } = (await res.json()) as { job_id: string }
  handlers.onStart?.(job_id)
  return subscribeJob(job_id, handlers)
}

/**
 * S4 「AI にもう一度考えさせる」: repair the design already on screen instead of
 * writing a new one. `skeleton` is what the person is looking at (their edits
 * included — deletions and splits are already in it), `baseline` is what the AI
 * last returned, and the difference between the two is what a person typed, so
 * the server can pin it through the round. `note` is their request in their own
 * words. Without this argument the call behaves exactly as before.
 */
export type RethinkRequest = {
  skeleton: MappingSkeleton
  baseline?: MappingSkeleton | null
  note?: string
}

/**
 * Phase 2b job 1: generate the mapping SKELETON (which source → which class,
 * keyed how) for human review — no properties or prose yet. Same SSE machinery
 * as propose; the done payload carries the editable skeleton + inspection.
 */
export async function proposeSkeleton(
  files: File[],
  domain: string,
  fks: string[],
  creds: LlmCredentials | null,
  handlers: SkeletonHandlers,
  language?: string,
  dialects?: Record<string, SourceDialect>,
  stagingId?: string | null,
  rethink?: RethinkRequest,
): Promise<JobHandle> {
  const form = new FormData()
  appendSources(form, files, stagingId)
  form.append('domain', domain)
  if (language) form.append('language', language)
  appendDialects(form, dialects)
  if (rethink) {
    form.append('skeleton', JSON.stringify(rethink.skeleton))
    if (rethink.baseline) form.append('baseline_skeleton', JSON.stringify(rethink.baseline))
    if (rethink.note) form.append('rethink', rethink.note)
  }
  const params = new URLSearchParams()
  for (const fk of fks) params.append('fk', fk)
  const query = params.toString()
  const url = query ? `/api/propose/skeleton?${query}` : '/api/propose/skeleton'

  const res = await apiFetch(url, { method: 'POST', body: form, headers: llmHeaders(creds) })
  if (!res.ok) await throwApiError(res, 'skeleton')
  const { job_id } = (await res.json()) as { job_id: string }
  handlers.onStart?.(job_id)
  return subscribeJob(job_id, handlers)
}

/**
 * Phase 2b job 2: from the CONFIRMED skeleton + the re-attached source, generate
 * each map's property table + the document, splice §9, and run the same
 * self-correction loop. The done payload is a normal {@link ProposeResult}.
 */
export async function proposeContinue(
  files: File[],
  skeleton: MappingSkeleton,
  domain: string,
  fks: string[],
  creds: LlmCredentials | null,
  handlers: ProposeHandlers,
  language?: string,
  autocorrect?: number,
  dialects?: Record<string, SourceDialect>,
  stagingId?: string | null,
  columnMeanings?: ColumnMeaning[],
  columnDecisions?: PreDesignColumnDecision[],
  deterministicRules?: boolean,
): Promise<JobHandle> {
  const form = new FormData()
  appendSources(form, files, stagingId)
  form.append('skeleton', JSON.stringify(skeleton))
  // かんたん経路 (ADR deterministic-design-assembly): §9 と文書を決定論で組む。
  // LLM は検証エラー時の refine と相談だけ。
  if (deterministicRules) form.append('deterministic_rules', '1')
  // The meanings and the keep/drop calls settled on the meaning screen. Sent
  // even when empty is pointless, so only a non-empty list rides along —
  // a design with neither is byte-identical to one made before this existed.
  if (columnMeanings?.length) form.append('column_meanings', JSON.stringify(columnMeanings))
  if (columnDecisions?.length) form.append('column_decisions', JSON.stringify(columnDecisions))
  form.append('domain', domain)
  if (language) form.append('language', language)
  appendDialects(form, dialects)
  const params = new URLSearchParams()
  for (const fk of fks) params.append('fk', fk)
  if (autocorrect !== undefined) params.set('autocorrect', String(autocorrect))
  const query = params.toString()
  const url = query ? `/api/propose/continue?${query}` : '/api/propose/continue'

  const res = await apiFetch(url, { method: 'POST', body: form, headers: llmHeaders(creds) })
  if (!res.ok) await throwApiError(res, 'continue')
  const { job_id } = (await res.json()) as { job_id: string }
  handlers.onStart?.(job_id)
  return subscribeJob(job_id, handlers)
}

/**
 * Re-compute the skeleton gate's deterministic evidence for an EDITED skeleton.
 * No LLM, no job — a plain synchronous call (typically <1s), so the gate can
 * re-check a hand-edited key/class while the human is still looking at it.
 */
/** ④「外とのつながり」の ☑ と名指しの (source, column)。 */
export interface LinkableColumn {
  source: string
  column: string
}

/** ☑ した列から作る種類につける表示名（契約メモ a・R2/R3）。S3 で決まった
 *  列の意味（{@link ColumnMeaning.label}）をそのまま渡す。省略した組は、
 *  サーバが列名そのものを既定にする。 */
export interface SkeletonKindLabel {
  source: string
  column: string
  label: string
}

/** ③④の答えから骨格を組み立てる（ADR skeleton-from-easy-judgments D5）。
 *  決定論・LLM 0・ジョブなし — /validate と同じ同期の呼び出しで、annotation を
 *  同梱して返す。metadata.provisional_card_keys が空でなければ、カードの ID は
 *  機械の仮置き（⑤で ⚠ として明示する）。 */
export interface AssembleMetadata {
  provisional_card_keys: Record<string, string>
  dataset_slug: string
  subject_bases?: Record<string, { column: string; base: string; template: string }>
  subject_base_rejected?: Record<string, string>
}

export async function assembleSkeleton(
  files: File[],
  opts: {
    linkable: LinkableColumn[]
    cardKeys: Record<string, string>
    excluded: LinkableColumn[]
    datasetName?: string
    dialects?: Record<string, SourceDialect>
    stagingId?: string | null
    labels?: SkeletonKindLabel[]
    /** 行の種類の表示名 {ファイル名: 表示名}（ADR kantan K64）。 */
    rowLabels?: Record<string, string>
    /** ID を元データの IRI に合わせる列 {ファイル名: 列名}（card_keys と同じ形）。 */
    subjectBases?: Record<string, string>
  },
): Promise<{
  skeleton: MappingSkeleton
  annotations: SkeletonAnnotations
  metadata: AssembleMetadata
}> {
  const form = new FormData()
  appendSources(form, files, opts.stagingId)
  form.append('linkable', JSON.stringify(opts.linkable))
  form.append('card_keys', JSON.stringify(opts.cardKeys))
  form.append('excluded', JSON.stringify(opts.excluded))
  if (opts.datasetName) form.append('dataset_name', opts.datasetName)
  if (opts.labels?.length) form.append('labels', JSON.stringify(opts.labels))
  if (opts.rowLabels && Object.keys(opts.rowLabels).length > 0)
    form.append('row_labels', JSON.stringify(opts.rowLabels))
  if (opts.subjectBases && Object.keys(opts.subjectBases).length > 0)
    form.append('subject_bases', JSON.stringify(opts.subjectBases))
  appendDialects(form, opts.dialects)
  const res = await apiFetch('/api/propose/skeleton/assemble', { method: 'POST', body: form })
  if (!res.ok) await throwApiError(res, 'assemble')
  return (await res.json()) as {
    skeleton: MappingSkeleton
    annotations: SkeletonAnnotations
    metadata: AssembleMetadata
  }
}

export async function validateSkeleton(
  files: File[],
  skeleton: MappingSkeleton,
  dialects?: Record<string, SourceDialect>,
  stagingId?: string | null,
): Promise<SkeletonAnnotations> {
  const form = new FormData()
  appendSources(form, files, stagingId)
  form.append('skeleton', JSON.stringify(skeleton))
  appendDialects(form, dialects)
  const res = await apiFetch('/api/propose/skeleton/validate', { method: 'POST', body: form })
  if (!res.ok) await throwApiError(res, 'skeleton validate')
  return ((await res.json()) as { annotations: SkeletonAnnotations }).annotations
}

/** Result payload carried by the SSE `done` event for a refine job. */
export interface RefineResult {
  refined_md: string
  metadata: Record<string, unknown>
}

export interface RefineHandlers {
  onStart?: (jobId: string) => void
  onStatus?: (message: string) => void
  onDone: (result: RefineResult) => void
  onError: (message: string) => void
  /** Liveness signal — see {@link ProposeHandlers.onPulse}. */
  onPulse?: () => void
  /** Terminal `cancelled` event — see {@link ProposeHandlers.onCancelled}. */
  onCancelled?: () => void
}

/**
 * Apply review comments to the current schema Markdown and subscribe to the
 * resulting job's SSE stream. Reuses the same job/SSE machinery as propose.
 */
export async function refineSchema(
  schemaMd: string,
  comments: string[],
  creds: LlmCredentials | null,
  handlers: RefineHandlers,
  language?: string,
  /** Which data this refine is about — a saved dataset, or a source still
   *  staged on the server. Naming it buys three things the server can only do
   *  knowing WHICH data this is: the closed-menu oracle (real filenames /
   *  columns / Tier-0 menu) so the manual round sees the same facts the
   *  automatic loop does, the same bounded self-correction round 0 runs, and
   *  the meanings/units a human typed are re-asserted on the result instead of
   *  being quietly rewritten (N6). */
  source?: { datasetId?: string | null; stagingId?: string | null },
): Promise<JobHandle> {
  const res = await apiFetch('/api/refine', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      ...llmHeaders(creds),
    },
    body: JSON.stringify({
      schema_md: schemaMd,
      comments,
      language: language || undefined,
      dataset_id: source?.datasetId || undefined,
      staging_id: source?.stagingId || undefined,
    }),
  })
  if (!res.ok) await throwApiError(res, 'refine')
  const { job_id } = (await res.json()) as { job_id: string }
  handlers.onStart?.(job_id)
  return subscribeJob(job_id, handlers)
}

/** Handlers for resuming an existing job by id (result shape is job-dependent). */
export interface ResumeHandlers {
  onStatus?: (message: string) => void
  onDone: (result: unknown) => void
  onError: (message: string) => void
  /** Liveness signal — see {@link ProposeHandlers.onPulse}. */
  onPulse?: () => void
  /** Terminal `cancelled` event — see {@link ProposeHandlers.onCancelled}. */
  onCancelled?: () => void
}

/**
 * Re-subscribe to an already-started job's SSE stream (no new POST). The server
 * JobManager replays started/running/done(/error), so a job that finished while
 * the UI was gone is recovered, and a still-running one keeps streaming. Returns
 * a {@link JobHandle} whose `close()` releases the stream.
 */
export function resumeJob(jobId: string, handlers: ResumeHandlers): JobHandle {
  return subscribeJob(jobId, handlers)
}

/**
 * Request a server-side cancel of a running job (POST /api/jobs/{id}/cancel —
 * idempotent). The job's SSE stream then ends with a terminal `cancelled` event,
 * which is what settles the subscribed UI; this call only *requests* the stop.
 */
export async function cancelJob(jobId: string): Promise<void> {
  const res = await apiFetch(`/api/jobs/${encodeURIComponent(jobId)}/cancel`, {
    method: 'POST',
    headers: authHeaders(),
  })
  if (!res.ok) await throwApiError(res, 'cancel')
}

/** One trap result from the trap validator. */
export interface TrapResult {
  id: string
  name: string
  status: 'pass' | 'fail' | 'warn' | 'skip'
  detail: string
  /**
   * Deterministic repair recipe issued by the failing check itself (where +
   * what shape + a paste-ready example derived from the design). English,
   * AI-directed: composeFixComment forwards it verbatim to the one-click fix.
   * Empty/absent on pass/skip.
   */
  fix?: string
}

/**
 * A failed api call, as STRUCTURE rather than as a sentence.
 *
 * Every call in this module used to throw `new Error("ingest failed (HTTP 404):
 * {\"detail\":…}")`, which dissolved the status and the server's detail into one
 * English string — so the screens that must react to WHICH failure this is (the
 * kantan stop card, the workbench's 404-recreate path) had no choice but to
 * classify by substring, and whatever they failed to recognise reached the
 * researcher raw. The fields below are what callers should branch on.
 *
 * `message` deliberately keeps the exact sentence this family always threw: it
 * is what the folded "技術情報" view shows, and `plainError`
 * (kantan/errorMessages.ts) still classifies on it.
 */
export class ApiError extends Error {
  /** Which call failed — this module's own English verb ("ingest", "propose"). */
  readonly op: string
  /** HTTP status of the failed response. */
  readonly status: number
  /** The response body verbatim (may be JSON, may be empty). */
  readonly body: string
  /** FastAPI's `{"detail": …}` unwrapped; the body itself when it is not that shape. */
  readonly detail: string
  /** Machine-readable cause when the server sends `{"detail": {"error": "…"}}`. */
  readonly code?: string

  constructor(op: string, status: number, body = '') {
    super(apiErrorMessage(op, status, body))
    this.name = 'ApiError'
    this.op = op
    this.status = status
    this.body = body
    const { detail, code } = unwrapDetail(body)
    this.detail = detail
    this.code = code
  }
}

/** The sentence this error family has always carried. Kept byte-for-byte —
 *  the stop card's deterministic classifier reads it (K11). */
function apiErrorMessage(op: string, status: number, body: string): string {
  return `${op} failed (HTTP ${status})${body ? `: ${body}` : ''}`
}

/** Pull the server's human/machine cause out of a FastAPI error body. Parse
 *  failure keeps the raw body — never less information than before. */
function unwrapDetail(body: string): { detail: string; code?: string } {
  const brace = body.indexOf('{')
  if (brace >= 0) {
    try {
      const parsed = JSON.parse(body.slice(brace)) as { detail?: unknown }
      const detail = parsed.detail
      if (typeof detail === 'string') return { detail }
      if (detail && typeof detail === 'object') {
        const error = (detail as { error?: unknown }).error
        if (typeof error === 'string') return { detail: error, code: error }
      }
    } catch {
      /* not JSON — the body is already the best detail we have */
    }
  }
  return { detail: body }
}

/**
 * Read a failed response and throw the {@link ApiError} for it. Always throws;
 * `await throwApiError(res, 'ingest')` is the one-line form every call site in
 * this module uses, so status/detail can never be lost on the way out again.
 */
export async function throwApiError(res: Response, op: string): Promise<never> {
  const body = await res.text().catch(() => '')
  throw new ApiError(op, res.status, body)
}

/** Registry meta for a persisted dataset (subset the workbench needs). */
export interface DatasetMeta {
  id: string
  name: string
  has_rml?: boolean
  ingested?: boolean
  graph_iri?: string
  triple_count?: number
  // Task E: design-time source CSVs persisted server-side (so a design-stage
  // dataset can be ingested from the catalog with no re-attach).
  has_source?: boolean
  source_files?: string[]
  // Redesign: whether the design (propose/refine Markdown) was persisted, so the
  // catalog can offer a "見直す" action that reopens it in the workbench.
  has_proposal?: boolean
  /**
   * Design weaknesses recorded at materialize (disconnected entities, unmapped
   * columns). Persisted so a published dataset can still say what it cannot
   * answer; absent on datasets materialized before this was stored, which is
   * why the catalog re-checks live rather than trusting this alone.
   */
  advisories?: string[]
}

/** One source column that several maps record as a plain value, with what a
 *  person needs to settle it: the candidate kinds, how many entities each of
 *  them mints (the evidence that makes "which is this about" answerable), and
 *  the owner the rows recommend — `null` when they tie and the call is entirely
 *  the human's. `actionable: false` = one candidate is an anonymous map with no
 *  handle to send back, so only the sentence can be shown. */
export interface DuplicateColumnFinding {
  source: string
  column: string
  maps: { map: string; label: string; entities: number | null }[]
  owner: string | null
  owner_label?: string
  actionable: boolean
  /** The English advisory this record stands for (same pass, same verdict). */
  text: string
}

export interface MaterializeResult {
  artifacts: Record<string, string | null> // filename -> contents
  complete: boolean
  warnings: string[]
  traps: TrapResult[]
  exit_code: number
  /** Present when the bundle was persisted to the registry (the default). */
  dataset?: DatasetMeta
  /**
   * Advisory design-validation issues (column references + Tier 0 function
   * parameters checked against the real source CSVs), surfaced at materialize so
   * the user can fix them BEFORE ingest. Empty/absent when the design is clean or
   * no source was available to check against (e.g. a brand-new design whose source
   * is attached after materialize). The hard ingest gate still re-checks.
   */
  validation_issues?: string[]
  /**
   * The one weakness whose resolution is a CHOICE, not another AI round: a
   * column two or more kinds both record as a plain value. Which of them the
   * column is ABOUT is a design judgement the rows often cannot settle (ADR
   * column-ownership-and-growth G1 leaves a tie unclaimed), so the person is
   * handed the candidates instead of the English paragraph. The same finding's
   * sentence is in `advisories` — these two never disagree; the api derives
   * them from one pass.
   */
  duplicate_columns?: DuplicateColumnFinding[]
  /**
   * Design WEAKNESSES — the design is valid but weak: entities that never link
   * to each other, columns left unmapped. Separate from `validation_issues`
   * because the force differs: a defect must be fixed, a weakness is the human's
   * call ("fix it" vs "continue anyway"). Needs no source, so unlike
   * `validation_issues` this IS populated on a brand-new design — which is the
   * whole point: the wizard mints its dataset inside the first materialize, and
   * until 2026-07-24 that call returned nothing at all, so a published dataset
   * (ZEM) had its two entities disconnected without a word to the user.
   */
  advisories?: string[]
}

/** Result of the human-gated substrate ingest. */
export interface IngestResult {
  dataset_id: string
  graph_iri: string
  graph_kind: string
  triple_count: number
  dataset: DatasetMeta
}

/** Result of persisting a dataset's design-time source CSVs (Task E). */
export interface AttachSourceResult {
  dataset_id: string
  source_files: string[]
  dataset: DatasetMeta
}

/**
 * Persist the CSVs a dataset was designed from (Task E). Called after a
 * materialize so the design-stage dataset carries its source server-side and
 * can later be ingested from the catalog with no CSV re-attach.
 */
export async function attachSource(
  datasetId: string,
  files: File[],
  stagingId?: string | null,
): Promise<AttachSourceResult> {
  const form = new FormData()
  appendSources(form, files, stagingId)
  const res = await apiFetch(`/api/datasets/${encodeURIComponent(datasetId)}/source`, {
    method: 'POST',
    headers: authHeaders(),
    body: form,
  })
  if (!res.ok) await throwApiError(res, 'attach source')
  return (await res.json()) as AttachSourceResult
}

/** Result of creating a document dataset from an uploaded JATS/Word file. */
export interface CreateDocumentResult {
  dataset_id: string
  source_files: string[]
  dataset: DatasetMeta
}

/**
 * Create a DOCUMENT dataset from one or MORE uploaded JATS (.xml) / Word (.docx) /
 * PDF (.pdf) files — no schema design (unlike CSV/JSON). The server persists the
 * source(s) (a .docx is converted to JATS by pandoc, a .pdf by the Docling sidecar at
 * ingest; source_kind=xml) and auto-attaches the document recall tools (search_text /
 * quote_with_citation / fetch_passage). Multiple documents land in ONE dataset. The
 * new dataset lands in the catalog at the design stage; ingest + promote are the
 * usual human gates.
 */
export async function createDocumentDataset(
  name: string,
  files: File[],
): Promise<CreateDocumentResult> {
  const form = new FormData()
  form.append('name', name)
  for (const file of files) form.append('files', file)
  const res = await apiFetch('/api/documents', { method: 'POST', headers: authHeaders(), body: form })
  if (!res.ok) await throwApiError(res, 'create document')
  return (await res.json()) as CreateDocumentResult
}

/**
 * RML design validation failed (the server returned a 422 whose body carries a
 * structured `issues` list): a referenced column is absent from the CSV, or a
 * function execution has a wrong/missing parameter. Carries the per-issue
 * messages so the UI can render a readable bulleted list instead of a raw string.
 */
export class IngestValidationError extends Error {
  issues: string[]
  constructor(issues: string[]) {
    super(issues.join('; '))
    this.name = 'IngestValidationError'
    this.issues = issues
  }
}

/**
 * Pull the `issues` array out of a design-validation 422 body
 * (`{detail: {error, issues: [...]}}`). Returns the string[] when present (and
 * non-empty), else null — so a plain error body falls back to the raw message.
 */
function parseIngestIssues(body: string): string[] | null {
  try {
    const parsed = JSON.parse(body) as { detail?: { issues?: unknown } }
    const issues = parsed?.detail?.issues
    if (Array.isArray(issues) && issues.length > 0) {
      return issues.map((i) => String(i))
    }
  } catch {
    /* not JSON — fall through to the raw-message path */
  }
  return null
}

/** A progress frame streamed while a (background) ingest runs. */
export interface IngestProgress {
  /** "materialize" | "materialized" | "upload" (+ future phases). */
  phase: string
  /** Rows loaded so far / total (present during the "upload" phase). */
  done?: number
  total?: number
  message?: string
}

/** The terminal `cancelled` outcome of an ingest job — callers branch on this
 *  to show "キャンセルしました" instead of an error. */
export class IngestCancelledError extends Error {
  constructor() {
    super('cancelled')
    this.name = 'IngestCancelledError'
  }
}

/** A saved ingest job turned out to belong to a DIFFERENT dataset — the api
 *  restarted and its job-N counter re-minted the id. The saved job is stale;
 *  callers clear it and reset silently. */
export class StaleIngestJobError extends Error {
  constructor() {
    super('stale job')
    this.name = 'StaleIngestJobError'
  }
}

/**
 * Live handle on a (background) ingest job. Unlike the old promise-only
 * wrapper, the job id is exposed so callers can persist it (reload recovery via
 * {@link resumeIngestJob}) and request a server-side cancel.
 */
export interface IngestJobHandle {
  jobId: string
  /** Settles with the ingest result on `done`; rejects with
   *  {@link IngestCancelledError} on the terminal `cancelled` event,
   *  {@link StaleIngestJobError} on a dataset mismatch, `Error` otherwise. */
  result: Promise<IngestResult>
  /** Ask the server to stop the job (its stream then ends with `cancelled`,
   *  which settles `result`). The staged partial graph is reclaimed server-side. */
  cancel: () => Promise<void>
  /** Release the EventSource only — the server-side job keeps running. */
  close: () => void
}

/**
 * Human gate (Phase 5 #15): run a dataset's approved RML through the Morph-KGC
 * substrate and load the result into an isolated staged graph. Pass the source
 * CSVs to upload them (they are also persisted as the dataset's source); pass
 * none to reuse the dataset's persisted design-time source (Task E — the
 * catalog ingests a design-stage dataset with no re-attach).
 *
 * The heavy work (Morph-KGC materialize → chunked streaming load) runs as a
 * background job (ADR scalable-declarative-ingestion.md): the POST returns
 * 202 + job_id and this attaches to the job's SSE stream, forwarding progress
 * frames to `onProgress`. Persist `handle.jobId` (see ingestJob.ts) so a reload
 * can re-attach with {@link resumeIngestJob}.
 */
export async function startIngestJob(
  datasetId: string,
  files: File[] = [],
  onProgress?: (p: IngestProgress) => void,
  onPulse?: () => void,
): Promise<IngestJobHandle> {
  // No files → send no body (the server falls back to the persisted source). With
  // files → multipart upload (also persisted). An empty multipart body is avoided
  // so the no-attach path matches a bare POST.
  let body: FormData | undefined
  if (files.length > 0) {
    body = new FormData()
    for (const file of files) {
      body.append('files', file)
    }
  }
  const res = await apiFetch(`/api/datasets/${encodeURIComponent(datasetId)}/ingest`, {
    method: 'POST',
    headers: authHeaders(),
    body,
  })
  if (!res.ok) {
    const detail = await res.text().catch(() => '')
    // A design-validation 422 carries {detail: {error, issues: [...]}} — surface the
    // structured issues so the UI renders a readable bulleted list, not a raw string.
    const issues = parseIngestIssues(detail)
    if (issues) throw new IngestValidationError(issues)
    throw new ApiError('ingest', res.status, detail)
  }
  const { job_id } = (await res.json()) as { job_id: string }
  return attachIngestJob(job_id, datasetId, onProgress, onPulse)
}

/**
 * Re-attach to a saved ingest job after a reload — no new POST. The server
 * JobManager replays started/running/done(/error/cancelled), so a job that
 * finished while the UI was gone is recovered, and a still-running one keeps
 * streaming. `datasetId` guards against a stale id (api restart re-mints job-N):
 * a frame or result for a different dataset rejects with StaleIngestJobError.
 */
export function resumeIngestJob(
  jobId: string,
  datasetId: string,
  onProgress?: (p: IngestProgress) => void,
  onPulse?: () => void,
): IngestJobHandle {
  return attachIngestJob(jobId, datasetId, onProgress, onPulse)
}

function attachIngestJob(
  jobId: string,
  datasetId: string,
  onProgress?: (p: IngestProgress) => void,
  onPulse?: () => void,
): IngestJobHandle {
  // The executor runs synchronously, so `settle` is assigned before use.
  let settle!: { resolve: (r: IngestResult) => void; reject: (e: Error) => void }
  const result = new Promise<IngestResult>((resolve, reject) => {
    settle = { resolve, reject }
  })
  const staleGuard = (frameDatasetId: unknown): boolean => {
    if (typeof frameDatasetId === 'string' && frameDatasetId !== datasetId) {
      handle.close()
      settle.reject(new StaleIngestJobError())
      return true
    }
    return false
  }
  const handle = subscribeJob<IngestResult>(jobId, {
    onPulse,
    onRunning: (data) => {
      if (staleGuard(data.dataset_id)) return
      onProgress?.(data as unknown as IngestProgress)
    },
    onDone: (r) => {
      if (staleGuard(r.dataset_id)) return
      settle.resolve(r)
    },
    onError: (m) => settle.reject(new Error(m)),
    onCancelled: () => settle.reject(new IngestCancelledError()),
  })
  return { jobId, result, cancel: handle.cancel, close: handle.close }
}

/** ☑ で拾った手がかり（S4「他のデータとつながる手がかり」）: どの列を材料に
 *  他データとつなげてよいか（F15）。 */
export interface MaterializeHandle {
  source: string
  column: string
  /** 出どころ。`fit` = 人が当てはめ提案の「値でもつなぐ」で付けた ☑（`term` を伴う）。
   *  `tick` = 人が直接付けた ☑。省略は `tick`（旧形式）。機械は書かない。 */
  via?: 'tick' | 'fit'
  /** `via: "fit"` のとき、当てはめ先の語の IRI。 */
  term?: string
}

/**
 * Split a proposal Markdown into the 4 artifacts and run the trap validator.
 * Synchronous on the server (no LLM); returns artifact contents + trap report.
 *
 * `datasetId` (the redesign path) re-materializes that EXISTING dataset in place
 * — same id / graphs / lifecycle / source preserved — instead of minting a new
 * one. Omit it for the normal new-design flow.
 *
 * `handles` carries the S4 ☑ ticks so the server can remember them past this
 * round (F15) and, on publish, use them to auto-link this dataset to others
 * that ticked the same kind of column. Omit on a redesign to keep the
 * dataset's existing ticks (the server carries them forward when absent).
 */
/** What the wizard settled BEFORE the design — the same two lists
 *  `/api/propose/continue` built it from (ADR meaning-before-identity). */
export interface SettledBeforeDesign {
  columnMeanings: ColumnMeaning[]
  columnDecisions: PreDesignColumnDecision[]
}

/** The JSON body of `POST /api/materialize`.
 *
 *  `settled` rides ONLY the call that mints the dataset (no `datasetId`): the
 *  server files it in the new dataset's own stores in the same step. On an
 *  existing dataset it is left out on purpose — the stores are the truth there
 *  and change only through the meaning screen's own save, so a re-save can
 *  never write what that screen was left without saving. */
export function materializeRequestBody(
  proposalMd: string,
  datasetName: string,
  datasetId?: string,
  stagingId?: string | null,
  handles?: MaterializeHandle[],
  settled?: SettledBeforeDesign,
  upper?: UpperItem[],
): Record<string, unknown> {
  const body: Record<string, unknown> = {
    proposal_md: proposalMd,
    dataset_name: datasetName,
  }
  if (datasetId) body.dataset_id = datasetId
  // The staged (not yet attached) source, so the save-time checks — column
  // existence with did-you-mean, dialect re-pin, numeric typing — run against
  // real data on a brand-new design instead of being skipped until attach.
  if (stagingId) body.staging_id = stagingId
  if (handles) body.handles = handles
  // 当てはめ（⑤の「一種にする」）。省略 = サーバが既存の upper.json を保つ。送れば置換。
  if (upper) body.upper = upper
  if (settled && !datasetId) {
    if (settled.columnMeanings.length > 0) body.column_meanings = settled.columnMeanings
    if (settled.columnDecisions.length > 0) body.column_decisions = settled.columnDecisions
  }
  return body
}

export async function materializeSchema(
  proposalMd: string,
  datasetName = 'dataset',
  datasetId?: string,
  stagingId?: string | null,
  handles?: MaterializeHandle[],
  settled?: SettledBeforeDesign,
  upper?: UpperItem[],
): Promise<MaterializeResult> {
  const body = materializeRequestBody(
    proposalMd,
    datasetName,
    datasetId,
    stagingId,
    handles,
    settled,
    upper,
  )
  const res = await apiFetch('/api/materialize', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...authHeaders() },
    body: JSON.stringify(body),
  })
  if (!res.ok) await throwApiError(res, 'materialize')
  return (await res.json()) as MaterializeResult
}

/** 見直し（redesign）でウィザードを開いたとき、その回で ☑ を打ち直させる前に、
 *  既に取り込み済みの ☑ handles を読み戻すための入口（F15・§1.1 の
 *  `GET /api/datasets/{dataset_id}/handles`）。読み取り専用（トークン不要）。 */
export async function fetchDatasetHandles(datasetId: string): Promise<MaterializeHandle[]> {
  const res = await apiFetch(`/api/datasets/${encodeURIComponent(datasetId)}/handles`, {
    headers: authHeaders(),
  })
  if (!res.ok) await throwApiError(res, 'handles')
  return ((await res.json()) as { handles?: MaterializeHandle[] }).handles ?? []
}

/** ③の ☑ を置き換えで保存する（設計後の意味の見直し）。送れば置換。 */
export async function saveDatasetHandles(
  datasetId: string,
  handles: MaterializeHandle[],
): Promise<MaterializeHandle[]> {
  const res = await apiFetch(`/api/datasets/${encodeURIComponent(datasetId)}/handles`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json', ...authHeaders() },
    body: JSON.stringify({ handles }),
  })
  if (!res.ok) await throwApiError(res, 'save handles')
  return ((await res.json()) as { handles?: MaterializeHandle[] }).handles ?? handles
}

/** 当てはめ 1 本（`upper.json` の項目）。⑤で種類を既にある語の一種にする、など。
 *  線を書くのは公開のときだけ（人が受けたものだけ・機械は書かない）。
 *  `applied_at` / `skipped` はサーバが書く（送っても信じない）。 */
export type UpperRelation = 'subClassOf' | 'equivalentClass' | 'subPropertyOf' | 'equivalentProperty'

export interface UpperItem {
  /** 種類・項目の IRI（このデータセットの ontology に居るもの）。 */
  subject: string
  /** 当てはめ先の語の IRI。 */
  term: string
  relation: UpperRelation
  /** 公開で線にした時刻。空 = まだ書いていない（公開で 1 回だけ消費する）。 */
  applied_at?: string | null
  skipped?: string
}

/** 当てはめを 1 本外す（`PUT /upper` の `remove: true`）。未消費の同じ線だけが消え、消費済み（もう
 *  公開で線になったもの）と、ほかの項目は残る。会話で受けた当てはめを、③の表から外すのに使う。 */
export async function removeDatasetUpper(
  datasetId: string,
  items: readonly Pick<UpperItem, 'subject' | 'term' | 'relation'>[],
): Promise<UpperItem[]> {
  const res = await apiFetch(`/api/datasets/${encodeURIComponent(datasetId)}/upper`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json', ...authHeaders() },
    body: JSON.stringify({ upper: items.map((i) => ({ ...i, remove: true })) }),
  })
  if (!res.ok) await throwApiError(res, 'remove upper')
  return ((await res.json()) as { upper?: UpperItem[] }).upper ?? []
}

/** 公開（promote／publish-names）が線と問いを書いた結果（応答の `upper_questions`）。
 *  書けなかった線の理由・検査で落ちた問い・警告を、画面が言うための材料。 */
export interface UpperQuestionsReport {
  upper?: {
    applied?: number
    skipped?: { subject: string; term: string; reason: string }[]
  }
  questions?: {
    written?: string[]
    lint_errors?: { id: string; errors?: string[] }[]
  }
  warnings?: string[]
}

/** 当てはめの一覧を読み戻す（見直しの開始時）。読み取り専用。 */
export async function fetchDatasetUpper(datasetId: string): Promise<UpperItem[]> {
  const res = await apiFetch(`/api/datasets/${encodeURIComponent(datasetId)}/upper`, {
    headers: authHeaders(),
  })
  if (!res.ok) await throwApiError(res, 'upper')
  return ((await res.json()) as { upper?: UpperItem[] }).upper ?? []
}

/** ⑥の「自分の問い」1 件（`questions.json` の項目）。閉じた選択だけで組む。
 *  `count` は種類（kind_iri）が要り、`range` / `top` は項目（property_iri）が要る。
 *  `lint_error` はサーバが書く（再設計で選択が通らなくなった問い）。 */
export type QuestionOp = 'count' | 'range' | 'top'

export interface QuestionDraft {
  id: string
  title: string
  op: QuestionOp
  kind_iri?: string
  property_iri?: string
  lint_error?: string
}

export async function fetchDatasetQuestions(datasetId: string): Promise<QuestionDraft[]> {
  const res = await apiFetch(`/api/datasets/${encodeURIComponent(datasetId)}/questions`, {
    headers: authHeaders(),
  })
  if (!res.ok) await throwApiError(res, 'questions')
  return ((await res.json()) as { questions?: QuestionDraft[] }).questions ?? []
}

/** 問いの下書きを置き換える（送れば置換）。公開までは宣言ツールに何も書かない。 */
export async function saveDatasetQuestions(
  datasetId: string,
  questions: QuestionDraft[],
): Promise<QuestionDraft[]> {
  const res = await apiFetch(`/api/datasets/${encodeURIComponent(datasetId)}/questions`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json', ...authHeaders() },
    body: JSON.stringify({ questions }),
  })
  if (!res.ok) await throwApiError(res, 'save questions')
  return ((await res.json()) as { questions?: QuestionDraft[] }).questions ?? questions
}

/** 問いの選択（閉じた選択。自由記述の SPARQL は無い）。 */
export interface QuestionSelection {
  op: QuestionOp
  kind_iri?: string
  property_iri?: string
}

/** 問いを下書きの graph で 1 回走らせる（/trial-queries と同じ読み先）。答えは
 *  {@link TrialQueries} と同じ形で、問いに当たる 1 つだけが入る。 */
export async function runTrialQuestion(
  datasetId: string,
  selection: QuestionSelection,
): Promise<TrialQueries> {
  const res = await apiFetch(`/api/datasets/${encodeURIComponent(datasetId)}/trial-queries/run`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...authHeaders() },
    body: JSON.stringify(selection),
  })
  if (!res.ok) await throwApiError(res, 'trial question')
  return (await res.json()) as TrialQueries
}

/** Per-class entity counts of a dataset's draft graph + per-file source data
 *  rows — the kantan tier's correspondence card (ADR kantan-mode-two-tier-ux.md
 *  K12). `classes` is empty when nothing is ingested yet or the store is
 *  unreachable; callers then hide the card. No triple counts by design. */
export interface DraftStats {
  dataset_id: string
  classes: { iri: string; curie?: string; n: number }[]
  source_rows: Record<string, number>
  /** False when nothing has been taken in yet, so there is nothing to count —
   *  as opposed to a count that was attempted and failed. Saying the latter for
   *  both read as an error on a screen where nothing was wrong. */
  counted?: boolean
}

export async function fetchDraftStats(datasetId: string): Promise<DraftStats> {
  const res = await apiFetch(`/api/datasets/${encodeURIComponent(datasetId)}/draft-stats`, {
    headers: authHeaders(),
  })
  if (!res.ok) await throwApiError(res, 'draft stats')
  return (await res.json()) as DraftStats
}

/** The design a dataset is CURRENTLY stored with (the server's own copy).
 *
 *  The kantan tier keeps a copy of the design in its snapshot, and the detail
 *  tier writes its own to the same dataset — so a round trip through the detail
 *  tier could leave the two disagreeing, with the wizard then refining and
 *  saving the older one over the newer (DETAIL-GAP-05). The server's copy
 *  settles it. Empty string when the dataset has no stored design. */
export async function fetchDatasetProposal(datasetId: string): Promise<string> {
  const res = await apiFetch(`/api/datasets/${encodeURIComponent(datasetId)}/proposal`, {
    headers: authHeaders(),
  })
  if (!res.ok) await throwApiError(res, 'proposal')
  return ((await res.json()) as { proposal_md?: string }).proposal_md ?? ''
}

/** Where a column that is NOT in the file's header came from. The dialect layer
 *  broadcasts an instrument file's preamble onto every row as extra columns, and
 *  when a preamble line carries no key of its own it has to invent the NAME
 *  (`preamble_1`). Showing that invented name as 「元の列名」 asks the reader
 *  about a word that appears nowhere in their file (live 2026-08-20). */
export interface ColumnOrigin {
  source: string
  /** 1-based line in that file. */
  line: number
  /** The raw preamble text this column was read from. */
  text: string
  /** Did the FILE give this column its name, or did the reader invent it? */
  named: boolean
}

export interface SourceSamples {
  /** Per persisted source, preserving duplicate column names across files. */
  sources: Record<string, Record<string, string[]>>
  /** Up to 3 real values per column. */
  columns: Record<string, string[]>
  /** Only the columns the reader synthesized — a header column is absent. */
  origins: Record<string, ColumnOrigin>
}

/** Up to 3 real values per column, read from the dataset's OWN persisted source,
 *  plus the origin of any column the reader synthesized from a preamble.
 *  What the column-meaning screen shows as evidence when this browser never
 *  parsed the file itself — a review reopened from the catalog, a resume after a
 *  reload, or any .xlsx (KZ-B-25). */
export async function fetchSourceSamples(datasetId: string): Promise<SourceSamples> {
  const res = await apiFetch(`/api/datasets/${encodeURIComponent(datasetId)}/source-samples`, {
    headers: authHeaders(),
  })
  if (!res.ok) await throwApiError(res, 'source samples')
  const body = (await res.json()) as {
    sources?: Record<string, Record<string, string[]>>
    columns?: Record<string, string[]>
    origins?: Record<string, ColumnOrigin>
  }
  return {
    sources: body.sources ?? {},
    columns: body.columns ?? {},
    origins: body.origins ?? {},
  }
}

/** One human correction to what a column MEANS or the unit it is in (K8). */
export interface DisplayMetaEdit {
  predicate: string
  map?: string
  source?: string
  column?: string
  label?: string
  unit?: string
}

/** Save meanings/units the human typed — deterministic, no AI, no re-ingest.
 *  Returns the rows the server actually changed. */
export async function saveDisplayMeta(
  datasetId: string,
  edits: DisplayMetaEdit[],
): Promise<string[]> {
  const res = await apiFetch(`/api/datasets/${encodeURIComponent(datasetId)}/display-meta`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...authHeaders() },
    body: JSON.stringify({ edits }),
  })
  if (!res.ok) await throwApiError(res, 'display meta')
  return ((await res.json()) as { changed?: string[] }).changed ?? []
}

/** Read what the columns of THIS dataset were settled to mean. */
export async function fetchColumnMeanings(datasetId: string): Promise<ColumnMeaning[]> {
  const res = await apiFetch(`/api/datasets/${encodeURIComponent(datasetId)}/column-meanings`, {
    headers: authHeaders(),
  })
  if (!res.ok) await throwApiError(res, 'column meanings')
  return ((await res.json()) as { meanings?: ColumnMeaning[] }).meanings ?? []
}

/** Save what the columns MEAN, keyed by `(source, column)` — deterministic, no
 *  AI, no re-ingest (ADR meaning-before-identity). The store holds the meaning
 *  whether or not the current design maps that column; the projection onto §9
 *  happens server-side. Returns the rows the server actually changed. */
export async function saveColumnMeanings(
  datasetId: string,
  meanings: ColumnMeaning[],
): Promise<string[]> {
  const res = await apiFetch(`/api/datasets/${encodeURIComponent(datasetId)}/column-meanings`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...authHeaders() },
    body: JSON.stringify({ meanings }),
  })
  if (!res.ok) await throwApiError(res, 'column meanings')
  return ((await res.json()) as { changed?: string[] }).changed ?? []
}

export type ColumnDecisionAction = 'include' | 'exclude' | 'own'

/** A human decision about one source column: whether it is mapped at all
 *  (`include` / `exclude`), or — when several kinds record it — which one KEEPS
 *  it (`own`, ADR column-ownership-and-growth G1). `map` names the owner for
 *  both `include` and `own`. */
export interface ColumnDecision {
  source: string
  column: string
  action: ColumnDecisionAction
  map?: string
  label?: string
  unit?: string
}

export interface ColumnDecisionResult {
  changed: string[]
  proposal_md: string
  requires_reingest: boolean
}

export async function fetchColumnDecisions(datasetId: string): Promise<ColumnDecision[]> {
  const res = await apiFetch(`/api/datasets/${encodeURIComponent(datasetId)}/column-decisions`, {
    headers: authHeaders(),
  })
  if (!res.ok) await throwApiError(res, 'column decisions')
  return ((await res.json()) as { decisions?: ColumnDecision[] }).decisions ?? []
}

/** One physical source column — how every per-column store names it. */
export interface ColumnRef {
  source: string
  column: string
}

/** Save all unresolved-column choices. Includes and owner verdicts change the
 * mapping deterministically; exclusions only record the human's decision. No LLM
 * is called. `stagingId` is the design-time source for a dataset whose own
 * source is not attached yet — the wizard settles a duplicated column at S5,
 * one step before the chain persists the files. `withdrawnExclusions` are the
 * columns whose stored 「取り込まない」 the person took back: they return to
 * "not decided" (nothing is included by this). */
export async function saveColumnDecisions(
  datasetId: string,
  decisions: ColumnDecision[],
  stagingId?: string | null,
  withdrawnExclusions: ColumnRef[] = [],
): Promise<ColumnDecisionResult> {
  const body: Record<string, unknown> = { decisions }
  if (stagingId) body.staging_id = stagingId
  if (withdrawnExclusions.length > 0) body.withdrawn_exclusions = withdrawnExclusions
  const res = await apiFetch(`/api/datasets/${encodeURIComponent(datasetId)}/column-decisions`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...authHeaders() },
    body: JSON.stringify(body),
  })
  if (!res.ok) await throwApiError(res, 'column decisions')
  return (await res.json()) as ColumnDecisionResult
}

/** One context literal of the trial "top" entity ("試料名: BiTe-04"). */
export interface TrialDetail {
  predicate_iri: string
  value: string
  label?: string
  unit?: string
}

/** The kantan tier's S7 ためす data (ADR K9): deterministic read-only queries
 *  over the draft graph — per-kind counts, the busiest numeric field's range,
 *  the entity holding its maximum (its IRI is the citation), or real entity
 *  IRIs (`samples`) when nothing is numeric. `available: false` = not ingested
 *  or the store did not answer — the UI offers a retry but the screen stays
 *  passable (S7 is enrichment; the human gates are S4/S6/S8). Labels/units come
 *  from the reviewed Mapping IR + model.yaml projection, never from an AI. */
export interface TrialQueries {
  dataset_id: string
  available: boolean
  /** Which data answered: the staged draft, or the version already published
   *  ('retracted' while that version is withdrawn from the public corpus).
   *  Null when nothing was read; absent on an older server. */
  read_from?: 'draft' | 'published' | 'retracted' | null
  classes: { iri: string; label?: string; n: number }[]
  count_sparql: string | null
  /** Plain entity count — only set when the draft declares no classes at all
   *  (a legal shape), so the first question never comes back empty-handed. */
  entities: { n: number; sparql: string } | null
  range: {
    predicate_iri: string
    label?: string
    unit?: string
    n: number
    min: string
    max: string
    sparql: string
  } | null
  top: {
    predicate_iri: string
    label?: string
    unit?: string
    value: string
    subject_iri: string
    subject_details: TrialDetail[]
    sparql: string
  } | null
  samples: {
    class_iri: string | null
    label?: string
    iris: string[]
    sparql: string
  } | null
}

export async function fetchTrialQueries(datasetId: string): Promise<TrialQueries> {
  const res = await apiFetch(`/api/datasets/${encodeURIComponent(datasetId)}/trial-queries`, {
    headers: authHeaders(),
  })
  if (!res.ok) await throwApiError(res, 'trial queries')
  return (await res.json()) as TrialQueries
}

/** One published term whose name the stored design now says differently. */
export interface PublishedNameChange {
  iri: string
  kind: 'property' | 'class'
  /** The name on the published side (what a page opened from a published ID shows). */
  published: string
  /** The name the stored design carries now. */
  design: string
}

/** Published names vs. the stored design's names — kantan ためす, in a review.
 *
 *  Saving a meaning rewrites the stored design only; the published names change
 *  at a publish. A meaning-only edit makes no draft, so that publish never
 *  comes — this is what is still waiting, and `publishDatasetNames` sends it. */
export interface PublishedNames {
  dataset_id: string
  /** False when there is nothing to compare: no published version, a pending
   *  draft (its own publish carries the names), or the store could not be read. */
  available: boolean
  changes: PublishedNameChange[]
}

export async function fetchPublishedNames(datasetId: string): Promise<PublishedNames> {
  const res = await apiFetch(`/api/datasets/${encodeURIComponent(datasetId)}/published-names`, {
    headers: authHeaders(),
  })
  if (!res.ok) await throwApiError(res, 'published names')
  return (await res.json()) as PublishedNames
}

/** Publish the names only — no re-ingest. Rewrites the names of terms that are
 *  already published to what the stored design says; nothing else moves. */
export async function publishDatasetNames(
  datasetId: string,
): Promise<{
  updated: number
  changes: PublishedNameChange[]
  upper_questions?: UpperQuestionsReport
}> {
  const res = await apiFetch(`/api/datasets/${encodeURIComponent(datasetId)}/publish-names`, {
    method: 'POST',
    headers: authHeaders(),
  })
  if (!res.ok) await throwApiError(res, 'publish names')
  return (await res.json()) as {
    updated: number
    changes: PublishedNameChange[]
    upper_questions?: UpperQuestionsReport
  }
}

/** Everything needed to re-open「データの数えかた」on an already-saved design. */
export interface RecountMaterials {
  dataset_id: string
  skeleton: MappingSkeleton
  /** Server-side copy of the persisted source (ADR source-staging.md), so the
   *  gate can re-check its evidence without the browser holding the files. */
  staging_id: string
  sources: { name: string; size: number }[]
  expires_at: string
}

/** Re-open the counting gate on a dataset whose design is already saved.
 *
 *  A catalog review starts at S6 and drops the browser's copy of the source, so
 *  the wizard has neither the skeleton nor a readable source when someone asks
 *  to go back to the counting. The server holds both; this fetches them. */
export async function recountDataset(datasetId: string): Promise<RecountMaterials> {
  const res = await apiFetch(`/api/datasets/${encodeURIComponent(datasetId)}/recount`, {
    method: 'POST',
    headers: authHeaders(),
  })
  if (!res.ok) await throwApiError(res, 'recount')
  return (await res.json()) as RecountMaterials
}

/** One map whose subject template changed — an address that moves. */
export interface IdMoveEntry {
  name: string
  old_name: string
  source: string
  /** 利用者が置いたファイル名。無ければ保存名（`source`）を出す。 */
  source_label?: string
  old_template: string
  new_template: string
}

/** One map whose OLD ids cannot be forwarded, and why. */
export interface IdMoveBlocked {
  name: string
  source: string
  /** 利用者が置いたファイル名。無ければ保存名（`source`）を出す。 */
  source_label?: string
  /** `no_matching_map` (the kind is gone) | `missing_columns` (the old key's
   *  columns are not in the current file). */
  reason: string
  missing_columns: string[]
}

/** What the pending re-ingest does to a dataset's PUBLISHED ids
 *  (ADR id-move-after-publish.md).
 *
 *  `changes_ids: false` covers everything that leaves addresses alone: a first
 *  publication, a meanings-only edit, a dataset that was never published. */
export interface IdMove {
  dataset_id: string
  changes_ids: boolean
  fully_movable?: boolean
  /** Forwarding rows actually written (old id → new id), measured, not planned. */
  forwarded?: number
  moved?: IdMoveEntry[]
  unchanged?: string[]
  blocked?: IdMoveBlocked[]
  /** The ledger could not be built at all — the old ids will stop resolving.
   *  The ones lost this way are the entries of `moved` (the plan could forward
   *  them), NOT of `blocked`, which may well be empty. */
  ledger_error?: boolean
}

/** Read before publishing an update: which already-cited ids move, and whether
 *  every one of them can be forwarded (K10 — the consequence is shown first). */
export async function fetchIdMove(datasetId: string): Promise<IdMove> {
  const res = await apiFetch(`/api/datasets/${encodeURIComponent(datasetId)}/id-move`, {
    headers: authHeaders(),
  })
  if (!res.ok) await throwApiError(res, 'id move')
  return (await res.json()) as IdMove
}

/** A dataset's stored design (propose/refine Markdown) for the redesign flow. */
export interface DatasetProposal {
  dataset_id: string
  dataset_name: string
  proposal_md: string
  has_proposal: boolean
}

/**
 * Fetch a dataset's stored design so the workbench can reopen it for a redesign
 * (refine/edit → re-materialize the same dataset). `has_proposal` is false for
 * datasets materialized before the design was persisted (the UI then steers the
 * user to recreate instead of reopen).
 */
export async function fetchProposal(datasetId: string): Promise<DatasetProposal> {
  const res = await apiFetch(`/api/datasets/${encodeURIComponent(datasetId)}/proposal`, {
    headers: authHeaders(),
  })
  if (!res.ok) await throwApiError(res, 'load design')
  return (await res.json()) as DatasetProposal
}

/**
 * Advisory design validation against the dataset's PERSISTED source (read-only).
 * Called after {@link attachSource} lands so a brand-new design gets the same
 * pre-ingest advice a redesign already gets at materialize (a fresh design has no
 * persisted source at materialize time, so its inline `validation_issues` is empty).
 * Never throws on a bad design — it returns the issue list; only a missing dataset
 * or transport error rejects.
 */
export interface DesignCheck {
  /** Defects: the design will not do what it says (bad column, wrong params). */
  issues: string[]
  /** Weaknesses: valid but poorly connected / incomplete. Human's judgement. */
  advisories: string[]
}

export async function validateDesign(datasetId: string): Promise<DesignCheck> {
  const res = await apiFetch(
    `/api/datasets/${encodeURIComponent(datasetId)}/validate-design`,
    { headers: authHeaders() },
  )
  if (!res.ok) await throwApiError(res, 'validate design')
  const data = (await res.json()) as { validation_issues?: string[]; advisories?: string[] }
  return { issues: data.validation_issues ?? [], advisories: data.advisories ?? [] }
}

/** Live handle on a subscribed job: `close()` releases the stream (the
 *  server-side job keeps running); `cancel()` asks the server to stop the job
 *  (the stream then ends with the terminal `cancelled` event). */
export interface JobHandle {
  jobId: string
  close: () => void
  cancel: () => Promise<void>
}

// Shared SSE subscription for background jobs (propose/refine/ingest/discover).
// Returns a JobHandle whose close() releases the stream. Exported so other
// api modules (crosswalkApi) reuse the reconnect handling below rather than
// growing a second, subtly different EventSource client.
export function subscribeJob<T>(
  jobId: string,
  handlers: {
    onStatus?: (m: string) => void
    onDone: (r: T) => void
    onError: (m: string) => void
    /** Fired on EVERY server-sent event (incl. heartbeats) — liveness signal. */
    onPulse?: () => void
    /** Terminal `cancelled` event; absent → falls back to onError('cancelled'). */
    onCancelled?: () => void
    /** The FULL parsed `running` frame — ingest progress carries structured
     *  fields (phase/done/total) that the message-only onStatus would drop. */
    onRunning?: (data: Record<string, unknown>) => void
  },
): JobHandle {
  // `EventSource` はヘッダを足せず、鍵の要る口（P0 Step 4c）に使えない。同じ動き（途中で切れたら
  // 繋ぎ直し・サーバが毎回最初から再生）の `fetch` のストリームで読む（`sseStream.ts`）。
  let finished = false
  const conn: SseConnection = openSse(`/api/jobs/${jobId}/stream`, {
    onEvent: (name, raw) => {
      if (finished) return
      switch (name) {
        case 'started':
          handlers.onPulse?.()
          handlers.onStatus?.('started')
          break
        case 'running': {
          handlers.onPulse?.()
          const data = JSON.parse(raw)
          handlers.onRunning?.(data)
          handlers.onStatus?.(data.message ?? 'running')
          break
        }
        // Keep-alive sent every ~15s while the job is idle (a minutes-long LLM call):
        // no state change — just proof the server and the stream are alive.
        case 'heartbeat':
          handlers.onPulse?.()
          break
        case 'done': {
          handlers.onPulse?.()
          const data = JSON.parse(raw)
          handlers.onDone(data.result as T)
          close()
          break
        }
        // Terminal user-requested cancel: the server stopped the job; the stream ends.
        case 'cancelled':
          handlers.onPulse?.()
          if (handlers.onCancelled) handlers.onCancelled()
          else handlers.onError('cancelled')
          close()
          break
        case 'error':
          // A server-sent `error` event: the job genuinely failed. Fatal.
          if (raw) {
            handlers.onPulse?.()
            handlers.onError(JSON.parse(raw).message ?? 'unknown error')
            close()
          }
          break
        default:
          break
      }
    },
    // A *transient* drop (common on long-lived SSE through a dev proxy during a
    // multi-minute LLM call): the stream reconnects by itself. The server's JobManager
    // replays started/running/done on reconnect, so the in-flight job (and its
    // result) is recovered without losing progress or clearing the saved job.
    // A permanent loss (the server answers non-200, e.g. 401/404) is `onFatal`.
    onFatal: () => {
      if (finished) return
      handlers.onError('connection lost')
      close()
    },
  })
  function close() {
    finished = true
    conn.close()
  }

  return { jobId, close, cancel: () => cancelJob(jobId) }
}

// ---------------------------------------------------------------------------
// Design-time source staging (ADR source-staging.md)
// ---------------------------------------------------------------------------

export interface StagedSources {
  stagingId: string
  /** Canonical (slugged) source names — the ones the design's rml:source uses. */
  sources: string[]
  /** Worksheet origin of every derived table, for multi-sheet workbooks (K6). */
  sheets: Record<string, SheetOrigin>
  expiresAt: string
}

/**
 * Give the dropped files a server-side home right away. Every later design call
 * passes the id instead of re-uploading, and S5's attach copies from it. Throws
 * on any failure — the caller keeps its own copy of the files and the legacy
 * upload path is unchanged (an old server, a closed write gate: both just mean
 * "no staging this time").
 */
export async function stageSources(files: File[]): Promise<StagedSources> {
  const form = new FormData()
  for (const file of files) form.append('files', file)
  const res = await apiFetch('/api/staging', { method: 'POST', headers: authHeaders(), body: form })
  if (!res.ok) await throwApiError(res, 'staging')
  const body = (await res.json()) as {
    staging_id: string
    sources: string[]
    sheets?: Record<string, SheetOrigin>
    expires_at: string
  }
  return {
    stagingId: body.staging_id,
    sources: body.sources ?? [],
    sheets: body.sheets ?? {},
    expiresAt: body.expires_at,
  }
}

/** Narrow a staged record to the tables the human chose (K6 「どのシートを使いますか？」).
 *  Every later design call reads only these, and the attach persists only these. */
export async function selectStagingSources(
  stagingId: string,
  sources: string[],
): Promise<string[]> {
  const res = await apiFetch(`/api/staging/${encodeURIComponent(stagingId)}/sources`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...authHeaders() },
    body: JSON.stringify({ sources }),
  })
  if (!res.ok) await throwApiError(res, 'staging sources')
  return ((await res.json()) as { sources: string[] }).sources ?? []
}

/** Whether a remembered staging record is still there.
 *
 *  Three values on purpose: only the server SAYING the record is gone (404 /
 *  410) is proof. A network blip on reload, an api still coming up, a 5xx —
 *  those say nothing about the record, and answering "gone" to them threw away
 *  a source the server was still holding, with no way back for a browser whose
 *  own copy (IndexedDB) is unavailable (RESUME-20). */
export type StagingLiveness = 'alive' | 'gone' | 'unknown'

/** Is a remembered staging id still live? (asked on reload before trusting it) */
export async function stagingAlive(stagingId: string): Promise<StagingLiveness> {
  try {
    const res = await apiFetch(`/api/staging/${encodeURIComponent(stagingId)}`)
    if (res.ok) return 'alive'
    return res.status === 404 || res.status === 410 ? 'gone' : 'unknown'
  } catch {
    return 'unknown'
  }
}

/** Forget a staged source (a fresh start). Best-effort. */
export async function unstageSources(stagingId: string): Promise<void> {
  try {
    await apiFetch(`/api/staging/${encodeURIComponent(stagingId)}`, {
      method: 'DELETE',
      headers: authHeaders(),
    })
  } catch {
    /* best-effort */
  }
}

// ---------------------------------------------------------------------------
// 表の形（reshape, ADR source-reshape.md §4.0） — 判断表そのものが宣言
// ---------------------------------------------------------------------------

/** ひとつの綴り（表記・単位）— pivot の群のメンバー、または群に入らなかった
 *  「同じ単位とみなす」候補（`other_units`）。`rows` は全行走査の一致行数
 *  （ゲートの表示用、GET でのみ埋まる）。 */
export interface ReshapeSpelling {
  label: string
  unit: string
  rows?: number
}

/** pivot の partner（もう1組の「ラベル＋値」— x 軸のような値）。群ごとに畳んだ
 *  表記の一覧を持つ。 */
export interface ReshapeGroupPartner {
  slug: string
  label: string
  unit: string
  members: ReshapeSpelling[]
}

/** pivot の判断表の1行 = 1群。`enabled` 省略時は既定で有効（R5）。 */
export interface ReshapeGroup {
  slug: string
  label: string
  unit: string
  table: string
  enabled?: boolean
  rows?: number
  members: ReshapeSpelling[]
  /** 畳まれなかった同じ物性の別単位・別綴り。人が `members` へ移して初めて畳まれる。 */
  other_units?: ReshapeSpelling[]
  partner?: ReshapeGroupPartner
}

export interface ReshapePivotPartnerSpec {
  label: string
  unit: string
  value: string
}

/** op ごとの読み方（source-dialect.md の6フィールド）。UI は編集しない。 */
export type ReshapeOpDialect = Partial<SourceDialect>

export interface ReshapeExplodeOp {
  kind: 'explode'
  source: string
  dialect?: ReshapeOpDialect
  table: string
  arrays: string[]
  index?: string
  carry: string[]
  /** propose() が全行走査で数えた入力行数（適用前の見積もり用。R12）。 */
  source_rows?: number
}

export interface ReshapePivotOp {
  kind: 'pivot'
  source: string
  dialect?: ReshapeOpDialect
  explode?: { arrays: string[]; index?: string }
  carry: string[]
  label: string
  unit: string
  value: string
  partner?: ReshapePivotPartnerSpec
  groups: ReshapeGroup[]
  /** propose() が全行走査で数えた入力行数（適用前の見積もり用。R12）。 */
  source_rows?: number
}

export interface ReshapeFlattenLong {
  table: string
  fields: string[]
}

export interface ReshapeWideCandidate {
  key: string
  /** スキャン母集団のうち、このキーに値が入っている行数。 */
  rows: number
  /** rows / スキャン行数（0〜1）。 */
  rate: number
}

export interface ReshapeFieldCandidate {
  field: string
  rows: number
  /** unnest のみ: 要素のうち、その項目に値がある割合（0〜1）。 */
  rate?: number
}

export interface ReshapeFlattenWide {
  table: string
  keys: string[]
  fields?: string[]
  /** R23: 値が 1 件でもある全キー（非空数の降順）。古い spec には無い。 */
  candidates?: ReshapeWideCandidate[]
  /** R23: 全候補キーの値の中で非空のフィールド名（非空数の降順）。 */
  field_candidates?: ReshapeFieldCandidate[]
}

export interface ReshapeFlattenOp {
  kind: 'flatten'
  source: string
  dialect?: ReshapeOpDialect
  column: string
  carry: string[]
  long: ReshapeFlattenLong
  wide: ReshapeFlattenWide
  /** propose() が全行走査で数えた入力行数（適用前の見積もり用。R12）。 */
  source_rows?: number
}

/** JSON 配列の列を「1 要素 1 行」の細長い表にする。`fields` が人の判断（列に
 *  する要素の項目）で、外した項目は派生表の `value_json` 列に JSON のまま残る。 */
export interface ReshapeUnnestOp {
  kind: 'unnest'
  source: string
  dialect?: ReshapeOpDialect
  column: string
  table: string
  /** 順序番号の列名（1 始まり）。古い spec には無い。 */
  index?: string
  /** 要素の形。scalar=文字列など／object=オブジェクト／mixed=両方。
   *  省略時は mixed 扱い。 */
  shape?: 'scalar' | 'object' | 'mixed'
  carry: string[]
  /** 列にする要素の項目（空でもよい）。 */
  fields: string[]
  /** 値が 1 件でもある全項目（割合つき）。古い spec には無い。 */
  field_candidates?: ReshapeFieldCandidate[]
  /** propose() が全行走査で数えた入力行数（適用前の見積もり用）。 */
  source_rows?: number
}

export type ReshapeOp =
  | ReshapeExplodeOp
  | ReshapePivotOp
  | ReshapeFlattenOp
  | ReshapeUnnestOp

/** 派生表 1 枚の列メタ — `origin` が K20 の出自（例:「もとの表で prop_y = "ZT"
 *  だった行から」）。適用（apply）が書く。 */
export interface ReshapeTableColumn {
  name: string
  unit?: string
  origin?: string
}

export interface ReshapeTableMeta {
  from: string
  op: number
  columns: ReshapeTableColumn[]
}

/** 保存則の実測（R11）。kind ごとにフィールドが違うので緩く持つ。 */
export interface ReshapeOpCounts {
  source_rows?: number
  elements_in?: number
  rows_out?: number
  dropped_non_numeric?: number
  truncated_length_mismatch?: number
  /** pivot のみ: 群の slug → 一致行数（サーバは Counter をそのまま JSON にする
   *  ので、スカラではなく群ごとの内訳）。 */
  rows_matched?: Record<string, number>
  rows_unmatched?: number
  elements_matched?: number
  tables?: Record<string, number>
  entries_in?: number
  entries_empty?: number
  wide_rows_out?: number
  wide_key_collisions?: number
  /** unnest のみ: JSON 配列として読めたセル数。 */
  cells_list?: number
  /** unnest のみ: 空のセル数。 */
  cells_blank?: number
  /** unnest のみ: JSON 配列として読めなかったセル数（元の表には残る）。 */
  cells_not_list?: number
  /** unnest のみ: 空の要素の数（行にしない）。 */
  elements_empty?: number
}

/** ReshapeSpec（ADR §4.0）— `ops` の判断表だけが人の編集対象。`tables` と
 *  `counts` は適用のたびにサーバが書く。 */
export interface ReshapeSpec {
  version: number
  ops: ReshapeOp[]
  tables?: Record<string, ReshapeTableMeta>
  counts?: Record<string, ReshapeOpCounts>
}

/** detect() が返す1件の検出（R4）。`columns`/`evidence` は kind ごとに形が
 *  違う自由形（表の形画面は kind と source だけで足りる）。 */
export interface ReshapeDetection {
  kind: 'explode' | 'pivot' | 'flatten' | 'unnest'
  source: string
  columns: Record<string, unknown>
  evidence: Record<string, unknown>
}

export interface StagingReshape {
  staging_id: string
  /** ソースごとの検出（見出し・帯の「ある/ない」判定に使う）。 */
  detections: Record<string, ReshapeDetection[]>
  /** 人がすでに適用した spec（`applied` = true のとき）、なければ機械の既定提案。 */
  spec: ReshapeSpec
  applied: boolean
  tables: Record<string, ReshapeTableMeta>
  counts: Record<string, ReshapeOpCounts>
  /** R8「追加で持ち回る列」の候補: 生ソース（派生表を除く）名 → その列名一覧。
   *  carry ピッカーはこれだけを候補にする — 全ソースの和集合を使うと、別ファイル
   *  の列を選べてしまい、選ぶと黙って全行空のまま派生表に足される事故になる。 */
  sourceColumns: Record<string, string[]>
}

export interface AppliedStagingReshape {
  staging_id: string
  spec: ReshapeSpec
  applied: true
  tables: Record<string, ReshapeTableMeta>
  counts: Record<string, ReshapeOpCounts>
  /** staging の sources 全体（raw ∪ 派生、R7）— そのまま `sources` state に使える。 */
  sources: string[]
  /** {@link StagingReshape.sourceColumns} と同じ。 */
  sourceColumns: Record<string, string[]>
}

export interface ClearedStagingReshape {
  staging_id: string
  /** 消えた派生表名。 */
  removed: string[]
  sources: string[]
}

export interface DatasetReshapeLedger {
  dataset_id: string
  spec: ReshapeSpec
  /** R14 で無効化された op の理由（`reshape.op_stale: …`）。 */
  stale: string[]
  counts: Record<string, ReshapeOpCounts>
}

/** GET /api/staging/{id}/reshape — 表の形画面が開くたびに読む（R12）。 */
export async function getStagingReshape(stagingId: string): Promise<StagingReshape> {
  const res = await apiFetch(`/api/staging/${encodeURIComponent(stagingId)}/reshape`)
  if (!res.ok) await throwApiError(res, 'reshape')
  const body = (await res.json()) as StagingReshape & { source_columns?: Record<string, string[]> }
  return { ...body, sourceColumns: body.source_columns ?? {} }
}

/** POST /api/staging/{id}/reshape — 「ととのえて進む」／判断表を変えての再適用。
 *  422（`reshape.invalid_spec` / `reshape.conservation`）は {@link ApiError} として
 *  投げる。 */
export async function applyStagingReshape(
  stagingId: string,
  spec: ReshapeSpec,
): Promise<AppliedStagingReshape> {
  const res = await apiFetch(`/api/staging/${encodeURIComponent(stagingId)}/reshape`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...authHeaders() },
    body: JSON.stringify({ spec }),
  })
  if (!res.ok) await throwApiError(res, 'reshape')
  const body = (await res.json()) as AppliedStagingReshape & {
    source_columns?: Record<string, string[]>
  }
  return { ...body, sourceColumns: body.source_columns ?? {} }
}

/** DELETE /api/staging/{id}/reshape — 「このまま進む」。適用済みの派生表を
 *  取り消し、raw だけに戻す。 */
export async function clearStagingReshape(stagingId: string): Promise<ClearedStagingReshape> {
  const res = await apiFetch(`/api/staging/${encodeURIComponent(stagingId)}/reshape`, {
    method: 'DELETE',
    headers: authHeaders(),
  })
  if (!res.ok) await throwApiError(res, 'reshape')
  return (await res.json()) as ClearedStagingReshape
}

/** GET /api/datasets/{id}/reshape — 公開後の見直し台帳（R18/R19）。台帳を
 *  一度も通らなかったデータセットは 404（呼び出し側で拾う）。 */
export async function getDatasetReshape(datasetId: string): Promise<DatasetReshapeLedger> {
  const res = await apiFetch(`/api/datasets/${encodeURIComponent(datasetId)}/reshape`)
  if (!res.ok) await throwApiError(res, 'reshape')
  return (await res.json()) as DatasetReshapeLedger
}

/** PUT /api/datasets/{id}/reshape — 台帳を編集して再生成（R18/R21）。 */
export async function putDatasetReshape(
  datasetId: string,
  spec: ReshapeSpec,
): Promise<DatasetReshapeLedger> {
  const res = await apiFetch(`/api/datasets/${encodeURIComponent(datasetId)}/reshape`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json', ...authHeaders() },
    body: JSON.stringify({ spec }),
  })
  if (!res.ok) await throwApiError(res, 'reshape')
  return (await res.json()) as DatasetReshapeLedger
}
