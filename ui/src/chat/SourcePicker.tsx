// 取り込み元のファイルの一覧のダイアログ（📎 →「〈サーバ名〉のファイル」）。開いたら MCP サーバの表と論文のファイルを取り、
// 名前で探し・種類で絞り・まとめて選んで、選んだ id を `onAttach` に渡す。Escape で閉じる。
import { useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { ATTACH_EXTS, addIds, extLabel, filterItems, formatSize, kindOf, rangeIds, removeIds, type KindFilter } from './sourcePickerUtil'
import { fetchSourceItems, type SourceItem } from './chatApi'
import { ThemesApiError } from '../themes/themesApi'

export type PickerState =
  | { phase: 'loading' }
  | { phase: 'error'; message: string }
  | { phase: 'ready'; items: SourceItem[]; truncated?: boolean }

const KINDS: KindFilter[] = ['all', 'table', 'document']

function dateOf(s: string, lang: string): string {
  const d = new Date(s)
  return Number.isNaN(d.getTime()) ? '' : d.toLocaleDateString(lang)
}

export interface SourcePickerViewProps {
  server: string
  state: PickerState
  selected: string[]
  busy: boolean
  /** 名前で探す語。 */
  query: string
  /** 種類の絞り込み。 */
  kind: KindFilter
  onQuery: (q: string) => void
  onKind: (k: KindFilter) => void
  /** 1 行の ☑。`range` は Shift を押しながら（直前に触った行からここまで）。 */
  onToggle: (id: string, range: boolean) => void
  /** 見えている行を全部選ぶ（`on`）／全部外す。 */
  onToggleVisible: (ids: string[], on: boolean) => void
  /** 選択を全部外す。 */
  onClear: () => void
  onAttach: () => void
  onClose: () => void
}

/** 見た目だけ（状態は持たない）。 */
export function SourcePickerView(p: SourcePickerViewProps) {
  const { server, state, selected, busy, query, kind } = p
  const { t, i18n } = useTranslation('chat')
  const items = state.phase === 'ready' ? state.items : []
  const visible = filterItems(items, query, kind)
  const visibleIds = visible.map((it) => it.id)
  const chosen = new Set(selected)
  const visibleChosen = visibleIds.filter((id) => chosen.has(id)).length
  const allOn = visible.length > 0 && visibleChosen === visible.length
  const count = (k: KindFilter) => filterItems(items, query, k).length
  return (
    <div className="source-picker-overlay" onMouseDown={(e) => e.target === e.currentTarget && p.onClose()}>
      <div className="source-picker" role="dialog" aria-modal="true" aria-label={t('sourcePicker.title')} data-testid="source-picker">
        <div className="source-picker-head">
          <h2>{t('sourcePicker.title')}</h2>
          <span className="source-picker-from">{t('sourcePicker.from', { server })}</span>
        </div>
        {items.length > 0 && (
          <div className="source-picker-tools">
            <input
              type="search"
              className="source-picker-search"
              data-testid="source-picker-search"
              value={query}
              autoFocus
              aria-label={t('sourcePicker.searchLabel')}
              placeholder={t('sourcePicker.searchPlaceholder')}
              onChange={(e) => p.onQuery(e.target.value)}
            />
            <div className="source-picker-kinds" role="group" aria-label={t('sourcePicker.kindLabel')}>
              {KINDS.map((k) => (
                <button key={k} type="button" className="source-picker-kind" aria-pressed={kind === k} data-testid={`source-picker-kind-${k}`} onClick={() => p.onKind(k)}>
                  {t(`sourcePicker.kind.${k}`)}
                  <span className="source-picker-kind-n">{count(k)}</span>
                </button>
              ))}
            </div>
            <div className="source-picker-bulk">
              <label>
                <input
                  type="checkbox"
                  data-testid="source-picker-all"
                  checked={allOn}
                  disabled={busy || visible.length === 0}
                  ref={(el) => {
                    if (el) el.indeterminate = visibleChosen > 0 && !allOn
                  }}
                  onChange={() => p.onToggleVisible(visibleIds, !allOn)}
                />
                <span>{t('sourcePicker.selectVisible', { n: visible.length })}</span>
              </label>
              <span className="source-picker-hint">{t('sourcePicker.shiftHint')}</span>
            </div>
          </div>
        )}
        <div className="source-picker-body">
          {state.phase === 'loading' && <p className="chat-note-line" data-testid="source-picker-loading">{t('sourcePicker.loading')}</p>}
          {state.phase === 'error' && (
            <p className="promote-err" role="alert" data-testid="source-picker-error">
              {state.message}
            </p>
          )}
          {state.phase === 'ready' && items.length === 0 && <p className="chat-note-line" data-testid="source-picker-empty">{t('sourcePicker.empty')}</p>}
          {items.length > 0 && visible.length === 0 && <p className="chat-note-line" data-testid="source-picker-nomatch">{t('sourcePicker.noMatch')}</p>}
          {visible.length > 0 && (
            <ul className="source-picker-list">
              {visible.map((it) => (
                <li key={it.id}>
                  <label>
                    <input
                      type="checkbox"
                      checked={chosen.has(it.id)}
                      disabled={busy}
                      onChange={(e) => p.onToggle(it.id, (e.nativeEvent as MouseEvent).shiftKey === true)}
                    />
                    <span className={`source-picker-ext source-picker-ext--${kindOf(it.name)}`}>{extLabel(it.name)}</span>
                    <span className="source-picker-name">
                      {it.name}
                      {it.folder && <span className="source-picker-folder">{it.folder}</span>}
                    </span>
                    <span className="source-picker-meta">
                      {it.size !== null && formatSize(it.size)}
                      {it.uploadedAt && ` ${dateOf(it.uploadedAt, i18n.language)}`}
                    </span>
                  </label>
                </li>
              ))}
            </ul>
          )}
          {state.phase === 'ready' && state.truncated && (
            <p className="chat-note-line" data-testid="source-picker-truncated">
              {t('sourcePicker.truncated', { n: items.length })}
            </p>
          )}
        </div>
        <div className="source-picker-foot">
          <span className="source-picker-count" data-testid="source-picker-count" aria-live="polite">
            {selected.length > 0 && t('sourcePicker.selected', { n: selected.length })}
            {selected.length > 0 && (
              <button type="button" className="source-picker-clear" disabled={busy} onClick={p.onClear}>
                {t('sourcePicker.clear')}
              </button>
            )}
          </span>
          <button type="button" className="btn btn--sm btn--ghost" onClick={p.onClose}>
            {t('sourcePicker.cancel')}
          </button>
          <button type="button" className="btn btn--sm btn--primary" data-testid="source-picker-attach" disabled={busy || selected.length === 0} onClick={p.onAttach}>
            {t('sourcePicker.attach')}
          </button>
        </div>
      </div>
    </div>
  )
}

export function SourcePicker({ server, onAttach, onClose }: { server: string; onAttach: (ids: string[], names: string[]) => Promise<boolean>; onClose: () => void }) {
  const { t } = useTranslation('chat')
  const [state, setState] = useState<PickerState>({ phase: 'loading' })
  const [selected, setSelected] = useState<string[]>([])
  const [busy, setBusy] = useState(false)
  const [query, setQuery] = useState('')
  const [kind, setKind] = useState<KindFilter>('all')
  // Shift の範囲選択の起点（直前に触った行）。
  const anchor = useRef<string | null>(null)

  useEffect(() => {
    let live = true
    fetchSourceItems(server, ATTACH_EXTS).then(
      (list) => live && setState({ phase: 'ready', items: list.items, truncated: list.truncated }),
      (e: unknown) => live && setState({ phase: 'error', message: e instanceof ThemesApiError && e.detail ? e.detail : t('sourcePicker.failed') }),
    )
    return () => {
      live = false
    }
  }, [server, t])
  useEffect(() => {
    const h = (e: KeyboardEvent) => e.key === 'Escape' && onClose()
    document.addEventListener('keydown', h)
    return () => document.removeEventListener('keydown', h)
  }, [onClose])

  const items = state.phase === 'ready' ? state.items : []
  return (
    <SourcePickerView
      server={server}
      state={state}
      selected={selected}
      busy={busy}
      query={query}
      kind={kind}
      onQuery={setQuery}
      onKind={setKind}
      onToggle={(id, range) => {
        const on = !selected.includes(id)
        const ids = range ? rangeIds(filterItems(items, query, kind).map((i) => i.id), anchor.current, id) : [id]
        anchor.current = id
        setSelected((cur) => (on ? addIds(cur, ids) : removeIds(cur, ids)))
      }}
      onToggleVisible={(ids, on) => setSelected((cur) => (on ? addIds(cur, ids) : removeIds(cur, ids)))}
      onClear={() => setSelected([])}
      onClose={onClose}
      onAttach={() => {
        setBusy(true)
        const names = selected.map((id) => items.find((i) => i.id === id)?.name ?? id)
        void onAttach(selected, names).then((ok) => {
          setBusy(false)
          if (ok) onClose()
        })
      }}
    />
  )
}
