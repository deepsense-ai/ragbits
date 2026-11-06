/**
 * A project's declared tools (ADR 0169), through the launcher's relay at `/api/agents/{name}/tools`.
 *
 * The list is the application's declarations, and the tools its extensions contribute: name, schemas
 * and how to present each one, from the tools' annotations (ADR 0241). A call
 * sends only the arguments — the launcher stamps who is calling, and the project binds the tool for
 * that operator, so a tool acting on a user's behalf acts on the operator's.
 */
import type { RJSFSchema } from '@rjsf/utils'
import { describeRefusal } from '../workflows/api'

/** One declared tool as the project's `/api/console/tools` lists it. */
export interface ConsoleTool {
  name: string
  title: string
  description: string
  group: string | null
  /** The tool acts on the world (sends, writes, buys): the console asks before calling. */
  confirm: boolean
  /** Tool annotations (ADR 0241): claims, `null` when the tool makes none. */
  read_only: boolean | null
  destructive: boolean | null
  /** The scope the project gates this tool on, when it says so. */
  scope: string | null
  input_schema: RJSFSchema
  output_schema: RJSFSchema | null
}

/** A call the tool answered: its result, or the exception it raised (screened for credentials). */
export type ToolCallResult =
  | { name: string; ok: true; result: unknown; elapsed_ms: number }
  | { name: string; ok: false; error: { type: string; message: string }; elapsed_ms: number }

export class ToolApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message)
  }
}

export const UNAVAILABLE = 'This project declares no tools for the console.'

export function toolApi(project: string) {
  const base = `/api/agents/${encodeURIComponent(project)}/tools`
  const request = async <T>(path: string, init?: RequestInit): Promise<T> => {
    const response = await fetch(base + path, init)
    if (!response.ok) {
      const text = await response.text()
      throw new ToolApiError(describeRefusal(response.status, text, UNAVAILABLE), response.status)
    }
    return response.json() as Promise<T>
  }
  return {
    list: async (): Promise<ConsoleTool[]> => (await request<{ tools: ConsoleTool[] }>('')).tools,
    call: (name: string, args: Record<string, unknown>): Promise<ToolCallResult> =>
      request<ToolCallResult>(`/${encodeURIComponent(name)}/call`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ arguments: args }),
      }),
  }
}

/** Tools by group, groups and tools in name order, the ungrouped last. */
export function groupTools(tools: ConsoleTool[], query = ''): [string, ConsoleTool[]][] {
  const needle = query.trim().toLowerCase()
  const matches = tools.filter(
    (tool) =>
      !needle ||
      [tool.name, tool.title, tool.description, tool.group ?? ''].some((text) => text.toLowerCase().includes(needle)),
  )
  const groups = new Map<string, ConsoleTool[]>()
  for (const tool of matches) {
    const key = tool.group ?? ''
    groups.set(key, [...(groups.get(key) ?? []), tool])
  }
  return [...groups.entries()]
    .sort(([a], [b]) => (a === '' ? 1 : b === '' ? -1 : a.localeCompare(b)))
    .map(([group, list]) => [group, [...list].sort((x, y) => x.title.localeCompare(y.title))])
}

/** The arguments typed as JSON: an object, or the sentence saying why not. */
export function parseArguments(text: string): Record<string, unknown> | string {
  if (!text.trim()) return {}
  try {
    const value: unknown = JSON.parse(text)
    return value && typeof value === 'object' && !Array.isArray(value)
      ? (value as Record<string, unknown>)
      : 'Arguments must be a JSON object.'
  } catch (cause) {
    return `Not valid JSON: ${cause instanceof Error ? cause.message : String(cause)}`
  }
}
