// 外側のストア（公開済みの写し）の準備の状態。`/health` の `outer_store`（鍵なし）を読む。
// 外側の口（公開データの ID を引くページ・統計）は、外側が出来るまで「準備中」を返す
// （ADR proposal-confirmation-model.md §14）。画面は先に動くので、待つ理由をここで言えるようにする。
import { useEffect, useState } from 'react'

import { apiFetch } from './apiFetch'
const API_BASE = ((import.meta.env.VITE_API_URL as string | undefined) ?? '').replace(/\/+$/, '')

export type OuterStatus =
  | 'ok'
  | 'building'
  | 'down'
  | 'unset'
  // 外側のストアが「外へつなげない」と確かめられていない（確かめ中・つなげる・分からない）。
  // 確かめられるまで外側の口は 503（ADR proposal-confirmation-model.md §16）
  | 'net_pending'
  | 'net_open'
  | 'net_unknown'
  | 'unknown'

const KNOWN: readonly string[] = [
  'ok',
  'building',
  'down',
  'unset',
  'net_pending',
  'net_open',
  'net_unknown',
]

/** `/health` の本文から状態を取り出す（読めなければ unknown）。 */
export function parseOuterStatus(body: unknown): OuterStatus {
  const v = (body as { outer_store?: unknown } | null)?.outer_store
  return typeof v === 'string' && KNOWN.includes(v) ? (v as OuterStatus) : 'unknown'
}

/** 公開データがまだ読めない状態か（準備中・停止・未設定・確かめ待ち）。unknown は断定しない。 */
export function isPreparing(s: OuterStatus): boolean {
  return (
    s === 'building' ||
    s === 'down' ||
    s === 'unset' ||
    s === 'net_pending' ||
    s === 'net_open' ||
    s === 'net_unknown'
  )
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
