/**
 * The channels a project added (ADR 0181): which ways a user reaches its agents, and how each is set up.
 *
 * Reading needs `channels.read` for the project. Each channel describes itself — its configuration
 * (credentials only as set or not set), the URLs another system must be told, the files it
 * generates for that system (a Slack app manifest) with links to where they go, and its problems.
 *
 * A channel with shared locations (ADR 0198) lists them too (`locations.tsx`): the Slack channels and group
 * DMs the agent is enabled in — each running as a service account — and where someone asked and nobody
 * enabled it, with each location's access, connections, conversations and memory behind the permissions
 * each needs.
 *
 * A channel that authenticates callers by service account key (the MCP channel) lists those keys
 * (`keys.tsx`): minted here, shown once, revoked here.
 */
import { useCallback, useEffect, useState } from 'react'

import { I } from '../console/Icons'
import {
  CHANNELS_MANAGE,
  CHANNELS_MEMORY_MANAGE,
  CHANNELS_MEMORY_READ,
  CHANNELS_READ,
  CONVERSATIONS_READ,
  PROJECT_SCOPES_MANAGE,
  PROJECT_USERS_MANAGE,
  allows,
  type Permissions,
} from '../permissions'
import {
  channelAction,
  channelState,
  listChannels,
  type ChannelActionRequest,
  type ChannelFile,
  type ConsoleChannel,
} from './api'
import { CopyButton } from './CopyButton'
import { KEY_ACTIONS, KeysPanel } from './keys'
import { LocationDetail, LocationsPanel, type LocationRights } from './locations'
import './channels.css'

function download(file: ChannelFile) {
  const url = URL.createObjectURL(new Blob([file.content], { type: file.media_type }))
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = file.filename
  anchor.click()
  URL.revokeObjectURL(url)
}

/** Whether the channel administers shared locations: it lists some, or offers an action that is not
 *  about service account keys. */
function hasLocations(channel: ConsoleChannel): boolean {
  return (channel.locations?.length ?? 0) > 0 || (channel.actions ?? []).some((action) => !KEY_ACTIONS.has(action))
}

function ChannelDetail({
  project,
  channel,
  rights,
  act,
}: {
  project: string
  channel: ConsoleChannel
  rights: LocationRights
  act: (action: ChannelActionRequest) => Promise<Record<string, unknown> | null>
}) {
  const state = channelState(channel)
  const [openLocation, setOpenLocation] = useState('')
  const location = (channel.locations ?? []).find((candidate) => candidate.id === openLocation)
  if (location)
    // A location's detail takes the whole pane: the channel's setup stays one click away, not above it.
    return (
      <div className="channelDetail">
        <LocationDetail project={project} channelId={channel.id} location={location} rights={rights} act={act} back={() => setOpenLocation('')} />
      </div>
    )
  return (
    <div className="channelDetail">
      <section className="panel">
        <div className="panelHead">
          <div>
            <p className="eyebrow">Channel</p>
            <h2>{channel.title}</h2>
            <code className="mono">{channel.id}</code>
          </div>
          <span className={`pill ${state.tone}`}>{state.label}</span>
        </div>
        {channel.summary && <p className="channelSummary">{channel.summary}</p>}
        {!channel.described && (
          <p className="channelNote">
            This channel does not describe itself; it contributes {channel.parts.join(' and ') || 'nothing'}.
          </p>
        )}
        {channel.problems.length > 0 && (
          <ul className="channelProblems" role="alert">
            {channel.problems.map((problem) => (
              <li key={problem}>{problem}</li>
            ))}
          </ul>
        )}
        {channel.facts.length > 0 && (
          <dl className="channelFacts">
            {channel.facts.map((fact) => (
              <div key={fact.label}>
                <dt>{fact.label}</dt>
                <dd>
                  {fact.value === null ? (
                    <span className="channelUnset">not set</span>
                  ) : fact.secret ? (
                    <span className="pill ok">{fact.value}</span>
                  ) : (
                    fact.value
                  )}
                  {fact.help && <small>{fact.help}</small>}
                </dd>
              </div>
            ))}
          </dl>
        )}
      </section>
      {(channel.files.length > 0 || channel.links.length > 0) && (
        <section className="panel" aria-label="Set up">
          <div className="panelHead">
            <div>
              <h2>Set up</h2>
              <p>Generated for this deployment, with its URLs filled in.</p>
            </div>
          </div>
          {channel.links.length > 0 && (
            <div className="channelLinks">
              {channel.links.map((link, index) => (
                <a key={link.label} className={index ? 'btn' : 'btn primary'} href={link.url} target="_blank" rel="noreferrer" title={link.help ?? undefined}>
                  <I name="external" size={14} /> {link.label}
                </a>
              ))}
            </div>
          )}
          {channel.files.map((file) => (
            <details className="channelFile" key={file.filename}>
              <summary>
                <span>
                  <b>{file.label}</b> <code className="mono">{file.filename}</code>
                </span>
              </summary>
              {file.help && <p className="channelNote">{file.help}</p>}
              <div className="channelFileActions">
                <CopyButton text={file.content} label={`Copy ${file.filename}`} />
                <button type="button" className="btn" onClick={() => download(file)}>
                  Download
                </button>
              </div>
              <pre className="channelJson">{file.content}</pre>
            </details>
          ))}
        </section>
      )}
      {hasLocations(channel) && <LocationsPanel channel={channel} rights={rights} act={act} open={setOpenLocation} />}
      {(channel.actions ?? []).includes('mint_key') && <KeysPanel key={channel.id} channel={channel} rights={rights} act={act} />}
      {channel.endpoints.length > 0 && (
        <section className="panel" aria-label="Endpoints">
          <div className="panelHead">
            <div>
              <h2>Endpoints</h2>
              <p>Where this channel answers, as another system must be told.</p>
            </div>
          </div>
          <div className="channelRows">
            {channel.endpoints.map((endpoint) => (
              <div className="channelRow" key={endpoint.label}>
                <div>
                  <b>{endpoint.label}</b>
                  <code className="mono">{endpoint.url}</code>
                  {endpoint.help && <small>{endpoint.help}</small>}
                </div>
                <CopyButton text={endpoint.url} label={`Copy ${endpoint.label}`} />
              </div>
            ))}
          </div>
        </section>
      )}
    </div>
  )
}

export function ChannelsPage({ project, permissions }: { project: string; permissions?: Permissions }) {
  const read = allows(permissions, CHANNELS_READ)
  const rights: LocationRights = {
    manage: allows(permissions, CHANNELS_MANAGE),
    roles: allows(permissions, PROJECT_USERS_MANAGE),
    scopes: allows(permissions, PROJECT_SCOPES_MANAGE),
    conversations: allows(permissions, CONVERSATIONS_READ),
    memoryRead: allows(permissions, CHANNELS_MEMORY_READ),
    memoryManage: allows(permissions, CHANNELS_MEMORY_MANAGE),
  }
  const [channels, setChannels] = useState<ConsoleChannel[] | null>(null)
  const [error, setError] = useState('')
  const [selected, setSelected] = useState('')

  const load = useCallback(async () => {
    setError('')
    try {
      const listed = await listChannels(project)
      setChannels(listed)
      setSelected((current) => (listed.some((channel) => channel.id === current) ? current : (listed[0]?.id ?? '')))
    } catch (cause) {
      setChannels([])
      setError(cause instanceof Error ? cause.message : String(cause))
    }
  }, [project])
  useEffect(() => {
    if (read) void load()
  }, [load, read])

  const act = useCallback(
    async (action: ChannelActionRequest) => {
      setError('')
      try {
        const result = await channelAction(project, selected, action)
        await load()
        return result
      } catch (cause) {
        setError(cause instanceof Error ? cause.message : String(cause))
        return null
      }
    },
    [load, project, selected],
  )

  if (!read)
    return (
      <main>
        <p className="error">Channel access is required to read a project's channels.</p>
      </main>
    )

  const channel = channels?.find((candidate) => candidate.id === selected) ?? null
  return (
    <main className="channelsPage">
      <header>
        <div>
          <p className="eyebrow">Project · Channels</p>
          <h1>Channels</h1>
          <p>
            The ways a user reaches <b>{project}</b>'s agents, and what each one needs to be set up.
          </p>
        </div>
        <div className="headActions">
          <button type="button" className="btn" onClick={() => void load()}>
            <I name="reload" size={15} /> Reload
          </button>
        </div>
      </header>
      {error && (
        <p role="alert" className="error channelsGap">
          {error}
        </p>
      )}
      {channels !== null && channels.length === 0 && !error ? (
        <section className="panel channelsGap">
          <div className="empty">
            <b>No channel is added</b>
            <code>app.add_channel(WebChannel()...)</code>
            The project serves the AG-UI endpoint only. Its main file adds a channel to be reached another way.
          </div>
        </section>
      ) : (
        <div className="channelsGrid">
          <section className="panel channelList" aria-label="Added channels">
            <div className="panelHead">
              <div>
                <h2>Added</h2>
                <p>{channels ? `${channels.length} channel${channels.length === 1 ? '' : 's'}` : 'Loading…'}</p>
              </div>
            </div>
            {(channels ?? []).map((entry) => {
              const state = channelState(entry)
              return (
                <button
                  type="button"
                  key={entry.id}
                  className="channelItem"
                  aria-pressed={entry.id === selected}
                  onClick={() => setSelected(entry.id)}
                >
                  <span>
                    <b>{entry.title}</b>
                    <span className={`pill ${state.tone}`}>{state.label}</span>
                  </span>
                  <code>{entry.id}</code>
                </button>
              )
            })}
          </section>
          {channel ? (
            <ChannelDetail project={project} channel={channel} rights={rights} act={act} />
          ) : (
            <section className="panel">
              <div className="empty">{channels === null ? 'Loading…' : 'Pick a channel to read how it is set up.'}</div>
            </section>
          )}
        </div>
      )}
    </main>
  )
}
