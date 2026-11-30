// 取り込み元のファイルの一覧で使う定数と整形・絞り込み・選択の計算。
/** `chat_attach.TABLE_EXTS` と同じ（ドット付き小文字）。後ろの 3 つは装置が出力したテキスト。 */
export const TABLE_EXTS = ['.csv', '.tsv', '.xlsx', '.xls', '.json', '.txt', '.dat', '.asc']
/** `chat_attach.DOCUMENT_EXTS` と同じ（論文: PDF・Word・JATS XML）。 */
export const DOCUMENT_EXTS = ['.pdf', '.docx', '.xml']
/** 📎 で添えられるもの（表と論文）。 */
export const ATTACH_EXTS = [...TABLE_EXTS, ...DOCUMENT_EXTS]

/** 大きさを KB / MB で。 */
export function formatSize(n: number): string {
  if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`
  return `${Math.max(1, Math.round(n / 1024))} KB`
}

/** 添える名前が全部論文か（論文は AI を使わないので、AI 未設定でも送れる）。 */
export function allDocumentNames(names: string[]): boolean {
  return names.length > 0 && names.every((n) => DOCUMENT_EXTS.some((e) => n.toLowerCase().endsWith(e)))
}

/** 一覧の種類の絞り込み。 */
export type KindFilter = 'all' | 'table' | 'document'

/** 名前から種類を決める（表でなければ論文。一覧には表と論文しか来ない）。 */
export function kindOf(name: string): 'table' | 'document' {
  const lower = name.toLowerCase()
  return TABLE_EXTS.some((e) => lower.endsWith(e)) ? 'table' : 'document'
}

/** 行に出す拡張子の印（`.xlsx` → `XLSX`）。拡張子が無ければ空。 */
export function extLabel(name: string): string {
  const m = /\.([A-Za-z0-9]{1,5})$/.exec(name)
  return m ? m[1].toUpperCase() : ''
}

/** 比べる前に、全角・半角と大文字・小文字の違いを消す。 */
function fold(s: string): string {
  return s.normalize('NFKC').toLowerCase()
}

/**
 * 名前（とフォルダ）で絞る。検索語は空白で区切り、全部の語を含む行だけ残す。並びは変えない。
 */
export function filterItems<T extends { name: string; folder: string | null }>(items: T[], query: string, kind: KindFilter): T[] {
  const words = fold(query).split(/\s+/).filter(Boolean)
  return items.filter((it) => {
    if (kind !== 'all' && kindOf(it.name) !== kind) return false
    if (words.length === 0) return true
    const hay = fold(`${it.name} ${it.folder ?? ''}`)
    return words.every((w) => hay.includes(w))
  })
}

/** 見えている行のうち、`anchor` から `target` まで（両端を含む）の id。どちらかが見えていなければ `target` だけ。 */
export function rangeIds(visibleIds: string[], anchor: string | null, target: string): string[] {
  const a = anchor === null ? -1 : visibleIds.indexOf(anchor)
  const b = visibleIds.indexOf(target)
  if (a < 0 || b < 0) return [target]
  return visibleIds.slice(Math.min(a, b), Math.max(a, b) + 1)
}

/** 選択に足す（順序は足した順・重複なし）。 */
export function addIds(selected: string[], ids: string[]): string[] {
  const have = new Set(selected)
  return [...selected, ...ids.filter((id) => !have.has(id))]
}

/** 選択から外す。 */
export function removeIds(selected: string[], ids: string[]): string[] {
  const drop = new Set(ids)
  return selected.filter((id) => !drop.has(id))
}
