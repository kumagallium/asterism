// Data for the dataset-centric Catalog / Home screens.
//
// Two layers are presented separately on purpose (design doc §6.6 / D8):
//
//   - Ontology layer (shared vocabulary = TBox): slow-changing, SHARED, high
//     blast radius — editing it ripples to every downstream consumer.
//   - Mapping layer (dataset → vocabulary binding = §9 mapping spec + MIE): fast-
//     changing, per-dataset/per-purpose, LOCAL and disposable.
//
// Making that edit-risk difference legible — and surfacing each mapping's
// PURPOSE — is the whole point of the two-layer split (handoff §1).
//
// LIVE-ONLY (no fixtures): every dataset shown here is REAL — the workbench-
// materialized drafts persisted to the api (/api/datasets), with their own
// designed vocabulary (model.yaml → classes), class diagram (diagram.md), and
// the external vocabularies they actually reuse (derived from the real term
// IRIs in each dataset's alignment report). The shared, cross-dataset vocabulary
// is introspected live from the store by ThemesView (demo-agent
// /demo/schema). Nothing is fabricated: when a signal is unavailable, the UI
// shows "—" or an explicit empty state rather than a placeholder.

import { fetchProposal, type UpperQuestionsReport } from './api'
import { fetchOuterStatus, isPreparing } from './outerStatus'
import { authHeaders } from './authToken'
import i18n from './i18n'
import { deriveReuses, localName } from './vocab'

import { apiFetch } from './apiFetch'
// ---- edit-risk (the layer-distinction signal) -----------------------------

export type EditRisk = 'high' | 'low'

// Maps an Ask citation/provenance `kind` to the vocabulary class it is typed
// with, so the UI can link a grounded answer to the ontology that backs it.
// Only kinds that correspond to a class in the seeded TBox are listed.
export const KIND_TO_CLASS: Record<string, string> = {
  curve: 'Curve',
  sample: 'Sample',
  paper: 'Paper',
  ingestion: 'IngestionActivity',
}

/** 画面に出すファイル名: `source_files`（保存名）を置いた名前に直し、同じ名前は
 *  1 回だけ、順序は保つ。照合や件数には使わない（そちらは保存名の `source_files`）。
 *
 *  `sameFormatOnly`: 「この名前で置き直してください」と案内する文に使う。変換して
 *  できたファイル（Excel のシートから作った CSV など）は、置いたブックの名前では
 *  置き直せないので、保存名のまま出す。 */
export function placedSourceNames(
  meta: { source_files?: string[]; source_names?: Record<string, string> },
  sameFormatOnly = false,
): string[] {
  const ext = (n: string) => n.slice(n.lastIndexOf('.') + 1).toLowerCase()
  const out: string[] = []
  for (const f of meta.source_files ?? []) {
    const placed = meta.source_names?.[f]
    const name = placed && (!sameFormatOnly || ext(placed) === ext(f)) ? placed : f
    if (!out.includes(name)) out.push(name)
  }
  return out
}

/**
 * The vocabulary class an Ask citation (or provenance step) links to, or
 * undefined when nothing known matches.
 *
 * The seeded starrydata kinds keep their mapping; ANY other kind links too as
 * soon as it names a class that actually exists in a catalogued dataset. Without
 * that second branch the Ask⇄ことば link appeared only for starrydata data, and
 * vanished silently for the datasets a person designed themselves.
 */
export function vocabClassFor(kind: string, known?: ReadonlySet<string>): string | undefined {
  const seeded = KIND_TO_CLASS[kind]
  if (seeded) return seeded
  return kind && known?.has(kind) ? kind : undefined
}

/** A kind name as it may reach the catalog: the design's display name
 *  (`classes`, from the diagram — K50) or the class's local name (what an Ask
 *  citation's `kind` usually carries, since the model reads the schema's
 *  identifiers). Both name the same kind, so both must find it (ADR kantan K59). */
export function datasetHasKind(
  d: Pick<CatalogDataset, 'classes' | 'classIris'>,
  kind: string,
): boolean {
  if (!kind) return false
  if (d.classes.includes(kind)) return true
  return d.classIris.some((iri) => iri === kind || localName(iri) === kind)
}

/** The human name of `kind` in `d`, for a screen that must not print an
 *  identifier: the display name itself when `kind` already is one, else the
 *  name the design gives the matching class IRI (`labels`, the dataset's
 *  `/rules` labels — the same reader the diagrams use, K51). Undefined when no
 *  name is known — the caller then shows no name rather than the raw kind (K59). */
export function kindDisplayName(
  d: Pick<CatalogDataset, 'classes' | 'classIris'>,
  kind: string,
  labels: Readonly<Record<string, string>> = {},
): string | undefined {
  if (!kind) return undefined
  if (d.classes.includes(kind)) return kind
  const iri = d.classIris.find((x) => x === kind || localName(x) === kind)
  const name = iri ? labels[iri] : undefined
  return name && name !== kind && name !== localName(iri ?? '') ? name : undefined
}

/** Kind names present in the catalogued datasets — the `known` set above:
 *  display names and the local names of the classes actually used. */
export function catalogClassNames(datasets: readonly CatalogDataset[]): Set<string> {
  const out = new Set<string>()
  for (const d of datasets) {
    for (const c of d.classes) out.add(c)
    for (const iri of d.classIris) out.add(localName(iri))
  }
  return out
}

/** The dataset slug of a minted IRI (`…/datasets/<slug>/…`, ADR K13), or null
 *  when this IRI carries no dataset segment. Pure reading — nothing is minted. */
export function datasetSlugFromIri(iri: string): string | null {
  const m = /\/datasets\/([^/#?]+)\//.exec(iri)
  return m ? m[1] : null
}

/**
 * Which catalogued dataset minted `iri` — or undefined when it cannot be told.
 *
 * Matched on the slug that appears in the dataset's OWN term IRIs (from its
 * alignment report), never guessed from its display name: a renamed dataset
 * still resolves, and a wrong dataset is never offered as "the source".
 */
export function findDatasetByIri(
  iri: string,
  datasets: readonly CatalogDataset[],
): CatalogDataset | undefined {
  const slug = datasetSlugFromIri(iri)
  if (!slug) return undefined
  return datasets.find((d) =>
    [...d.classIris, ...d.predicates].some((term) => datasetSlugFromIri(term) === slug),
  )
}

// ---- ontology layer -------------------------------------------------------

export interface OntologyEntry {
  id: string
  name: string
  prefix: string
  baseIri: string
  description: string
  /** Own (minted) classes in this vocabulary. */
  classes: string[]
  /** Vocabularies reused instead of re-minting (the "Reuse" story, QUDT-style). */
  reuses: { prefix: string; what: string }[]
  /** Mermaid classDiagram source (rendered with mermaid.js). */
  mermaid: string
  editRisk: EditRisk
}

// ---- mapping layer --------------------------------------------------------

export type MappingArtifactKind = 'mie' | 'shex' | 'mapping' | 'spec' | 'design'

export interface MappingArtifact {
  kind: MappingArtifactKind
  name: string
  /** i18n key (+ params), resolved at RENDER time so the artifact list follows
   * the active language (a fetch-time `i18n.t()` would bake the language in). */
  summaryKey: string
  summaryParams?: Record<string, string | number>
}

export interface MappingPurpose {
  /** Short tag shown prominently (the showcase signal — handoff §1). */
  tag: string
  /** One-line elaboration of what query/analysis this binding serves. */
  detail: string
}

export interface MappingEntry {
  id: string
  name: string
  dataset: string
  /** Which ontology (by id) this dataset is bound into. */
  targetOntologyId: string
  targetOntologyName: string
  description: string
  /** Purpose tags — WHY this mapping exists. Surfaced first, on purpose. */
  purposes: MappingPurpose[]
  artifacts: MappingArtifact[]
  editRisk: EditRisk
}

// ---- live datasets (materialized via the workbench, persisted to /api) ----
// These are what closes the authoring→catalog loop: a dataset materialized in
// the workbench is persisted (api V1a) and surfaces here. They are DRAFTS (a
// freshly designed TBox + mapping) until promoted into the canonical graph. The
// fetch is best-effort: if the workbench API is absent, the catalog renders an
// empty state (no error, no fixture).

// Workbench API base. Same-origin by default (Vite proxies /api → :8080);
// override with VITE_API_URL to point at a separately-hosted API.
const API_BASE = ((import.meta.env.VITE_API_URL as string | undefined) ?? '').replace(/\/+$/, '')

/** Reuse/New split of a draft's predicates + classes vs the canonical graph. */
export interface AlignmentReport {
  predicates: { reuse: string[]; new: string[] }
  classes: { reuse: string[]; new: string[] }
}

interface DatasetMeta {
  id: string
  name: string
  created_at: string
  classes?: string[]
  class_count?: number
  complete?: boolean
  exit_code?: number
  has_mie?: boolean
  // Phase 5: declarative RML presence + draft-graph ingest status.
  has_rml?: boolean
  // Whether the reviewed §9 Mapping IR spec (mapping.yaml) is persisted — the
  // human-readable source the RML was deterministically compiled from.
  has_mapping_ir?: boolean
  // Redesign: whether the design (propose/refine Markdown) was persisted, so the
  // catalog can offer a "見直す" action that reopens it in the workbench.
  has_proposal?: boolean
  // Design weaknesses recorded at materialize (disconnected entities, unmapped
  // columns). Absent on datasets published before this was stored — the detail
  // view re-checks live, so it never depends on this alone.
  advisories?: string[]
  ingested?: boolean
  ingested_at?: string
  triple_count?: number
  graph_iri?: string
  // Task E: design-time source files persisted server-side (lets the catalog
  // ingest a design-stage dataset with no re-attach). source_kind (#19) labels the
  // source and picks the right file picker; "xml" marks a document dataset (its
  // accumulation feed is documents, not CSV/JSON batches).
  has_source?: boolean
  source_files?: string[]
  /** 保存名 → 利用者が置いたファイル名（日本語だけの名前などを保存名に直したぶんだけ）。 */
  source_names?: Record<string, string>
  source_kind?: 'csv' | 'json' | 'xml'
  // S4: whether the draft was promoted into the canonical (default) graph.
  promoted?: boolean
  promoted_at?: string
  triples_promoted?: number
  // #20 P3 lifecycle: "active" | "retracted" (tombstoned) | "deleted"; version bumps on re-promote.
  status?: string
  version?: number
  // Reuse/New term split computed against canonical at ingest/promote time. Its
  // full term IRIs are the truthful source for "which external vocabularies does
  // this dataset actually reuse" (deriveReuses) — no extra query, no UI minting.
  alignment?: AlignmentReport
  // crosswalk-hub.md ④: the hub registry dataset is a bridge, not a normal dataset —
  // it carries these facets and is surfaced as the crosswalk view, not a list card.
  is_crosswalk?: boolean
  crosswalk_participants?: string[]
  crosswalk_shared_compositions?: number
  // incremental-ingest.md: a live "feed" dataset that has had batches appended
  // (the device-feed path). append_seq counts appends; appends is the per-batch log.
  feed?: boolean
  append_seq?: number
  triples_appended?: number
  appends?: {
    seq: number
    batch_files: string[]
    triples_in_batch: number
    appended_at: string
  }[]
}

// ---- ingest-rules transparency (the rules viewer) ---------------------------
// The rules that produce the citable facts are themselves reviewable: a
// deterministic, LLM-free projection of the persisted RML (GET /rules), the raw
// artifact contents (GET /api/datasets/{id} — already served, now surfaced), and
// the redesign history with server-side diffs (GET /history).

/** One term-map value: how a subject/object/argument gets its value. */
export interface RuleTerm {
  kind?: 'reference' | 'template' | 'constant' | 'function' | 'join' | 'unknown'
  reference?: string
  template?: string
  constant?: string
  constant_is_iri?: boolean
  function?: string
  function_iri?: string
  args?: (RuleTerm & { param: string })[]
  parent_map?: string
  conditions?: { child: string; parent: string }[]
  /** この行の行き先の map（別の種類の主語そのもの）。api がつながりの検査と
   *  同じ 1 関数で決める — 変換つきの主語や、主語のテンプレートにはまる定数も含む。 */
  target_map?: string
  datatype?: string
  language?: string
  term_type?: string
}

export interface RuleProperty extends RuleTerm {
  predicate: string
  predicate_iri: string
  /** Reviewer-facing meaning from the Mapping IR (kantan-mode ADR K8). */
  label?: string
  /** Human-readable unit notation from the Mapping IR (display only). */
  unit?: string
}

export interface RuleMap {
  id: string
  source?: string
  iterator?: string
  formulation?: string
  subject: RuleTerm & { classes?: string[]; class_iris?: string[] }
  properties: RuleProperty[]
}

export interface DatasetRules {
  maps: RuleMap[]
  prefixes: Record<string, string>
  warnings: string[]
  /** model.yaml labels keyed by full term IRI (same projection promote uses). */
  labels: Record<string, string>
}

/** The human-readable projection of a dataset's persisted mapping. */
export async function getDatasetRules(datasetId: string): Promise<DatasetRules> {
  const res = await apiFetch(`${API_BASE}/api/datasets/${encodeURIComponent(datasetId)}/rules`)
  if (!res.ok) throw new Error(await _errText(res, 'rules'))
  return (await res.json()) as DatasetRules
}

/** 種類ごとの件数（データセット単位）。`GET /api/kinds/counts` の返答そのまま。
 *  `dataset_id` は**登録 id**（カタログの `live-…` ではない — `datasetApiId` 参照）。 */
export interface KindCounts {
  graphs: {
    graph: string
    dataset_id: string | null
    hub: boolean
    kinds: { class_iri: string; count: number }[]
  }[]
  /** 行数の上限で切れたとき true（黙って欠けさせない）。 */
  truncated: boolean
}

export async function getKindCounts(): Promise<KindCounts> {
  const res = await apiFetch(`${API_BASE}/api/kinds/counts`)
  if (!res.ok) throw new Error(await _errText(res, 'kind counts'))
  return (await res.json()) as KindCounts
}

/** Raw artifact contents (file name → text), incl. proposal.md when stored.
 * The detail endpoint already ships every artifact; this surfaces them. */
export async function getDatasetArtifactContents(
  datasetId: string,
): Promise<Record<string, string>> {
  const res = await apiFetch(`${API_BASE}/api/datasets/${encodeURIComponent(datasetId)}`)
  if (!res.ok) throw new Error(await _errText(res, 'artifacts'))
  const body = (await res.json()) as { artifacts?: Record<string, string> }
  const contents: Record<string, string> = { ...(body.artifacts ?? {}) }
  try {
    const p = await fetchProposal(datasetId)
    if (p.has_proposal) contents['proposal.md'] = p.proposal_md
  } catch {
    // proposal is optional enrichment — the artifact files still show.
  }
  return contents
}

/** One redesign snapshot's directory metadata (contents fetched by id). */
export interface DatasetHistoryEntry {
  id: string
  saved_at: string
  artifacts: string[]
}

export async function getDatasetHistory(datasetId: string): Promise<DatasetHistoryEntry[]> {
  const res = await apiFetch(`${API_BASE}/api/datasets/${encodeURIComponent(datasetId)}/history`)
  if (!res.ok) throw new Error(await _errText(res, 'history'))
  const body = (await res.json()) as { snapshots?: DatasetHistoryEntry[] }
  return body.snapshots ?? []
}

export interface DatasetHistorySnapshot {
  snapshot: { id: string; saved_at: string; artifacts: Record<string, string> }
  /** Unified diffs (snapshot → current), only for files that actually changed. */
  diffs: Record<string, string>
}

export async function getDatasetHistorySnapshot(
  datasetId: string,
  snapshotId: string,
): Promise<DatasetHistorySnapshot> {
  const res = await apiFetch(
    `${API_BASE}/api/datasets/${encodeURIComponent(datasetId)}/history/${encodeURIComponent(snapshotId)}`,
  )
  if (!res.ok) throw new Error(await _errText(res, 'history'))
  return (await res.json()) as DatasetHistorySnapshot
}

/** Preview which draft terms are Reuse (in canonical) vs New, before promoting. */
export async function getAlignment(datasetId: string): Promise<AlignmentReport> {
  const res = await apiFetch(`${API_BASE}/api/datasets/${encodeURIComponent(datasetId)}/alignment`)
  if (!res.ok) {
    const detail = await res.text().catch(() => '')
    throw new Error(`alignment failed (HTTP ${res.status})${detail ? `: ${detail}` : ''}`)
  }
  return ((await res.json()) as { alignment: AlignmentReport }).alignment
}

/** Human-gated promotion: MOVE the draft graph into canonical so Ask can cite it. */
export async function promoteDataset(
  datasetId: string,
): Promise<{
  triples_promoted: number
  alignment: AlignmentReport
  upper_questions?: UpperQuestionsReport
}> {
  const res = await apiFetch(`${API_BASE}/api/datasets/${encodeURIComponent(datasetId)}/promote`, {
    method: 'POST',
    headers: authHeaders(),
  })
  if (!res.ok) {
    const detail = await res.text().catch(() => '')
    throw new Error(`promote failed (HTTP ${res.status})${detail ? `: ${detail}` : ''}`)
  }
  return (await res.json()) as {
    triples_promoted: number
    alignment: AlignmentReport
    upper_questions?: UpperQuestionsReport
  }
}

/**
 * The message a failed catalog call throws.
 *
 * The api now answers these with a finished human sentence
 * (`{"detail":"このデータはまだ公開されていないため…"}`), and the screens show
 * the thrown message as-is — so wrapping it in `retract failed (HTTP 400): {…}`
 * buried the one readable part inside an English/JSON shell. When the body
 * carries a string `detail`, that sentence IS the message; anything else keeps
 * the old shape so an unexpected failure still names its operation and status.
 *
 * (The promote path builds its own message inline and is deliberately left
 * alone: the kantan stop card classifies it by the "(HTTP …)" prefix.)
 */
async function _errText(res: Response, op: string): Promise<string> {
  const body = await res.text().catch(() => '')
  // 同じデータセットを変える別の操作が進んでいる（409・{code, message}）。画面の言語の文にする
  if (res.status === 409 && body.includes('"dataset.busy"')) return i18n.t('gallery:api.datasetBusy')
  const detail = _detailSentence(body)
  if (detail) return detail
  return `${op} failed (HTTP ${res.status})${body ? `: ${body}` : ''}`
}

/** The `detail` string of a FastAPI error body, or '' when there isn't one. */
function _detailSentence(body: string): string {
  if (!body.trimStart().startsWith('{')) return ''
  try {
    const parsed = JSON.parse(body) as { detail?: unknown }
    return typeof parsed.detail === 'string' ? parsed.detail.trim() : ''
  } catch {
    return ''
  }
}

/** #20 P3: withdraw a promoted dataset from the citable corpus (tombstone, not
 * delete — data + IRIs stay so existing citations keep resolving). */
export async function retractDataset(datasetId: string): Promise<void> {
  const res = await apiFetch(`${API_BASE}/api/datasets/${encodeURIComponent(datasetId)}/retract`, {
    method: 'POST',
    headers: authHeaders(),
  })
  if (!res.ok) throw new Error(await _errText(res, 'retract'))
}

/** #20 P3: undo a retraction — the dataset re-enters the citable scope. */
export async function reinstateDataset(datasetId: string): Promise<void> {
  const res = await apiFetch(`${API_BASE}/api/datasets/${encodeURIComponent(datasetId)}/reinstate`, {
    method: 'POST',
    headers: authHeaders(),
  })
  if (!res.ok) throw new Error(await _errText(res, 'reinstate'))
}

/** #20 P3: hard-delete a dataset. A promoted (citable) dataset needs force=true
 * (the backend returns 409 otherwise and steers you to retract). */
export async function deleteDataset(datasetId: string, force = false): Promise<void> {
  const q = force ? '?force=true' : ''
  const res = await apiFetch(`${API_BASE}/api/datasets/${encodeURIComponent(datasetId)}${q}`, {
    method: 'DELETE',
    headers: authHeaders(),
  })
  if (!res.ok) throw new Error(await _errText(res, 'delete'))
}

/** Change a dataset's DISPLAY name only — the id (the IRI seed / data identity) is
 * immutable, so graphs, IRIs and existing citations are untouched. */
export async function renameDataset(datasetId: string, name: string): Promise<void> {
  const res = await apiFetch(`${API_BASE}/api/datasets/${encodeURIComponent(datasetId)}/rename`, {
    method: 'POST',
    headers: { ...authHeaders(), 'content-type': 'application/json' },
    body: JSON.stringify({ name }),
  })
  if (!res.ok) throw new Error(await _errText(res, 'rename'))
}

/** Result of an incremental append (ADR incremental-ingest.md): a new batch was
 * POST-merged into the dataset's live canonical graph (it grew; existing IRIs stay;
 * re-emitted rows dedupe). */
export interface AppendResult {
  dataset_id: string
  live_graph: string
  triples_in_batch: number
  append_seq: number
  crosswalk_stale: boolean
  dataset: DatasetMeta
}

/**
 * Incremental append: grow a *promoted* dataset's live feed with a new batch
 * (the device-feed path). Materializes ONLY the batch (O(new)) and merges it into
 * the live graph, so the new facts are immediately citable while existing
 * triples/IRIs are untouched (re-emitted rows dedupe). The batch filename(s) must
 * match the dataset's rml:source. 200 with the result (no SSE — batches are small).
 */
export async function appendToDataset(datasetId: string, files: File[]): Promise<AppendResult> {
  const form = new FormData()
  for (const file of files) form.append('files', file)
  const res = await apiFetch(`${API_BASE}/api/datasets/${encodeURIComponent(datasetId)}/append`, {
    method: 'POST',
    headers: authHeaders(),
    body: form,
  })
  if (!res.ok) throw new Error(await _errText(res, 'append'))
  return (await res.json()) as AppendResult
}

export interface DocumentAppendResult {
  dataset_id: string
  live_graph: string
  paper_iri: string
  triples_in_batch: number
  append_seq: number
  dataset: DatasetMeta
}

/**
 * Add ONE document to an existing, promoted document dataset (the "定例ミーティング"
 * path). Structures just the new doc (Word→JATS server-side if needed) and merges it
 * into the live graph, so search_text / quote_with_citation then span every document
 * added. 200 with the result (no SSE — one document structures in milliseconds).
 */
export async function appendDocument(
  datasetId: string,
  file: File,
): Promise<DocumentAppendResult> {
  const form = new FormData()
  form.append('file', file)
  const res = await apiFetch(`${API_BASE}/api/datasets/${encodeURIComponent(datasetId)}/documents`, {
    method: 'POST',
    headers: authHeaders(),
    body: form,
  })
  if (!res.ok) throw new Error(await _errText(res, 'append document'))
  return (await res.json()) as DocumentAppendResult
}

/** A materialized dataset adapted to both layers (ontology + mapping). */
export interface LiveDataset {
  meta: DatasetMeta
  ontology: OntologyEntry
  mapping: MappingEntry
}

// All term IRIs a dataset actually uses, from its alignment report (classes +
// predicates, reuse + new). Empty when no alignment has been computed yet.
function alignmentTermIris(a?: AlignmentReport): string[] {
  if (!a) return []
  return [...a.classes.reuse, ...a.classes.new, ...a.predicates.reuse, ...a.predicates.new]
}

// Structural predicates carry no vocabulary signal in the per-dataset view.
const STRUCTURAL_NS = [
  'http://www.w3.org/1999/02/22-rdf-syntax-ns#',
  'http://www.w3.org/2000/01/rdf-schema#',
  'http://www.w3.org/2002/07/owl#',
]

/** Reuse/New term IRIs (classes + predicates) minus structural ones — the
 *  kantan publish screen's ことば summary (S8): "standard words used as-is"
 *  vs "words new to this dataset". Structural terms (rdf:type, rdfs:label…)
 *  are plumbing, not vocabulary, so they are not counted as words. */
export function alignmentWordSplit(a: AlignmentReport): { reuse: string[]; added: string[] } {
  const real = (xs: string[]) => xs.filter((x) => !STRUCTURAL_NS.some((ns) => x.startsWith(ns)))
  return {
    reuse: [...real(a.classes.reuse), ...real(a.predicates.reuse)],
    added: [...real(a.classes.new), ...real(a.predicates.new)],
  }
}

/** Real predicate IRIs the dataset uses (from alignment), minus structural ones. */
function datasetPredicateIris(a?: AlignmentReport): string[] {
  if (!a) return []
  return [...a.predicates.reuse, ...a.predicates.new].filter(
    (p) => !STRUCTURAL_NS.some((ns) => p.startsWith(ns)),
  )
}

/** Real class IRIs the dataset uses (from alignment), minus structural ones. */
function datasetClassIris(a?: AlignmentReport): string[] {
  if (!a) return []
  return [...a.classes.reuse, ...a.classes.new].filter(
    (c) => !STRUCTURAL_NS.some((ns) => c.startsWith(ns)),
  )
}

function toOntology(meta: DatasetMeta, mermaid: string): OntologyEntry {
  return {
    id: `live-${meta.id}`,
    name: meta.name,
    prefix: '(draft)',
    baseIri: meta.id,
    description: i18n.t('gallery:api.ontologyDescription', { date: meta.created_at.slice(0, 10) }),
    classes: meta.classes ?? [],
    // Reuse story straight from the real term IRIs this dataset uses (no fixture).
    reuses: deriveReuses(alignmentTermIris(meta.alignment)),
    mermaid,
    // A draft TBox is local/disposable until promoted — low risk to edit.
    editRisk: 'low',
  }
}

/** The lifecycle stage of a workbench-built dataset (Phase 5 #15). */
export type DatasetStage = 'design' | 'ingested' | 'promoted'

export function datasetStage(meta: { ingested?: boolean; promoted?: boolean }): DatasetStage {
  if (meta.promoted) return 'promoted'
  if (meta.ingested) return 'ingested'
  return 'design'
}

/** Short label + tone for each lifecycle stage. Resolved at call time so the
 *  badge text follows the active language (do not hoist to a module constant). */
export function stageInfo(): Record<DatasetStage, { badge: string; tone: 'design' | 'ingested' | 'promoted' }> {
  return {
    design: { badge: i18n.t('gallery:api.stage.designBadge'), tone: 'design' },
    ingested: { badge: i18n.t('gallery:api.stage.ingestedBadge'), tone: 'ingested' },
    promoted: { badge: i18n.t('gallery:api.stage.promotedBadge'), tone: 'promoted' },
  }
}

function toMapping(meta: DatasetMeta): MappingEntry {
  const stage = datasetStage(meta)
  const n = meta.triples_promoted ?? meta.triple_count ?? '?'
  const artifacts: MappingArtifact[] = []
  if (meta.has_rml) {
    const rmlKey =
      stage === 'promoted'
        ? 'gallery:api.rmlSummary.promoted'
        : stage === 'ingested'
          ? 'gallery:api.rmlSummary.ingested'
          : 'gallery:api.rmlSummary.design'
    artifacts.push({
      kind: 'mapping',
      name: 'mapping.rml.ttl',
      summaryKey: rmlKey,
      summaryParams: { n: String(n) },
    })
  }
  if (meta.has_mapping_ir) {
    artifacts.push({ kind: 'spec', name: 'mapping.yaml', summaryKey: 'gallery:api.mappingIrSummary' })
  }
  if (meta.has_mie) {
    artifacts.push({ kind: 'mie', name: 'mie.yaml', summaryKey: 'gallery:api.mieSummary' })
  }
  if (meta.has_proposal) {
    artifacts.push({ kind: 'design', name: 'proposal.md', summaryKey: 'gallery:api.proposalSummary' })
  }
  const description =
    stage === 'promoted'
      ? i18n.t('gallery:api.mappingDescription.promoted', { n })
      : stage === 'ingested'
        ? i18n.t('gallery:api.mappingDescription.ingested', { n })
        : i18n.t('gallery:api.mappingDescription.design')
  return {
    id: `live-${meta.id}`,
    name: meta.name,
    dataset: i18n.t('gallery:api.mappingDataset', { date: meta.created_at.slice(0, 10) }),
    targetOntologyId: `live-${meta.id}`,
    targetOntologyName: meta.name,
    description,
    purposes: [],
    artifacts,
    editRisk: 'low',
  }
}

/**
 * Fetch datasets the user has materialized. API 障害（接続不可・非200）は throw
 * する — 従来は空配列に丸めていたため、障害時にカタログ/ホームが「まだデータ
 * セットがありません＋データを追加」という事実に反する空状態を表示し、
 * GalleryView に用意されたエラー分岐が到達不能になっていた。
 */
export async function getLiveDatasets(): Promise<LiveDataset[]> {
  const res = await apiFetch(`${API_BASE}/api/datasets`)
  if (!res.ok) throw new Error(`datasets: HTTP ${res.status}`)
  const body = (await res.json()) as { datasets?: DatasetMeta[] }
  const metas: DatasetMeta[] = Array.isArray(body.datasets) ? body.datasets : []
  // Pull each dataset's detail for its Mermaid diagram + the richer meta (which
  // carries the alignment report) — best-effort per item.
  return Promise.all(
    metas.map(async (meta) => {
      let mermaid = ''
      let full = meta
      try {
        const res = await apiFetch(`${API_BASE}/api/datasets/${encodeURIComponent(meta.id)}`)
        if (res.ok) {
          const detail = (await res.json()) as {
            meta?: DatasetMeta
            artifacts?: { 'diagram.md'?: string }
          }
          mermaid = extractMermaid(detail.artifacts?.['diagram.md'] ?? '')
          if (detail.meta) full = { ...meta, ...detail.meta }
        }
      } catch {
        // leave mermaid empty + use the list meta; the card still renders
      }
      return { meta: full, ontology: toOntology(full, mermaid), mapping: toMapping(full) }
    }),
  )
}

// Pull the ```mermaid fenced block out of a diagram.md (mirror of the api side).
function extractMermaid(diagramMd: string): string {
  const m = /```mermaid\s*\n([\s\S]*?)```/.exec(diagramMd)
  return (m ? m[1] : diagramMd).trim()
}

// ---- dataset-centric catalog (real data) ----------------------------------
// The Catalog/Home/Shared-vocab screens are dataset-first. To stay truthful (no
// fabricated datasets/counts), datasets come ONLY from the workbench-materialized
// drafts persisted to /api/datasets. No demo placeholders, no static canonical.

export type CatalogStatusKind = 'pub' | 'draft' | 'design'

/** The REGISTRY id of a catalogued dataset. `CatalogDataset.id` is a synthetic
 *  catalog id (`live-<id>`) that distinguishes the catalog's own rows; every API
 *  call, route and tool result speaks the registry id. Stated once here — the
 *  same strip was being written inline wherever the two had to be matched up,
 *  and a lookup that forgot it silently found nothing (live 2026-08-20: an
 *  answer's source dataset came out as a raw id with no name and no link). */
export function registryIdOf(dataset: Pick<CatalogDataset, 'id'> & { live?: { meta: { id: string } } }): string {
  return dataset.live?.meta.id ?? dataset.id.replace(/^live-/, '')
}

export interface CatalogDataset {
  id: string
  name: string
  sub: string
  statusKind: CatalogStatusKind
  /** `key` is a locale-independent id ('class' | 'file') for data matching; `label` is display-only.
   *  K12: the raw triple count is NOT in here — it does not correspond to rows, so
   *  calling it "facts" on a card hides a collapsed primary key. See `factCount`. */
  counts: { key?: string; value: string; label: string }[]
  /** The stored triple count, formatted — for the few screens that legitimately
   *  want the raw size (SPARQL/detail tooling). Never rendered on a kantan card. */
  factCount?: string
  /** `status === 'retracted'`: still `promoted` in the registry (the flag is not
   *  cleared) but withdrawn from citation, so the "published" pill alone would lie. */
  retracted: boolean
  /** Re-ingested after a publish (version ≥ 1, staged but not promoted again): the
   *  PUBLISHED version is still live and citable, so this is not a plain draft. */
  updatePending: boolean
  purposes: { tag: string; detail: string }[]
  classes: string[]
  reuses: { prefix: string; what: string }[]
  /** Real predicate IRIs the dataset uses (from alignment); structural ones dropped. */
  predicates: string[]
  /** Real class IRIs the dataset uses (from alignment); structural ones dropped. The
   * grounding/接地 UI grounds the dataset's OWN minted terms to external standards. */
  classIris: string[]
  artifacts: {
    kind: string
    name: string
    /** i18n key + params — translated at render (language-reactive). */
    detailKey: string
    detailParams?: Record<string, string | number>
  }[]
  mermaid?: string
  /** Present for materialized drafts; carries the backend handle for promote. */
  live?: LiveDataset
  /** The crosswalk hub bridge (crosswalk-hub.md ④): surfaced as its own view, not a
   * normal list card, and excluded from being a crosswalk participant. */
  isCrosswalk: boolean
}

const ARTIFACT_KIND_LABEL: Record<MappingArtifactKind, string> = {
  mie: 'MIE',
  shex: 'ShEx',
  mapping: 'RML',
  spec: 'IR',
  design: 'MD',
}

function liveToCatalog(l: LiveDataset): CatalogDataset {
  const stage = datasetStage(l.meta)
  const statusKind: CatalogStatusKind =
    stage === 'promoted' ? 'pub' : stage === 'ingested' ? 'draft' : 'design'
  const n = l.meta.triples_promoted ?? l.meta.triple_count
  const counts = [
    { key: 'class', value: String(l.ontology.classes.length), label: i18n.t('gallery:api.count.class') },
  ]
  // K12: kinds and files, not triples. "1,234 事実" does not correspond to the
  // rows the reader put in, so a collapsed primary key stays invisible behind it.
  const fileCount = l.meta.source_files?.length ?? 0
  if (fileCount > 0)
    counts.push({ key: 'file', value: String(fileCount), label: i18n.t('shared:count.file') })
  // 直近のライフサイクルイベントを表す（常に「設計を保存」だと公開済みでも
  // 設計日しか見えず誤解を招く）。日時はイベントに対応するものへ。
  const sub =
    stage === 'promoted'
      ? i18n.t('gallery:api.catalogSubPublished', {
          date: (l.meta.promoted_at ?? l.meta.created_at).slice(0, 10),
        })
      : stage === 'ingested'
        ? i18n.t('gallery:api.catalogSubDraft', {
            date: (l.meta.ingested_at ?? l.meta.created_at).slice(0, 10),
          })
        : i18n.t('gallery:api.catalogSub', { date: l.meta.created_at.slice(0, 10) })
  return {
    id: l.ontology.id,
    name: l.meta.name,
    sub,
    statusKind,
    counts,
    factCount: n != null ? n.toLocaleString() : undefined,
    retracted: l.meta.status === 'retracted',
    updatePending: stage === 'ingested' && (l.meta.version ?? 0) >= 1,
    purposes: [],
    classes: l.ontology.classes,
    reuses: l.ontology.reuses,
    predicates: datasetPredicateIris(l.meta.alignment),
    classIris: datasetClassIris(l.meta.alignment),
    artifacts: l.mapping.artifacts.map((a) => ({
      kind: ARTIFACT_KIND_LABEL[a.kind],
      name: a.name,
      detailKey: a.summaryKey,
      detailParams: a.summaryParams,
    })),
    mermaid: l.ontology.mermaid || undefined,
    live: l,
    isCrosswalk: l.meta.is_crosswalk === true,
  }
}

/**
 * Whether Ask can cite this dataset: a published version is live in the canonical
 * graph. A retracted dataset is NOT (its `promoted` flag is still set, so the raw
 * stage would say yes); a published dataset with a re-ingested draft staged on top
 * still IS, because the published version keeps answering until it is re-promoted.
 */
export function isAskable(d: CatalogDataset): boolean {
  if (d.isCrosswalk || d.retracted) return false
  return d.statusKind === 'pub' || d.updatePending
}

/** All catalogued datasets: the workbench-materialized drafts. Real, live-only. */
export async function getCatalogDatasets(): Promise<CatalogDataset[]> {
  const live = await getLiveDatasets()
  return live.map(liveToCatalog)
}

// Run a scalar-returning SPARQL aggregate against the read-only endpoint.
// Best-effort: any failure (no API, empty store, parse error) resolves to null
// so the UI shows "—" rather than a fabricated number.
async function sparqlScalar(query: string): Promise<number | null> {
  try {
    const res = await apiFetch(`${API_BASE}/api/sparql`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...authHeaders() },
      body: JSON.stringify({ query }),
    })
    if (!res.ok) return null
    const json = (await res.json()) as {
      results?: { bindings?: Array<Record<string, { value?: string }>> }
    }
    const row = json.results?.bindings?.[0]
    const first = row ? Object.values(row)[0]?.value : undefined
    if (first == null) return null
    const n = Number(first)
    return Number.isFinite(n) ? n : null
  } catch {
    return null
  }
}

/** Graph-wide stats for Home, measured from the store (null when unavailable). */
export async function getGraphStats(): Promise<{
  facts: number | null
  classes: number | null
  datasets: number
  /** 公開データの写し（外側のストア）がまだ出来ていない（数は「—」でなく「準備中」と出す） */
  preparing: boolean
}> {
  const [facts, classes, datasets] = await Promise.all([
    sparqlScalar('SELECT (COUNT(*) AS ?n) WHERE { ?s ?p ?o }'),
    sparqlScalar('SELECT (COUNT(DISTINCT ?c) AS ?n) WHERE { ?s a ?c }'),
    // The crosswalk hub is a bridge, not a dataset — exclude it from the count so
    // Home matches the Catalog (which also hides it).
    getCatalogDatasets().then((d) => d.filter((x) => !x.isCrosswalk).length),
  ])
  return { facts, classes, datasets, preparing: isPreparing(await fetchOuterStatus()) }
}
