/**
 * `returnToFor` — which post-login target the sign-in gate offers the server.
 *
 * The case that produced this: the launcher publishes `localhost` and binds `127.0.0.1`, the console
 * links each chat relatively so it inherits whichever the operator typed, and an absolute
 * `window.location.href` on the other spelling is an origin the server does not know itself by. It
 * drops it, and the callback's `return_to or "/"` lands the user on the operator console after a
 * login that in fact succeeded.
 */
import { describe, expect, it } from 'vitest'
import { returnToFor } from '../src/returnTo'

function at(href: string): Location {
    const url = new URL(href)
    return {
        href: url.href,
        origin: url.origin,
        pathname: url.pathname,
        search: url.search,
        hash: url.hash,
    } as Location
}

describe('returnToFor', () => {
    it('sends a relative path when the API is same-origin', () => {
        // Behind the launcher: the SPA and the API are one origin, whatever it is called.
        expect(returnToFor('/travel', at('http://localhost:8000/travel/'))).toBe('/travel/')
    })

    it('sends a relative path on the other spelling of loopback too', () => {
        // The whole point. `127.0.0.1` is a different origin to the browser and to the server's own
        // allowlist, but a relative path needs neither to agree about the hostname.
        expect(returnToFor('/travel', at('http://127.0.0.1:8000/travel/'))).toBe('/travel/')
    })

    it('keeps the query and hash, which carry the route the user was on', () => {
        expect(returnToFor('', at('http://localhost:8000/travel/?c=abc#top'))).toBe('/travel/?c=abc#top')
    })

    it('sends the absolute URL when the frontend and API are genuinely different origins', () => {
        // Vite on :5173 against an API on :8100. A relative path would land on the API, which serves
        // no app — the absolute URL is the only thing that gets the user back to the frontend.
        expect(returnToFor('http://localhost:8100', at('http://localhost:5173/'))).toBe('http://localhost:5173/')
    })

    it('falls back to the absolute URL rather than failing a login on an unparseable apiUrl', () => {
        expect(returnToFor('http://[bad', at('http://localhost:8000/travel/'))).toBe('http://localhost:8000/travel/')
    })
})
