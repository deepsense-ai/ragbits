import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { FEATURES_MANAGE, FEATURES_READ, type Permissions } from '../permissions'
import { type FeatureFlag, PluginsPage } from './PluginsPage'

const permissions = (...ids: string[]): Permissions => ({
    allow: ids.map((permission) => ({ permission, projects: null })),
    deny: [],
})

const plugins = [
    { id: 'memory', projects: ['travel'], ui_enabled: true },
    { id: 'feedback', projects: ['travel'], ui_enabled: true },
]

let flags: FeatureFlag[]
let sent: { url: string; method: string; body: unknown }[]

beforeEach(() => {
    sent = []
    flags = [{ id: 'memory', enabled: true, default: true, updated_at: null, updated_by: null }]
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
        const method = init?.method ?? 'GET'
        const body = init?.body ? JSON.parse(String(init.body)) : undefined
        sent.push({ url, method, body })
        if (method === 'PUT') {
            const id = url.split('/').pop()
            flags = flags.map((flag) => (flag.id === id ? { ...flag, enabled: body.enabled, updated_by: 'ada@example.com' } : flag))
            return new Response(JSON.stringify(flags.find((flag) => flag.id === id)))
        }
        return new Response(JSON.stringify({ features: flags }))
    }))
})

afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
})

it('offers a switch only for flagged extensions and sends the flipped state', async () => {
    render(<PluginsPage plugins={plugins} project="travel" permissions={permissions(FEATURES_READ, FEATURES_MANAGE)} />)
    const toggle = await screen.findByRole('switch', { name: 'Feature flag memory' })
    expect(screen.queryByRole('switch', { name: 'Feature flag feedback' })).toBeNull()
    expect(toggle).toBeChecked()

    fireEvent.click(toggle)

    await waitFor(() => expect(screen.getByRole('switch', { name: 'Feature flag memory' })).not.toBeChecked())
    expect(sent.at(-1)).toEqual({ url: '/api/agents/travel/features/memory', method: 'PUT', body: { enabled: false } })
})

it('shows the switch read-only without features.manage', async () => {
    render(<PluginsPage plugins={plugins} project="travel" permissions={permissions(FEATURES_READ)} />)
    expect(await screen.findByRole('switch', { name: 'Feature flag memory' })).toBeDisabled()
})

it('reads no flags without features.read', async () => {
    render(<PluginsPage plugins={plugins} project="travel" permissions={permissions()} />)
    await screen.findByText('memory')
    expect(screen.queryByRole('switch')).toBeNull()
    expect(sent).toEqual([])
})
