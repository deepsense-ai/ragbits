import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { CHANNELS_READ, type Permissions } from '../permissions'
import { channelState, type ConsoleChannel } from './api'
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
