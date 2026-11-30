import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, describe, expect, it, vi } from 'vitest'
import '../i18n'
import { ThemesApiError } from '../themes/themesApi'
import type { Point, Reply, SessionSummary, Turn } from './chatApi'
import { PointCard } from './PointCard'
import { ChatPane } from './ChatPane'
import { AddPanel } from './AddPanel'
import { Composer } from './Composer'
import { HandForm } from './HandForm'
import { WAYS, targetsFor } from './handWays'
import { NoteLine, ReplyCard, SENTENCE_LIMIT } from './ReplyCard'
import { SourcePickerView } from './SourcePicker'
import { addIds, allDocumentNames, extLabel, filterItems, formatSize, kindOf, rangeIds, removeIds } from './sourcePickerUtil'
import { evidenceOf, fetchSourceItems, normalizeTurn } from './chatApi'
import { SessionList } from './SessionList'

const noop = () => {}
const reply = (over: Partial<Reply> = {}): Reply => ({
  text: '問い「熱伝導率を下げる要素は？」を覚えました。',
  ops: [],
  sentences: [],
  questions: [],
  bindings: [],
  suggestions: [],
  notes: [],
  answer: null,
  table: null,
  ...over,
})
const turn = (over: Partial<Turn> = {}): Turn => ({
  id: 't1',
  at: '2026-10-22T00:00:00Z',
  user: { text: 'q', attachments: [] },
  reply: reply(),
  batch: 'cabc12345x:t1',
  state: 'proposed',
  before: null,
  commit: null,
  by: 'human',
  attachment: null,
  job_id: null,
  ...over,
})
const card = (t: Turn, canConfirm = true, count = 2) =>
  renderToStaticMarkup(<ReplyCard turn={t} canConfirm={canConfirm} count={count} busy={false} onConfirm={noop} onRevert={noop} onAsk={noop} />)
const text = (html: string) => html.replace(/<[^>]*>/g, '')

const summary = (over: Partial<SessionSummary> = {}): SessionSummary => ({
  id: 'cabc12345x',
  title: '熱電材料',
  theme_id: null,
  draft_id: 'd1',
  created_at: '0',
  updated_at: '1',
  turns: 2,
  proposed: 2,
  ...over,
})
const list = (over: Partial<Parameters<typeof SessionList>[0]> = {}) =>
  renderToStaticMarkup(
    <SessionList
      sessions={[summary(), summary({ id: 'cdef67890y', title: '', proposed: 0 })]}
      error={null}
      activeId="cabc12345x"
      onNew={noop}
      onOpen={noop}
      onChanged={noop}
      onDeleted={noop}
      {...over}
    />,
  )

describe('ReplyCard', () => {
  it('route: chat の返事は札が出ず、「知識グラフに追加」のチップが出る', () => {
    const t = turn({ route: 'chat', state: 'none', by: 'ai', reply: reply({ text: 'どういたしまして' }) })
    const html = renderToStaticMarkup(<ReplyCard turn={t} canConfirm={false} count={0} busy={false} onConfirm={noop} onRevert={noop} onAsk={noop} onPropose={noop} />)
    expect(html).toContain('どういたしまして')
    expect(html).not.toContain('data-testid="reply-card"')
    expect(html).toContain('data-testid="reply-propose"')
    expect(html).toContain('知識グラフに追加')
  })
  it('未確認の最後の返事には 確認＋件数と「戻す」。札の上の行はこの手番の件数', () => {
    const html = card(turn({ reply: reply({ ops: [{ op: 'add_concept' }, { op: 'add_relation' }] }) }))
    expect(html).toContain('data-testid="reply-confirm"')
    expect(html).toContain('data-testid="reply-revert"')
    expect(text(html)).toContain('承認 2 件')
    expect(text(html)).toContain('知識グラフへの提案 · 2 件')
  })
  it('最後でない未確認の返事には ✓ を出さず、「戻す」は残る', () => {
    const html = card(turn(), false)
    expect(html).not.toContain('reply-confirm')
    expect(html).toContain('reply-revert')
  })
  it('state: none の返事には ✓ も「戻す」も出さない', () => {
    const html = card(turn({ state: 'none' }))
    expect(html).not.toContain('reply-confirm')
    expect(html).not.toContain('reply-revert')
  })
  it('確認済みは日時つきの印、取り消し済みはその印だけ', () => {
    expect(text(card(turn({ state: 'confirmed', commit: { theme_id: 'x', minted: [], lines: 1, questions: [], batch: 'b', at: '2026-10-22T09:30:00Z' } }), false))).toContain('承認済み ·')
    const rev = card(turn({ state: 'reverted' }), false)
    expect(text(rev)).toContain('取り消し済み')
    expect(rev).not.toContain('reply-revert')
  })
  it('文は 6 行まで・残りは「ほか N 件」', () => {
    const sentences = Array.from({ length: SENTENCE_LIMIT + 3 }, (_, i) => `文${i}`)
    const html = card(turn({ reply: reply({ sentences }) }))
    expect(html).toContain('ほか 3 件')
    expect(html).toContain('文0')
    expect(html).toContain(`文${SENTENCE_LIMIT + 2}`)
  })
  it('チップと notes の全 kind を描ける・commit_error は赤い 1 行', () => {
    const kinds = ['ai_unset', 'ai_failed', 'dropped', 'no_question', 'commit_error', 'info']
    const html = card(
      turn({
        reply: reply({
          questions: ['熱伝導率を下げる要素は？'],
          notes: kinds.map((kind) => ({ kind, text: `注記-${kind}`, choice: null })),
        }),
      }),
    )
    for (const k of kinds) expect(html).toContain(`注記-${k}`)
    expect(html).toContain('class="chat-chip"')
    expect(html).toMatch(/class="promote-err"[^>]*data-note-kind="commit_error"/)
  })
  it('文言に「そう」「線」「ことば」「下書き」「置く」は無い', () => {
    expect(text(card(turn()))).not.toMatch(/そう|線|ことば|下書き|置く|pending/)
  })
})

describe('表を添える（クリップ）', () => {
  const binding = (column: string, decided: 'bind' | 'skip' = 'bind') => ({ column, label: column, term: column, term_label: column, relation: 'eq', subject: '', decided })
  it('入力欄にクリップ（隠し input・表の拡張子だけ）があり、絵文字は使わない', () => {
    const html = renderToStaticMarkup(<Composer onSend={async () => true} onAttach={noop} busy={false} noKey={false} onOpenSettings={noop} />)
    expect(html).toContain('data-testid="chat-attach"')
    expect(html).toMatch(/type="file"[^>]*multiple|multiple[^>]*type="file"/)
    expect(html).toContain('accept=".csv,.tsv,.xlsx,.xls,.json,.txt,.dat,.asc,.pdf,.docx,.xml"')
    expect(text(html)).not.toContain('📎')
    expect(html).toContain('<svg')
    expect(html).toContain('data-testid="chat-send"')
  })
  it('running の手番は「読んでいます…（段の 1 行）」で、✓ も戻すも出さない', () => {
    const html = renderToStaticMarkup(
      <ReplyCard turn={turn({ state: 'running', job_id: 'j1' })} canConfirm count={0} busy={false} onConfirm={noop} onRevert={noop} onAsk={noop} progress="列の意味を調べています" />,
    )
    expect(html).toContain('chat-thinking')
    expect(html).toContain('data-testid="reply-reading"')
    expect(text(html)).toContain('読んでいます…（列の意味を調べています）')
    expect(html).not.toContain('reply-confirm')
    expect(html).not.toContain('reply-revert')
  })
  it('bindings は 1 行ずつ「結ぶ／結ばない」のラジオ・既定は decided', () => {
    const html = card(turn({ attachment: { dataset_id: 'd', name: '価格表.csv', rows: 12, kinds: [], id_column: 'id' }, reply: reply({ bindings: [binding('価格'), binding('備考', 'skip')] }) }))
    expect(html.match(/<li class="chat-binding"/g)).toHaveLength(2)
    expect(text(html)).toContain('列「価格」は「価格」と同じもの')
    expect(text(html)).toContain('結ぶ')
    expect(text(html)).toContain('結ばない')
    expect(html).toContain('name="bind-t1-0"')
    expect(text(html)).toContain('価格表.csv・12 行')
    expect(text(html)).not.toContain('📎')
    const radios = [...html.matchAll(/<input[^>]*name="bind-t1-(0|1)"[^>]*>/g)].map((m) => m[0])
    expect(radios.filter((r) => r.includes('checked'))).toHaveLength(2)
  })
  it('choice はラジオ 1 組＋「決める」・決めたあとは印だけ', () => {
    const choice = { label: 'ID にする列', options: [{ value: 'id', label: '番号' }, { value: 'code', label: '記号' }], default: 'id' }
    const html = card(turn({ reply: reply({ notes: [{ kind: 'choice_id', text: 'ID の候補が 2 つあります', choice }] }) }))
    // onChoose を渡さない描画では「決める」は出ない（渡した描画で確かめる）
    const withBtn = renderToStaticMarkup(
      <ReplyCard turn={turn({ reply: reply({ notes: [{ kind: 'choice_id', text: 'x', choice }] }) })} canConfirm count={0} busy={false} onConfirm={noop} onRevert={noop} onAsk={noop} onChoose={noop} />,
    )
    expect(html).not.toContain('choice-decide')
    expect(withBtn).toContain('data-testid="choice-decide"')
    expect(text(withBtn)).toContain('決める')
    expect(withBtn.match(/type="radio"/g)).toHaveLength(2)
    const done = renderToStaticMarkup(
      <ReplyCard turn={turn({ reply: reply({ notes: [{ kind: 'choice_id', text: 'x', choice: { ...choice, chosen: 'code' } }] }) })} canConfirm count={0} busy={false} onConfirm={noop} onRevert={noop} onAsk={noop} onChoose={noop} />,
    )
    expect(done).not.toContain('choice-decide')
    expect(text(done)).toContain('決めた: 記号')
  })
  it('📎 の手番に「機械」は出ない・名前の一致には出る', () => {
    const at = { dataset_id: 'd', name: 'a.csv', rows: 1, kinds: [], id_column: 'id' }
    expect(text(card(turn({ by: 'machine', attachment: at })))).not.toContain('自動（名前の一致）')
    expect(text(card(turn({ by: 'machine', user: null, reply: reply({ suggestions: [{ subject: 'a', term: 'b', relation: 'eq' }] }) })))).toContain('自動（名前の一致）')
  })
  it('選び待ちに ✓ は無く、表の手番の ✓ は「公開」', () => {
    const choice = { label: 'L', options: [{ value: 'a', label: 'A' }], default: 'a' }
    const wait = card(turn({ reply: reply({ notes: [{ kind: 'choice_id', text: 'x', choice }] }) }), false)
    expect(wait).not.toContain('reply-confirm')
    const pub = card(turn({ attachment: { dataset_id: 'd', name: 'a.csv', rows: 1, kinds: [], id_column: 'id' } }))
    expect(text(pub)).toContain('公開')
    expect(text(pub)).not.toContain('件')
  })
  it('論文の見出しは「名前・節 n・文 m」・関係の候補の欄は出ない', () => {
    const at = { kind: 'document' as const, dataset_id: 'd', name: '論文', rows: 0, kinds: [], id_column: '', sections: 5, paragraphs: 20, sentences: 80 }
    const html = card(turn({ attachment: at, reply: reply({ text: '読み込みました' }) }))
    expect(text(html)).toContain('論文・節 5・文 80')
    expect(text(html)).not.toContain('行')
    expect(html).not.toContain('data-testid="reply-bindings"')
    expect(text(html)).toContain('公開')
  })
  it('既にある関係を支える提案の札の文がそのまま出る（13a）', () => {
    const line = '既にある関係「粒界 は 熱伝導率 を下げる」を、この論文も支えます'
    const ops = [{ op: 'add_relation', from: 'n1', rel: 'lowers', to: 'n2', supports: true }]
    expect(card(turn({ reply: reply({ text: 't', ops, sentences: [line] }) }))).toContain(line)
  })
  it('論文の提案: 関係の行の下に根拠の文・根拠の無い関係の行は今どおり・✓ は「承認」', () => {
    const at = { kind: 'document' as const, dataset_id: 'd', name: '論文', rows: 0, kinds: [], id_column: '', sections: 5, paragraphs: 20, sentences: 80 }
    const ev = { iri: 'https://x/sent/1', text: 'Grain boundary scattering lowers the lattice thermal conductivity.', path: '2-5' }
    const ops = [
      { op: 'add_concept', key: 'n1', label_ja: '粒界' },
      { op: 'add_relation', from: 'n1', rel: 'lowers', to: 'n2', evidence: [ev] },
      { op: 'add_relation', from: 'n2', rel: 'affects', to: 'n3' },
    ]
    const html = card(
      turn({
        attachment: at,
        paper: { draft_id: 'x', created: true, promoted: false },
        reply: reply({ text: '読み込みました', ops, sentences: ['粒界', '粒界は熱伝導率を下げる', '熱伝導率は性能指数を変える'] }),
      }),
    )
    expect(html.match(/data-testid="reply-evidence"/g)).toHaveLength(1) // 根拠の無い関係には出ない
    expect(html).toContain(ev.text)
    expect(html).toContain('title="根拠の文: ' + ev.text)
    // 150 字を超える文は札では切って「…」・title に全文
    const long = 'あ'.repeat(200)
    const cut = card(turn({ attachment: at, reply: reply({ ops: [{ op: 'add_relation', evidence: [{ iri: 'i', text: long, path: null }] }], sentences: ['x'] }) }))
    expect(cut).toContain('あ'.repeat(150) + '…')
    expect(cut).toContain('title="根拠の文: ' + long)
    expect(text(html)).toContain('知識グラフへの提案 · 3 件')
    expect(text(html)).toContain('承認')
    expect(text(html)).not.toContain('公開')
    // 提案の無い論文・文の手番の提案には根拠の欄が出ない
    const plain = card(turn({ attachment: at, reply: reply({ text: '読み込みました' }) }))
    expect(plain).not.toContain('reply-evidence')
    expect(card(turn({ reply: reply({ ops, sentences: ['a', 'b', 'c'] }) }))).toContain('reply-evidence')
    // 行と提案の並びが合わなければ（長さが違う）出さない
    expect(card(turn({ reply: reply({ ops, sentences: ['a', 'b'] }) }))).not.toContain('reply-evidence')
  })
  it('機械の手番は suggestions を 1 行ずつ・新しい kind も描ける', () => {
    const html = card(turn({ by: 'machine', user: null, reply: reply({ text: '', suggestions: [{ subject: '価格', term: '値段', relation: 'eq' }] }) }))
    expect(text(html)).toContain('「価格」は「値段」と同じもの')
    const kinds = ['shape', 'ingest_stop', 'attach_failed', 'unsupported']
    const notes = card(turn({ reply: reply({ notes: kinds.map((kind) => ({ kind, text: `注記-${kind}`, choice: null })) }) }))
    for (const k of kinds) expect(notes).toContain(`chat-note chat-note--${k}`)
    expect(text(notes)).not.toMatch(/そう|線|ことば|下書き|置く|pending/)
  })
})

describe('AddPanel（AI 未設定のとき右に出すかんたん）', () => {
  it('上に「データを添える」と「閉じる」・sky-add-area の見た目', () => {
    const html = renderToStaticMarkup(<AddPanel onClose={noop} />)
    expect(html).toContain('class="sky-add-area chat-add-area"')
    expect(html).toContain('data-testid="add-area"')
    expect(html).toContain('data-testid="add-close"')
    expect(text(html)).toContain('データを添える')
    expect(text(html)).toContain('閉じる')
  })
})

describe('SessionList', () => {
  it('行・新しいチャット・提案の印・題が空なら「新しいチャット」', () => {
    const html = list()
    expect(html.match(/data-testid="session-row"/g)).toHaveLength(2)
    expect(html).toContain('data-testid="session-new"')
    expect(text(html)).toContain('熱電材料')
    expect(text(html)).toContain('提案 2')
  })
  it('鍵が無い（401）ときは一覧の代わりに 1 行', () => {
    const html = list({ error: new ThemesApiError('x', 401, '') })
    expect(html).not.toContain('session-row')
    expect(text(html)).toContain('設定 › サーバで鍵を入れると、チャットを保存できます')
  })
  it('ブランド・≡・⚙ は NavRail に移ったので、ここには出ない', () => {
    const html = list()
    expect(html).not.toContain('list-toggle')
    expect(html).not.toContain('chat-brand')
    expect(html).not.toContain('設定')
  })
})

describe('HandForm', () => {
  const draft = {
    draft_id: 'd1',
    theme_label: '',
    questions: [],
    relations: [],
    concepts: [
      { key: 'h1', label: '熱伝導率', kind: 'property' as const, use: 'new' },
      { key: 'h2', label: '散乱', kind: 'class' as const, use: 'new' },
    ],
  }
  it('概念が 2 つ以上あれば関係の行（12 つ）も出る', () => {
    const html = renderToStaticMarkup(<HandForm draft={draft} nextKey="h3" busy={false} onSubmit={async () => true} />)
    expect(html).toContain('data-testid="hand-form"')
    expect((html.match(/<option value="(sub|eq|quantity|part|lowers|raises|affects|makes|measures|becomes|competes|has_property)"/g) ?? []).length).toBe(12)
    expect(text(html)).toContain('競合する')
    expect(text(html)).toContain('物性')
    expect(text(html)).toContain('下げる')
  })
  it('問いがあれば 3 行目「答え方」（18 の方法）と testid が出る', () => {
    const withQ = { ...draft, questions: ['熱伝導率を下げるものは？'] }
    const html = renderToStaticMarkup(<HandForm draft={withQ} nextKey="h3" busy={false} onSubmit={async () => true} onAnswer={async () => true} />)
    for (const id of ['hand-answer-q', 'hand-answer-way', 'hand-answer-target', 'hand-answer', 'hand-name', 'hand-kind', 'hand-add', 'hand-rel-from', 'hand-rel-kind', 'hand-rel-to', 'hand-rel-add']) {
      expect(html).toContain(`data-testid="${id}"`)
    }
    expect((html.match(/<option value="(factors:(lowers|raises|affects)|parts|kinds|makers|products|measurers|measured|sources|outcomes|competitors|properties|bearers|missing|count|range|top)"/g) ?? []).length).toBe(18)
    const none = renderToStaticMarkup(<HandForm draft={draft} nextKey="h3" busy={false} onSubmit={async () => true} onAnswer={async () => true} />)
    expect(none).not.toContain('hand-answer')
  })
  it('新しい 10 の選択肢と、bearers を選ぶと対象は項目だけ', () => {
    const withQ = { ...draft, questions: ['熱伝導率を持つ材料は？'] }
    const html = renderToStaticMarkup(<HandForm draft={withQ} nextKey="h3" busy={false} onSubmit={async () => true} onAnswer={async () => true} />)
    expect(html).toContain('<option value="bearers">〜を持つ材料</option>')
    expect(html).toContain('<option value="missing">〜でまだ無い物性</option>')
    const need = (id: string) => WAYS.find((w) => w.id === id)?.need ?? ''
    expect(targetsFor(draft.concepts, need('bearers')).map((c) => c.key)).toEqual(['h1'])
    expect(targetsFor(draft.concepts, need('measurers')).map((c) => c.key)).toEqual(['h1', 'h2'])
    expect(targetsFor(draft.concepts, need('makers')).map((c) => c.key)).toEqual(['h2'])
  })
  it('概念が無いうちは名前の行だけ', () => {
    const html = renderToStaticMarkup(<HandForm draft={null} nextKey="h1" busy={false} onSubmit={async () => true} />)
    expect(html).not.toContain('value="lowers"')
  })

  it('text と箇条書きが同じなら 1 回だけ・人の手番は箇条書きだけ', () => {
    const same = text(card(turn({ reply: reply({ text: '足しました', sentences: ['足しました'] }) })))
    expect(same.split('足しました').length - 1).toBe(1)
    const hand = card(turn({ user: null, reply: reply({ text: '足しました', sentences: ['A を足す'] }) }))
    expect(hand).not.toContain('chat-card-text')
    expect(hand).toContain('A を足す')
  })
  it('機械の手番には印・state none には ✓ も戻すも出ない', () => {
    const m = card(turn({ by: 'machine', state: 'none' }))
    expect(text(m)).toContain('自動（名前の一致）')
    expect(m).not.toContain('reply-confirm')
    expect(m).not.toContain('reply-revert')
    expect(text(card(turn({ by: 'ai' })))).not.toContain('自動（名前の一致）')
  })
  it('機械の手番の text と同じ注記は二重に出さない（違う注記は残す）', () => {
    const same = card(turn({ by: 'machine', state: 'none', reply: reply({ text: '同じ文です', notes: [{ kind: 'info', text: '同じ文です', choice: null }] }) }))
    expect(same.split('同じ文です').length - 1).toBe(1)
    const diff = card(turn({ by: 'machine', state: 'none', reply: reply({ text: '本文', notes: [{ kind: 'info', text: '別の注記', choice: null }] }) }))
    expect(diff).toContain('別の注記')
  })
  it('残した語は名前で出る（引けなければ slug）', () => {
    const t = turn({ state: 'confirmed', commit: { at: '2026-10-22T00:00:00Z', kept: [{ slug: 'thermal', reason: '使用中' }, { slug: 'zzz', reason: '使用中' }] } as Turn['commit'] })
    const html = renderToStaticMarkup(<ReplyCard turn={t} canConfirm={false} count={0} busy={false} onConfirm={noop} onRevert={noop} onAsk={noop} names={new Map([['thermal', '熱伝導率']])} />)
    expect(text(html)).toContain('熱伝導率')
    expect(text(html)).toContain('zzz')
    expect(text(html)).not.toContain('thermal')
  })
  it('注記 ai_failed・info が描ける', () => {
    const h = card(turn({ state: 'none', reply: reply({ notes: [{ kind: 'ai_failed', text: '失敗', choice: null }, { kind: 'info', text: '補足', choice: null }] }) }))
    expect(h).toContain('data-note-kind="ai_failed"')
    expect(h).toContain('data-note-kind="info"')
  })
})

describe('ChatPane の楽観表示', () => {
  const pane = (over: Partial<Parameters<typeof ChatPane>[0]> = {}) =>
    renderToStaticMarkup(
      <ChatPane session={null} loading={false} loadError={null} busy sending error={null} noKey={false} onSend={async () => true} onConfirm={noop} onRevert={noop} onOpenSettings={noop} {...over} />,
    )
  it('送った文が末尾に出て、その下に「考えています」', () => {
    const html = pane({ pendingUser: '熱伝導率を下げるには？' })
    const t = text(html)
    expect(html).toContain('data-testid="pending-user"')
    expect(t.indexOf('熱伝導率を下げるには？')).toBeGreaterThanOrEqual(0)
    expect(t.indexOf('考えています')).toBeGreaterThan(t.indexOf('熱伝導率を下げるには？'))
  })
  it('文が無ければ人の文は出さない', () => {
    expect(pane({ sending: false, busy: false })).not.toContain('pending-user')
  })
})

describe('ReplyCard の ✓ で外した件数', () => {
  const commit = { theme_id: 't', minted: [], lines: 1, questions: [], batch: 'b', at: '2026-10-22T00:00:00Z' }
  it('削除しました・残した', () => {
    const t = text(
      card(turn({ state: 'confirmed', commit: { ...commit, removed: { terms: 3, lines: 2 }, kept: [{ slug: 'seebeck', reason: '使われている' }] } }), false),
    )
    expect(t).toContain('削除しました: 用語 3・関係 2')
    expect(t).toContain('残した: seebeck（使われている）')
  })
  it('外していなければ出さない', () => {
    expect(text(card(turn({ state: 'confirmed', commit }), false))).not.toContain('削除しました')
  })
})


const point = (over: Partial<Point> = {}): Point => ({
  iri: 'https://ex.org/term/lattice',
  kind: 'term',
  label: '格子熱伝導率',
  term_kind: 'property',
  sentences: [
    { text: '格子熱伝導率は熱伝導率の一部', relation: 'isPartOf', source: 'https://ex.org/term/lattice', target: 'https://ex.org/term/kappa', drafted_by: 'ai', at: '2026-10-22T01:00:00Z', batch: 'cabc12345x:t1', reason: '', session_id: 'cabc12345x', turn_id: 't1' },
  ],
  provenance: { drafted_by: 'ai', at: '2026-10-22T01:00:00Z', theme_id: 'th', session_id: 'cabc12345x', turn_id: 't1' },
  questions: [{ title: '熱伝導率を下げる要素は？', mode: 'knowledge', answering: 2, knowledge: 1 }],
  members: [{ iri: 'https://ex.org/kind/sample', label: '試料', dataset_label: '熱電データ' }],
  can_revert: true,
  confirmed: true,
  standard: null,
  dataset_label: '',
  revert: { session_id: 'cabc12345x', turn_id: 't1' },
  ...over,
})
const pcard = (p: Point) =>
  renderToStaticMarkup(<PointCard point={p} busy={false} titleOf={() => '熱電材料'} onContents={noop} onRevert={noop} onRemove={noop} onHighlight={noop} />)

describe('PointCard', () => {
  it('用語: 名前・種別・文・来歴（話の題・日付・AI が足し）・チャットを開く・中身・戻す・問い・入っている種類', () => {
    const html = pcard(point())
    const tx = text(html)
    expect(html).toContain('data-testid="point-card"')
    expect(tx).toContain('格子熱伝導率')
    expect(tx).toContain('項目')
    expect(html).not.toContain('point-sentences')
    expect(tx).toContain('チャット「熱電材料」で 2026-10-22 に AI が追加し、人が承認')
    expect(html).toContain('href="#/chat/cabc12345x"')
    expect(html).toContain('data-testid="point-contents"')
    expect(html).toContain('data-testid="point-revert"')
    expect(tx).toContain('知識 1')
    expect(tx).toContain('データ 2')
    expect(tx).toContain('試料')
  })
  it('種類: 中身が出る・標準用語は出ない・禁句が画面に無い', () => {
    const html = pcard(point({ kind: 'kind', members: [], can_revert: false, revert: null, sentences: [] }))
    expect(html).toContain('data-testid="point-contents"')
    expect(html).not.toContain('point-revert')
    for (const w of ['線', 'ことば', '下書き', 'pending']) expect(text(html)).not.toContain(w)
  })
  it('標準用語・つながり・未確認の提案（取り消す手番が無い）: 中身も戻すも出ない。確認済みの線は外す提案の戻すだけ', () => {
    for (const kind of ['std', 'hub'] as const) {
      const html = pcard(point({ kind, members: [], can_revert: false, confirmed: true, revert: null, provenance: null, sentences: [] }))
      expect(html).not.toContain('point-contents')
      expect(html).not.toContain('point-revert')
      expect(html).toContain(`data-kind="${kind}"`)
    }
    const draft = pcard(point({ kind: 'draft', members: [], can_revert: false, confirmed: false, revert: null, provenance: null, sentences: [] }))
    expect(draft).not.toContain('point-contents')
    expect(draft).not.toContain('point-revert')
    const line = pcard(point({ kind: 'line', members: [], can_revert: true, confirmed: true, revert: null, provenance: null, sentences: [] }))
    expect(line).not.toContain('point-contents')
    expect(line).toContain('point-revert')
  })
  it('用語でも入っている種類が無ければ中身は出ない・確認済みの用語の戻すは外す提案として出る', () => {
    const html = pcard(point({ members: [], revert: null }))
    expect(html).not.toContain('point-contents')
    expect(html).toContain('point-revert')
    expect(text(html)).not.toContain('この提案を取り消します')
  })
  it('機械の来歴は「名前の一致」', () => {
    const html = pcard(point({ provenance: { drafted_by: 'machine', at: '2026-10-22T01:00:00Z', theme_id: null, session_id: null, turn_id: null } }))
    expect(text(html)).toContain('に 名前の一致')
    expect(html).not.toContain('point-open-session')
  })
})

describe('ReplyCard の表と答え', () => {
  it('表: 見出し・行・ほか N 件', () => {
    const html = card(
      turn({
        state: 'none',
        reply: reply({
          table: {
            kind: { iri: 'k', label: '試料' },
            columns: [{ iri: 'p1', label: '組成' }, { iri: 'p2', label: '相' }],
            rows: [{ iri: 's1', label: '試料1', cells: { p1: { text: 'Bi2Te3' }, p2: { text: '0123456789012345678901234567890', iri: 'https://ex.org/x' } } }],
            total: 25,
            truncated: true,
          },
        }),
      }),
      false,
    )
    expect(html).toContain('data-testid="reply-table"')
    expect(text(html)).toContain('組成')
    expect(text(html)).toContain('Bi2Te3')
    expect(text(html)).toContain('ほか 24 件')
    expect(text(html)).toContain('012345678901234567890123…')
    expect(html).toContain('title="0123456789012345678901234567890"')
  })
  it('答えの出典: 論文の根拠の文は「…」＋論文名 · 節・ほかの出典は今のまま', () => {
    const html = card(
      turn({
        state: 'none',
        reply: reply({
          text: 'x',
          answer: {
            text: 'x',
            citations: [
              { iri: 'https://ex.org/sent/1', label: '論文X', dataset_id: 'p1', dataset_label: '論文X', quote: '粒界はフォノンを散乱する。', section: 'Results' },
              { iri: 'https://ex.org/sent/2', label: '論文X', dataset_id: 'p1', dataset_label: '論文X', quote: '節の題名が無い文。', section: null, path: '3' },
              { iri: 'k', label: '価格表', dataset_id: 'd1', dataset_label: 'スーパー' },
            ],
            notes: [],
            warnings: [],
            verified_tools: [],
            unverified_sparql: false,
            answered: true,
          },
        }),
      }),
      false,
    )
    expect(html).toContain('chat-citation-quote')
    expect(text(html)).toContain('粒界はフォノンを散乱する。')
    expect(text(html)).toContain('論文X · Results')
    expect(text(html)).toContain('価格表')
    expect(text(html)).toContain('論文X · 節 3')
    expect(html.match(/chat-citation-quote/g)).toHaveLength(2)
  })
  it('答え: 本文・出典（名前とデータセット名）・警告・決定論の印。✓ も戻すも無い', () => {
    const html = card(
      turn({
        state: 'none',
        reply: reply({
          text: '3 件です',
          answer: {
            text: '3 件です',
            citations: [{ iri: 'k', label: '価格表', dataset_id: 'd1', dataset_label: 'スーパー' }],
            notes: [],
            warnings: ['一部の値は推定です'],
            verified_tools: ['count'],
            unverified_sparql: false,
            answered: true,
          },
        }),
      }),
      false,
    )
    expect(html).toContain('data-testid="reply-answer"')
    expect(text(html)).toContain('価格表')
    expect(text(html)).toContain('スーパー')
    expect(text(html)).toContain('一部の値は推定です')
    expect(html).toContain('data-testid="reply-verified"')
    expect(html).not.toContain('reply-confirm')
    expect(html).not.toContain('reply-revert')
  })
})

describe('点の 1 枚の穴（11d）', () => {
  it('線の 1 枚: 見出しが文そのもの・文は重ねない・「文はまだありません」は出ない', () => {
    const html = pcard(point({ kind: 'line', label: '格子熱伝導率 → 熱伝導率', members: [], can_revert: false, revert: null, provenance: null }))
    expect(html).toContain('<h3><span>格子熱伝導率は熱伝導率の一部</span>')
    expect(html).not.toContain('point-sentences')
    expect(text(html)).not.toContain('つながり')
    expect(text(html)).not.toContain('文はまだありません')
  })
  it('文の一覧は 1 枚に出さない（「文」のタブへ）', () => {
    const withS = pcard(point({ kind: 'draft', members: [], can_revert: false, revert: null, provenance: null }))
    expect(withS).not.toContain('point-sentences')
    const none = pcard(point({ kind: 'draft', sentences: [], members: [], can_revert: false, revert: null, provenance: null }))
    expect(text(none)).not.toContain('文はまだありません')
    expect(text(pcard(point({ kind: 'term', sentences: [] })))).not.toContain('文はまだありません')
  })
  it('標準用語は ≡ prefix:label・種類の見出しは「結ばれた用語」', () => {
    const html = pcard(point({ standard: { iri: 'http://qudt.org/Kelvin', label: 'Kelvin', prefix: 'qudt' } }))
    expect(text(html)).toContain('≡ qudt:Kelvin')
    const k = pcard(point({ kind: 'kind', can_revert: false, revert: null }))
    expect(text(k)).toContain('結ばれた用語')
    expect(text(k)).not.toContain('入っている種類')
  })
  it('公開済みの種類: 名前の下にデータセット名が出る', () => {
    const html = pcard(point({ kind: 'kind', label: '商品', dataset_label: '価格表', members: [] }))
    expect(html).toContain('data-testid="point-dataset"')
    expect(text(html)).toContain('価格表')
    expect(pcard(point({ kind: 'kind', label: '商品', members: [] }))).not.toContain('point-dataset')
  })
  it('薄い星: 名前・データセット名・まだ公開していません。ほかは出ない', () => {
    const html = pcard(point({ kind: 'kind', label: '商品', thin: { dataset: '価格表' }, members: [], sentences: [], can_revert: false, revert: null }))
    expect(html).toContain('data-thin="true"')
    expect(text(html)).toContain('商品')
    expect(text(html)).toContain('価格表')
    expect(text(html)).toContain('まだ公開していません')
    expect(html).not.toContain('point-contents')
  })
  it('戻す: 確認済み（confirmed）は外す提案の確認文・未確認は取り消し・標準の語には出ない', () => {
    const open = (p: Point) => renderToStaticMarkup(<PointCard point={p} busy={false} onContents={noop} onRevert={noop} onRemove={noop} onHighlight={noop} />)
    expect(open(point({ confirmed: true }))).toContain('point-revert')
    expect(open(point({ confirmed: false, kind: 'draft', revert: { session_id: 'cabc12345x', turn_id: 't2' } }))).toContain('point-revert')
    expect(open(point({ confirmed: false, kind: 'draft', revert: null }))).not.toContain('point-revert')
    expect(open(point({ kind: 'std', confirmed: true, revert: null }))).not.toContain('point-revert')
  })
  it('確認済みの返事に「戻す」・戻した結果の 1 行・失敗は赤い 1 行', () => {
    const confirmed = turn({ state: 'confirmed', commit: { theme_id: 't', minted: ['a', 'b'], lines: 3, questions: [], batch: 'b', at: '2026-10-22T00:00:00Z' } })
    expect(card(confirmed, false)).toContain('data-testid="reply-undo"')
    const done = renderToStaticMarkup(
      <ReplyCard turn={confirmed} canConfirm={false} count={0} busy={false} onConfirm={noop} onRevert={noop} onAsk={noop} undone={{ lines: 3, terms: 2, questions: 0, kept: [{ slug: 'x', reason: 'r' }] }} />,
    )
    expect(text(done)).toContain('取り消しました: 関係 3・用語 2（残した: x）')
    const withEv = renderToStaticMarkup(
      <ReplyCard turn={confirmed} canConfirm={false} count={0} busy={false} onConfirm={noop} onRevert={noop} onAsk={noop} undone={{ lines: 0, terms: 0, questions: 0, evidence: 3, kept: [] }} />,
    )
    expect(text(withEv)).toContain('取り消しました: 関係 0・用語 0・根拠の文 3')
    expect(text(done)).not.toContain('根拠の文')
    expect(done).not.toContain('reply-undone-kept-lines')
    const keptLines = renderToStaticMarkup(
      <ReplyCard turn={confirmed} canConfirm={false} count={0} busy={false} onConfirm={noop} onRevert={noop} onAsk={noop} undone={{ lines: 1, terms: 0, questions: 0, kept_lines: 2, kept: [] }} />,
    )
    expect(text(keptLines)).toContain('関係 2 本は、ほかの論文が支えているので残しました')
    const failed = renderToStaticMarkup(
      <ReplyCard turn={confirmed} canConfirm={false} count={0} busy={false} onConfirm={noop} onRevert={noop} onAsk={noop} undone={{ lines: 0, terms: 0, questions: 0, kept: [], failed: [{ what: '文', reason: '失敗' }] }} />,
    )
    expect(failed).toContain('reply-undo-failed')
    expect(failed).toContain('data-testid="reply-undo"')
    expect(card(turn({ state: 'proposed' }), true)).not.toContain('reply-undo')
  })
  it('Ask の印: 検証していない問い合わせ・答えが出ませんでした', () => {
    const base = { text: '3 件', citations: [], notes: [], warnings: [], verified_tools: [] as string[] }
    const mk = (extra: object) => card(turn({ state: 'none', reply: reply({ answer: { ...base, unverified_sparql: false, answered: true, ...extra } }) }), false)
    expect(text(mk({ unverified_sparql: true }))).toContain('検証していない問い合わせで答えました')
    expect(text(mk({ answered: false }))).toContain('答えが出ませんでした')
    expect(text(mk({}))).not.toContain('答えが出ませんでした')
  })
})

describe('取り込み元の切り替え', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('Composer: sourceHome 無しは hidden input があり、メニューは出ない', () => {
    const html = renderToStaticMarkup(<Composer onSend={async () => true} onAttach={noop} busy={false} noKey={false} onOpenSettings={noop} />)
    expect(html).toContain('data-testid="chat-attach-input"')
    expect(html).not.toContain('aria-haspopup')
  })

  it('Composer: sourceHome ありは 📎 がメニューを開く形になる', () => {
    const html = renderToStaticMarkup(
      <Composer onSend={async () => true} onAttach={noop} sourceHome="drive" onAttachFromSource={async () => true} busy={false} noKey={false} onOpenSettings={noop} />,
    )
    expect(html).toContain('aria-haspopup="menu"')
    expect(html).toContain('data-testid="chat-attach-input"')
  })

  const pickerProps = { server: 'drive', busy: false, query: '', kind: 'all' as const, onQuery: noop, onKind: noop, onToggle: noop, onToggleVisible: noop, onClear: noop, onAttach: noop, onClose: noop }

  it('SourcePickerView: 一覧を出し、選んだ id だけ checked', () => {
    const items = [
      { id: 'a', name: '価格表.csv', mimeType: 'text/csv', size: 2048, uploadedAt: '2026-10-01T00:00:00Z', folder: null },
      { id: 'b', name: '在庫.xlsx', mimeType: '', size: null, uploadedAt: null, folder: null },
    ]
    const html = renderToStaticMarkup(<SourcePickerView {...pickerProps} state={{ phase: 'ready', items }} selected={['b']} />)
    expect(html).toContain('価格表.csv')
    expect(html).toContain('2 KB')
    // 行の ☑ は 1 つだけ（「すべて選ぶ」は全部は選ばれていないので付かない）
    expect(html.match(/checked=""/g)).toHaveLength(1)
    expect(html).toContain('1 件を選択中')
    expect(html).toContain('表示中の 2 件をすべて選ぶ')
    expect(formatSize(3 * 1024 * 1024)).toBe('3.0 MB')
    // 論文だけなら AI 未設定でも送る（表が 1 つでも混ざれば今どおり）
    expect(allDocumentNames(['a.PDF', 'b.docx', 'c.xml'])).toBe(true)
    expect(allDocumentNames(['a.pdf', 'b.csv'])).toBe(false)
    expect(allDocumentNames([])).toBe(false)
    const empty = renderToStaticMarkup(<SourcePickerView {...pickerProps} state={{ phase: 'ready', items: [] }} selected={[]} />)
    expect(empty).toContain('添えられるファイルがありません')
    expect(empty).toContain('disabled')
    // 1 件も無いときは、探す欄も出さない
    expect(empty).not.toContain('source-picker-search')
  })

  it('SourcePickerView: 名前と種類で絞る。絞って隠れた行の選択は残る', () => {
    const items = [
      { id: 'a', name: 'XRD 測定.xlsx', mimeType: '', size: null, uploadedAt: null, folder: '測定' },
      { id: 'b', name: 'Heusler compounds.pdf', mimeType: '', size: null, uploadedAt: null, folder: null },
      { id: 'c', name: 'Seebeck.csv', mimeType: '', size: null, uploadedAt: null, folder: null },
    ]
    const byName = renderToStaticMarkup(<SourcePickerView {...pickerProps} query="heusler" state={{ phase: 'ready', items }} selected={['a']} />)
    expect(byName).toContain('Heusler compounds.pdf')
    expect(byName).not.toContain('Seebeck.csv')
    // 選んだ a は見えていないが、件数には数える
    expect(byName).toContain('1 件を選択中')
    expect(byName).toContain('表示中の 1 件をすべて選ぶ')
    const tables = renderToStaticMarkup(<SourcePickerView {...pickerProps} kind="table" state={{ phase: 'ready', items }} selected={['a', 'c']} />)
    expect(tables).not.toContain('Heusler compounds.pdf')
    // 見えている 2 行が全部選ばれている → 行 2 つ＋「すべて選ぶ」で 3 つ
    expect(tables.match(/checked=""/g)).toHaveLength(3)
    expect(tables).toContain('>XLSX<')
    const none = renderToStaticMarkup(<SourcePickerView {...pickerProps} query="無い名前" state={{ phase: 'ready', items }} selected={[]} />)
    expect(none).toContain('条件に合うファイルがありません')
    const cut = renderToStaticMarkup(<SourcePickerView {...pickerProps} state={{ phase: 'ready', items, truncated: true }} selected={[]} />)
    expect(cut).toContain('新しい順に 3 件までを出しています')
  })

  it('sourcePickerUtil: 絞り込み・範囲・足す／外す', () => {
    const items = [
      { id: 'a', name: 'ＸＲＤ 測定.XLSX', folder: '2026 実験' },
      { id: 'b', name: 'paper.pdf', folder: null },
      { id: 'c', name: 'data.json', folder: null },
    ]
    // 全角・大文字の違いを消して比べる。語は全部含むものだけ。フォルダ名でも当たる
    expect(filterItems(items, 'xrd 測定', 'all').map((i) => i.id)).toEqual(['a'])
    expect(filterItems(items, 'xrd paper', 'all')).toEqual([])
    expect(filterItems(items, '実験', 'all').map((i) => i.id)).toEqual(['a'])
    expect(filterItems(items, '  ', 'document').map((i) => i.id)).toEqual(['b'])
    expect(filterItems(items, '', 'table').map((i) => i.id)).toEqual(['a', 'c'])
    expect(kindOf('a.XLS')).toBe('table')
    expect(kindOf('a.xml')).toBe('document')
    // 装置が出力したテキストは表
    expect(['xrd.TXT', 'zem.dat', 'scan.asc'].map(kindOf)).toEqual(['table', 'table', 'table'])
    expect(extLabel('a.tar.Csv')).toBe('CSV')
    expect(extLabel('名前だけ')).toBe('')
    // 範囲は向きを問わず両端を含む。起点が無い・見えていないときはその行だけ
    expect(rangeIds(['a', 'b', 'c', 'd'], 'c', 'a')).toEqual(['a', 'b', 'c'])
    expect(rangeIds(['a', 'b', 'c', 'd'], 'b', 'd')).toEqual(['b', 'c', 'd'])
    expect(rangeIds(['a', 'b'], null, 'b')).toEqual(['b'])
    expect(rangeIds(['a', 'b'], 'z', 'b')).toEqual(['b'])
    expect(addIds(['a'], ['b', 'a', 'c'])).toEqual(['a', 'b', 'c'])
    expect(removeIds(['a', 'b', 'c'], ['b', 'z'])).toEqual(['a', 'c'])
  })

  it('fetchSourceItems: 拡張子を本文で送り、items と truncated を返す', async () => {
    const fetchMock = vi.fn(async () => new Response(JSON.stringify({ server: 'drive', truncated: true, items: [{ id: 'a', name: 'x.csv', mimeType: 'text/csv', size: 10, uploadedAt: null, folder: null }] })))
    vi.stubGlobal('fetch', fetchMock)
    const list = await fetchSourceItems('drive', ['.csv'])
    expect(list.items.map((i) => i.id)).toEqual(['a'])
    expect(list.truncated).toBe(true)
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit]
    expect(url).toContain('/api/mcp-servers/drive/source-items')
    expect(JSON.parse(init.body as string)).toEqual({ exts: ['.csv'] })
    // 古いサーバ（truncated を返さない）は false として読む
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ server: 'drive', items: [] }))))
    expect((await fetchSourceItems('drive', ['.csv'])).truncated).toBe(false)
  })

  it('NoteLine: duplicate_source は radio 無しで text だけ', () => {
    const note = { kind: 'duplicate_source', text: '「X」は既にデータセット「Y」の取り込み元です（同じ中身）。', choice: null }
    const html = renderToStaticMarkup(<NoteLine note={note as never} name="n" busy={false} />)
    expect(html).toContain('chat-note--duplicate_source')
    expect(html).toContain('取り込み元です')
    expect(html).not.toContain('radio')
    expect(html).not.toContain('fieldset')
  })
})

describe('論文の提案の受け取り（12b）', () => {
  it('手番の paper と関係の evidence を落とさない・形が違うものは無いものとして扱う', () => {
    const raw = {
      ...turn({ state: 'proposed' }),
      paper: { draft_id: 'x', created: true, promoted: false },
    }
    expect(normalizeTurn(raw)?.paper).toEqual({ draft_id: 'x', created: true, promoted: false })
    expect(normalizeTurn(turn())?.paper).toBeUndefined()
    expect(normalizeTurn({ ...turn(), paper: { created: true } })?.paper).toBeUndefined()
    const ev = { iri: 'https://x/s', text: '文', path: null }
    expect(evidenceOf({ op: 'add_relation', evidence: [ev, { iri: 'a', text: '', path: null }, 3] })).toEqual([ev])
    expect(evidenceOf({ op: 'add_concept', evidence: [ev] })).toEqual([])
    expect(evidenceOf(undefined)).toEqual([])
  })
})

describe('論文の表（13c）', () => {
  const paper = { kind: 'document' as const, dataset_id: 'p1', name: '論文', rows: 0, kinds: [], id_column: '', sections: 3, paragraphs: 9, sentences: 40 }
  const tb = (over: Record<string, unknown> = {}) => ({ id: 'tbl1', label: 'Table 2', caption: 'Seebeck と ZT', n_rows: 12, n_cols: 5, header: ['試料', 'S', 'ZT'], imported: null, ...over })

  it('表ごとに 1 行・「データとして取り込む」と列名の title', () => {
    const html = card(turn({ attachment: paper, reply: reply({ tables: [tb(), tb({ id: 'tbl2', label: '', caption: '' })] }) }))
    expect(text(html)).toContain('論文の表 · 2 件')
    expect(text(html)).toContain('表 2 — Seebeck と ZT（12 行 × 5 列）')
    expect(text(html)).toContain('tbl2（12 行 × 5 列）')
    expect(html.match(/data-testid="paper-table-import"/g)).toHaveLength(2)
    expect(html).toContain('title="試料 | S | ZT"')
  })

  it('取り込んだ表は「取り込みました → 新しい手番へ」に変わる・取り消された手番なら押せる', () => {
    const t = turn({ attachment: paper, reply: reply({ tables: [tb({ imported: 'n1' })] }) })
    const done = renderToStaticMarkup(<ReplyCard turn={t} canConfirm count={0} busy={false} onConfirm={noop} onRevert={noop} onAsk={noop} importedAlive={() => true} />)
    expect(text(done)).toContain('取り込みました → 新しい手番へ')
    expect(done).not.toContain('data-testid="paper-table-import"')
    const again = renderToStaticMarkup(<ReplyCard turn={t} canConfirm count={0} busy={false} onConfirm={noop} onRevert={noop} onAsk={noop} importedAlive={() => false} onImportTable={noop} />)
    expect(again).toContain('data-testid="paper-table-import"')
  })

  it('取り消した論文・表の無い論文・表の手番には欄が出ない', () => {
    expect(card(turn({ attachment: paper, state: 'proposed' }))).not.toContain('paper-tables')
    const reverted = card(turn({ attachment: paper, state: 'reverted', reply: reply({ tables: [tb()] }) }))
    expect(reverted).toContain('disabled')
    expect(card(turn({ attachment: { ...paper, kind: 'table' }, reply: reply({ tables: [tb()] }) }))).not.toContain('paper-tables')
  })

  it('取り込んだ表の手番の頭に「論文「X」の表 2 から」', () => {
    const t = turn({ attachment: { ...paper, kind: 'table', rows: 12, source_paper: { dataset_id: 'p1', table_id: 'tbl1', label: 'Table 2', caption: '', name: '論文' } }, source_paper: { dataset_id: 'p1', table_id: 'tbl1', label: 'Table 2', caption: '', name: '論文' } })
    expect(text(card(t))).toContain('論文「論文」の表 2 から')
  })

  it('normalizeTurn は tables・source_paper を読む', () => {
    const raw = { ...turn(), source_paper: { dataset_id: 'p1', table_id: 'tbl1', label: 'Table 2', caption: 'c', name: '論文' }, reply: { ...reply(), tables: [tb({ imported: 'n1' }), { nope: 1 }] } }
    const n = normalizeTurn(raw)
    expect(n?.source_paper?.table_id).toBe('tbl1')
    expect(n?.reply.tables).toEqual([tb({ imported: 'n1' })])
    expect(normalizeTurn(turn())?.reply.tables).toBeUndefined()
  })
})

describe('論文の表の取り込み（13c 見直し）', () => {
  it('読んでいる間にも出所が出る', () => {
    const sp = { dataset_id: 'p1', table_id: 'tbl1', label: 'Table 1', caption: '', name: '論文' }
    expect(text(card(turn({ state: 'running', source_paper: sp })))).toContain('論文「論文」の表 1 から')
  })
  it('表の行のボタンは控えめ（主ボタンにしない）', () => {
    const paper = { kind: 'document' as const, dataset_id: 'p1', name: '論文', rows: 0, kinds: [], id_column: '' }
    const html = card(turn({ attachment: paper, reply: reply({ tables: [{ id: 'a', label: '', caption: '', n_rows: 2, n_cols: 2, header: ['x', 'y'], imported: null }] }) }))
    expect(html).toMatch(/class="btn btn--sm btn--ghost" data-testid="paper-table-import"/)
  })
})
