import { describe, expect, it, vi, afterEach } from 'vitest'
import { signOut } from '../src/auth'

const stubFetch = (impl: () => unknown) => vi.stubGlobal('fetch', vi.fn(async () => impl()))

afterEach(() => vi.unstubAllGlobals())

describe('signOut', () => {
    it('posts to /api/auth/logout with the session cookie', async () => {
        const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => ({
            ok: true,
            json: async () => ({ success: true }),
        }))
        vi.stubGlobal('fetch', fetchMock)

        await signOut('http://x')

        const [url, init] = fetchMock.mock.calls[0]
        expect(url).toBe('http://x/api/auth/logout')
        expect(init?.method).toBe('POST')
        // Without this the server sees no session and deletes nothing.
        expect(init?.credentials).toBe('include')
    })

    it('returns the URL an issuer that keeps its own session answers with', async () => {
        stubFetch(() => ({
            ok: true,
            json: async () => ({
                success: true,
                sign_out_url: 'https://pool.auth.eu-west-1.amazoncognito.com/logout?client_id=a',
            }),
        }))
        expect(await signOut('http://x')).toBe(
            'https://pool.auth.eu-west-1.amazoncognito.com/logout?client_id=a'
        )
    })

    it('returns nothing for a provider that keeps no session upstream', async () => {
        // Google and the local password provider: the field is omitted entirely, not sent as null.
        stubFetch(() => ({ ok: true, json: async () => ({ success: true }) }))
        expect(await signOut('http://x')).toBeUndefined()
    })

    it('returns nothing rather than navigating somewhere useless', async () => {
        // A non-string would become `location.assign(undefined)` — a navigation to the literal
        // string "undefined" — so it is checked rather than passed through.
        for (const sign_out_url of [null, '', 42, {}, undefined]) {
            stubFetch(() => ({ ok: true, json: async () => ({ success: true, sign_out_url }) }))
            expect(await signOut('http://x')).toBeUndefined()
        }
    })

    it('returns nothing when the logout failed', async () => {
        stubFetch(() => ({ ok: false, status: 500, json: async () => ({}) }))
        expect(await signOut('http://x')).toBeUndefined()
    })

    it('returns nothing when the body cannot be read', async () => {
        // The logout still happened server-side; the caller re-checks /api/auth/user either way.
        stubFetch(() => ({
            ok: true,
            json: async () => {
                throw new SyntaxError('not json')
            },
        }))
        expect(await signOut('http://x')).toBeUndefined()
    })
})
