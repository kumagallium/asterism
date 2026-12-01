// Client for the demo agent's grounded-answer surface.
//
// IMPORTANT (boundary): the runtime answer-generating LLM lives OUTSIDE the
// asterism core — in a separate "demo agent" (consumption layer) on its OWN
// origin (:8090), distinct from the workbench API (:8080). This module only
// speaks the two HTTP contracts below; it contains NO answer-generation logic.
// While the demo agent is built, a front-end mock returns fixtures so the UI
// can be developed against the contract. Those fixtures are OPT-IN
// (VITE_DEMO_MODE=mock); by default this calls the real agent at
// VITE_DEMO_AGENT_URL (default: the page's own origin — the api's /demo relay, which
// checks the key; the demo agent's own port is not reachable from outside, P0 Step 4c).
//
//   POST {AGENT}/demo/ask        { question }            -> AskResponse
//   GET  {AGENT}/demo/provenance?iri=<iri>               -> ProvenanceChain
//
// NB: /demo/* must NOT be routed through the workbench API (:8080); the agent
// is a separate backend. That is why we use an absolute base URL here rather
// than a same-origin path (which the Vite proxy would forward to :8080).
//
// The mock fixtures mirror the contract samples in the demo handoff.

import i18n from './i18n'
import { answerCredentials, type LlmCredentials, llmHeaders } from './settings/store'

import { apiFetch } from './apiFetch'
// ---- contract types (§3) -------------------------------------------------

// Field values come from real RDF rows: a missing composition/title/DOI arrives
// as null. Consumers must tolerate null/undefined (CitationCard skips them).
export type CitationFieldValue = string | number | boolean | null | undefined

export interface CitationField {
  [key: string]: CitationFieldValue
}

export interface Citation {
  iri: string
  kind: string // "curve" | "sample" | "paper" | ...
  label: string
  fields: CitationField
}

export interface VerifiedTool {
  dataset: string
  name: string
  title: string
}

export interface AskResponse {
  answer: string
  citations: Citation[]
  notes: string[]
  // Read-only SPARQL the agent ran to derive the answer. Empty for the typed
  // (starrydata) path; populated when the LLM escape writes queries over a
  // user-designed schema. Disclosed in the UI so the answer is verifiable.
  sparql: string[]
  // P4-2b provenance: which human-vetted typed tools the answer used
  // (deterministic, reproducible, citable) and whether an unverified
  // LLM-generated SPARQL escape was used. Drives the answer provenance badge.
  verifiedTools?: VerifiedTool[]
  unverifiedSparql?: boolean
  // False when the turn produced no answer text at all (the agent exhausted its
  // attempts). The UI must not dress that up as a finding — it renders the
  // "didn't work" state with a retry and example questions instead. Absent on
  // older agents / the mock, where it is treated as answered.
  answered?: boolean
  // Deterministic caveats the tools raised about their own results — e.g. a
  // number stored as an untyped literal that this answer ORDERed or compared
  // (SPARQL then compares text, so the "maximum" can be wrong). Shown as an
  // amber strip whether or not the model chose to mention it.
  warnings?: DataWarning[]
}

export interface DataWarning {
  kind: string
  variable?: string
  message: string
}

export interface ProvenanceStep {
  step: string // "curve" | "sample" | "paper" | "digitization" | "ingestion"
  iri: string
  label: string
  detail: string
}

export interface ProvenanceChain {
  iri: string
  chain: ProvenanceStep[]
}

// ---- mode switch ----------------------------------------------------------

// LIVE by default. The fixtures exist so the UI could be built before the demo
// agent shipped; defaulting to them means any build that forgets the env var
// serves a stranger's made-up numbers to someone looking at their own data —
// and the only sign is one small badge (live 2026-08-20: a dogfooding session
// published a real dataset, asked a question, and got Curve/Sample/Paper from
// a starrydata fixture). Every shipping build already sets `live` explicitly;
// this only changes what happens when nobody said. Fixtures are now opt-in:
// VITE_DEMO_MODE=mock.
const MODE = (import.meta.env.VITE_DEMO_MODE as string | undefined) ?? 'live'
const IS_MOCK = MODE === 'mock'

// Base URL of the demo calls. Default '' = same origin: the api's /demo relay checks
// the key and passes the call to the demo agent (a separate backend that checks no
// key itself). Trailing slash trimmed so `${AGENT_BASE}/demo/ask` is well-formed.
const AGENT_BASE = (
  (import.meta.env.VITE_DEMO_AGENT_URL as string | undefined) ?? ''
).replace(/\/+$/, '')

// ---- fixtures (the 3 canonical demo questions) ----------------------------
// Kept here so the UI renders end-to-end before the demo agent ships. Values
// mirror the handoff contract samples.

const CURVE_IRI = 'https://example.org/starrydata/resource/curve/1-2-3'
const SAMPLE_IRI = 'https://example.org/starrydata/resource/sample/1-2'
const PAPER_IRI = 'https://example.org/starrydata/resource/paper/456'

// The display strings (answer / notes / human labels) are resolved at CALL time
// via i18n.t — never frozen at module load — so they follow the active language.
// The `match` regexes are query-matching LOGIC (they include both Japanese and
// English keywords) and are intentionally NOT translated.
const ASK_FIXTURES: { match: (q: string) => boolean; build: () => AskResponse }[] = [
  {
    // (2) ZT ranking — the headline "grounding payoff" demo
    match: (q) => /zt|熱電|ranking|ランキング|最も高い|highest/i.test(q),
    build: () => ({
      answer: i18n.t('shared:demo.zt.answer'),
      citations: [
        {
          iri: CURVE_IRI,
          kind: 'curve',
          label: i18n.t('shared:demo.zt.curveLabel'),
          fields: { propertyY: 'ZT', yMax: 2.6 },
        },
        {
          iri: SAMPLE_IRI,
          kind: 'sample',
          label: 'SnSe',
          fields: { composition: 'SnSe' },
        },
      ],
      notes: [i18n.t('shared:demo.zt.note')],
      sparql: [],
    }),
  },
  {
    // (1) composition search
    match: (q) => /組成|composition|SnSe|含む|contain/i.test(q),
    build: () => ({
      answer: i18n.t('shared:demo.composition.answer'),
      citations: [
        {
          iri: SAMPLE_IRI,
          kind: 'sample',
          label: 'SnSe',
          fields: { composition: 'SnSe', measurements: 'Seebeck, ZT' },
        },
        {
          iri: PAPER_IRI,
          kind: 'paper',
          label: i18n.t('shared:demo.composition.paperLabel'),
          fields: { DOI: '10.1038/nature13184' },
        },
      ],
      notes: [],
      sparql: [],
    }),
  },
  {
    // (3) general / user-designed schema — exercises the LLM SPARQL escape, so
    // the answer comes with the read-only query it ran (disclosure panel).
    match: (q) => /sparql|スキーマ|クエリ|一般|どんな|新しい|widget/i.test(q),
    build: () => ({
      answer: i18n.t('shared:demo.schema.answer'),
      citations: [
        {
          iri: 'https://example.org/w1',
          kind: 'Widget',
          label: 'alpha',
          fields: { name: 'alpha' },
        },
      ],
      notes: [],
      sparql: [
        'SELECT ?w ?n WHERE {\n  ?w a <https://example.org/Widget> ;\n     <https://example.org/name> ?n\n} LIMIT 50',
      ],
    }),
  },
]

function askFallback(): AskResponse {
  return {
    answer: i18n.t('shared:demo.fallback.answer'),
    citations: [],
    notes: [i18n.t('shared:demo.fallback.note')],
    sparql: [],
  }
}

function provenanceFixture(): ProvenanceChain {
  return {
    iri: CURVE_IRI,
    chain: [
      { step: 'curve', iri: CURVE_IRI, label: i18n.t('shared:demo.provenance.curveLabel'), detail: 'yMax=2.6' },
      { step: 'sample', iri: SAMPLE_IRI, label: 'SnSe', detail: 'composition=SnSe' },
      {
        step: 'paper',
        iri: PAPER_IRI,
        label: i18n.t('shared:demo.provenance.paperLabel'),
        detail: 'DOI 10.1038/nature13184',
      },
      {
        step: 'digitization',
        iri: 'https://example.org/starrydata/resource/digitization/1-2-3',
        label: 'WebPlotDigitizer',
        detail: 'from Fig.3',
      },
      {
        step: 'ingestion',
        iri: 'https://example.org/starrydata/resource/ingestion/2026-05-31',
        label: 'IngestionActivity',
        detail: '2026-05-31',
      },
    ],
  }
}

// ---- response normalization (real-data edge cases) -----------------------
// Real agent responses can omit fields or send nulls (empty citations/notes,
// null composition/title, variable-length chains). Normalize at the boundary
// so every consumer gets well-typed arrays and never crashes on a missing key.

function asString(v: unknown): string {
  return typeof v === 'string' ? v : ''
}

function normalizeCitation(raw: unknown): Citation {
  const r = (raw ?? {}) as Record<string, unknown>
  const fields = r.fields && typeof r.fields === 'object' ? (r.fields as CitationField) : {}
  return {
    iri: asString(r.iri),
    kind: asString(r.kind),
    label: asString(r.label),
    fields,
  }
}

function normalizeVerifiedTool(raw: unknown): VerifiedTool {
  const r = (raw ?? {}) as Record<string, unknown>
  const name = asString(r.name)
  return { dataset: asString(r.dataset), name, title: asString(r.title) || name }
}

function normalizeAsk(raw: unknown): AskResponse {
  const r = (raw ?? {}) as Record<string, unknown>
  return {
    answer: asString(r.answer),
    citations: Array.isArray(r.citations) ? r.citations.map(normalizeCitation) : [],
    notes: Array.isArray(r.notes) ? r.notes.map(asString).filter(Boolean) : [],
    sparql: Array.isArray(r.sparql) ? r.sparql.map(asString).filter(Boolean) : [],
    verifiedTools: Array.isArray(r.verified_tools)
      ? r.verified_tools.map(normalizeVerifiedTool).filter((t) => t.name)
      : [],
    unverifiedSparql: r.unverified_sparql === true,
    // Only an explicit `false` means "no answer" — a missing field is an older
    // agent, and treating that as unanswered would blank out every reply.
    answered: r.answered === false ? false : undefined,
    warnings: Array.isArray(r.warnings)
      ? r.warnings
          .map((w) => {
            const o = (w ?? {}) as Record<string, unknown>
            return { kind: asString(o.kind), variable: asString(o.variable), message: asString(o.message) }
          })
          .filter((w) => w.kind)
      : [],
  }
}

function normalizeChain(raw: unknown, iri: string): ProvenanceChain {
  const r = (raw ?? {}) as Record<string, unknown>
  const chain = Array.isArray(r.chain)
    ? r.chain.map((s): ProvenanceStep => {
        const o = (s ?? {}) as Record<string, unknown>
        return {
          step: asString(o.step),
          iri: asString(o.iri),
          label: asString(o.label),
          detail: asString(o.detail),
        }
      })
    : []
  return { iri: asString(r.iri) || iri, chain }
}

// ---- public API -----------------------------------------------------------

/** One earlier turn of the chat a question continues (`history` in /demo/ask). */
export interface AskHistoryTurn {
  role: 'user' | 'assistant'
  content: string
}

/** Ask failed: when the agent returns a structured `detail` (`{code, message}`,
 *  e.g. Copilot CLI missing / not signed in), show the same plain-words guidance
 *  as the settings screen; otherwise keep the raw "ask failed (HTTP …)" text. */
export function askFailureMessage(status: number, body: string): string {
  try {
    const detail = (JSON.parse(body) as { detail?: unknown }).detail
    if (detail && typeof detail === 'object') {
      const { code, message } = detail as { code?: unknown; message?: unknown }
      const fallback = typeof message === 'string' ? message : ''
      if (typeof code === 'string' && code.startsWith('copilot_')) {
        const key = `settings:form.copilotError.${code}`
        if (i18n.exists(key)) return i18n.t(key)
      }
      if (fallback) return fallback
    }
  } catch {
    // not JSON: fall through to the raw text
  }
  return `ask failed (HTTP ${status})${body ? `: ${body}` : ''}`
}

/** Ask a natural-language question; get a grounded answer + citations + notes.
 *
 * The deterministic typed path needs no key. When it finds nothing (e.g. a
 * user-designed schema), the agent falls back to an LLM that writes read-only
 * SPARQL — that path needs a key. We reuse the workbench's user-brought key
 * (sessionStorage, never persisted) so a question over a freshly-designed
 * schema "just works" without a second key prompt.
 *
 * `history` = the earlier turns of the chat thread this question belongs to
 * (oldest first; see askThreads.historyFor). The agent is stateless — the
 * thread lives in the browser — and replays these as the LLM's message prefix
 * so follow-ups resolve. Omit/empty for a single question.
 *
 * `signal` aborts the wait (the chat's stop button); the agent's own work is
 * not cancelled server-side, the caller just stops listening.
 *
 * `language` is the UI language, so the answer prose comes back in the language
 * the reader is reading the screen in (the agent used to answer in Japanese
 * whatever the UI said). Agents that don't know the field ignore it. */
export async function ask(
  question: string,
  creds?: LlmCredentials | null,
  history: AskHistoryTurn[] = [],
  signal?: AbortSignal,
): Promise<AskResponse> {
  if (IS_MOCK) {
    await delay(1400, signal) // feel of a real call (long enough to try "stop")
    const hit = ASK_FIXTURES.find((f) => f.match(question))
    return hit ? hit.build() : askFallback()
  }
  const language = i18n.language.startsWith('en') ? 'en' : 'ja'
  const res = await apiFetch(`${AGENT_BASE}/demo/ask`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      // Ask は「答える AI」（design §21）。demo-agent は役割を知らないので、その組だけを送る
      ...llmHeaders(answerCredentials(creds ?? null)),
    },
    body: JSON.stringify(
      history.length > 0 ? { question, history, language } : { question, language },
    ),
    signal,
  })
  if (!res.ok) {
    const detail = await res.text().catch(() => '')
    throw new Error(askFailureMessage(res.status, detail))
  }
  return normalizeAsk(await res.json())
}

/** Resolve the provenance chain (curve→sample→paper→digitization→ingestion) for an IRI. */
export async function provenance(iri: string): Promise<ProvenanceChain> {
  if (IS_MOCK) {
    await delay(250)
    // The mock returns the canonical chain regardless of iri; live mode keys on it.
    return { ...provenanceFixture(), iri }
  }
  const res = await apiFetch(`${AGENT_BASE}/demo/provenance?iri=${encodeURIComponent(iri)}`)
  if (!res.ok) {
    const detail = await res.text().catch(() => '')
    throw new Error(`provenance failed (HTTP ${res.status})${detail ? `: ${detail}` : ''}`)
  }
  return normalizeChain(await res.json(), iri)
}

// ---- live vocabulary (schema_summary) -------------------------------------
// The schema-agnostic introspection of whatever is ACTUALLY in the store
// (classes / predicates with usage counts), enriched with rdfs:label projected
// from each dataset's TBox (#20 step5). This is what makes the vocabulary view
// real + generic: it reflects the live canonical FROM-merge, not a hardcoded
// starrydata fixture, and labels appear once a dataset's ontology is projected.

export interface SchemaTerm {
  iri: string
  count: number
  label?: string
}

export interface SchemaSummary {
  classes: SchemaTerm[]
  predicates: SchemaTerm[]
}

const SCHEMA_FIXTURE: SchemaSummary = {
  classes: [
    { iri: 'https://example.org/starrydata/ontology#Curve', count: 1240, label: 'Curve' },
    { iri: 'https://example.org/starrydata/ontology#Sample', count: 318, label: 'Sample' },
    { iri: 'https://example.org/starrydata/ontology#Paper', count: 96, label: 'Paper' },
  ],
  predicates: [
    { iri: 'https://example.org/starrydata/ontology#yMax', count: 1240, label: 'yMax' },
    { iri: 'https://example.org/starrydata/ontology#ofSample', count: 1240, label: 'ofSample' },
    { iri: 'https://example.org/starrydata/ontology#fromPaper', count: 318, label: 'fromPaper' },
  ],
}

function normalizeTerms(raw: unknown): SchemaTerm[] {
  if (!Array.isArray(raw)) return []
  return raw
    .map((t): SchemaTerm => {
      const o = (t ?? {}) as Record<string, unknown>
      return {
        iri: asString(o.iri),
        count: typeof o.count === 'number' ? o.count : Number(o.count) || 0,
        label: typeof o.label === 'string' ? o.label : undefined,
      }
    })
    .filter((t) => t.iri)
}

/** Live vocabulary actually present in the canonical store (best-effort).
 *
 * Returns ``null`` when the agent is unreachable so callers can fall back to the
 * curated ontology fixture rather than showing an error. */
export async function getSchema(): Promise<SchemaSummary | null> {
  if (IS_MOCK) {
    await delay(300)
    return SCHEMA_FIXTURE
  }
  try {
    const res = await apiFetch(`${AGENT_BASE}/demo/schema`)
    if (!res.ok) return null
    const data = (await res.json()) as Record<string, unknown>
    return {
      classes: normalizeTerms(data.classes),
      predicates: normalizeTerms(data.predicates),
    }
  } catch {
    return null
  }
}

/** True when serving fixtures (so the UI can show a "demo data" hint). */
export const isMockMode = IS_MOCK

/** Rejects with an AbortError (like fetch) if `signal` aborts first. */
function delay(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(new DOMException('aborted', 'AbortError'))
      return
    }
    const id = setTimeout(() => {
      signal?.removeEventListener('abort', onAbort)
      resolve()
    }, ms)
    function onAbort() {
      clearTimeout(id)
      reject(new DOMException('aborted', 'AbortError'))
    }
    signal?.addEventListener('abort', onAbort, { once: true })
  })
}

/** True for a fetch/delay rejected because its AbortSignal fired. */
export function isAbortError(e: unknown): boolean {
  return e instanceof DOMException && e.name === 'AbortError'
}
