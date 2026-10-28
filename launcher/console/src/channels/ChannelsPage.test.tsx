import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import {
  CHANNELS_MANAGE,
  CHANNELS_READ,
  PROJECT_SCOPES_MANAGE,
  PROJECT_USERS_MANAGE,
  type Permissions,
} from '../permissions'
import { accessChanges, channelState, type ChannelPlace, type ConsoleChannel } from './api'
import { ChannelsPage } from './ChannelsPage'

const permissions = (...ids: string[]): Permissions => ({
  allow: ids.map((permission) => ({ permission, projects: null })),
  deny: [],
})

const channel = (id: string, extra: Partial<ConsoleChannel> = {}): ConsoleChannel => ({
  id,
  title: id,
  summary: null,
  parts: ['routes'],
  described: true,
  facts: [],
  endpoints: [],
  files: [],
  links: [],
  problems: [],
  ...extra,
})

const SLACK = channel('slack', {
  title: 'Slack',
  facts: [
    { label: 'Bot token', value: 'set', help: null, secret: true },
    { label: 'Workspace', value: null, help: null, secret: false },
  ],
  endpoints: [{ label: 'Events', url: 'https://ragbits.example.com/slack/events', help: null }],
  files: [{ label: 'App manifest', filename: 'manifest.json', content: '{"a":1}', media_type: 'application/json', help: null }],
  links: [{ label: 'Create the Slack app', url: 'https://api.slack.com/apps?new_app=1', help: null }],
  problems: ['No account link is declared.'],
})

let channels: ConsoleChannel[]

beforeEach(() => {
  channels = [channel('web', { title: 'Web' }), SLACK]
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => new Response(JSON.stringify({ channels }))),
  )
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

it('names a channel by its problems first, then whether it describes itself', () => {
  expect(channelState(SLACK).tone).toBe('warn')
  expect(channelState(channel('web')).tone).toBe('ok')
  expect(channelState(channel('hook', { described: false })).tone).toBe('dim')
})

it('lists the channels and shows the picked one with its endpoints, files and problems', async () => {
  render(<ChannelsPage project="travel" permissions={permissions(CHANNELS_READ)} />)
  fireEvent.click(await screen.findByRole('button', { name: /Slack/ }))

  expect(vi.mocked(fetch).mock.calls[0][0]).toBe('/api/agents/travel/channels')
  expect(screen.getByRole('alert').textContent).toContain('No account link is declared.')
  expect(screen.getByText('not set')).toBeTruthy()
  expect(screen.getByText('https://ragbits.example.com/slack/events')).toBeTruthy()
  expect(screen.getByRole('link', { name: /Create the Slack app/ }).getAttribute('href')).toBe(SLACK.links[0].url)
  expect(screen.getByRole('button', { name: 'Copy manifest.json' })).toBeTruthy()
})

it('says how to add a channel when the project has none', async () => {
  channels = []
  render(<ChannelsPage project="travel" permissions={permissions(CHANNELS_READ)} />)
  expect(await screen.findByText(/app.add_channel/)).toBeTruthy()
})

it('reads nothing without the channels permission', () => {
  render(<ChannelsPage project="travel" permissions={permissions()} />)
  expect(fetch).not.toHaveBeenCalled()
})

const WITH_PLACES = channel('slack', {
  title: 'Slack',
  actions: ['enable', 'disable', 'set_access', 'bind_connection', 'unbind_connection', 'dismiss'],
  options: { connections: ['gmail'] },
  places: [
    {
      id: 'C1',
      label: '#general',
      kind: 'channel',
      status: 'enabled',
      roles: ['slack-room'],
      scopes: ['reports:read'],
      connections: [],
      facts: [{ label: 'Enabled by', value: 'ops@corp.example', help: null, secret: false }],
    },
    { id: 'C2', label: 'C2', kind: 'channel', status: 'requested', roles: [], scopes: [], connections: [], facts: [] },
  ],
})

it('lists a channel’s places read-only without channels.manage', async () => {
  channels = [WITH_PLACES]
  render(<ChannelsPage project="travel" permissions={permissions(CHANNELS_READ)} />)
  expect(await screen.findByTestId('place-C1')).toHaveTextContent('#general')
  expect(screen.getByTestId('place-C1')).toHaveTextContent('Roles: slack-room')
  expect(screen.getByTestId('place-C2')).toHaveTextContent('requested')
  expect(screen.queryByRole('button', { name: 'Disable' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Enable a place' })).toBeNull()
})

it('posts an operator’s place action to the channel and reloads', async () => {
  channels = [WITH_PLACES]
  const fetchMock = vi.fn(async (_url: string, init?: RequestInit) =>
    init?.method === 'POST'
      ? new Response(JSON.stringify({ result: { status: 'enabled', place: 'C2' } }))
      : new Response(JSON.stringify({ channels })),
  )
  vi.stubGlobal('fetch', fetchMock)
  render(<ChannelsPage project="travel" permissions={permissions(CHANNELS_READ, CHANNELS_MANAGE)} />)
  await screen.findByTestId('place-C2')
  fireEvent.click(screen.getByRole('button', { name: 'Enable' }))
  await vi.waitFor(() => expect(fetchMock.mock.calls.some(([, init]) => init?.method === 'POST')).toBe(true))
  const [url, init] = fetchMock.mock.calls.find(([, init]) => init?.method === 'POST')!
  expect(url).toBe('/api/agents/travel/channels/slack/actions')
  expect(JSON.parse(String(init?.body))).toEqual({ name: 'enable', place: 'C2' })
})

it('shows a refused action’s sentence', async () => {
  channels = [WITH_PLACES]
  vi.stubGlobal(
    'fetch',
    vi.fn(async (_url: string, init?: RequestInit) =>
      init?.method === 'POST'
        ? new Response(JSON.stringify({ detail: 'A direct message is one person’s, never a shared place.' }), { status: 422 })
        : new Response(JSON.stringify({ channels })),
    ),
  )
  render(<ChannelsPage project="travel" permissions={permissions(CHANNELS_READ, CHANNELS_MANAGE)} />)
  await screen.findByTestId('place-C1')
  fireEvent.click(screen.getByRole('button', { name: 'Disable' }))
  expect(await screen.findByRole('alert')).toHaveTextContent('one person’s')
})

const STORED: ChannelPlace = {
  id: 'C9',
  label: '#ops',
  kind: 'channel',
  status: 'enabled',
  roles: ['slack-room'],
  scopes: ['connections:gmail', 'reports:read'],
  connections: [],
  facts: [],
  direct_scopes: ['connections:gmail'],
  denied_scopes: ['connections:slack'],
  assignable_roles: ['admin', 'mailer', 'slack-room'],
}

const ALL_RIGHTS = [CHANNELS_READ, CHANNELS_MANAGE, PROJECT_USERS_MANAGE, PROJECT_SCOPES_MANAGE]

/** Serve `place` (or whatever `next` became) and record every action posted. */
function serving(place: ChannelPlace) {
  let current = place
  const posted: Record<string, unknown>[] = []
  const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => {
    if (init?.method === 'POST') {
      posted.push(JSON.parse(String(init.body)))
      return new Response(JSON.stringify({ result: {} }))
    }
    return new Response(JSON.stringify({ channels: [channel('slack', { title: 'Slack', actions: ['set_access'], places: [current] })] }))
  })
  vi.stubGlobal('fetch', fetchMock)
  return {
    posted,
    store: (next: ChannelPlace) => {
      current = next
    },
  }
}

it('opens the access editor on what is stored, apart from what it comes to', async () => {
  serving(STORED)
  render(<ChannelsPage project="travel" permissions={permissions(...ALL_RIGHTS)} />)
  const row = await screen.findByTestId('place-C9')
  expect(row).toHaveTextContent('Holds: connections:gmail, reports:read')
  expect(screen.getByLabelText('Granted directly')).toHaveValue('connections:gmail')
  expect(screen.getByLabelText('Denied directly')).toHaveValue('connections:slack')
  expect(screen.getByRole('checkbox', { name: 'slack-room' })).toBeChecked()
  expect(screen.getByRole('checkbox', { name: 'mailer' })).not.toBeChecked()
  // Nothing edited, nothing to save — a save of what was read could only lose something.
  expect(screen.getByRole('button', { name: 'No changes' })).toBeDisabled()
})

it('saves only the part that changed, and an emptied field clears that part', async () => {
  const served = serving(STORED)
  render(<ChannelsPage project="travel" permissions={permissions(...ALL_RIGHTS)} />)
  fireEvent.click(await screen.findByRole('checkbox', { name: 'mailer' }))
  served.store({ ...STORED, roles: ['mailer', 'slack-room'] })
  fireEvent.click(screen.getByRole('button', { name: 'Save access' }))
  await vi.waitFor(() => expect(served.posted).toHaveLength(1))
  expect(served.posted[0]).toEqual({ name: 'set_access', place: 'C9', arguments: { roles: ['mailer', 'slack-room'] } })
  await screen.findByRole('button', { name: 'No changes' })

  fireEvent.change(screen.getByLabelText('Denied directly'), { target: { value: '' } })
  fireEvent.click(screen.getByRole('button', { name: 'Save access' }))
  await vi.waitFor(() => expect(served.posted).toHaveLength(2))
  expect(served.posted[1].arguments).toEqual({ denied_scopes: [] })
})

it('reopens on the refreshed stored state after a save', async () => {
  const served = serving(STORED)
  render(<ChannelsPage project="travel" permissions={permissions(...ALL_RIGHTS)} />)
  fireEvent.change(await screen.findByLabelText('Granted directly'), { target: { value: 'reports:read' } })
  served.store({ ...STORED, direct_scopes: ['reports:read'], scopes: ['reports:read'] })
  fireEvent.click(screen.getByRole('button', { name: 'Save access' }))
  await vi.waitFor(() => expect(screen.getByTestId('place-C9')).toHaveTextContent('Holds: reports:read'))
  expect(screen.getByLabelText('Granted directly')).toHaveValue('reports:read')
  expect(screen.getByLabelText('Denied directly')).toHaveValue('connections:slack')
  expect(screen.getByRole('button', { name: 'No changes' })).toBeDisabled()
})

it('offers only the parts the operator may change', async () => {
  serving(STORED)
  render(<ChannelsPage project="travel" permissions={permissions(CHANNELS_READ, CHANNELS_MANAGE)} />)
  const row = await screen.findByTestId('place-C9')
  expect(screen.queryByRole('checkbox')).toBeNull()
  expect(screen.queryByLabelText('Granted directly')).toBeNull()
  expect(screen.queryByRole('button', { name: /Save access|No changes/ })).toBeNull()
  expect(row).toHaveTextContent('needs Manage project users')
  expect(row).toHaveTextContent('needs Manage project scopes')
  cleanup()

  const served = serving(STORED)
  render(<ChannelsPage project="travel" permissions={permissions(CHANNELS_READ, CHANNELS_MANAGE, PROJECT_SCOPES_MANAGE)} />)
  fireEvent.change(await screen.findByLabelText('Granted directly'), { target: { value: '' } })
  fireEvent.click(screen.getByRole('button', { name: 'Save access' }))
  await vi.waitFor(() => expect(served.posted).toHaveLength(1))
  expect(served.posted[0].arguments).toEqual({ direct_scopes: [] })
})

it('does not edit the access of a place on a project older than the editor', async () => {
  const older = { ...STORED }
  delete older.direct_scopes
  delete older.denied_scopes
  delete older.assignable_roles
  serving(older)
  render(<ChannelsPage project="travel" permissions={permissions(...ALL_RIGHTS)} />)
  expect(await screen.findByTestId('place-C9')).toHaveTextContent('older than the access editor')
  expect(screen.queryByRole('button', { name: /Save access|No changes/ })).toBeNull()
})

it('computes the changes as sets, never from the effective scopes', () => {
  expect(accessChanges(STORED, { roles: ['slack-room'], direct_scopes: ['connections:gmail'], denied_scopes: ['connections:slack'] })).toEqual({})
  expect(accessChanges(STORED, { roles: ['slack-room'], direct_scopes: null, denied_scopes: null })).toEqual({})
  expect(accessChanges(STORED, { roles: [], direct_scopes: ['connections:gmail'], denied_scopes: [] })).toEqual({ roles: [], denied_scopes: [] })
})

it('says how a place holds each bound connection, and whether it is in reach', async () => {
  channels = [
    channel('slack', {
      title: 'Slack',
      actions: ['enable'],
      places: [
        {
          id: 'C9',
          label: '#ops',
          kind: 'channel',
          status: 'enabled',
          roles: [],
          scopes: [],
          connections: ['drive', 'gmail'],
          facts: [],
          bindings: [
            { connection: 'drive', name: 'Drive', credential: 'shared', bound: true, authorized: true, available: true, effective: true },
            { connection: 'gmail', name: 'Gmail', credential: 'account', bound: true, authorized: false, available: true, effective: false },
            { connection: 'cal', name: 'Calendar', credential: 'account', bound: false, authorized: true, available: false, effective: false },
          ],
        },
      ],
    }),
  ]
  render(<ChannelsPage project="travel" permissions={permissions(CHANNELS_READ)} />)
  expect(await screen.findByTestId('binding-C9-drive')).toHaveTextContent('Drive: shared credential, in reach')
  expect(screen.getByTestId('binding-C9-gmail')).toHaveTextContent('Gmail: own grant, scope not held')
  expect(screen.queryByTestId('binding-C9-cal')).toBeNull()
})
