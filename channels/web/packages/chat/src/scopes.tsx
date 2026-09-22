/**
 * What this caller may see: the scopes the permissions extension reports for them
 * (`GET /api/permissions/me`), read once per session and handed to the widget's own controls and
 * to every plugin (`ctx.scopes`). An affordance the server would refuse is not offered — and,
 * for the prototype controls of ADR 0142, an affordance an administrator revoked is not shown.
 *
 * `null` means "unknown": the permissions feature is off, nobody is signed in yet, or the read
 * failed. A gate reads `null` as "not held", never as "everything".
 */
import { createContext, useContext, useEffect } from 'react'
import { createApiTransport } from '@ragbits/agui'

export type Scopes = readonly string[] | null

const ScopesContext = createContext<Scopes>(null)
export const ScopesProvider = ScopesContext.Provider

/** Whether the caller holds `scope`; false while the scopes are unknown. */
export function useHasScope(scope: string): boolean {
    return useContext(ScopesContext)?.includes(scope) ?? false
}

export async function fetchScopes(
    apiUrl: string,
    headers: Record<string, string> | undefined,
    onAuthError: () => void,
    signal?: AbortSignal
): Promise<Scopes> {
    const request = createApiTransport({ apiUrl, headers, onAuthError })
    const response = await request('/api/permissions/me', { signal })
    if (!response.ok) return null
    const payload = (await response.json()) as { scopes?: unknown }
    return Array.isArray(payload.scopes) ? payload.scopes.filter((s): s is string => typeof s === 'string') : null
}

/**
 * Reads the scopes when it mounts — placed inside the sign-in gate, so mounting is what "the
 * session is admitted" means — and again whenever `sessionKey` changes. Renders nothing.
 */
export function ScopesLoader({
    apiUrl,
    authHeaders,
    onAuthError,
    sessionKey,
    onLoaded,
}: {
    apiUrl: string
    authHeaders?: Record<string, string>
    onAuthError: () => void
    sessionKey: unknown
    onLoaded: (scopes: Scopes) => void
}) {
    useEffect(() => {
        const controller = new AbortController()
        fetchScopes(apiUrl, authHeaders, onAuthError, controller.signal)
            .then((scopes) => {
                if (!controller.signal.aborted) onLoaded(scopes)
            })
            .catch(() => {
                // Unreachable or aborted: the gates stay shut, which is the safe reading.
                if (!controller.signal.aborted) onLoaded(null)
            })
        return () => controller.abort()
        // `sessionKey` is the re-read trigger, not an input.
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [apiUrl, authHeaders, onAuthError, onLoaded, sessionKey])
    return null
}
