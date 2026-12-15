import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { FEATURES_MANAGE, FEATURES_READ, type Permissions } from '../permissions'
import { parseConsoleTheme, type ThemeChoice } from '../console/theme'
import { type FeatureFlag, PluginsPage, type ThemeMenu } from './PluginsPage'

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

const ocean = parseConsoleTheme({ id: 'ocean', label: 'Ocean', scheme: 'system', tokens: { light: { '--accent': '#0e7490' }, dark: { '--accent': '#22d3ee' } } })!
const forest = parseConsoleTheme({ id: 'forest', label: 'Forest', scheme: 'light', tokens: { light: { '--accent': '#2f6f4e' }, dark: null } })!

const menu = (choice: ThemeChoice, chosen: ThemeChoice[]): ThemeMenu => ({
    offered: [ocean, forest],
    project: forest,
    choice,
    choose: (next) => chosen.push(next),
})

it("lists the project's themes in a menu and passes on the operator's pick", async () => {
    const chosen: ThemeChoice[] = []
    render(<PluginsPage plugins={plugins} project="travel" permissions={permissions()} themes={menu({ kind: 'project' }, chosen)} />)
    const group = await screen.findByRole('radiogroup', { name: 'Console theme' })
    expect(group).toBeTruthy()
    expect(screen.getByRole('radio', { name: /Project default/ })).toBeChecked()
    expect(screen.getByText('Follows the project: Forest')).toBeTruthy()
    // A theme without a dark half offers no scheme.
    expect(screen.queryByRole('combobox', { name: 'Forest scheme' })).toBeNull()

    fireEvent.click(screen.getByRole('radio', { name: /Ocean/ }))
    fireEvent.change(screen.getByRole('combobox', { name: 'Ocean scheme' }), { target: { value: 'dark' } })
    fireEvent.click(screen.getByRole('radio', { name: /^Console/ }))

    expect(chosen).toEqual([
        { kind: 'theme', id: 'ocean', scheme: 'system' },
        { kind: 'theme', id: 'ocean', scheme: 'dark' },
        { kind: 'console' },
    ])
})

it('shows the project default checked when the picked theme is gone', async () => {
    render(
        <PluginsPage
            plugins={plugins}
            project="travel"
            permissions={permissions()}
            themes={menu({ kind: 'theme', id: 'retired', scheme: 'light' }, [])}
        />,
    )
    expect(await screen.findByRole('radio', { name: /Project default/ })).toBeChecked()
})

it('isolates installed panels and omits disabled or unknown plugins', async () => {
    const panels = { memory: '<h1>Usage</h1>', feedback: 'disabled', unknown: 'unknown' }
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ features: flags, panels }))))
    const listed = [plugins[0], { ...plugins[1], enabled: false }]
    render(<PluginsPage plugins={listed} project="travel" permissions={permissions(FEATURES_READ)} />)
    const frame = await screen.findByTitle('memory extension')
    expect(frame).toHaveAttribute('sandbox', 'allow-scripts')
    expect(frame.getAttribute('srcdoc')).toContain("default-src 'none'")
    expect(frame.getAttribute('srcdoc')).toContain('<h1>Usage</h1>')
    expect(screen.queryByTitle('unknown extension')).toBeNull()
    expect(screen.queryByTitle('feedback extension')).toBeNull()
})
