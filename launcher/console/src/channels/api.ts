/**
 * The channels a project added (ADR 0181), through the launcher's relay at `/api/agents/{name}/channels`.
 *
 * Each channel describes itself: what it is configured with (a credential only as set or not set),
 * the URLs and files another system must be given, and what keeps it from working.
 */
import { describeRefusal } from '../workflows/api'

export interface ChannelFact {
  label: string
  /** `null` reads *not set*. */
  value: string | null
  help: string | null
  /** The value says whether a credential is set, never what it is. */
  secret: boolean
}

export interface ChannelEndpoint {
  label: string
  url: string
  help: string | null
}

export interface ChannelFile {
  label: string
  filename: string
  content: string
  media_type: string
  help: string | null
}

export interface ChannelLink {
  label: string
  url: string
  help: string | null
}

/**
 * A shared location a channel administers (ADR 0198) — a Slack channel or group DM. `status` is
 * `enabled`, `disabled`, or `requested` (someone asked there and nobody enabled it).
 *
 * What its service account may reach comes in parts an editor keeps apart: `roles`, the scopes
 * granted (`direct_scopes`) and denied (`denied_scopes`) to it directly — `null` where the project
 * records no direct scopes, absent from a project older than this editor — and `scopes`, what all of
 * that comes to in effect, for reading only. `assignable_roles` are the roles it may be given.
 */
export interface ChannelLocation {
  id: string
  label: string
  kind: string
  status: 'enabled' | 'disabled' | 'requested' | string
  roles: string[]
  scopes: string[]
  connections: string[]
  facts: ChannelFact[]
  direct_scopes?: string[] | null
  denied_scopes?: string[] | null
  assignable_roles?: string[]
  /** The service account it runs as (ADR 0220), and whether that account is stopped. */
  service_account?: string | null
  service_account_disabled?: boolean
  /** The names an operator may assign it to, and the other locations on the same account. */
  service_accounts?: string[]
  shared_with?: string[]
  /** How the location holds each connection (ADR 0202); absent from a project older than this console. */
  bindings?: LocationBinding[]
  /** Where each scope comes from, as the scope source explains it (ADR 0209); `sources: null` is unknown. */
  provenance?: ScopeProvenance[]
}

/** One scope the location holds or is denied, and where it comes from — for reading only. */
export interface ScopeProvenance {
  scope: string
  /** `role <name>`, `direct grant`, `default` — or `null` when the scope source does not say. */
  sources: string[] | null
  denied: boolean
  effective: boolean
}

/** A location connection's lifecycle state (ADR 0210). */
export type ConnectionState =
  | 'missing_permission'
  | 'not_configured'
  | 'unknown'
  | 'unavailable'
  | 'connected'
  | 'pending'
  | 'revoked'
  | 'unbound'

/** What a location's own turn last observed through a connection, while it still describes this credential. */
export interface ObservedResult {
  outcome: 'resolved' | 'unresolved' | 'answered' | 'raised' | string
  error?: string | null
  at: string | null
}

/** The last operator decision about a location's connection. */
export interface LocationEventRecord {
  event: 'consent_started' | 'consent_cancelled' | 'bound' | 'revoked' | 'unbound' | string
  by: string | null
  at: string | null
}

/**
 * One connection as a location holds it: its own grant (`account`) or a shared credential it was bound
 * to (`shared` — a tenant-wide grant or a project key), and whether its next turn reaches it.
 */
export interface LocationBinding {
  connection: string
  name: string
  credential: 'account' | 'shared' | null
  bound: boolean
  authorized: boolean
  /** A credential is present — never that the provider answers; `null` when it cannot be told passively. */
  available: boolean | null
  effective: boolean
  /** Absent from a project older than ADR 0210. */
  state?: ConnectionState
  required_scope?: string | null
  connectable?: boolean
  pending_until?: string | null
  /** The named shared credentials to choose from (ADR 0211), labels only; empty for one credential. */
  choices?: SharedCredentialChoice[]
  /** The named credential this location's binding chose. */
  choice?: string | null
  last_event?: LocationEventRecord | null
  last_credential?: ObservedResult | null
  last_call?: ObservedResult | null
  provider_health?: 'unknown'
}

/** One named shared credential a location may be bound to — never its value. */
export interface SharedCredentialChoice {
  id: string
  label: string
  /** `null`: whether it is set up cannot be told without asking its provider. */
  configured: boolean | null
}

/** The state of a binding, derived for a project older than ADR 0210 from what it did say. */
export function connectionState(binding: LocationBinding): ConnectionState {
  if (binding.state) return binding.state
  if (!binding.authorized) return 'missing_permission'
  if (binding.bound) return binding.available === null ? 'unknown' : binding.available ? 'connected' : 'not_configured'
  return 'unbound'
}

export const STATE_LABELS: Record<ConnectionState, string> = {
  missing_permission: 'Permission missing',
  not_configured: 'Not set up',
  unknown: 'Presence unknown',
  unavailable: 'Unavailable',
  connected: 'Connected',
  pending: 'Authorization pending',
  revoked: 'Revoked',
  unbound: 'Not bound',
}

/**
 * One service account key a channel authenticates callers with (the MCP channel). Only its `prefix`
 * is ever listed; the secret is answered once, by the `mint_key` action that created it.
 */
export interface ChannelKey {
  id: string
  label: string
  service_account: string
  prefix: string
  /** What the key reaches, as the channel names it. */
  resource: string
  created_at: string | null
  created_by: string | null
  last_used_at: string | null
}

/** What `mint_key` answers: the key as listed, and its secret — shown once, never again. */
export interface MintedKey {
  key: ChannelKey
  secret: string
}

/** One channel as the project's `/api/console/channels` lists it. */
export interface ConsoleChannel {
  id: string
  title: string
  summary: string | null
  /** What the channel contributes: `routes` it mounts, a `task` it runs for the server's lifetime. */
  parts: string[]
  /** The channel describes itself; one that does not is listed by its id alone. */
  described: boolean
  facts: ChannelFact[]
  endpoints: ChannelEndpoint[]
  files: ChannelFile[]
  links: ChannelLink[]
  problems: string[]
  /** Absent on a project from before channel administration (ADR 0198). */
  locations?: ChannelLocation[]
  actions?: string[]
  options?: Record<string, string[]>
  /** The service account keys a channel authenticates callers with; absent where it takes none. */
  keys?: ChannelKey[]
}

export class ChannelApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message)
  }
}

export const UNAVAILABLE = "This project's ragbits serves no channel list — upgrade it to read its channels here."

export async function listChannels(project: string): Promise<ConsoleChannel[]> {
  const response = await fetch(`/api/agents/${encodeURIComponent(project)}/channels`)
  if (!response.ok) {
    const text = await response.text()
    throw new ChannelApiError(describeRefusal(response.status, text, UNAVAILABLE), response.status)
  }
  return ((await response.json()) as { channels: ConsoleChannel[] }).channels
}

/** A channel's health in a word: what the list shows beside its name. */
export function channelState(channel: ConsoleChannel): { tone: 'ok' | 'warn' | 'dim'; label: string } {
  if (channel.problems.length)
    return { tone: 'warn', label: `${channel.problems.length} problem${channel.problems.length === 1 ? '' : 's'}` }
  return channel.described ? { tone: 'ok', label: 'Configured' } : { tone: 'dim', label: 'Not described' }
}

/** What the console sends for one channel action; the launcher stamps the operator. */
export interface ChannelActionRequest {
  name: string
  location?: string
  arguments?: Record<string, unknown>
}

/** Ask a channel to change its administration (ADR 0198); answers its result or throws its sentence. */
export async function channelAction(
  project: string,
  channel: string,
  action: ChannelActionRequest,
): Promise<Record<string, unknown>> {
  const response = await fetch(
    `/api/agents/${encodeURIComponent(project)}/channels/${encodeURIComponent(channel)}/actions`,
    { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(action) },
  )
  if (!response.ok) {
    const text = await response.text()
    let detail = ''
    try {
      detail = String((JSON.parse(text) as { detail?: unknown }).detail ?? '')
    } catch {
      detail = ''
    }
    throw new ChannelApiError(detail || describeRefusal(response.status, text, UNAVAILABLE), response.status)
  }
  return ((await response.json()) as { result: Record<string, unknown> }).result
}

// --- location reads (ADR 0209) ----------------------------------------------------------------------

/** One conversation of a location, as its index says it — never a transcript. */
export interface LocationConversation {
  conversation_id: string
  title: string | null
  status: string | null
  channel: string | null
  created_at: string | null
  updated_at: string | null
  turns: number
  started_by: string | null
  speakers: string[]
  more_speakers: number
}

export interface LocationConversationPage {
  location: string
  tenant_id: string
  conversations: LocationConversation[]
  total: number
  offset: number
  limit: number
}

/** One entry of a location's memory. */
export interface LocationMemoryEntry {
  id: string
  type: string
  content: string
  created_at: string
  updated_at: string
  last_used_at: string
  source_conversation_id: string | null
  inactive: boolean
}

export type LocationMemoryPage =
  | { available: false; reason: string }
  | { available: true; location: string; entries: LocationMemoryEntry[]; total: number; offset: number; limit: number }

async function readJson<T>(response: Response): Promise<T> {
  if (!response.ok) {
    const text = await response.text()
    let detail = ''
    try {
      detail = String((JSON.parse(text) as { detail?: unknown }).detail ?? '')
    } catch {
      detail = ''
    }
    throw new ChannelApiError(detail || describeRefusal(response.status, text, UNAVAILABLE), response.status)
  }
  return (await response.json()) as T
}

function locationBase(project: string, channel: string, location: string): string {
  return `/api/agents/${encodeURIComponent(project)}/channels/${encodeURIComponent(channel)}/locations/${encodeURIComponent(location)}`
}

export async function locationConversations(
  project: string,
  channel: string,
  location: string,
  page: { offset: number; limit: number },
): Promise<LocationConversationPage> {
  const query = new URLSearchParams({ offset: String(page.offset), limit: String(page.limit) })
  return readJson(await fetch(`${locationBase(project, channel, location)}/conversations?${query}`))
}

export async function locationMemory(
  project: string,
  channel: string,
  location: string,
  page: { offset: number; limit: number; search: string },
): Promise<LocationMemoryPage> {
  const query = new URLSearchParams({ offset: String(page.offset), limit: String(page.limit) })
  if (page.search.trim()) query.set('search', page.search.trim())
  return readJson(await fetch(`${locationBase(project, channel, location)}/memory?${query}`))
}

export async function forgetLocationMemory(project: string, channel: string, location: string, memoryId: string): Promise<void> {
  await readJson(
    await fetch(`${locationBase(project, channel, location)}/memory/forget`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ memory_id: memoryId }),
    }),
  )
}
