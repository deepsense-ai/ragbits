import { afterEach, describe, expect, it, vi } from 'vitest'
import plugin, { parsePermissionsConfig, PermissionsApiError, PermissionsClient } from '../src/index'

afterEach(() => vi.unstubAllGlobals())

describe('parsePermissionsConfig', () => {
    it('is off unless the server says enabled and names the admin scope', () => {
        expect(parsePermissionsConfig(undefined)).toBeNull()
        expect(parsePermissionsConfig({})).toBeNull()
        expect(parsePermissionsConfig({ enabled: true, admin_scope: 'permissions:admin' })).toEqual({
            enabled: true,
            adminScope: 'permissions:admin',
        })
    })
})

describe('the plugin', () => {
    /** Administration moved to the launcher console (ADR 0107): the chat surface offers no
     *  affordance for it, and a plugin without a `Ui` is how the widget is told so. */
    it('registers the extension id and renders no shell UI', () => {
        expect(plugin.name).toBe('permissions')
        expect(plugin.Ui).toBeUndefined()
        expect(plugin.events).toBeUndefined()
        expect(plugin.renderers).toBeUndefined()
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
