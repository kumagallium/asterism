// 取り込み元の問いの入口（PR「問いの入口」）: 読み取り・まとめ・タブの数・20 行ずつ・「答えて」の引数・用語の行の問い。
// DOM の環境は無いので、hook が useTranslation だけの部品は関数として呼んで onClick を直に押す。
import type { ReactElement, ReactNode } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it, vi } from 'vitest'

vi.mock('react-i18next', async (importOriginal) => ({
  ...(await importOriginal<typeof import('react-i18next')>()),
  useTranslation: () => ({ t: (key: string, o?: Record<string, unknown>) => (o && 'n' in o ? `${key}#${String(o.n)}` : key), i18n: { language: 'ja' } }),
}))

import { A, B, ledger, row } from './graphPlace/fixtures'
import { GraphPlaceSide } from './graphPlace/GraphPlace'
import { TermRow } from './graphPlace/LedgerRows'
import { DEFAULT_FILTER, summarizeTerms } from './graphPlace/ledgerView'
import type { LedgersApi } from './graphPlace/useLedgers'
import { latestGuard, normalizeLedgerQuestions, refreshLedgerQuestions, type LedgerQuestion, type LedgerQuestionSource, type LedgerQuestions } from './ledgerAnswer/ledgerQuestionsApi'
import { LedgerQuestionRow, LedgerQuestionsSection } from './LedgerQuestionsSection'
import { QuestionsPanel } from './QuestionsPanel'
import { askLedgerQuestion, dropStoredLedgerQuestions, indexQuestionsByTerm, ledgerGroups, LEDGER_PAGE, moreShown, questionsForTab, questionTabCounts, sentKey } from './questionsState'
import { EMPTY_SKY, type SkyQuestion } from '../sky/skyApi'

type El = ReactElement<Record<string, unknown>>
const isEl = (n: unknown): n is El => !!n && typeof n === 'object' && 'props' in (n as object)
function byTestId(node: ReactNode, id: string, out: El[] = []): El[] {
  if (Array.isArray(node)) for (const c of node) byTestId(c, id, out)
  else if (isEl(node)) {
    if (node.props['data-testid'] === id) out.push(node)
    byTestId(node.props.children as ReactNode, id, out)
  }
  return out
}
const press = (el: El) => (el.props.onClick as () => void)()

const lq = (i: number, over: Partial<LedgerQuestion> = {}): LedgerQuestion => ({
  name: `lq_makers_t${i}`,
  source: 'graphium',
  op: 'makers',
  term: { id: `t${i}`, name: `語${i}` },
  text: `語${i} を作る手法は`,
  count: i + 1,
  storeName: null,
  ...over,
})
const src = (n: number, source = 'graphium', title = 'Graphium'): LedgerQuestionSource => ({
  source,
  title,
  questions: Array.from({ length: n }, (_, i) => lq(i, { source, name: `lq_${source}_${i}` })),
})
const sq = (over: Partial<SkyQuestion>): SkyQuestion =>
  ({ tool_name: 'q1', title: 'データの問い', mode: 'data', theme_id: null, theme_label: '', answering: 0, knowledge: 0, total_datasets: 1, needs: [], shape: '', ...over }) as SkyQuestion

const panelProps = { sky: EMPTY_SKY, proposed: [], onPick: () => {}, onAsk: async () => true, busy: false }

describe('取り込み元の問いを読む', () => {
  it('壊れた行は捨てる・store_name を持つ・全件の数を数える', () => {
    const out = normalizeLedgerQuestions({
      total: 99,
      sources: [
        { source: 'graphium', title: 'Graphium', questions: [{ name: 'lq_a', source: 'graphium', op: 'kinds', term: { id: 't', name: '語' }, text: '語の一種', count: 2, store_name: 'kq_t_kinds' }, { name: 'lq_b' }, null, { text: 'x', term: { id: 't' } }] },
        { source: 'empty', title: '空', questions: [] },
        { title: '名前なし', questions: [] },
      ],
    })
    expect(out.sources).toHaveLength(1)
    expect(out.total).toBe(1)
    expect(out.sources[0].questions[0]).toMatchObject({ name: 'lq_a', storeName: 'kq_t_kinds', term: { id: 't', name: '語' }, count: 2 })
  })
  it('形が違えば空', () => {
    expect(normalizeLedgerQuestions('x').total).toBe(0)
    expect(normalizeLedgerQuestions({ sources: 3 }).sources).toEqual([])
  })
})

describe('同じ問いを 2 行にしない・タブの数', () => {
  const stored = { ...src(2), questions: [lq(0, { storeName: 'kq_t0_makers' }), lq(1)] }
  const qs = [
    sq({ tool_name: 'kq_t0_makers', mode: 'knowledge', knowledge: 1 }), // 取り込み元がストアに置いた問い → 台帳の行へまとめる
    sq({ tool_name: 'kq_t0_makers', mode: 'knowledge', knowledge: 1, theme_id: 'th1' }), // 話が持つ問いは残す
    sq({ tool_name: 'kq_other', mode: 'knowledge', knowledge: 1 }), // 台帳に対応が無い
    sq({ tool_name: 'd1', answering: 1 }), // データの問い
  ]
  it('mode=knowledge・theme_id なし・store_name と同じ名前だけ除く', () => {
    expect(dropStoredLedgerQuestions(qs, [stored]).map((q) => `${q.tool_name}|${q.theme_id}`)).toEqual(['kq_t0_makers|th1', 'kq_other|null', 'd1|null'])
    expect(dropStoredLedgerQuestions(qs, [src(2)])).toHaveLength(4) // store_name が無ければ何も除かない
  })
  it('問い n / m ＝今の問い＋取り込み元の問い（取り込みの結果の N と同じ）', () => {
    const rest = dropStoredLedgerQuestions(qs, [stored])
    expect(questionTabCounts(rest, 2)).toEqual({ n: 3 + 2, m: 3 + 2 })
    // 取り込んだ直後（今の問いが 0）なら、結果の 1 枚の「答えられる問い N」と同じ N
    expect(questionTabCounts([], 183)).toEqual({ n: 183, m: 183 })
    expect(questionTabCounts([sq({ answering: 0 })], 4)).toEqual({ n: 4, m: 5 })
  })
  it('パネルは除いたあとの行だけを出す（台帳の行は別の節）', () => {
    const html = renderToStaticMarkup(<QuestionsPanel {...panelProps} questions={dropStoredLedgerQuestions(qs, [stored])} ledgerQuestions={[stored]} onAskLedger={() => {}} />)
    expect(html.match(/data-testid="question-row"/g)).toHaveLength(3)
    expect(html.match(/data-testid="ledger-question-row"/g)).toHaveLength(2)
  })
})

describe('「問い」のタブの節', () => {
  it('「答えて」を押すと {source, name, text} が渡る。busy の間・送ったあとは押せない', () => {
    const onAsk = vi.fn()
    const q = lq(3)
    const tree = LedgerQuestionRow({ q, busy: false, sent: false, onAsk })
    press(byTestId(tree, 'ledger-question-ask')[0])
    expect(onAsk).toHaveBeenCalledTimes(1)
    expect(byTestId(LedgerQuestionRow({ q, busy: true, sent: false, onAsk }), 'ledger-question-ask')[0].props.disabled).toBe(true)
    expect(byTestId(LedgerQuestionRow({ q, busy: false, sent: true, onAsk }), 'ledger-question-ask')[0].props.disabled).toBe(true)
  })
  it('1 行＝✓＋文＋件数', () => {
    const html = renderToStaticMarkup(<ul><LedgerQuestionRow q={lq(1)} busy={false} sent={false} onAsk={() => {}} /></ul>)
    expect(html).toContain('✓')
    expect(html).toContain('語1 を作る手法は')
    expect(html).toContain('ledger.note#2')
  })
  it('最初は 20 行・「さらに表示（残り n）」', () => {
    const html = renderToStaticMarkup(<LedgerQuestionsSection sources={[src(45)]} onAskLedger={() => {}} busy={false} />)
    expect(html.match(/data-testid="ledger-question-row"/g)).toHaveLength(LEDGER_PAGE)
    expect(LEDGER_PAGE).toBe(20)
    expect(html).toContain('ledger.more#25')
    const few = renderToStaticMarkup(<LedgerQuestionsSection sources={[src(20)]} onAskLedger={() => {}} busy={false} />)
    expect(few).not.toContain('ledger-questions-more')
  })
  it('取り込み元が 2 つ以上のときだけ名前で小見出し・20 行は取り込み元をまたいで数える', () => {
    const one = renderToStaticMarkup(<LedgerQuestionsSection sources={[src(2)]} onAskLedger={() => {}} busy={false} />)
    expect(one).not.toContain('chat-questions-sub')
    const two = renderToStaticMarkup(<LedgerQuestionsSection sources={[src(15), src(15, 'lab', 'Lab')]} onAskLedger={() => {}} busy={false} />)
    expect(two).toContain('>Graphium<')
    expect(two).toContain('>Lab<')
    expect(two.match(/data-testid="ledger-question-row"/g)).toHaveLength(20)
    expect(two).toContain('ledger.more#10')
  })
  it('空は、今の問い・提案・取り込み元の問いが全部 0 のときだけ', () => {
    const empty = renderToStaticMarkup(<QuestionsPanel {...panelProps} questions={[]} />)
    expect(empty).toContain('empty')
    const withLedger = renderToStaticMarkup(<QuestionsPanel {...panelProps} questions={[]} ledgerQuestions={[src(1)]} onAskLedger={() => {}} />)
    expect(withLedger).not.toContain('>empty<')
    expect(withLedger).toContain('data-testid="ledger-questions"')
  })
})

describe('「知識グラフ」の用語のタブ', () => {
  const rows = [row({ from: A, to: B, key: 'k1' })]
  const a = summarizeTerms(rows.map((r) => ({ ...r, source: 'graphium' }))).find((x) => x.termId === 't-a')!
  const qa = [lq(0, { term: { id: 't-a', name: 'ゲルマ' }, name: 'lq_kinds_ta', text: 'ゲルマ の一種' }), lq(1, { term: { id: 't-a', name: 'ゲルマ' }, name: 'lq_makers_ta', text: 'ゲルマ を作る手法は' })]
  const base = { open: true, onToggle: () => {}, pending: false, error: null, onConfirmAll: () => {}, lang: 'ja' as const }
  it('その語を対象にする問いがあれば「問い n」・開くと「答えられる問い」。押すと {source, name, text} が渡る', () => {
    const onAskLedger = vi.fn()
    const tree = TermRow({ ...base, term: a, questions: qa, onAskLedger })
    expect(byTestId(tree, 'gp-term-questions-n')).toHaveLength(1)
    const buttons = byTestId(tree, 'gp-term-question')
    expect(buttons).toHaveLength(2)
    press(buttons[1])
    expect(onAskLedger).toHaveBeenLastCalledWith({ source: 'graphium', name: 'lq_makers_ta', text: 'ゲルマ を作る手法は' })
    expect(byTestId(TermRow({ ...base, term: a, questions: qa, onAskLedger, busy: true }), 'gp-term-question')[0].props.disabled).toBe(true)
  })
  it('問いが無い語には何も出さない', () => {
    const tree = TermRow({ ...base, term: a, questions: [], onAskLedger: () => {} })
    expect(byTestId(tree, 'gp-term-questions-n')).toHaveLength(0)
    expect(byTestId(tree, 'gp-term-questions')).toHaveLength(0)
  })
  it('突き合わせは「取り込み元」と「語 id」の両方（Map を 1 回作って引く）', () => {
    const other = { ...src(1, 'lab', 'Lab'), questions: [lq(0, { source: 'lab', term: { id: 't-a', name: 'ゲルマ' } })] }
    const mine = { ...src(1), questions: [qa[0]] }
    const idx = indexQuestionsByTerm([mine, other])
    expect(idx.get('graphium|t-a')).toHaveLength(1)
    expect(idx.get('lab|t-a')).toHaveLength(1)
    expect(idx.get('graphium|t-zzz')).toBeUndefined()
    expect(idx.get('graphium|t-a')![0].source).toBe('graphium')
  })
  it('右の一覧: 用語のタブで開いた語に問いが出る（絞り込みと関係なく）', () => {
    const api: LedgersApi = { status: 'ok', ledgers: [ledger('graphium', rows)], failed: [], filter: { ...DEFAULT_FILTER }, setFilter: () => {}, drafts: [], reload: () => {}, review: async () => {}, assign: async () => {} }
    const html = renderToStaticMarkup(
      <GraphPlaceSide api={api} lang="ja" focus={{ source: 'graphium', termId: 't-a', nonce: 1 }} onOpenImport={() => {}} point={null} onClosePoint={() => {}} questions={[{ ...src(1), questions: qa }]} onAskLedger={() => {}} />,
    )
    expect(html).toContain('term.questions#2')
    expect(html.match(/data-testid="gp-term-question"/g)).toHaveLength(2)
  })
})

describe('節の「回答」と「さらに表示」の配線', () => {
  const track = () => {
    let sent: ReadonlySet<string> = new Set()
    return { get: () => sent, set: (f: (c: ReadonlySet<string>) => ReadonlySet<string>) => { sent = f(sent) } }
  }
  it('onAskLedger に {source, name, text} を渡し、送った印は source|name', async () => {
    const t = track()
    const onAskLedger = vi.fn(async () => true)
    const q = lq(1)
    await askLedgerQuestion(q, onAskLedger, t.set)
    expect(onAskLedger).toHaveBeenCalledWith({ source: 'graphium', name: q.name, text: q.text })
    expect([...t.get()]).toEqual([sentKey(q)])
    expect(sentKey(q)).toBe(`graphium|${q.name}`)
  })
  it('失敗（false・例外）で印が戻る。取り込み元が違う同名の問いは巻き込まない', async () => {
    const t = track()
    const mine = lq(1)
    const other = lq(1, { source: 'lab' }) // 同じ名前・別の取り込み元
    await askLedgerQuestion(other, async () => true, t.set)
    expect(await askLedgerQuestion(mine, async () => false, t.set)).toBe(false)
    expect([...t.get()]).toEqual(['lab|' + other.name])
    expect(await askLedgerQuestion(mine, async () => { throw new Error('x') }, t.set)).toBe(false)
    expect([...t.get()]).toEqual(['lab|' + other.name])
  })
  it('「さらに表示」は 20 → 40 → 全部', () => {
    const sources = [src(45)]
    const rowsAt = (n: number) => ledgerGroups(sources, n).reduce((a, g) => a + g.rows.length, 0)
    expect(rowsAt(LEDGER_PAGE)).toBe(20)
    const second = moreShown(LEDGER_PAGE)
    expect(second).toBe(40)
    expect(rowsAt(second)).toBe(40)
    expect(rowsAt(moreShown(second))).toBe(45)
  })
})

describe('取得（hook の中身）', () => {
  const got = (n: number): LedgerQuestions => ({ total: n, sources: [] })
  it('成功したら置く。dep が変わるたびに新しい札で取り直す', async () => {
    const g = latestGuard()
    let v: LedgerQuestions | null = null
    const set = (x: LedgerQuestions) => { v = x }
    const fetcher = vi.fn(async () => got(3))
    expect(await refreshLedgerQuestions(fetcher, 'ja', g.next(), set)).toBe(true)
    expect(v).toEqual(got(3))
    fetcher.mockResolvedValueOnce(got(5))
    await refreshLedgerQuestions(fetcher, 'en', g.next(), set)
    expect(fetcher).toHaveBeenLastCalledWith('en')
    expect(v).toEqual(got(5))
  })
  it('後から返った古い取得は捨てる', async () => {
    const g = latestGuard()
    let v: LedgerQuestions | null = null
    const set = (x: LedgerQuestions) => { v = x }
    let resolveOld: (x: LedgerQuestions) => void = () => {}
    const old = refreshLedgerQuestions(() => new Promise<LedgerQuestions>((r) => { resolveOld = r }), 'ja', g.next(), set)
    await refreshLedgerQuestions(async () => got(7), 'ja', g.next(), set)
    resolveOld(got(1))
    expect(await old).toBe(false)
    expect(v).toEqual(got(7))
  })
  it('失敗したら何も置かない（直前の値が残る）', async () => {
    const g = latestGuard()
    const set = vi.fn()
    expect(await refreshLedgerQuestions(async () => { throw new Error('HTTP 500') }, 'ja', g.next(), set)).toBe(false)
    expect(set).not.toHaveBeenCalled()
  })
})

describe('問いのタブの数（ChatApp が呼ぶ 1 つの関数）', () => {
  const imported = (n: number): LedgerQuestions => ({ total: n, sources: [src(n)] })
  it('取り込み直後は n == m == 結果の N', () => {
    expect(questionsForTab([], imported(183))).toMatchObject({ questions: [], n: 183, m: 183 })
  })
  it('確認して kq_ がストアに出来た後も数が変わらない', () => {
    const withStore: LedgerQuestions = { total: 3, sources: [{ ...src(3), questions: [lq(0, { storeName: 'kq_t0_makers' }), lq(1), lq(2)] }] }
    const before = questionsForTab([], withStore)
    const after = questionsForTab([sq({ tool_name: 'kq_t0_makers', mode: 'knowledge', knowledge: 1 })], withStore) // ストアに kq_ が出来た
    expect(after.questions).toEqual([])
    expect({ n: after.n, m: after.m }).toEqual({ n: before.n, m: before.m })
    expect(after.n).toBe(3)
  })
})
