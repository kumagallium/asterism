import { describe, expect, it } from 'vitest'
import { isPreparing, parseOuterStatus } from './outerStatus'

describe('outerStatus', () => {
  it('reads the four states from /health and nothing else', () => {
    for (const s of [
      'ok',
      'building',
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
  it('says "preparing" for building / down / unset, never for ok or unknown', () => {
    expect(isPreparing('building')).toBe(true)
    expect(isPreparing('down')).toBe(true)
    expect(isPreparing('unset')).toBe(true)
    // 外へつなげないと確かめられるまで、外側の口は 503 のまま（4d）
    for (const s of ['net_pending', 'net_open', 'net_unknown'] as const) {
      expect(isPreparing(s)).toBe(true)
    }
    expect(isPreparing('ok')).toBe(false)
    expect(isPreparing('unknown')).toBe(false)
  })
})
