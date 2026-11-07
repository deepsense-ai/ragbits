/**
 * A project's registered sub-agents, through the launcher's relay at `/api/agents/{name}/subagents` —
 * the tools relay (ADR 0169) for sub-agents.
 *
 * The list is what the application registered with `app.subagent(...)`: name, framework and the
 * input and output schemas. A run sends only the input — the launcher stamps who is running it. The
 * page streams it (ADR 0252): the AG-UI events of the sub-run arrive as SSE frames while it runs, then
 * one frame with its structured output or its failure.
 */
import { SseParser, type AguiEvent } from '@ragbits/agui'
import type { RJSFSchema } from '@rjsf/utils'
import { describeRefusal } from '../workflows/api'

/** One registered sub-agent as the project's `/api/console/subagents` lists it. */
export interface ConsoleSubagent {
  name: string
  /** A human title; `null` when the application gave none. */
  label: string | null
  description: string
  /** The SDK it is built on, e.g. `pydantic_ai`, `openai_agents`. */
  framework: string
  input_schema: RJSFSchema
  /** `null` when the sub-agent returns plain text rather than a structured output. */
  output_schema: RJSFSchema | null
}

/** How a run the sub-agent finished ended: its structured output, or the exception it raised. */
export type SubagentOutcome =
  | { ok: true; output: unknown; duration_ms: number }
  | { ok: false; error: { type: string; message: string }; duration_ms: number }

/**
 * A run answered at once (`/run`): its outcome and the events of the sub-run — the inner AG-UI
 * events, `RUN_STARTED` through the terminal.
 */
export type SubagentRunResult = SubagentOutcome & { events: AguiEvent[] }

/**
 * How a streamed run ended: with its outcome; `interrupted`, when the launcher stopped relaying it
 * (its time limit, or a project stream that broke off) and says why; or `cut`, when the stream just
 * ended before its result.
 */
export type SubagentStreamEnd =
  | { kind: 'outcome'; outcome: SubagentOutcome }
  | { kind: 'interrupted'; reason: string; detail: string }
  | { kind: 'cut' }

/** One frame of a streamed run, as the project (or, for `interrupted`, the launcher) writes it. */
type StreamFrame =
  | { event: AguiEvent }
  | { result: SubagentOutcome }
  | { interrupted: { reason: string; detail: string } }

/**
 * Read a streamed run's body to its end, handing each chunk's events to `onEvents` as they arrive
 * (one call per network chunk, so a burst re-renders once). Resolves with how the run ended.
 */
export async function readRunStream(
  body: ReadableStream<Uint8Array>,
  onEvents: (events: AguiEvent[]) => void,
): Promise<SubagentStreamEnd> {
  const parser = new SseParser()
  const decoder = new TextDecoder()
  const reader = body.getReader()
  let end: SubagentStreamEnd = { kind: 'cut' }
  const take = (payloads: string[]) => {
    const events: AguiEvent[] = []
    for (const payload of payloads) {
      let frame: StreamFrame
      try {
        frame = JSON.parse(payload) as StreamFrame
      } catch {
        continue // a frame the stream left half-written when it broke off
      }
      if ('event' in frame) events.push(frame.event)
      else if ('result' in frame) end = { kind: 'outcome', outcome: frame.result }
      else if ('interrupted' in frame) end = { kind: 'interrupted', ...frame.interrupted }
    }
    if (events.length) onEvents(events)
  }
  for (;;) {
    const { done, value } = await reader.read()
    if (done) break
    take(parser.push(decoder.decode(value, { stream: true })))
  }
  take(parser.push(decoder.decode()))
  take(parser.end())
  return end
}

export class SubagentApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message)
  }
}

export const UNAVAILABLE = 'This project registers no sub-agents.'

export function subagentApi(project: string) {
  const base = `/api/agents/${encodeURIComponent(project)}/subagents`
  const request = async <T>(path: string, init?: RequestInit): Promise<T> => {
    const response = await fetch(base + path, init)
    if (!response.ok) {
      const text = await response.text()
      throw new SubagentApiError(describeRefusal(response.status, text, UNAVAILABLE), response.status)
    }
    return response.json() as Promise<T>
  }
  return {
    list: async (): Promise<ConsoleSubagent[]> => (await request<{ subagents: ConsoleSubagent[] }>('')).subagents,
    run: (name: string, input: Record<string, unknown>): Promise<SubagentRunResult> =>
      request<SubagentRunResult>(`/${encodeURIComponent(name)}/run`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ input }),
      }),
    /**
     * Run one and stream it: `onEvents` hears the sub-run's events as they happen. Aborting `signal`
     * stops the run — the launcher drops the project's stream and the project cancels it. A refusal
     * (403, 413, 422, 404, a project that is not running) throws before any event.
     */
    stream: async (
      name: string,
      input: Record<string, unknown>,
      onEvents: (events: AguiEvent[]) => void,
      signal?: AbortSignal,
    ): Promise<SubagentStreamEnd> => {
      const response = await fetch(`${base}/${encodeURIComponent(name)}/stream`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
        body: JSON.stringify({ input }),
        signal,
      })
      if (!response.ok || !response.body) {
        const text = await response.text()
        throw new SubagentApiError(describeRefusal(response.status, text, UNAVAILABLE), response.status)
      }
      return readRunStream(response.body, onEvents)
    },
  }
}

/** The title a sub-agent shows: its label, or its name when it has none. */
export const subagentTitle = (subagent: ConsoleSubagent): string => subagent.label || subagent.name

/** Sub-agents in title order, those matching the filter. */
export function filterSubagents(subagents: ConsoleSubagent[], query = ''): ConsoleSubagent[] {
  const needle = query.trim().toLowerCase()
  return subagents
    .filter(
      (subagent) =>
        !needle ||
        [subagent.name, subagent.label ?? '', subagent.description, subagent.framework].some((text) =>
          text.toLowerCase().includes(needle),
        ),
    )
    .sort((a, b) => subagentTitle(a).localeCompare(subagentTitle(b)))
}

/** The input typed as JSON: an object, or the sentence saying why not. */
export function parseInput(text: string): Record<string, unknown> | string {
  if (!text.trim()) return {}
  try {
    const value: unknown = JSON.parse(text)
    return value && typeof value === 'object' && !Array.isArray(value)
      ? (value as Record<string, unknown>)
      : 'Input must be a JSON object.'
  } catch (cause) {
    return `Not valid JSON: ${cause instanceof Error ? cause.message : String(cause)}`
  }
}
