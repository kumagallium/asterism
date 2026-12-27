// 「Graphium とつなぐ」の起動ファイルと vault を機械で探す。最後の結果は画面の部品の外（モジュール）に控える。
// ImportPlace は場所を移るたびに作り直されるので、控えが無いと、開くたびに探し終えるまで札の並びが決まらない。
import { GRAPHIUM_PRESET, locatePreset } from '../../settings/mcpPresets'

export interface GraphiumLocation {
  script: string | null
  root: string | null
  /** 利用者のホーム（入力欄の `~/` を直すのにも使う）。 */
  userHome: string
}

let last: GraphiumLocation | undefined

/** 前に探した結果（まだ 1 度も探し終えていなければ undefined）。 */
export const lastLocation = (): GraphiumLocation | undefined => last

/** 探して、結果を控える。探せなかったとき（口が失敗した）は null を返し、控えは前のまま残す。 */
export async function searchGraphium(): Promise<GraphiumLocation | null> {
  try {
    const { script, root, userHome } = await locatePreset(GRAPHIUM_PRESET)
    last = { script, root, userHome }
    return last
  } catch {
    return null
  }
}
