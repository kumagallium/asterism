// 問いのタブの純粋な計算（PR 11l）。
import { isAnswerable, type SkyData, type SkyQuestion } from '../sky/skyApi'
import type { AskLedger, LedgerQuestion, LedgerQuestionSource } from './ledgerAnswer/ledgerQuestionsApi'
import { settleAsk } from './chatState'

/** 要る用語 → 結ばれたデータセット名（重複なし）。`union`＝全部の用語に結ばれたものが無く、和集合に落ちた。 */
export function datasetNamesOf(q: SkyQuestion, sky: SkyData): { names: string[]; union: boolean } {
  const label = new Map(sky.datasets.map((d) => [d.id, d.label]))
  const sets = q.needs.map((iri) => new Set((sky.terms.find((x) => x.iri === iri)?.members ?? []).map((m) => m.dataset_id)))
  if (sets.length === 0) return { names: [], union: false }
  const all = [...new Set(sets.flatMap((s) => [...s]))]
  const both = all.filter((id) => sets.every((s) => s.has(id)))
  const union = both.length === 0
  const names = (union ? all : both).map((id) => label.get(id)).filter((x): x is string => !!x)
  return { names: [...new Set(names)], union }
}

/** 問いの文の同一判定: 前後の空白と全角・半角の「？」の差を無視する。 */
export function normalizeQuestion(s: string): string {
  return s.trim().replace(/[？?]+$/, '').trim()
}

// ── 取り込み元の問い（PR「問いの入口」） ──

/** 取り込み元の問いを 1 度に見せる行数（「さらに表示」で同じだけ増やす）。 */
export const LEDGER_PAGE = 20

/**
 * `/api/sky` の問いから、取り込み元の問いと同じものを除く。除くのは、取り込み元がストアに置いた問い
 * （`mode === 'knowledge'` かつ `theme_id == null`）で、`tool_name` がどれかの `store_name` と同じもの
 * （台帳の行が、確認済みも未確認も含めて答える）。話が持つ問い（`theme_id` あり）とデータの問いはそのまま。
 */
export function dropStoredLedgerQuestions(questions: readonly SkyQuestion[], sources: readonly LedgerQuestionSource[]): SkyQuestion[] {
  const stored = new Set(sources.flatMap((s) => s.questions.flatMap((q) => (q.storeName ? [q.storeName] : []))))
  if (stored.size === 0) return [...questions]
  return questions.filter((q) => !(q.mode === 'knowledge' && q.theme_id == null && stored.has(q.tool_name)))
}

/** 問いのタブの「問い n / m」。n＝今の問いのうち答えられる数＋取り込み元の問いの数・m＝今の問いの数＋取り込み元の問いの数。 */
export function questionTabCounts(questions: readonly SkyQuestion[], ledgerTotal: number): { n: number; m: number } {
  return { n: questions.filter(isAnswerable).length + ledgerTotal, m: questions.length + ledgerTotal }
}

/** 問いのタブに出す、まとめたあとの今の問いと「問い n / m」。ChatApp はこれを呼ぶだけ。 */
export function questionsForTab(
  skyQuestions: readonly SkyQuestion[],
  ledgerQs: { total: number; sources: readonly LedgerQuestionSource[] },
): { questions: SkyQuestion[]; n: number; m: number } {
  const questions = dropStoredLedgerQuestions(skyQuestions, ledgerQs.sources)
  return { questions, ...questionTabCounts(questions, ledgerQs.total) }
}

/** `<取り込み元>|<語 id>`（用語の行の id と同じ）→ その語を対象にする取り込み元の問い。1 回作って引く。 */
export function indexQuestionsByTerm(sources: readonly LedgerQuestionSource[]): Map<string, LedgerQuestion[]> {
  const out = new Map<string, LedgerQuestion[]>()
  for (const s of sources)
    for (const q of s.questions) {
      const key = `${s.source}|${q.term.id}`
      const list = out.get(key)
      if (list) list.push(q)
      else out.set(key, [q])
    }
  return out
}

/** 送った印の鍵（取り込み元＋問いの名前。取り込み元が違う同名の問いを巻き込まない）。 */
export const sentKey = (q: Pick<LedgerQuestion, 'source' | 'name'>) => `${q.source}|${q.name}`

type SetSent = (f: (cur: ReadonlySet<string>) => ReadonlySet<string>) => void

/** 「回答」を押した: 送った印を付け、`onAskLedger` に {source, name, text} を渡す。失敗（false・例外）なら印を戻す。 */
export function askLedgerQuestion(q: LedgerQuestion, onAskLedger: AskLedger, setSent: SetSent): Promise<boolean> {
  const key = sentKey(q)
  setSent((cur) => new Set([...cur, key]))
  return settleAsk(() => onAskLedger({ source: q.source, name: q.name, text: q.text })).then((ok) => {
    if (!ok)
      setSent((cur) => {
        const next = new Set(cur)
        next.delete(key)
        return next
      })
    return ok
  })
}

/** 「さらに表示」を押したあとの行数。 */
export const moreShown = (shown: number): number => shown + LEDGER_PAGE

/** 取り込み元の順に並べたまま、先頭から `shown` 行だけを取り込み元ごとに区切る。 */
export function ledgerGroups(sources: readonly LedgerQuestionSource[], shown: number): { source: LedgerQuestionSource; rows: LedgerQuestion[] }[] {
  return sources.flatMap((s, i) => {
    const before = sources.slice(0, i).reduce((n, x) => n + x.questions.length, 0)
    const rows = s.questions.slice(0, Math.max(0, shown - before))
    return rows.length > 0 ? [{ source: s, rows }] : []
  })
}
