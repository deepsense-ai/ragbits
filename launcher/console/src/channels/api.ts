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
