/**
 * A project's app config (ADR 0279), through the launcher's relay at `/api/agents/{name}/config`.
 *
 * The list is every field of the project's `rb2.AppConfig` class: its value, its default, where
 * the value came from and whether the class marked it editable. Setting one sends only the value —
 * the launcher stamps who changed it — and the project validates it against the field's annotation.
 */
import { describeRefusal } from '../workflows/api'

/** Where a field's current value came from. */
export type ConfigSource = 'console' | 'environment' | 'default' | 'argument'

/** One field as the project's `/api/console/config` lists it. A secret's `value` is always null. */
export interface ConfigField {
  name: string
  label: string
  description: string
  /** The field's JSON Schema, from its annotation (`{}` for a type pydantic cannot describe). */
  schema: Record<string, unknown>
  env: string | null
  editable: boolean
  secret: boolean
  source: ConfigSource
  /** Whether the field has a value at all (a secret's one fact). */
  set: boolean
  value: unknown
  default: unknown
  updated_at: string | null
  updated_by: string | null
}

export interface AppConfigListing {
  /** The class's name, e.g. `Config`. */
  config: string
  fields: ConfigField[]
}

export class ConfigApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message)
  }
}

export const UNAVAILABLE =
  'This project serves no app config. Declare an rb2.AppConfig class and call app.set_app_config(config).'

export function configApi(project: string) {
  const base = `/api/agents/${encodeURIComponent(project)}/config`
  const request = async <T>(path: string, init?: RequestInit): Promise<T> => {
    const response = await fetch(base + path, init)
    if (!response.ok) {
      const text = await response.text()
      throw new ConfigApiError(describeRefusal(response.status, text, UNAVAILABLE), response.status)
    }
    return response.json() as Promise<T>
  }
  return {
    list: (): Promise<AppConfigListing> => request<AppConfigListing>(''),
    set: (name: string, value: unknown): Promise<ConfigField> =>
      request<ConfigField>(`/${encodeURIComponent(name)}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ value }),
      }),
    reset: (name: string): Promise<ConfigField> =>
      request<ConfigField>(`/${encodeURIComponent(name)}`, { method: 'DELETE' }),
  }
}

/** How a field is edited: a switch, a number, a choice, a line of text, or JSON for anything else. */
export type Editor = 'boolean' | 'integer' | 'number' | 'choice' | 'text' | 'json'

export function editorFor(schema: Record<string, unknown>): Editor {
  if (Array.isArray(schema.enum)) return 'choice'
  switch (schema.type) {
    case 'boolean':
      return 'boolean'
    case 'integer':
      return 'integer'
    case 'number':
      return 'number'
    case 'string':
      return 'text'
    default:
      return 'json'
  }
}

/** A value as the text its editor shows. */
export function draftOf(editor: Editor, value: unknown): string {
  if (editor === 'json') return JSON.stringify(value, null, 2) ?? 'null'
  return value === null || value === undefined ? '' : String(value)
}

/** The editor's text as the value to send, or an error naming what is wrong with it. */
export function parseDraft(editor: Editor, text: string): { value: unknown } | { error: string } {
  switch (editor) {
    case 'boolean':
      return { value: text === 'true' }
    case 'integer':
    case 'number': {
      const number = Number(text)
      if (text.trim() === '' || !Number.isFinite(number)) return { error: 'Enter a number.' }
      if (editor === 'integer' && !Number.isInteger(number)) return { error: 'Enter a whole number.' }
      return { value: number }
    }
    case 'json':
      try {
        return { value: JSON.parse(text) }
      } catch {
        return { error: 'Enter valid JSON.' }
      }
    default:
      return { value: text }
  }
}

/** A value as one line for the read-only list. */
export function shown(field: ConfigField): string {
  if (field.secret) return field.set ? 'Set' : 'Not set'
  if (field.value === null || field.value === undefined) return '—'
  return typeof field.value === 'string' ? field.value : JSON.stringify(field.value)
}

/** Where the value came from, in one line. */
export function provenance(field: ConfigField): string {
  switch (field.source) {
    case 'console': {
      const by = field.updated_by ? ` by ${field.updated_by}` : ''
      const at = field.updated_at
        ? ` · ${new Date(field.updated_at).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' })}`
        : ''
      return `Changed in the console${by}${at}`
    }
    case 'environment':
      return `From ${field.env ?? 'the environment'}`
    case 'argument':
      return 'Set in code'
    default:
      return 'Default'
  }
}
