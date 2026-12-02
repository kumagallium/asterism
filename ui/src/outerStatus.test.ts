import { describe, expect, it } from 'vitest'
import { isClosed, isPreparing, parseOuterStatus, statusWord } from './outerStatus'

describe('outerStatus', () => {
  it('reads the four states from /health and nothing else', () => {
    for (const s of [
      'ok',
      'building',
      'startup_sync',
      'down',
      'unset',
      'net_pending',
      'net_open',
      'net_unknown',
    ] as const) {
      expect(parseOuterStatus({ status: 'ok', outer_store: s })).toBe(s)
    }
    expect(parseOuterStatus({ outer_store: 'weird' })).toBe('unknown')
    expect(parseOuterStatus(null)).toBe('unknown')
    expect(parseOuterStatus({})).toBe('unknown')
  })
  it('says "preparing" only for states that open by waiting (building / startup_sync / net_pending / short down)', () => {
    for (const s of ['building', 'startup_sync', 'net_pending', 'down'] as const) {
      expect(isPreparing(s)).toBe(true)
      expect(isClosed(s)).toBe(false)
    }
    expect(isPreparing('ok')).toBe(false)
    expect(isPreparing('unknown')).toBe(false)
  })
  it('says "closed" (not "preparing") for states that stay closed until someone acts', () => {
    for (const s of ['net_open', 'net_unknown', 'unset', 'down_long'] as const) {
      expect(isClosed(s)).toBe(true)
      expect(isPreparing(s)).toBe(false)
    }
    expect(isClosed('ok')).toBe(false)
    expect(isClosed('unknown')).toBe(false)
  })
  it('shows the /health word (down_long is down)', () => {
    expect(statusWord('net_open')).toBe('net_open')
    expect(statusWord('down_long')).toBe('down')
  })
})
