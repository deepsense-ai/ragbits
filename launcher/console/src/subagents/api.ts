/**
 * A project's registered sub-agents, through the launcher's relay at `/api/agents/{name}/subagents` —
 * the tools relay (ADR 0169) for sub-agents.
 *
 * The list is what the application registered with `app.subagent(...)`: name, framework and the
 * input and output schemas. A run sends only the input — the launcher stamps who is running it — and
 * answers with the sub-agent's structured output and the AG-UI events of the sub-run, its trace.
 */
import type { AguiEvent } from '@ragbits/agui'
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

/**
 * A run the sub-agent finished: its structured output, or the exception it raised. Either way the
 * events of the sub-run come back — the inner AG-UI events, `RUN_STARTED` through the terminal.
 */
export type SubagentRunResult =
  | { ok: true; output: unknown; events: AguiEvent[]; duration_ms: number }
  | { ok: false; error: { type: string; message: string }; events: AguiEvent[]; duration_ms: number }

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
