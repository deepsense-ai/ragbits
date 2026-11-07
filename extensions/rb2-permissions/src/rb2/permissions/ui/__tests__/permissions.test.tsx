import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ChatStore } from '@ragbits/agui'
import { ShellSurfaces, type ChatPluginUiContext } from '@ragbits/chat'
import plugin, { parsePermissionsConfig, PermissionsApiError, PermissionsClient } from '../src/index'

afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
})

describe('parsePermissionsConfig', () => {
    it('is off unless the server says enabled and names the admin scope', () => {
        expect(parsePermissionsConfig(undefined)).toBeNull()
        expect(parsePermissionsConfig({})).toBeNull()
        expect(parsePermissionsConfig({ enabled: true, admin_scope: 'permissions:admin' })).toEqual({
            enabled: true,
            adminScope: 'permissions:admin',
            workspaceEntry: true,
        })
        expect(
            parsePermissionsConfig({ enabled: true, admin_scope: 'permissions:admin', workspace_entry: false })?.workspaceEntry,
        ).toBe(false)
    })
})

describe('the plugin', () => {
    /** A plugin context the way the widget hands it: one workspace home mounted, the caller's
     *  scopes already read (`ctx.scopes`). */
    const context = (over: Partial<ChatPluginUiContext> = {}): { ctx: ChatPluginUiContext; home: HTMLElement } => {
        const home = document.createElement('div')
        document.body.appendChild(home)
        const ctx: ChatPluginUiContext = {
            apiUrl: 'https://agent.test',
            variant: 'full',
            store: new ChatStore({ url: 'https://agent.test/agui' }),
            uiConfig: { consoleUrl: '/admin/' } as unknown as ChatPluginUiContext['uiConfig'],
            scopes: ['permissions:admin'],
            featureConfig: { enabled: true, admin_scope: 'permissions:admin' },
            readOnly: false,
            sharedWithMe: false,
            openedConversation: null,
            slots: { headerActions: null, headerCenter: null, sidebar: home, menu: null, composerAbove: null, dock: null },
            setFeedback: () => {},
            setSlashCommands: () => {},
            onAuthError: vi.fn(),
            shell: new ShellSurfaces(),
            openConversation: vi.fn(async () => false),
            ...over,
        }
        return { ctx, home }
    }
    const Ui = plugin.Ui!

    /** Administration itself lives in the launcher console (ADR 0107): the chat surface folds
     *  nothing and renders no event — the one thing it draws is the way there (ADR 0142). */
    it('registers the extension id with no fold and no renderers', () => {
        expect(plugin.name).toBe('permissions')
        expect(plugin.events).toBeUndefined()
        expect(plugin.renderers).toBeUndefined()
    })

    it('offers the console as a workspace link to a caller holding the admin scope', () => {
        const { ctx, home } = context()
        render(<Ui ctx={ctx} />)
        const link = screen.getByTestId('permissions-console-link')
        expect(home.contains(link)).toBe(true)
        // A relative console URL is the launcher's, so it resolves against the API origin.
        expect(link).toHaveAttribute('href', 'https://agent.test/admin/')
        expect(link).toHaveTextContent('Admin console')
    })

    it('resolves the console against the page when the host hands the widget a relative API URL', () => {
        // A same-origin host passes `''` as `apiUrl`: a fine prefix for fetch, but not a URL to
        // resolve against — the plugin must not crash the whole render over it.
        const { ctx } = context({ apiUrl: '' })
        render(<Ui ctx={ctx} />)
        expect(screen.getByTestId('permissions-console-link')).toHaveAttribute(
            'href',
            new URL('/admin/', window.location.href).toString(),
        )
    })

    it('offers nothing to a caller without the scope, while the scopes are unknown, with no console published, or with the entry turned off', () => {
        for (const over of [
            { scopes: ['reports:read'] },
            { scopes: null },
            { uiConfig: { consoleUrl: null } as unknown as ChatPluginUiContext['uiConfig'] },
            { featureConfig: { enabled: true, admin_scope: 'permissions:admin', workspace_entry: false } },
        ] satisfies Partial<ChatPluginUiContext>[]) {
            const { ctx } = context(over)
            const view = render(<Ui ctx={ctx} />)
            expect(screen.queryByTestId('permissions-console-link')).toBeNull()
            view.unmount()
        }
    })
})

describe('PermissionsClient', () => {
    it('reads the caller’s own standing with the widget’s credentials', async () => {
        const fetch = vi.fn(async () =>
            new Response(JSON.stringify({ scopes: ['reports:read'], roles: ['manager'], admin: false }), { status: 200 }),
        )
        vi.stubGlobal('fetch', fetch)
        const client = new PermissionsClient({ baseUrl: 'https://agent.test/', headers: { authorization: 'Bearer t' } })
        await expect(client.me()).resolves.toEqual({ scopes: ['reports:read'], roles: ['manager'], admin: false })
        const [url, init] = fetch.mock.calls[0] as unknown as [string, RequestInit]
        expect(url).toBe('https://agent.test/api/permissions/me')
        expect(init.credentials).toBe('include')
        expect((init.headers as Record<string, string>).authorization).toBe('Bearer t')
    })

    it('reports a 401 to the auth-expiry flow and surfaces the server’s reason', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ detail: 'signed out' }), { status: 401 })))
        const onAuthError = vi.fn()
        const client = new PermissionsClient({ baseUrl: 'https://agent.test', onAuthError })
        await expect(client.me()).rejects.toBeInstanceOf(PermissionsApiError)
        expect(onAuthError).toHaveBeenCalledOnce()
    })
})
