// 読み口の鍵（P0 Step 4c）: 画面の fetch が全部、鍵を足す共通の道（apiFetch）を通る事の検査。
//
// - 素の `fetch(` が、許可した 3 つの部品以外に無い
// - `EventSource` を使っていない（ヘッダを足せず、鍵の要る口に使えない。fetch のストリームに替えた）
// - `<a href>`・`<img src>`・`window.open` が、鍵の要る口（/api・/jobs・/demo）を指していない
//   （ブラウザが直に取りに行く要求には鍵が付かない）
import { describe, expect, it, vi, afterEach, beforeEach } from 'vitest'
import ts from 'typescript'
import { apiFetch, withAuth } from './apiFetch'

const sources = import.meta.glob(['./**/*.ts', './**/*.tsx', '!./**/*.test.ts', '!./**/*.test.tsx'], {
  query: '?raw',
  import: 'default',
  eager: true,
}) as Record<string, string>

// コメントと文字列の中身は見ない（コードの呼びだけを見る）ために、行コメントとブロックコメントを落とす
function stripComments(src: string): string {
  return src.replace(/\/\*[\s\S]*?\*\//g, '').replace(/(^|[^:'"`])\/\/.*$/gm, '$1')
}


// TypeScript の構文木で、グローバルの `fetch` という識別子への参照を全部拾う
// （`fetch(...)`・`f = fetch`・既定値 `x = fetch`・引数渡し `use(fetch)`・`window.fetch`／`globalThis.fetch`）。
// 拾わない物: `typeof fetch`（型）・別の物の `.fetch` メソッド・オブジェクトのキー名・宣言名。
function bareFetchReferences(src: string, file: string): string[] {
  const sf = ts.createSourceFile(file, src, ts.ScriptTarget.Latest, true, file.endsWith('x') ? ts.ScriptKind.TSX : ts.ScriptKind.TS)
  const out: string[] = []
  const visit = (node: ts.Node) => {
    if (ts.isIdentifier(node) && node.text === 'fetch') {
      const p = node.parent
      let skip = false
      if (ts.isTypeQueryNode(p)) skip = true
      else if (ts.isPropertyAccessExpression(p) && p.name === node) {
        const base = p.expression.getText(sf)
        skip = !['window', 'globalThis', 'self'].includes(base)
      } else if (
        (ts.isPropertyAssignment(p) || ts.isPropertySignature(p) || ts.isMethodDeclaration(p) || ts.isMethodSignature(p) ||
          ts.isParameter(p) || ts.isVariableDeclaration(p) || ts.isBindingElement(p) || ts.isFunctionDeclaration(p) ||
          ts.isImportSpecifier(p) || ts.isExportSpecifier(p) || ts.isPropertyDeclaration(p)) && (p as { name?: ts.Node }).name === node
      ) skip = true
      if (!skip) out.push(String(sf.getLineAndCharacterOfPosition(node.getStart(sf)).line + 1))
    }
    ts.forEachChild(node, visit)
  }
  visit(sf)
  return out
}

// 素の fetch を許す部品（理由つき）
const RAW_FETCH_ALLOWED: Record<string, string> = {
  './apiFetch.ts': '鍵を足す共通の道そのもの',
  './sseStream.ts': 'SSE の読み手。鍵は withAuth で足す',
  './desktop/backend.ts': '窓の起動待ち（/health・鍵なしで残す口）。画面の外の疎通確認',
}

describe('画面の fetch は鍵を足す共通の道を通る', () => {
  it('ソースが集まっている（検査が空振りしない）', () => {
    expect(Object.keys(sources).length).toBeGreaterThan(100)
    expect(Object.keys(sources)).toContain('./apiFetch.ts')
  })

  it('素の fetch への参照（呼び・既定値・代入・引数渡し）は許可した部品にしか無い', () => {
    const offenders: string[] = []
    for (const [file, src] of Object.entries(sources)) {
      if (file in RAW_FETCH_ALLOWED) continue
      for (const at of bareFetchReferences(src, file)) offenders.push(`${file}:${at}`)
    }
    expect(offenders).toEqual([])
  })

  it('許可した部品の理由が空でない', () => {
    for (const reason of Object.values(RAW_FETCH_ALLOWED)) expect(reason.length).toBeGreaterThan(3)
    for (const f of Object.keys(RAW_FETCH_ALLOWED)) expect(sources).toHaveProperty([f])
  })

  it('EventSource を使っていない', () => {
    const offenders = Object.entries(sources)
      .filter(([, src]) => /new\s+EventSource\s*\(|\bEventSource\.(CLOSED|OPEN|CONNECTING)\b/.test(stripComments(src)))
      .map(([f]) => f)
    expect(offenders).toEqual([])
  })

  it('<a href>・<img src>・window.open が鍵の要る口を指していない', () => {
    const keyed = /['"`](?:\$\{[^}]*\})?\/(?:api|jobs|demo)(?:\/|\b)/
    const offenders: string[] = []
    for (const [file, src] of Object.entries(sources)) {
      const code = stripComments(src)
      for (const m of code.matchAll(/(?:href|src)=\{([^}]*(?:\{[^}]*\}[^}]*)*)\}|(?:href|src)=("[^"]*"|'[^']*')|window\.open\(([^)]*)\)|location\.(?:href|assign)\s*=\s*([^\n;]*)/g)) {
        const arg = m[1] ?? m[2] ?? m[3] ?? m[4] ?? ''
        if (keyed.test(arg) || /^["'`]?\/(?:api|jobs|demo)\b/.test(arg.trim())) offenders.push(`${file}: ${m[0]}`)
      }
    }
    expect(offenders).toEqual([])
  })
})

describe('検査の見張り（わざと壊して落ちる形）', () => {
  it('素の fetch( と EventSource と鍵の要る <a href> を、検査の目が見つける', () => {
    const bad = "const r = await fetch('/api/x'); new EventSource('/api/jobs/1/stream'); <a href={`/api/themes/1/template.csv.zip`}>x</a>"
    expect(bareFetchReferences(bad, 'x.tsx').length).toBe(1)
    // 既定値・代入・引数渡し・window.fetch も拾う（呼びの形でなくても）
    expect(bareFetchReferences('export function f(impl: typeof fetch = fetch) {}', 'x.ts').length).toBe(1)
    expect(bareFetchReferences('const g = fetch; use(fetch); window.fetch(1)', 'x.ts').length).toBe(3)
    expect(bareFetchReferences('apiFetch(1); const o = { fetch: 1 }; x.fetch(2); type T = typeof fetch', 'x.ts').length).toBe(0)
    expect(/new\s+EventSource\s*\(/.test(stripComments(bad))).toBe(true)
    const m = [...bad.matchAll(/(?:href|src)=\{([^}]*)\}/g)][0]
    expect(/['"`](?:\$\{[^}]*\})?\/(?:api|jobs|demo)/.test(m[1])).toBe(true)
    // コメントの中の fetch( は拾わない
    expect(/(^|[^\w.$])fetch\(/.test(stripComments('// fetch(x)\n/* fetch(y) */ apiFetch(z)'))).toBe(false)
  })
})

describe('withAuth / apiFetch', () => {
  const store = new Map<string, string>()
  beforeEach(() => {
    store.clear()
    vi.stubGlobal('sessionStorage', {
      getItem: (k: string) => store.get(k) ?? null,
      setItem: (k: string, v: string) => void store.set(k, v),
      removeItem: (k: string) => void store.delete(k),
    })
  })
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('鍵が無く、ヘッダも無ければ、呼び手の引数をそのまま渡す', async () => {
    const f = vi.fn(async () => new Response('{}'))
    vi.stubGlobal('fetch', f)
    const init = { method: 'GET' }
    await apiFetch('/api/x', init)
    expect(f).toHaveBeenCalledWith('/api/x', init)
    expect(withAuth(undefined)).toBeUndefined()
  })

  it('鍵があれば X-Asterism-Token を足す。呼び手のヘッダは残し、同名は呼び手が勝つ', async () => {
    store.set('asterism.apiToken', 'k1')
    const f = vi.fn(async () => new Response('{}'))
    vi.stubGlobal('fetch', f)
    await apiFetch('/api/x', { headers: { 'Content-Type': 'application/json' } })
    expect(f).toHaveBeenCalledWith('/api/x', {
      headers: { 'Content-Type': 'application/json', 'X-Asterism-Token': 'k1' },
    })
    await apiFetch('/api/y', { headers: { 'x-asterism-token': 'mine' } })
    expect(f).toHaveBeenLastCalledWith('/api/y', { headers: { 'x-asterism-token': 'mine' } })
    await apiFetch('/api/z', { headers: new Headers({ Authorization: 'Bearer abc' }) })
    expect(f).toHaveBeenLastCalledWith('/api/z', { headers: { authorization: 'Bearer abc' } })
    await apiFetch('/api/w')
    expect(f).toHaveBeenLastCalledWith('/api/w', { headers: { 'X-Asterism-Token': 'k1' } })
  })
})
