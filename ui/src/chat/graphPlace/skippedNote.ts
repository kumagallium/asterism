// 確認・取り消し・違う・戻すで変えられなかった分（`skipped`・`stale`）→ 行のそばの 1 行の i18n キー。
import type { ReviewResult } from './knowledgeRelationsApi'

export interface SkippedNote {
  key: string
  n?: number
}

/** 画面に出した関係が台帳の今の関係と違って確認されなかった行（`stale`）が最優先（読み直して確かめ直してもらう）。 */
export function skippedNoteOf(res: ReviewResult | void): SkippedNote | null {
  if (!res || res.skipped.length === 0) return null
  if (res.stale && res.stale.length > 0) return { key: 'skipped.changed' }
  const r = res.skipped[0].reason
  if (r === 'pair_has_relation' || r === 'cycle' || r === 'unknown') return { key: `skipped.${r}` }
  if (/^(already_|not_)/.test(r)) return { key: 'skipped.stale' }
  return { key: 'skipped.other', n: res.skipped.length }
}
