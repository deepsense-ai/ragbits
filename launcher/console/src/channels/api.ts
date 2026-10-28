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
 * A shared place a channel administers (ADR 0198) — a Slack channel or group DM. `status` is
 * `enabled`, `disabled`, or `requested` (someone asked there and nobody enabled it).
 *
 * What the place's account may reach comes in parts an editor keeps apart: `roles`, the scopes
 * granted (`direct_scopes`) and denied (`denied_scopes`) to it directly — `null` where the project
 * records no direct scopes, absent from a project older than this editor — and `scopes`, what all of
 * that comes to in effect, for reading only. `assignable_roles` are the roles it may be given.
 */
export interface ChannelPlace {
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
  /** How the place holds each connection (ADR 0202); absent from a project older than this console. */
  bindings?: PlaceBinding[]
}

/**
 * One connection as a place holds it: its own grant (`account`) or a shared credential it was bound
 * to (`shared` — a tenant-wide grant or a project key), and whether its next turn reaches it.
 */
export interface PlaceBinding {
  connection: string
  name: string
  credential: 'account' | 'shared' | null
  bound: boolean
  authorized: boolean
  available: boolean
  effective: boolean
}

/** A binding in a few words: whose credential, and why it is or is not in reach. */
export function bindingState(binding: PlaceBinding): string {
  const whose = binding.credential === 'shared' ? 'shared credential' : 'own grant'
  if (binding.effective) return `${whose}, in reach`
  if (!binding.authorized) return `${whose}, scope not held`
  if (!binding.available) return binding.credential === 'shared' ? 'shared credential not set up' : 'consent not finished'
  return whose
}

/** What changes when an access edit is saved: only the parts that differ from what was read. */
export function accessChanges(
  place: ChannelPlace,
  edited: { roles: string[]; direct_scopes: string[] | null; denied_scopes: string[] | null },
): Record<string, string[]> {
  const same = (a: readonly string[] | null | undefined, b: readonly string[] | null) =>
    JSON.stringify([...new Set(a ?? [])].sort()) === JSON.stringify([...new Set(b ?? [])].sort())
  const changes: Record<string, string[]> = {}
  if (!same(place.roles, edited.roles)) changes.roles = edited.roles
  if (edited.direct_scopes !== null && !same(place.direct_scopes, edited.direct_scopes))
    changes.direct_scopes = edited.direct_scopes
  if (edited.denied_scopes !== null && !same(place.denied_scopes, edited.denied_scopes))
    changes.denied_scopes = edited.denied_scopes
  return changes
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
  places?: ChannelPlace[]
  actions?: string[]
  options?: Record<string, string[]>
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
  place?: string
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
