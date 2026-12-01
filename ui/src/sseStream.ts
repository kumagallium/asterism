// `EventSource` の替え（P0 Step 4c）。ヘッダを足せる `fetch` のストリームで SSE を読む。
//
// `EventSource` は要求のヘッダを足せないので、鍵の要る口（`/api/jobs/{id}/stream`）に使えない。
// ここは **今の `EventSource` と同じ動き**にそろえる:
//  - 200 で `text/event-stream` のときだけ開く。それ以外（401・404・別の型）は再接続せず、
//    そのまま終わり（`onFatal`）。`EventSource` の「接続の失敗」と同じ。
//  - 途中で切れたら（本文の終わり・通信の失敗）、`retry` の時間（既定 3 秒）のあとに繋ぎ直す。
//    **サーバは毎回、最初から再生する**（今のサーバは `id:` を付けず `Last-Event-ID` を見ない）ので、
//    繋ぎ直すとイベントが先頭から届き直す。`id:` が来たときだけ `Last-Event-ID` を付け直す
//    （仕様どおり。今は付かない）。
//  - 名前の無いイベントは `message`。コメント行（`:`）は無視。`close()` で止める。
// 鍵は `apiFetch` と同じ道（`withAuth`）で足す。

import { withAuth } from './apiFetch'

export interface SseHandlers {
  /** 1 つのイベントが揃った（空行で区切られた）とき。`name` が無ければ `message`。 */
  onEvent: (name: string, data: string, lastEventId: string) => void
  /** 繋がった（200・`text/event-stream`）。再接続でも毎回呼ぶ。 */
  onOpen?: () => void
  /** 切れて、繋ぎ直しを待つ（`EventSource` の readyState が CONNECTING の間）。 */
  onReconnecting?: () => void
  /** 繋ぎ直さず終わった（200 以外・別の型）。`EventSource` の CLOSED と同じ。 */
  onFatal?: (reason: string) => void
}

export interface SseConnection {
  close: () => void
}

const DEFAULT_RETRY_MS = 3000

export function openSse(url: string, handlers: SseHandlers): SseConnection {
  let closed = false
  let controller: AbortController | null = null
  let retryMs = DEFAULT_RETRY_MS
  let lastId = ''
  let timer: ReturnType<typeof setTimeout> | null = null

  const wait = (ms: number) =>
    new Promise<void>((resolve) => {
      timer = setTimeout(resolve, ms)
    })

  async function run(): Promise<void> {
    while (!closed) {
      controller = new AbortController()
      let fatal: string | null = null
      try {
        const headers: Record<string, string> = {
          Accept: 'text/event-stream',
          'Cache-Control': 'no-cache',
        }
        if (lastId) headers['Last-Event-ID'] = lastId
        const res = await fetch(url, { ...withAuth({ headers }), signal: controller.signal })
        const type = res.headers.get('content-type') ?? ''
        if (res.status !== 200 || !type.toLowerCase().startsWith('text/event-stream') || !res.body) {
          fatal = `status ${res.status}`
        } else {
          handlers.onOpen?.()
          await readFrames(res.body)
        }
      } catch {
        if (closed) return
      }
      if (closed) return
      if (fatal) {
        handlers.onFatal?.(fatal)
        return
      }
      handlers.onReconnecting?.()
      await wait(retryMs)
    }
  }

  async function readFrames(body: ReadableStream<Uint8Array>): Promise<void> {
    const reader = body.getReader()
    const decoder = new TextDecoder()
    let buffer = ''
    let name = ''
    let data: string[] = []
    const dispatch = () => {
      if (data.length > 0 || name) {
        handlers.onEvent(name || 'message', data.join('\n'), lastId)
      }
      name = ''
      data = []
    }
    for (;;) {
      const { value, done } = await reader.read()
      if (done) return
      buffer += decoder.decode(value, { stream: true })
      // 行の区切りは \n・\r\n・\r。末尾の \r は次の \n と対かもしれないので持ち越す
      const hold = buffer.endsWith('\r') ? '\r' : ''
      const parts = (hold ? buffer.slice(0, -1) : buffer).split(/\r\n|\n|\r/)
      buffer = (parts.pop() ?? '') + hold
      for (const line of parts) {
        if (line === '') {
          dispatch()
          continue
        }
        if (line.startsWith(':')) continue
        const i = line.indexOf(':')
        const field = i < 0 ? line : line.slice(0, i)
        let val = i < 0 ? '' : line.slice(i + 1)
        if (val.startsWith(' ')) val = val.slice(1)
        if (field === 'event') name = val
        else if (field === 'data') data.push(val)
        else if (field === 'id' && !val.includes('\0')) lastId = val
        else if (field === 'retry' && /^\d+$/.test(val)) retryMs = Number(val)
      }
    }
  }

  void run()

  return {
    close: () => {
      closed = true
      if (timer) clearTimeout(timer)
      controller?.abort()
    },
  }
}
