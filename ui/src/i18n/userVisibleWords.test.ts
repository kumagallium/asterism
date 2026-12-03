import { describe, expect, it } from 'vitest'

// 利用者に見える文（i18n の全部の値）に、内部の名前を出さない（P0 Step 5・契約 §0-2）。
// 日本語: 「外側のストア」「戸口」「写す役」／英語: "outer store"・"outer door"。
// 「口」「回」「控え」「札」のような 1〜2 文字の語は、ふつうの言葉（「入口」「窓口」「控えから戻す」）に
// 含まれるので、ここでは見ない（Step 5 の文の定数にだけ、api の検査が掛ける）。

const modules = import.meta.glob('./locales/*/*.json', { eager: true, import: 'default' }) as Record<
  string,
  unknown
>

const FORBIDDEN: Record<string, RegExp> = {
  ja: /外側のストア|戸口|写す役/,
  en: /\bouter[ -]store\b|\bouter[ -]door\b/i,
}

/** 値（文字列・配列・入れ子）を全部たどって、(キーの道, 文) を返す。 */
export function* walkStrings(value: unknown, path: string): Generator<[string, string]> {
  if (typeof value === 'string') {
    yield [path, value]
  } else if (Array.isArray(value)) {
    for (let i = 0; i < value.length; i++) yield* walkStrings(value[i], `${path}[${i}]`)
  } else if (value !== null && typeof value === 'object') {
    for (const [k, v] of Object.entries(value)) yield* walkStrings(v, path ? `${path}.${k}` : k)
  }
}

describe('i18n: no internal names in what the user reads', () => {
  it('reads every locale file (the scan is not empty)', () => {
    const langs = new Set(Object.keys(modules).map((p) => p.split('/')[2]))
    expect(langs).toEqual(new Set(['ja', 'en']))
    const n = Object.entries(modules).reduce((sum, [p, mod]) => sum + [...walkStrings(mod, p)].length, 0)
    expect(n).toBeGreaterThan(1000)
  })

  it('has no forbidden word in any value of any locale file', () => {
    const found: string[] = []
    for (const [file, mod] of Object.entries(modules)) {
      const lang = file.split('/')[2]
      const re = FORBIDDEN[lang]
      for (const [path, text] of walkStrings(mod, '')) {
        if (re.test(text)) found.push(`${file} ${path}: ${text}`)
      }
    }
    expect(found).toEqual([])
  })

  it('the scan itself catches a forbidden word (so a pass means something)', () => {
    const sample = { a: { b: ['外側のストアは準備中です'], c: 'the outer store is busy' } }
    const texts = [...walkStrings(sample, '')]
    expect(texts.filter(([, t]) => FORBIDDEN.ja.test(t))).toHaveLength(1)
    expect(texts.filter(([, t]) => FORBIDDEN.en.test(t))).toHaveLength(1)
  })
})
