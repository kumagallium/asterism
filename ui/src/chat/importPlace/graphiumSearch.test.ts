import { afterEach, expect, it, vi } from 'vitest'
import { lastLocation, searchGraphium } from './graphiumSearch'

afterEach(() => vi.unstubAllGlobals())
const answer = (body: unknown, status = 200) => vi.stubGlobal('fetch', async () => new Response(JSON.stringify(body), { status }))

it('探した結果を控える。探せなかったときは null を返し、控えは前のまま', async () => {
  expect(lastLocation()).toBeUndefined()
  answer({ detail: 'x' }, 500)
  expect(await searchGraphium()).toBeNull()
  expect(lastLocation()).toBeUndefined()

  answer({ found: null, file: null, dir: null, user_home: '/Users/baker' })
  expect(await searchGraphium()).toEqual({ script: null, root: null, userHome: '/Users/baker' })
  expect(lastLocation()).toEqual({ script: null, root: null, userHome: '/Users/baker' })

  answer({ detail: 'x' }, 500)
  expect(await searchGraphium()).toBeNull()
  expect(lastLocation()).toEqual({ script: null, root: null, userHome: '/Users/baker' })

  answer({ found: null, file: '/app/graphium-mcp.mjs', dir: '/v', user_home: '/Users/baker' })
  await searchGraphium()
  expect(lastLocation()).toEqual({ script: '/app/graphium-mcp.mjs', root: '/v', userHome: '/Users/baker' })
})
