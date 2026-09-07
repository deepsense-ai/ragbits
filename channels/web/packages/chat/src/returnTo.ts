/**
 * Where a redirect sign-in should land the browser once it comes back.
 *
 * The server vets this against an allowlist before storing it (`rb2.config.validate_return_to`)
 * and **silently drops** anything it cannot place, falling back to `/`. Under the launcher `/` is
 * the operator console, so a dropped `return_to` turns a perfectly successful login into what looks
 * like a bounce to the wrong app.
 *
 * The way it got dropped in practice: the launcher binds `127.0.0.1` and publishes `localhost`, both
 * reach the same server, and the console links each project's chat with a *relative* href — so the
 * chat inherits whichever spelling the operator happened to type. Sending `window.location.href`
 * then offers the server an origin that is not the one it knows itself by, and the guard is right to
 * refuse it.
 *
 * A same-origin-relative path sidesteps the whole question: `validate_return_to` always accepts one,
 * and it resolves against the origin the *callback* is served from — which is the origin that just
 * set the session cookie, and therefore the only origin where landing signed in is even possible.
 * Where the frontend and the API genuinely differ (Vite on :5173 against an API on :8100) a relative
 * path would land on the API instead, so there the absolute URL is still the right answer.
 */
export function returnToFor(apiUrl: string, location: Location = window.location): string {
    const here = `${location.pathname}${location.search}${location.hash}`
    try {
        // `apiUrl` may be absolute (`http://localhost:8100`), a path (`/travel`), or empty
        // (same-origin root); resolving against the document normalizes all three.
        const api = new URL(apiUrl || '/', location.href)
        return api.origin === location.origin ? here : location.href
    } catch {
        // An unparseable apiUrl is not a reason to fail a login; the absolute URL is what the
        // caller would have sent anyway.
        return location.href
    }
}
