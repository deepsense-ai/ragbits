/**
 * The channels a project added (ADR 0181): which ways a user reaches its agents, and how each is set up.
 *
 * Reading needs `channels.read` for the project. Each channel describes itself — its configuration
 * (credentials only as set or not set), the URLs another system must be told, the files it
 * generates for that system (a Slack app manifest) with links to where they go, and its problems.
 */
import { useCallback, useEffect, useState } from 'react'

import { I } from '../console/Icons'
import { CHANNELS_READ, allows, type Permissions } from '../permissions'
import { channelState, listChannels, type ChannelFile, type ConsoleChannel } from './api'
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

function ChannelDetail({ channel }: { channel: ConsoleChannel }) {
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
            <ChannelDetail channel={channel} />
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
