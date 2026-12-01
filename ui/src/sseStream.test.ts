// 取り込みの進み具合の読み手（fetch のストリーム）: 今の EventSource と同じ動きかを確かめる。
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { openSse } from './sseStream'
import { subscribeJob } from './api'

const enc = new TextEncoder()

function sseResponse(chunks: string[], status = 200, type = 'text/event-stream'): Response {
  const body = new ReadableStream<Uint8Array>({
    start(c) {
      for (const ch of chunks) c.enqueue(enc.encode(ch))
      c.close()
    },
  })
  return new Response(status === 200 ? body : null, { status, headers: { 'content-type': type } })
}

const store = new Map<string, string>()
beforeEach(() => {
  vi.useFakeTimers()
  store.clear()
  vi.stubGlobal('sessionStorage', {
    getItem: (k: string) => store.get(k) ?? null,
    setItem: (k: string, v: string) => void store.set(k, v),
    removeItem: (k: string) => void store.delete(k),
  })
})
afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

async function flush() {
  for (let i = 0; i < 20; i++) await Promise.resolve()
}

describe('openSse', () => {
  it('鍵を足して GET する・名前つきのイベントと行の区切りの揺れを読む', async () => {
    store.set('asterism.apiToken', 'k1')
    const f = vi.fn(async () =>
      sseResponse(['event: started\r\ndata: {"a":1}\r\n\r\n', ': hb\n\nevent: running\ndata: {"m"', ':"x"}\n\n']),
    )
    vi.stubGlobal('fetch', f)
    const seen: Array<[string, string]> = []
    const c = openSse('/api/jobs/j1/stream', { onEvent: (n, d) => seen.push([n, d]) })
    await flush()
    c.close()
    expect(seen).toEqual([
      ['started', '{"a":1}'],
      ['running', '{"m":"x"}'],
    ])
    const [url, init] = f.mock.calls[0] as unknown as [string, RequestInit]
    expect(url).toBe('/api/jobs/j1/stream')
    expect((init.headers as Record<string, string>)['X-Asterism-Token']).toBe('k1')
    expect((init.headers as Record<string, string>)['Accept']).toBe('text/event-stream')
  })

  it('切れたら 3 秒後に繋ぎ直す（サーバが最初から再生する）。id が来たら Last-Event-ID を付ける', async () => {
    const calls: Array<Record<string, string>> = []
    let n = 0
    vi.stubGlobal(
      'fetch',
      vi.fn(async (_u: string, init: RequestInit) => {
        calls.push(init.headers as Record<string, string>)
        n += 1
        return n === 1
          ? sseResponse(['id: 7\nevent: started\ndata: {}\n\n']) // ここで本文が終わる＝切れる
          : sseResponse(['id: 8\nevent: done\ndata: {"result":1}\n\n'])
      }),
    )
    const seen: string[] = []
    let reconnecting = 0
    const c = openSse('/api/jobs/j/stream', {
      onEvent: (name) => seen.push(name),
      onReconnecting: () => (reconnecting += 1),
    })
    await flush()
    expect(seen).toEqual(['started'])
    expect(n).toBe(1)
    await vi.advanceTimersByTimeAsync(2999)
    expect(n).toBe(1) // まだ繋ぎ直さない
    await vi.advanceTimersByTimeAsync(2)
    await flush()
    expect(n).toBe(2)
    expect(reconnecting).toBeGreaterThanOrEqual(1)
    expect(calls[0]['Last-Event-ID']).toBeUndefined()
    expect(calls[1]['Last-Event-ID']).toBe('7')
    c.close()
  })

  it('401・404・別の型は繋ぎ直さず終わる（EventSource の CLOSED と同じ）', async () => {
    for (const [status, type] of [[401, 'application/json'], [404, 'application/json'], [200, 'application/json']] as const) {
      const f = vi.fn(async () => sseResponse([], status, type))
      vi.stubGlobal('fetch', f)
      const fatal = vi.fn()
      const c = openSse('/api/jobs/j/stream', { onEvent: () => {}, onFatal: fatal })
      await flush()
      await vi.advanceTimersByTimeAsync(10000)
      expect(fatal).toHaveBeenCalledTimes(1)
      expect(f).toHaveBeenCalledTimes(1)
      c.close()
    }
  })

  it('通信の失敗は繋ぎ直す・close() のあとは繋がない', async () => {
    let n = 0
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        n += 1
        throw new TypeError('network')
      }),
    )
    const c = openSse('/x', { onEvent: () => {} })
    await flush()
    await vi.advanceTimersByTimeAsync(3100)
    await flush()
    expect(n).toBe(2)
    c.close()
    await vi.advanceTimersByTimeAsync(10000)
    expect(n).toBe(2)
  })
})

describe('subscribeJob（fetch のストリーム）', () => {
  it('started→running→done を今までと同じ順で渡し、done で止まる', async () => {
    const f = vi.fn(async () =>
      sseResponse([
        'event: started\ndata: {}\n\n',
        'event: running\ndata: {"message":"phase1","done":1,"total":2}\n\n',
        'event: heartbeat\ndata: {"status":"running"}\n\n',
        'event: done\ndata: {"result":{"ok":true}}\n\n',
      ]),
    )
    vi.stubGlobal('fetch', f)
    const log: string[] = []
    subscribeJob<{ ok: boolean }>('j9', {
      onStatus: (m) => log.push(`status:${m}`),
      onDone: (r) => log.push(`done:${r.ok}`),
      onError: (m) => log.push(`error:${m}`),
      onPulse: () => log.push('pulse'),
      onRunning: (d) => log.push(`running:${d.done}/${d.total}`),
    })
    await flush()
    await vi.advanceTimersByTimeAsync(10000)
    expect(log).toEqual([
      'pulse', 'status:started',
      'pulse', 'running:1/2', 'status:phase1',
      'pulse',
      'pulse', 'done:true',
    ])
    expect(f).toHaveBeenCalledTimes(1) // done のあとは繋ぎ直さない
  })

  it('途中で切れても繋ぎ直して、最初から再生された結果を受け取る', async () => {
    let n = 0
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        n += 1
        return n === 1
          ? sseResponse(['event: started\ndata: {}\n\n'])
          : sseResponse(['event: started\ndata: {}\n\n', 'event: done\ndata: {"result":5}\n\n'])
      }),
    )
    const done = vi.fn()
    const err = vi.fn()
    subscribeJob<number>('j', { onDone: done, onError: err })
    await flush()
    await vi.advanceTimersByTimeAsync(3100)
    await flush()
    expect(done).toHaveBeenCalledWith(5)
    expect(err).not.toHaveBeenCalled()
  })

  it('サーバの error イベントは致命・401 は connection lost', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => sseResponse(['event: error\ndata: {"message":"boom"}\n\n'])))
    const err = vi.fn()
    subscribeJob('j', { onDone: () => {}, onError: err })
    await flush()
    expect(err).toHaveBeenCalledWith('boom')

    vi.stubGlobal('fetch', vi.fn(async () => sseResponse([], 401, 'application/json')))
    const err2 = vi.fn()
    subscribeJob('j', { onDone: () => {}, onError: err2 })
    await flush()
    expect(err2).toHaveBeenCalledWith('connection lost')
  })

  it('close() で止まる（サーバのジョブは走り続ける・cancel とは別）', async () => {
    let n = 0
    vi.stubGlobal('fetch', vi.fn(async () => { n += 1; return sseResponse(['event: started\ndata: {}\n\n']) }))
    const h = subscribeJob('j', { onDone: () => {}, onError: () => {} })
    await flush()
    h.close()
    await vi.advanceTimersByTimeAsync(20000)
    expect(n).toBe(1)
  })
})
