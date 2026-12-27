// 窓口 2 枚（Graphium とつなぐ・ファイルを置く）の並び。
// まだつないでいなくて、Graphium のアプリが見つからない人には、「ファイルを置く」を先に出し、Graphium の札は
// 畳む（押すと欄が開く）。見つかる人・つないである人の並びは変えない。
import { useEffect, useState } from 'react'
import type { GraphiumLocation } from './graphiumSearch'

export type CardOrder = 'graphium' | 'files'

/** 並びが決まるまで札を描かずに待つ長さ（ms）。過ぎたら、前からの並びで「探しています…」を出す。 */
export const ORDER_WAIT_MS = 500

export interface OrderInput {
  /** 設定を読み終えた（それまでは「Graphium とつなぐ」の札が出るかも決まらない）。 */
  ready: boolean
  /** 「Graphium とつなぐ」の札が出る（単一ユーザーモード）。 */
  single: boolean
  /** 設定に Graphium の登録がある。 */
  registered: boolean
  /** 鍵が無い: 「ファイルを置く」にボタンが出ない。 */
  noKey: boolean
  /** 機械で探した結果（undefined=まだ探し終えていない・null=探せなかった）。前に開いたときの結果のこともある。 */
  located: GraphiumLocation | null | undefined
  /** この場所を開いてから探し終えた（それまでの located は、前に開いたときの結果）。 */
  searched: boolean
  /** ORDER_WAIT_MS を過ぎた。 */
  waited: boolean
}

/** 並びが、アプリが見つかるかで変わるか（つないである人・Graphium の札が出ない人・鍵が無い人では変わらない）。 */
const dependsOnSearch = (i: OrderInput): boolean => i.single && !i.registered && !i.noKey

/** 今分かっていることで決まる並び。まだ決められないあいだは null。 */
export function decideOrder(i: OrderInput): CardOrder | null {
  if (!i.ready || (dependsOnSearch(i) && i.located === undefined)) return i.waited ? 'graphium' : null
  // 探せなかったとき（null）も、画面には「見つかりませんでした」と出る。見つからないときと同じに扱う
  return dependsOnSearch(i) && !i.located?.script ? 'files' : 'graphium'
}

/**
 * 並びを決めてよいか。アプリが見つかるかで変わるとき、前に開いたときの結果で描いた並びは仮（そのあいだに Graphium を
 * 入れた人がいる）。今回の結果が返るか、ORDER_WAIT_MS を過ぎたら決める。
 */
export const isSettled = (i: OrderInput): boolean => !dependsOnSearch(i) || i.searched || i.waited

/**
 * 窓口の並び。null のあいだは札を隠しておく（描いてから入れ替えると、開くたびに札が跳ぶ）。
 * 1 度決めた並びは、この場所を離れるまで変えない（つなぐ準備で登録が書かれた瞬間に、札が入れ替わらないように）。
 */
export function useCardOrder(now: Omit<OrderInput, 'waited'>): CardOrder | null {
  const [kept, setKept] = useState<CardOrder | null>(null)
  const [waited, setWaited] = useState(false)
  const input = { ...now, waited }
  const order = kept ?? decideOrder(input)
  if (kept === null && order !== null && isSettled(input)) setKept(order)
  useEffect(() => {
    if (kept !== null) return
    const id = setTimeout(() => setWaited(true), ORDER_WAIT_MS)
    return () => clearTimeout(id)
  }, [kept])
  return order
}

/**
 * Graphium の札を畳むか。見つかった・押して開いた・つなぐのに失敗した（理由と欄を並べて見せる）なら畳まない。
 * 「ファイルを置く」にボタンが無い（鍵が無い）ときも畳まない（押せる主役が窓口から無くなるため）。
 */
export function isFolded(o: {
  order: CardOrder | null
  registered: boolean
  noKey: boolean
  located: GraphiumLocation | null | undefined
  opened: boolean
  failed: boolean
}): boolean {
  return o.order === 'files' && !o.registered && !o.noKey && !o.located?.script && !o.opened && !o.failed
}
