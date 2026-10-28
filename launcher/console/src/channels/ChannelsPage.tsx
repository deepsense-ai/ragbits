/**
 * The channels a project added (ADR 0181): which ways a user reaches its agents, and how each is set up.
 *
 * Reading needs `channels.read` for the project. Each channel describes itself — its configuration
 * (credentials only as set or not set), the URLs another system must be told, the files it
 * generates for that system (a Slack app manifest) with links to where they go, and its problems.
 *
 * A channel with shared places (ADR 0198) lists them too: the Slack channels and group DMs the agent
 * is enabled in — each running as its own account, with its own roles, scopes and connections — and
 * where someone asked and nobody enabled it. Changing any of that needs `channels.manage`; changing a
 * place's roles also needs the project's users permission, and its scopes the project's scopes
 * permission — the launcher refuses either without it, and the editor does not offer it.
 */
import { useCallback, useEffect, useState } from 'react'

import { I } from '../console/Icons'
import {
  CHANNELS_MANAGE,
  CHANNELS_READ,
  PROJECT_SCOPES_MANAGE,
  PROJECT_USERS_MANAGE,
  allows,
  type Permissions,
} from '../permissions'
import {
  accessChanges,
  bindingState,
  channelAction,
  channelState,
  listChannels,
  type ChannelActionRequest,
  type ChannelFile,
  type ChannelPlace,
  type ConsoleChannel,
} from './api'
import './channels.css'

function CopyButton({ text, label }: { text: string; label: string }) {
  const [copied, setCopied] = useState(false)
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text)
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1500)
    } catch {
      setCopied(false)
    }
  }
  return (
    <button type="button" className="btn" aria-label={label} onClick={() => void copy()}>
      {copied ? 'Copied' : 'Copy'}
    </button>
  )
}

function download(file: ChannelFile) {
  const url = URL.createObjectURL(new Blob([file.content], { type: file.media_type }))
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = file.filename
  anchor.click()
  URL.revokeObjectURL(url)
}

function names(text: string): string[] {
  return text
    .split(',')
    .map((part) => part.trim())
    .filter(Boolean)
}

/** What the operator may change about a place's access, beyond `channels.manage`. */
interface AccessRights {
  roles: boolean
  scopes: boolean
}

/**
 * A place's roles and direct scopes, as stored, edited apart from what they come to in effect.
 * Remounted (by its `key`) whenever what is stored changes, so it always opens on the stored state.
 * Saves only the parts that differ; an emptied field clears that part on purpose.
 */
function AccessEditor({
  place,
  rights,
  act,
}: {
  place: ChannelPlace
  rights: AccessRights
  act: (action: ChannelActionRequest) => Promise<Record<string, unknown> | null>
}) {
  const recorded = place.direct_scopes !== null && place.direct_scopes !== undefined
  const offered = [...new Set([...(place.assignable_roles ?? []), ...place.roles])].sort()
  const [roles, setRoles] = useState<string[]>(place.roles)
  const [granted, setGranted] = useState((place.direct_scopes ?? []).join(', '))
  const [denied, setDenied] = useState((place.denied_scopes ?? []).join(', '))
  if (place.direct_scopes === undefined)
    return <small>This project is older than the access editor — change this place's access after upgrading it.</small>
  const changes = accessChanges(place, {
    roles,
    direct_scopes: recorded && rights.scopes ? names(granted) : null,
    denied_scopes: recorded && rights.scopes ? names(denied) : null,
  })
  const changed = Object.keys(changes).length > 0
  return (
    <fieldset className="placeAccess" aria-label={`Access of ${place.label}`}>
      <legend>Access</legend>
      {rights.roles && offered.length > 0 ? (
        <div className="placeRoles" role="group" aria-label="Roles">
          <span>Roles</span>
          {offered.map((role) => (
            <label key={role}>
              <input
                type="checkbox"
                checked={roles.includes(role)}
                onChange={(event) =>
                  setRoles((current) =>
                    event.target.checked ? [...current, role].sort() : current.filter((held) => held !== role),
                  )
                }
              />{' '}
              {role}
            </label>
          ))}
        </div>
      ) : (
        <small>
          Roles: {place.roles.join(', ') || 'none'}
          {rights.roles ? ' — this project lists no roles to choose from.' : ' — changing them needs Manage project users.'}
        </small>
      )}
      {!recorded ? (
        <small>This project records no direct scopes — give the place a role instead.</small>
      ) : rights.scopes ? (
        <>
          <label>
            Granted directly <input value={granted} onChange={(event) => setGranted(event.target.value)} placeholder="reports:read" />
          </label>
          <label>
            Denied directly <input value={denied} onChange={(event) => setDenied(event.target.value)} placeholder="none" />
          </label>
        </>
      ) : (
        <small>
          Granted directly: {(place.direct_scopes ?? []).join(', ') || 'none'} · Denied directly:{' '}
          {(place.denied_scopes ?? []).join(', ') || 'none'} — changing them needs Manage project scopes.
        </small>
      )}
      <small>Holds is what these come to: every role's scopes and the direct grants, without the denies.</small>
      {(rights.roles || (recorded && rights.scopes)) && (
        <button
          type="button"
          className="btn"
          disabled={!changed}
          onClick={() => void act({ name: 'set_access', place: place.id, arguments: changes })}
        >
          {changed ? 'Save access' : 'No changes'}
        </button>
      )}
    </fieldset>
  )
}

function PlaceRow({
  place,
  manage,
  rights,
  connections,
  act,
}: {
  place: ChannelPlace
  manage: boolean
  rights: AccessRights
  connections: string[]
  act: (action: ChannelActionRequest) => Promise<Record<string, unknown> | null>
}) {
  const [bind, setBind] = useState('')
  const enabled = place.status === 'enabled'
  const bindable = connections.filter((id) => !place.connections.includes(id))
  return (
    <div className="channelRow placeRow" data-testid={`place-${place.id}`}>
      <div>
        <b>{place.label}</b> <span className={`pill ${enabled ? 'ok' : place.status === 'requested' ? 'warn' : 'dim'}`}>{place.status}</span>
        <small>
          {place.kind} · <code className="mono">{place.id}</code>
        </small>
        {place.status !== 'requested' && (
          <small>
            Roles: {place.roles.join(', ') || 'none'} · Holds: {place.scopes.join(', ') || 'nothing'}
            {place.direct_scopes && place.direct_scopes.length > 0 && <> · Granted directly: {place.direct_scopes.join(', ')}</>}
            {place.denied_scopes && place.denied_scopes.length > 0 && <> · Denied directly: {place.denied_scopes.join(', ')}</>} ·
            Connections: {place.connections.join(', ') || 'none'}
          </small>
        )}
        {(place.bindings ?? [])
          .filter((binding) => binding.bound)
          .map((binding) => (
            <small key={binding.connection} data-testid={`binding-${place.id}-${binding.connection}`}>
              {binding.name}: {bindingState(binding)}
            </small>
          ))}
        {place.facts
          .filter((fact) => fact.value !== null)
          .map((fact) => (
            <small key={fact.label}>
              {fact.label}: {fact.value}
            </small>
          ))}
        {manage && enabled && (
          <AccessEditor
            key={JSON.stringify([place.roles, place.direct_scopes, place.denied_scopes, place.assignable_roles])}
            place={place}
            rights={rights}
            act={act}
          />
        )}
        {manage && enabled && (
          <div className="placeForms">
            {place.connections.map((id) => (
              <button
                type="button"
                className="btn"
                key={id}
                onClick={() => void act({ name: 'unbind_connection', place: place.id, arguments: { connection: id } })}
              >
                Unbind {id}
              </button>
            ))}
            {bindable.length > 0 && (
              <>
                <select aria-label="Connection to bind" value={bind} onChange={(event) => setBind(event.target.value)}>
                  <option value="">Bind a connection…</option>
                  {bindable.map((id) => (
                    <option key={id} value={id}>
                      {id}
                    </option>
                  ))}
                </select>
                <button
                  type="button"
                  className="btn"
                  disabled={!bind}
                  onClick={async () => {
                    const result = await act({ name: 'bind_connection', place: place.id, arguments: { connection: bind } })
                    const url = result?.authorize_url
                    if (typeof url === 'string') window.open(url, '_blank', 'noopener')
                  }}
                >
                  Bind
                </button>
              </>
            )}
          </div>
        )}
      </div>
      {manage && (
        <div className="channelFileActions">
          {enabled ? (
            <button type="button" className="btn" onClick={() => void act({ name: 'disable', place: place.id })}>
              Disable
            </button>
          ) : (
            <button type="button" className="btn primary" onClick={() => void act({ name: 'enable', place: place.id })}>
              Enable
            </button>
          )}
          {place.status === 'requested' && (
            <button type="button" className="btn" onClick={() => void act({ name: 'dismiss', place: place.id })}>
              Dismiss
            </button>
          )}
        </div>
      )}
    </div>
  )
}

function PlacesPanel({
  channel,
  manage,
  rights,
  act,
}: {
  channel: ConsoleChannel
  manage: boolean
  rights: AccessRights
  act: (action: ChannelActionRequest) => Promise<Record<string, unknown> | null>
}) {
  const [placeId, setPlaceId] = useState('')
  const [kind, setKind] = useState('channel')
  const places = channel.places ?? []
  const connections = channel.options?.connections ?? []
  return (
    <section className="panel" aria-label="Places">
      <div className="panelHead">
        <div>
          <h2>Places</h2>
          <p>
            Shared places the agent answers in. Each runs as its own account — its roles, scopes and connections — and
            nobody in it needs a linked account. A 1:1 direct message always runs as the person.
          </p>
        </div>
      </div>
      {places.length === 0 && <div className="empty">No place is enabled, and nobody has asked in one yet.</div>}
      <div className="channelRows">
        {places.map((place) => (
          <PlaceRow key={place.id} place={place} manage={manage} rights={rights} connections={connections} act={act} />
        ))}
      </div>
      {manage && (
        <form
          className="placeForms"
          onSubmit={(event) => {
            event.preventDefault()
            if (placeId.trim())
              void act({ name: 'enable', place: placeId.trim(), arguments: { channel_type: kind } }).then((result) => {
                if (result) setPlaceId('')
              })
          }}
        >
          <label>
            Channel id <input value={placeId} onChange={(event) => setPlaceId(event.target.value)} placeholder="C0123456789" />
          </label>
          <select aria-label="Place kind" value={kind} onChange={(event) => setKind(event.target.value)}>
            <option value="channel">Channel</option>
            <option value="group">Private channel</option>
            <option value="mpim">Group DM</option>
          </select>
          <button type="submit" className="btn primary">
            Enable a place
          </button>
        </form>
      )}
    </section>
  )
}

function ChannelDetail({
  channel,
  manage,
  rights,
  act,
}: {
  channel: ConsoleChannel
  manage: boolean
  rights: AccessRights
  act: (action: ChannelActionRequest) => Promise<Record<string, unknown> | null>
}) {
  const state = channelState(channel)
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
      {(channel.actions?.length ?? 0) > 0 && <PlacesPanel channel={channel} manage={manage} rights={rights} act={act} />}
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
  const read = allows(permissions, CHANNELS_READ, project)
  const manage = allows(permissions, CHANNELS_MANAGE, project)
  const rights: AccessRights = {
    roles: allows(permissions, PROJECT_USERS_MANAGE, project),
    scopes: allows(permissions, PROJECT_SCOPES_MANAGE, project),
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
            <ChannelDetail channel={channel} manage={manage} rights={rights} act={act} />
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
