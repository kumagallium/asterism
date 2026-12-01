// アプリの口（`/api/*`・`/jobs`・`/demo/*`）を叩く fetch の共通の道（P0 Step 4c）。
//
// 読み口は全部、鍵が要る（無ければ 401）。鍵を足す所をここ 1 か所にして、画面の fetch は
// 全部この道を通す（`ui/src/apiFetch.guard.test.ts` が、素の `fetch(`・`EventSource`・鍵の要る口を
// 指す `<a href>`／`<img src>` が無いことを検査で固定する）。
//
// 鍵の出どころは `authToken.ts` の `authHeaders()`（`VITE_API_TOKEN` か sessionStorage）。
// デスクトップ・サーバ・開発では、経路（loopback の注入・caddy・vite の proxy）が鍵を足すので、
// ここで足す物は空（`{}`）のことが多い。足す物が無く、呼び手のヘッダも無いときは、
// 呼び手の引数をそのまま `fetch` へ渡す（形を変えない）。呼び手が鍵のヘッダを自分で付けていたら、
// それを優先する。

import { authHeaders } from './authToken'

function headerEntries(h: HeadersInit | undefined): Record<string, string> {
  if (!h) return {}
  if (h instanceof Headers) return Object.fromEntries(h.entries())
  if (Array.isArray(h)) return Object.fromEntries(h)
  return { ...(h as Record<string, string>) }
}

/** 鍵を足して `fetch` する。`init.headers` の同名のヘッダが勝つ。 */
export function apiFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  return fetch(input, withAuth(init))
}

/** `init` に鍵のヘッダを足した物（足す物が無く、ヘッダも無ければ、そのまま）。 */
export function withAuth(init?: RequestInit): RequestInit | undefined {
  const auth = authHeaders()
  if (Object.keys(auth).length === 0) return init
  const own = headerEntries(init?.headers)
  const has = (name: string) => Object.keys(own).some((k) => k.toLowerCase() === name.toLowerCase())
  const merged: Record<string, string> = { ...own }
  for (const [k, v] of Object.entries(auth)) {
    if (!has(k) && !has('authorization')) merged[k] = v
  }
  return { ...(init ?? {}), headers: merged }
}
