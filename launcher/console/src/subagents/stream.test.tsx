import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { SUBAGENTS_READ, SUBAGENTS_RUN, type Permissions } from '../permissions'
import { readRunStream, type ConsoleSubagent } from './api'
import { SubagentsPage } from './SubagentsPage'

const encoder = new TextEncoder()
const frame = (payload: unknown) => `data: ${JSON.stringify(payload)}\n\n`

const started = { event: { type: 'RUN_STARTED', threadId: '', runId: 'r1' } }
const text = (delta: string) => [
  { event: { type: 'TEXT_MESSAGE_START', messageId: 'm1', role: 'assistant' } },
  { event: { type: 'TEXT_MESSAGE_CONTENT', messageId: 'm1', delta } },
]
const finished = [
  { event: { type: 'TEXT_MESSAGE_END', messageId: 'm1' } },
  { event: { type: 'RUN_FINISHED', threadId: '', runId: 'r1', result: { text: 'done' } } },
]
const result = { result: { name: 'writer', ok: true, output: { text: 'done' }, duration_ms: 12 } }

/** A body the test writes to chunk by chunk, closing it when it says. */
function controlledBody() {
  let controller!: ReadableStreamDefaultController<Uint8Array>
  const body = new ReadableStream<Uint8Array>({ start: (c) => void (controller = c) })
  return {
    body,
    write: (text: string) => controller.enqueue(encoder.encode(text)),
    close: () => controller.close(),
    fail: (reason: unknown) => controller.error(reason),
  }
}

const bodyOf = (...chunks: string[]) =>
  new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk))
      controller.close()
    },
  })

describe('readRunStream', () => {
  it('hands over events as they arrive and ends with the outcome', async () => {
    const seen: string[][] = []
    const whole = [started, ...text('hi'), ...finished].map(frame).join('') + frame(result)
    // Split mid-frame: a frame is only taken once its blank line has arrived.
    const end = await readRunStream(bodyOf(whole.slice(0, 50), whole.slice(50), ': keep-alive\n\n'), (events) =>
      seen.push(events.map((event) => event.type)),
    )

    expect(seen.flat()).toEqual([
      'RUN_STARTED',
      'TEXT_MESSAGE_START',
      'TEXT_MESSAGE_CONTENT',
      'TEXT_MESSAGE_END',
      'RUN_FINISHED',
    ])
    expect(end).toEqual({ kind: 'outcome', outcome: result.result })
  })

  it('says why the launcher interrupted a run, past a frame left half-written', async () => {
    const interrupted = { interrupted: { reason: 'deadline', detail: 'The launcher relays a run for at most 900 s.' } }
    const end = await readRunStream(bodyOf(frame(started), 'data: {"event":{"ty', '\n\n' + frame(interrupted)), () => {})

    expect(end).toEqual({ kind: 'interrupted', ...interrupted.interrupted })
  })

  it('reports a stream that ended before its result as cut', async () => {
    expect(await readRunStream(bodyOf(frame(started)), () => {})).toEqual({ kind: 'cut' })
  })
})

describe('the Sub-agents page', () => {
  const permissions: Permissions = {
    allow: [SUBAGENTS_READ, SUBAGENTS_RUN].map((permission) => ({ permission, projects: null })),
    deny: [],
  }
  const writer: ConsoleSubagent = {
    name: 'writer',
    label: 'Writer',
    description: 'Writes things.',
    framework: 'pydantic_ai',
    input_schema: { type: 'object', properties: {} },
    output_schema: null,
  }
  let stream: ReturnType<typeof controlledBody>
  let posted: { url: string; signal?: AbortSignal | null }[]

  beforeEach(() => {
    stream = controlledBody()
    posted = []
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init?: RequestInit) => {
        if (init?.method === 'POST') {
          posted.push({ url, signal: init.signal })
          // As a browser does: aborting the fetch errors the body being read.
          init.signal?.addEventListener('abort', () => stream.fail(new DOMException('aborted', 'AbortError')))
          return new Response(stream.body, { headers: { 'content-type': 'text/event-stream' } })
        }
        return new Response(JSON.stringify({ subagents: [writer] }))
      }),
    )
  })

  afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
  })

  it('shows the trace while the run is running, then its outcome', async () => {
    render(<SubagentsPage project="shop" permissions={permissions} />)
    fireEvent.click(await screen.findByRole('button', { name: /Run/ }))

    stream.write([started, ...text('Drafting the haiku')].map(frame).join(''))
    expect(await screen.findByText(/Drafting the haiku/)).toBeInTheDocument()
    expect(screen.getByText('Running')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Stop' })).toBeInTheDocument()
    expect(posted[0].url).toBe('/api/agents/shop/subagents/writer/stream')

    stream.write(finished.map(frame).join('') + frame(result))
    stream.close()
    expect(await screen.findByText('Succeeded')).toBeInTheDocument()
    expect(screen.getByText('12 ms')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Stop' })).not.toBeInTheDocument()
  })

  it('stops a run by aborting its stream', async () => {
    render(<SubagentsPage project="shop" permissions={permissions} />)
    fireEvent.click(await screen.findByRole('button', { name: /Run/ }))
    stream.write(frame(started))
    fireEvent.click(await screen.findByRole('button', { name: 'Stop' }))

    expect(await screen.findByText('Stopped. The run was cancelled.')).toBeInTheDocument()
    await waitFor(() => expect(posted[0].signal?.aborted).toBe(true))
  })

  it('says when the launcher interrupted the run', async () => {
    render(<SubagentsPage project="shop" permissions={permissions} />)
    fireEvent.click(await screen.findByRole('button', { name: /Run/ }))
    stream.write(frame(started) + frame({ interrupted: { reason: 'deadline', detail: 'Relayed for at most 900 s.' } }))
    stream.close()

    expect(await screen.findByText('Relayed for at most 900 s.')).toBeInTheDocument()
    expect(screen.getByText('Ended')).toBeInTheDocument()
  })
})
