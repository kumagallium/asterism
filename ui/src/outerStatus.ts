// 外側のストア（公開済みの写し）の準備の状態。`/health` の `outer_store`（鍵なし）を読む。
// 外側の口（公開データの ID を引くページ・統計）は、外側が出来るまで「準備中」を返す
// （ADR proposal-confirmation-model.md §14）。画面は先に動くので、待つ理由をここで言えるようにする。
import { useEffect, useState } from 'react'

import { apiFetch } from './apiFetch'
const API_BASE = ((import.meta.env.VITE_API_URL as string | undefined) ?? '').replace(/\/+$/, '')

export type OuterStatus =
  | 'ok'
  | 'building'
  // この起動の最初の合わせが済むまで（出来た印は在るが、落ちる前の途中の姿かもしれない）。待てば開く
  | 'startup_sync'
  | 'down'
  | 'unset'
  // 外側のストアが「外へつなげない」と確かめられていない（確かめ中・つなげる・分からない）。
  // 確かめられるまで外側の口は 503（ADR proposal-confirmation-model.md §16）
  | 'net_pending'
  | 'net_open'
  | 'net_unknown'
  // `down` が長く続いている（待っても開かないとみなす・DOWN_LONG_MS）
  | 'down_long'
  | 'unknown'

const KNOWN: readonly string[] = [
  'ok',
  'building',
  'startup_sync',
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

/** 待てば開く状態か（出来ている最中・確かめ中・短い間の停止）。「準備中」と言ってよい。unknown は断定しない。 */
export function isPreparing(s: OuterStatus): boolean {
  return s === 'building' || s === 'startup_sync' || s === 'net_pending' || s === 'down'
}

/** 閉じたまま（待っても開かない）か。「準備中」とは言わない別の一言を出す。 */
export function isClosed(s: OuterStatus): boolean {
  return s === 'net_open' || s === 'net_unknown' || s === 'unset' || s === 'down_long'
}

/** 画面の小さな添え字に出す `/health` の語（`down_long` は `down`）。 */
export function statusWord(s: OuterStatus): string {
  return s === 'down_long' ? 'down' : s
}

/** `down` がこの時間以上続いたら、閉じたままとみなす。 */
export const DOWN_LONG_MS = 60_000
const POLL_MS = 10_000

export async function fetchOuterStatus(): Promise<OuterStatus> {
  try {
    const res = await apiFetch(`${API_BASE}/health`)
    // /health は内側が落ちていると 503 でも本文を返す
    return parseOuterStatus(await res.json())
  } catch {
    return 'unknown'
  }
}

/** 公開データの準備の状態。出来るまで（`ok` になるまで）10 秒ごとに読み直し、`down` が
 * `DOWN_LONG_MS` 続いたら `down_long`（閉じたまま）にする。 */
export function useOuterStatus(): OuterStatus {
  const [status, setStatus] = useState<OuterStatus>('unknown')
  useEffect(() => {
    let live = true
    let downSince: number | null = null
    let timer: ReturnType<typeof setTimeout> | undefined
    const tick = async () => {
      let s = await fetchOuterStatus()
      if (s === 'down') {
        downSince = downSince ?? Date.now()
        if (Date.now() - downSince >= DOWN_LONG_MS) s = 'down_long'
      } else {
        downSince = null
      }
      if (!live) return
      setStatus(s)
      if (s !== 'ok') timer = setTimeout(() => void tick(), POLL_MS)
    }
    void tick()
    return () => {
      live = false
      if (timer) clearTimeout(timer)
    }
  }, [])
  return status
}
