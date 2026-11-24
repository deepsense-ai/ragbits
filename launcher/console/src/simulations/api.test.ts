import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { describeRefusal, readCatalogue, SimulationApiError, simulationsApi } from './api'

const ID = 'fedcba9876543210fedcba9876543210'
const run = { id: ID, target_id: 'echo', scenario: { name: 'S', persona: 'P', tasks: [] }, max_turns: 3, status: 'queued', created_at: 'x', finished_at: null, turns: [], error: null }
let sent: { url: string; method: string; body: unknown }[]
let reply: (url: string) => Response

beforeEach(() => {
  sent = []
  reply = () => new Response(JSON.stringify(run), { status: 200 })
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init?: RequestInit) => {
      sent.push({ url, method: init?.method ?? 'GET', body: init?.body ? JSON.parse(String(init.body)) : undefined })
      return reply(url)
    }),
  )
})
afterEach(() => vi.unstubAllGlobals())

describe('simulationsApi', () => {
  it('uses only the fixed launcher routes for the project', async () => {
    const api = simulationsApi('my project')
    reply = (url) =>
      new Response(
        JSON.stringify(
          url.endsWith('/simulations')
            ? { contract: 'ragbits.simulations.v1', targets: [], limits: { max_turns: 30, max_concurrent: 2 } }
            : url.includes('?limit') ? [run] : run,
        ),
        { status: url.endsWith('/runs') ? 202 : 200 },
      )
    await api.catalogue()
    await api.runs()
    await api.run(ID)
    const body = { target_id: 'echo', scenario: { name: 'S', persona: 'P', tasks: [{ goal: 'g', expected: 'e' }] }, max_turns: 3 }
    await api.start(body)
    await api.cancel(ID)
    const base = '/api/agents/my%20project/simulations'
    expect(sent).toEqual([
      { url: base, method: 'GET', body: undefined },
      { url: `${base}/runs?limit=20`, method: 'GET', body: undefined },
      { url: `${base}/runs/${ID}`, method: 'GET', body: undefined },
      { url: `${base}/runs`, method: 'POST', body },
      { url: `${base}/runs/${ID}/cancel`, method: 'POST', body: undefined },
    ])
  })

  it('never builds a URL from a malformed run id', async () => {
    const api = simulationsApi('p')
    await expect(api.run('../admin')).rejects.toBeInstanceOf(SimulationApiError)
    await expect(api.cancel(ID.toUpperCase())).rejects.toBeInstanceOf(SimulationApiError)
    expect(sent).toEqual([])
  })

  it('filters malformed history entries and rejects a malformed single run', async () => {
    const api = simulationsApi('p')
    reply = () => new Response(JSON.stringify([null, 7, { id: 'nope' }, run]), { status: 200 })
    expect((await api.runs()).map((r) => r.id)).toEqual([ID])
    reply = () => new Response(JSON.stringify({ runs: [] }), { status: 200 })
    await expect(api.runs()).rejects.toThrow('malformed run list')
    reply = () => new Response('null', { status: 200 })
    await expect(api.run(ID)).rejects.toThrow('malformed run')
  })

  it('marks a 404 as the extension being unavailable', async () => {
    reply = () => new Response('{"detail":"Not Found"}', { status: 404 })
    const error = await simulationsApi('p').catalogue().catch((e) => e)
    expect(error).toBeInstanceOf(SimulationApiError)
    expect(error.unavailable).toBe(true)
    expect(error.message).toBe('Simulations are not enabled on this project.')
  })
})

describe('describeRefusal', () => {
  it('reads FastAPI validation details', () => {
    expect(describeRefusal(422, JSON.stringify({ detail: [{ loc: ['body', 'max_turns'], msg: 'too large' }] }))).toBe('max_turns: too large')
  })
  it('keeps a plain sentence and bounds a long one', () => {
    expect(describeRefusal(409, 'Too many active runs')).toBe('Too many active runs')
    expect(describeRefusal(500, 'x'.repeat(1000))).toHaveLength(301)
  })
  it('never shows an HTML error page', () => {
    expect(describeRefusal(502, '<html><body>Bad gateway</body></html>')).toBe('The project is not answering. Start it and try again.')
    expect(describeRefusal(403, '')).toMatch(/permissions/)
  })
})

describe('readCatalogue', () => {
  it('refuses another contract', () => {
    expect(() => readCatalogue({ contract: 'ragbits.simulations.v2', targets: [] })).toThrow(/unsupported simulations contract/)
    expect(() => readCatalogue(null)).toThrow(/none/)
  })
  it('drops malformed targets and bounds limits', () => {
    expect(
      readCatalogue({
        contract: 'ragbits.simulations.v1',
        targets: [
          null,
          { id: '' },
          { id: 'a' },
          { id: 'b', title: 'B', description: 'desc' },
          { id: 'c', title: 'C', available: false, detail: 'C_URL is not set' },
          { id: 'd', title: 'D', available: true, detail: 'ignored when available' },
        ],
        limits: { max_turns: 99, max_concurrent: 'two' },
      }),
    ).toEqual({
      contract: 'ragbits.simulations.v1',
      targets: [
        { id: 'a', title: 'a', description: '', available: true, detail: null },
        { id: 'b', title: 'B', description: 'desc', available: true, detail: null },
        { id: 'c', title: 'C', description: '', available: false, detail: 'C_URL is not set' },
        { id: 'd', title: 'D', description: '', available: true, detail: null },
      ],
      limits: { max_turns: 30, max_concurrent: 1 },
      insights: null,
    })
  })

  it('reads the insights readiness block when the project reports one', () => {
    const insights = {
      contract: 'ragbits.insights.v1',
      state: 'unconfigured',
      summary: '1 target registered, none can run',
      checks: [{ id: 'target.c', label: 'C', ok: false, detail: 'C_URL is not set' }],
      next_action: { label: 'See why no target can run', route: 'simulations', permission: 'admin:simulations:read' },
    }
    expect(readCatalogue({ contract: 'ragbits.simulations.v1', targets: [], limits: {}, insights }).insights).toEqual(insights)
    expect(readCatalogue({ contract: 'ragbits.simulations.v1', targets: [], limits: {}, insights: { state: 'x' } }).insights).toBeNull()
  })
})
