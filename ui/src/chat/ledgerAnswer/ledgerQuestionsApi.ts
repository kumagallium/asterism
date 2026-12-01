// 取り込み元の「答えられる問い」を読む口（PR「問いの入口」）。`GET /api/knowledge-questions?lang=` を取って形を確かめる。
// 壊れた行（名前・取り込み元・語・文が無い）は捨てる。読めなければ空（画面は今までどおり）。
import { useEffect, useRef, useState } from 'react'
import { authHeaders } from '../../authToken'

import { apiFetch } from '../../apiFetch'
const API_BASE = ((import.meta.env.VITE_API_URL as string | undefined) ?? '').replace(/\/+$/, '')

/** 取り込み元の問い 1 つ（名前 `lq_…` を `ask_ledger` で送ると、AI を使わずに答えが返る）。 */
export interface LedgerQuestion {
  name: string
  source: string
  op: string
  term: { id: string; name: string }
  text: string
  count: number
  /** ストア側の同じ問い（`/api/sky` の `kq_…`）の名前。語がストアに置かれていないときは無い。 */
  storeName: string | null
}

export interface LedgerQuestionSource {
  source: string
  title: string
  questions: LedgerQuestion[]
}

export interface LedgerQuestions {
  /** 取り込み元の問いの全件数（取り込みの結果の「答えられる問い」と同じ数）。 */
  total: number
  sources: LedgerQuestionSource[]
}

/** 問いを押す（`ask_ledger`）。チャットに移り、AI を使わない答えが返る。 */
export type AskLedger = (q: { source: string; name: string; text: string }) => Promise<boolean> | boolean | void

export const NO_LEDGER_QUESTIONS: LedgerQuestions = { total: 0, sources: [] }

type Obj = Record<string, unknown>
const isObj = (x: unknown): x is Obj => !!x && typeof x === 'object' && !Array.isArray(x)
const str = (x: unknown): string | null => (typeof x === 'string' && x !== '' ? x : null)

function normalizeQuestion(x: unknown, source: string): LedgerQuestion | null {
  if (!isObj(x) || !isObj(x.term)) return null
  const name = str(x.name)
  const text = str(x.text)
  const termId = str(x.term.id)
  if (!name || !text || !termId) return null
  return {
    name,
    source: str(x.source) ?? source,
    op: str(x.op) ?? '',
    term: { id: termId, name: str(x.term.name) ?? termId },
    text,
    count: typeof x.count === 'number' && Number.isFinite(x.count) ? x.count : 0,
    storeName: str(x.store_name),
  }
}

/** 返りを正す。形が違えば空。 */
export function normalizeLedgerQuestions(body: unknown): LedgerQuestions {
  if (!isObj(body) || !Array.isArray(body.sources)) return NO_LEDGER_QUESTIONS
  const sources: LedgerQuestionSource[] = []
  for (const s of body.sources) {
    const source = isObj(s) ? str(s.source) : null
    if (!isObj(s) || !source) continue
    const questions = (Array.isArray(s.questions) ? s.questions : []).flatMap((q) => normalizeQuestion(q, source) ?? [])
    if (questions.length === 0) continue
    sources.push({ source, title: str(s.title) ?? source, questions })
  }
  return { total: sources.reduce((n, s) => n + s.questions.length, 0), sources }
}

export async function fetchLedgerQuestions(lang: 'ja' | 'en'): Promise<LedgerQuestions> {
  const res = await apiFetch(`${API_BASE}/api/knowledge-questions?lang=${lang}`, { headers: authHeaders() })
  if (!res.ok) throw new Error(`HTTP ${res.status}`)
  return normalizeLedgerQuestions(await res.json())
}

/** 後から返った古い取得を捨てるための札。`next()` で新しい札を取ると、前の札は古くなる。 */
export function latestGuard(): { next: () => () => boolean } {
  let seq = 0
  return {
    next: () => {
      const mine = ++seq
      return () => mine === seq
    },
  }
}

/**
 * 1 回取り直す。成功したら（まだ最新なら）`set`・失敗したら何もしない（直前の値を残す。最初の取得の失敗は空のまま）。
 * 返りは「値を置いたか」。
 */
export async function refreshLedgerQuestions(fetcher: typeof fetchLedgerQuestions, lang: 'ja' | 'en', isCurrent: () => boolean, set: (v: LedgerQuestions) => void): Promise<boolean> {
  try {
    const r = await fetcher(lang)
    if (!isCurrent()) return false
    set(r)
    return true
  } catch {
    return false
  }
}

/** 取り込み元の問いを読む。`dep` が変わるたび（台帳を読み直すたび）に取り直す。読めなければ直前の値のまま（最初は空）。 */
export function useLedgerQuestions(dep: unknown, lang: 'ja' | 'en', fetcher: typeof fetchLedgerQuestions = fetchLedgerQuestions): LedgerQuestions {
  const [data, setData] = useState<LedgerQuestions>(NO_LEDGER_QUESTIONS)
  const guard = useRef(latestGuard())
  useEffect(() => {
    void refreshLedgerQuestions(fetcher, lang, guard.current.next(), setData)
  }, [dep, lang, fetcher])
  return data
}
