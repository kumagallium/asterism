import { describe, expect, it } from 'vitest'
import { skippedNoteOf } from './skippedNote'

describe('skippedNoteOf', () => {
  it('stale（画面と台帳の関係が違った）が最優先で、変わったことを知らせる', () => {
    expect(skippedNoteOf({ changed: [], skipped: [{ key: 'k', reason: 'changed' }], stale: ['k'] })).toEqual({ key: 'skipped.changed' })
    expect(skippedNoteOf({ changed: ['a'], skipped: [{ key: 'k', reason: 'unknown' }], stale: ['k'] })).toEqual({ key: 'skipped.changed' })
  })
  it('これまでの理由はそのまま', () => {
    expect(skippedNoteOf({ changed: [], skipped: [{ key: 'k', reason: 'cycle' }] })).toEqual({ key: 'skipped.cycle' })
    expect(skippedNoteOf({ changed: [], skipped: [{ key: 'k', reason: 'already_confirmed' }] })).toEqual({ key: 'skipped.stale' })
    expect(skippedNoteOf({ changed: [], skipped: [{ key: 'k', reason: 'x' }] })).toEqual({ key: 'skipped.other', n: 1 })
    expect(skippedNoteOf({ changed: ['k'], skipped: [] })).toBeNull()
  })
})
