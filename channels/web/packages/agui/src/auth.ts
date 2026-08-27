/** Ending a session — here, and at the issuer that granted it. */

/** End the session on the server, and return where the browser must go next, if anywhere.
 *
 * An issuer that keeps its own session (a Cognito Hosted UI, an Okta org) answers `/logout` with
 * the URL that ends it there too. Deleting the local row without following it leaves the issuer's
 * cookie in place, so the next sign-in is answered with no prompt and the user lands straight back
 * in — a sign-out button that visibly does nothing (ADR 0051).
 *
 * Returns `undefined` when there is nothing further to do, which is the common case: Google and the
 * local password provider keep no session for this to end. A logout that fails, or answers with a
 * body that cannot be read, also returns `undefined` — the caller re-checks `/api/auth/user`
 * either way, and that is what decides whether the user is actually signed out.
 */
export async function signOut(apiUrl: string): Promise<string | undefined> {
    const res = await fetch(`${apiUrl}/api/auth/logout`, {
        method: 'POST',
        credentials: 'include',
    })
    if (!res.ok) return undefined
    try {
        const body = await res.json()
        const url = (body as { sign_out_url?: unknown })?.sign_out_url
        return typeof url === 'string' && url !== '' ? url : undefined
    } catch {
        return undefined
    }
}
