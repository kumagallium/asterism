// 「問い」のタブの節「取り込んだ知識で答えられる問い」（PR「問いの入口」）。
// 1 行＝✓＋問いの文＋小さな 1 行（件数・AI を使わない）＋「答えて」。押すと `onAskLedger` でチャットに移り、AI を使わない答えが返る。
// 最初は 20 行・「さらに表示」で 20 行ずつ。取り込み元が 2 つ以上なら取り込み元の名前で小見出し。
import { useState } from 'react'
import { useTranslation } from 'react-i18next'
import type { AskLedger, LedgerQuestion, LedgerQuestionSource } from './ledgerAnswer/ledgerQuestionsApi'
import { askLedgerQuestion, ledgerGroups, LEDGER_PAGE, moreShown, sentKey } from './questionsState'

/** 1 行。hook は文言だけ（押したときの引数を直に検査できる）。 */
export function LedgerQuestionRow({ q, busy, sent, onAsk }: { q: LedgerQuestion; busy: boolean; sent: boolean; onAsk: () => void }) {
  const { t } = useTranslation('questions')
  return (
    <li className="chat-question" data-testid="ledger-question-row" data-name={q.name}>
      <span className="chat-question-mark is-ok" role="img" aria-label={t('row.answerable')}>
        ✓
      </span>
      <div className="chat-question-body">
        <span className="chat-question-title">{q.text}</span>
        <span className="chat-question-note">{t('ledger.note', { n: q.count })}</span>
      </div>
      <button type="button" className="link-btn chat-question-ask" data-testid="ledger-question-ask" disabled={busy || sent} onClick={onAsk}>
        {sent ? t('row.sent') : t('row.ask')}
      </button>
    </li>
  )
}

export interface LedgerQuestionsSectionProps {
  sources: LedgerQuestionSource[]
  onAskLedger: AskLedger
  busy: boolean
}

export function LedgerQuestionsSection({ sources, onAskLedger, busy }: LedgerQuestionsSectionProps) {
  const { t } = useTranslation('questions')
  const [shown, setShown] = useState(LEDGER_PAGE)
  const [sent, setSent] = useState<ReadonlySet<string>>(new Set())
  const total = sources.reduce((n, s) => n + s.questions.length, 0)
  if (total === 0) return null
  const ask = (q: LedgerQuestion) => void askLedgerQuestion(q, onAskLedger, setSent)
  const groups = ledgerGroups(sources, shown)
  return (
    <section className="chat-questions-ledger" data-testid="ledger-questions">
      <p className="chat-questions-head">{t('ledger.title')}</p>
      {groups.map(({ source, rows }) => (
        <div key={source.source} data-testid="ledger-questions-source">
          {sources.length >= 2 && <p className="chat-questions-sub">{source.title}</p>}
          <ul className="chat-questions-list">
            {rows.map((q) => (
              <LedgerQuestionRow key={sentKey(q)} q={q} busy={busy} sent={sent.has(sentKey(q))} onAsk={() => ask(q)} />
            ))}
          </ul>
        </div>
      ))}
      {total > shown && (
        <button type="button" className="btn btn--sm btn--ghost" data-testid="ledger-questions-more" onClick={() => setShown(moreShown)}>
          {t('ledger.more', { n: total - shown })}
        </button>
      )}
    </section>
  )
}
