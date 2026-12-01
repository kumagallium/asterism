// 外側のストア（公開済みの写し）の準備の状態。`/health` の `outer_store`（鍵なし）を読む。
// 外側の口（公開データの ID を引くページ・統計）は、外側が出来るまで「準備中」を返す
// （ADR proposal-confirmation-model.md §14）。画面は先に動くので、待つ理由をここで言えるようにする。
import { useEffect, useState } from 'react'

import { apiFetch } from './apiFetch'
const API_BASE = ((import.meta.env.VITE_API_URL as string | undefined) ?? '').replace(/\/+$/, '')

export type OuterStatus = 'ok' | 'building' | 'down' | 'unset' | 'unknown'

/** `/health` の本文から状態を取り出す（読めなければ unknown）。 */
export function parseOuterStatus(body: unknown): OuterStatus {
  const v = (body as { outer_store?: unknown } | null)?.outer_store
  return v === 'ok' || v === 'building' || v === 'down' || v === 'unset' ? v : 'unknown'
}

/** 公開データがまだ読めない状態か（準備中・停止・未設定）。unknown は断定しない。 */
export function isPreparing(s: OuterStatus): boolean {
  return s === 'building' || s === 'down' || s === 'unset'
}

export async function fetchOuterStatus(): Promise<OuterStatus> {
  try {
    const res = await apiFetch(`${API_BASE}/health`)
    // /health は内側が落ちていると 503 でも本文を返す
    return parseOuterStatus(await res.json())
  } catch {
    return 'unknown'
  }
}

/** 公開データの準備の状態（最初に 1 回読む）。 */
export function useOuterStatus(): OuterStatus {
  const [status, setStatus] = useState<OuterStatus>('unknown')
  useEffect(() => {
    let live = true
    void fetchOuterStatus().then((s) => {
      if (live) setStatus(s)
    })
    return () => {
      live = false
    }
  }, [])
  return status
}
