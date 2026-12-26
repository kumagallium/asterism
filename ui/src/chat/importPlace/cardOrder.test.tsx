// 窓口 2 枚の並び。決め方（関数）と、「取り込み」の場所に出る姿（renderToStaticMarkup・単一ユーザーモード）。
import { useState } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { GraphiumLocation } from './graphiumSearch'

const env = vi.hoisted(() => ({
  single: true,
  loaded: true,
  registered: false,
  located: undefined as { script: string | null; root: string | null; userHome: string } | undefined,
}))
vi.mock('../../appSettings', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../appSettings')>()),
  isAppSettingsServerMode: () => env.single,
  isAppSettingsLoaded: () => env.loaded,
  getServerSetting: (key: string) => (key === 'mcpServers' && env.registered ? { graphium: { enabled: true } } : undefined),
}))
vi.mock('./graphiumSearch', async (importOriginal) => ({
  ...(await importOriginal<typeof import('./graphiumSearch')>()),
  lastLocation: () => env.located,
}))

import '../../i18n'
import { ImportPlace } from '../ImportPlace'
import { decideOrder, isFolded, isSettled, useCardOrder, type CardOrder, type OrderInput } from './cardOrder'

const HOME = '/Users/baker'
const missing: GraphiumLocation = { script: null, root: null, userHome: HOME }
const vaultOnly: GraphiumLocation = { ...missing, root: `${HOME}/Documents/Graphium` }
const found: GraphiumLocation = { ...vaultOnly, script: '/Applications/Graphium.app/graphium-mcp.mjs' }

describe('並びの決め方', () => {
  const now = (over: Partial<OrderInput> = {}): OrderInput => ({
    ready: true,
    single: true,
    registered: false,
    noKey: false,
    located: missing,
    searched: true,
    waited: false,
    ...over,
  })
  /** 状態が順に変わったときの、それぞれの並び。DOM の無い試験なので、描いている途中の setState で描き直しを通す。 */
  const orders = (...steps: OrderInput[]) => {
    const seen: (CardOrder | null)[] = []
    function Probe() {
      const [i, setI] = useState(0)
      const order = useCardOrder(steps[i])
      seen.splice(i, 1, order)
      if (i < steps.length - 1) setI(i + 1)
      return null
    }
    renderToStaticMarkup(<Probe />)
    return seen
  }
  it('アプリが見つからない・探せなかったときは「ファイルを置く」が先（vault のフォルダだけあっても同じ）', () => {
    expect(decideOrder(now())).toBe('files')
    expect(decideOrder(now({ located: vaultOnly }))).toBe('files')
    expect(decideOrder(now({ located: null }))).toBe('files')
  })
  it('見つかった人・つないである人の並びは変えない', () => {
    expect(decideOrder(now({ located: found }))).toBe('graphium')
    expect(decideOrder(now({ located: { ...found, root: null } }))).toBe('graphium')
    expect(decideOrder(now({ registered: true }))).toBe('graphium')
  })
  it('「ファイルを置く」にボタンが出ない・Graphium の札が出ないときも、前からの並び', () => {
    expect(decideOrder(now({ noKey: true }))).toBe('graphium')
    expect(decideOrder(now({ single: false }))).toBe('graphium')
  })
  it('設定を読み終え、探し終えるまでは決めない。待つ時間を過ぎたら前からの並び', () => {
    expect(decideOrder(now({ ready: false }))).toBeNull()
    expect(decideOrder(now({ located: undefined }))).toBeNull()
    expect(decideOrder(now({ ready: false, waited: true }))).toBe('graphium')
    expect(decideOrder(now({ located: undefined, waited: true }))).toBe('graphium')
    // つないである人・複数ユーザーのサーバでは、探す結果を待たない
    expect(decideOrder(now({ registered: true, located: undefined }))).toBe('graphium')
    expect(decideOrder(now({ single: false, located: undefined }))).toBe('graphium')
  })
  it('1 度決めた並びは変わらない（つなぐ準備で登録が書かれた・設定で外した・あとから見つかった）', () => {
    expect(orders(now(), now({ registered: true }))).toEqual(['files', 'files'])
    expect(orders(now({ registered: true, searched: false }), now())).toEqual(['graphium', 'graphium'])
    expect(orders(now({ located: undefined, searched: false }), now(), now({ located: found }))).toEqual([null, 'files', 'files'])
  })
  it('前に開いたときの結果ですぐ描く。その並びは仮で、今回の結果が返ったときに決める', () => {
    const before = { searched: false }
    expect(orders(now(before), now(), now({ located: found }))).toEqual(['files', 'files', 'files'])
    // そのあいだに Graphium を入れた・消した
    expect(orders(now(before), now({ located: found }), now())).toEqual(['files', 'graphium', 'graphium'])
    expect(orders(now({ ...before, located: found }), now(), now({ registered: true }))).toEqual(['graphium', 'files', 'files'])
  })
  it('仮の並びを決めるのは、今回の結果が返るか、待つ時間を過ぎたとき。見つかるかで変わらない人はすぐ決める', () => {
    const before = now({ searched: false })
    expect(isSettled(before)).toBe(false)
    expect(isSettled({ ...before, located: found })).toBe(false)
    expect(isSettled({ ...before, searched: true })).toBe(true)
    expect(isSettled({ ...before, waited: true })).toBe(true)
    expect(isSettled({ ...before, registered: true })).toBe(true)
    expect(isSettled({ ...before, single: false })).toBe(true)
    expect(isSettled({ ...before, noKey: true })).toBe(true)
  })
  it('畳むのは「ファイルを置く」が先のときだけ。見つかった・つないだ・開いた・失敗した・鍵が無いなら畳まない', () => {
    const o = { order: 'files' as const, registered: false, noKey: false, located: missing, opened: false, failed: false }
    expect(isFolded(o)).toBe(true)
    expect(isFolded({ ...o, located: null })).toBe(true)
    expect(isFolded({ ...o, order: 'graphium' })).toBe(false)
    expect(isFolded({ ...o, order: null })).toBe(false)
    expect(isFolded({ ...o, located: found })).toBe(false)
    expect(isFolded({ ...o, registered: true })).toBe(false)
    expect(isFolded({ ...o, opened: true })).toBe(false)
    expect(isFolded({ ...o, failed: true })).toBe(false)
    expect(isFolded({ ...o, noKey: true })).toBe(false)
  })
})

describe('「取り込み」の窓口', () => {
  const noop = () => {}
  const place = (over: Partial<Parameters<typeof ImportPlace>[0]> = {}) =>
    renderToStaticMarkup(
      <ImportPlace
        datasets={[]}
        proposed={[]}
        status="ok"
        onRetry={noop}
        busy={false}
        noKey={false}
        sourceHome={null}
        onAttach={noop}
        onAttachFromSource={async () => true}
        onOpenDataset={noop}
        lang="ja"
        {...over}
      />,
    )
  /** 出ている札の順（DOM の順＝Tab と読み上げの順）。 */
  const order = (html: string) => [...html.matchAll(/<section class="imp-card" data-testid="(import-attach|import-graphium)"/g)].map((m) => m[1])
  /** 主役の色のボタン。 */
  const primary = (html: string) => [...html.matchAll(/<button[^>]*class="btn btn--sm"[^>]*data-testid="([^"]+)"/g)].map((m) => m[1])
  const hidden = (html: string) => html.includes('class="imp-cards is-waiting"')

  beforeEach(() => {
    env.single = true
    env.loaded = true
    env.registered = false
    env.located = undefined
  })

  it('見つからない: 「ファイルを置く」が先・欄は出ない・主役の色は「この PC のファイル」だけ', () => {
    env.located = missing
    const html = place()
    expect(order(html)).toEqual(['import-attach', 'import-graphium'])
    expect(primary(html)).toEqual(['import-attach-local'])
    expect(html).toContain('場所を入れてつなぐ')
    expect(html).not.toContain('imp-form')
    expect(html).not.toContain('import-graphium-go')
    expect(hidden(html)).toBe(false)
  })
  it('見つかった: Graphium が先・主役の色は「つなぐ」だけ', () => {
    env.located = found
    const html = place()
    expect(order(html)).toEqual(['import-graphium', 'import-attach'])
    expect(primary(html)).toEqual(['import-graphium-go'])
    expect(html).not.toContain('import-graphium-open')
    expect(hidden(html)).toBe(false)
  })
  it('つないである: 探した結果を待たずに出す・主役の色は「取り込む」だけ', () => {
    env.registered = true
    const html = place()
    expect(order(html)).toEqual(['import-graphium', 'import-attach'])
    expect(primary(html)).toEqual(['import-graphium-go'])
    expect(html).toContain('取り込む')
    expect(hidden(html)).toBe(false)
  })
  it('設定を読み終えるまで・初めて探し終えるまでは、場所を取ったまま隠す', () => {
    expect(hidden(place())).toBe(true)
    env.located = missing
    env.loaded = false
    expect(hidden(place())).toBe(true)
  })
  it('複数ユーザーのサーバ: 「ファイルを置く」だけ。設定を読み終えたら、探すのを待たずに出す', () => {
    env.single = false
    const html = place()
    expect(order(html)).toEqual(['import-attach'])
    expect(html).toContain('この PC のファイル')
    expect(primary(html)).toEqual([])
    expect(hidden(html)).toBe(false)
  })
  it('鍵が無い: 「ファイルを置く」にボタンが無いので、Graphium が先・畳まない', () => {
    env.located = missing
    const html = place({ noKey: true })
    expect(order(html)).toEqual(['import-graphium', 'import-attach'])
    expect(html).toContain('import-graphium-script')
    expect(html).not.toContain('import-graphium-open')
  })
})
