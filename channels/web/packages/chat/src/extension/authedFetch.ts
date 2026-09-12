/**
 * The one way an extension UI calls its own `/api/*` routes: the plugin context's API origin,
 * cookies, the bearer headers of embedded mode, a rejected credential routed into the widget's
 * auth-expiry flow, and a rejection — never a response — once the caller's signal aborts.
 *
 * Every in-scope extension UI (skills, memory, search, shares, reports, files, the permissions
 * admin) fetches through this, so the conventions live in one place and a host embedding the
 * widget with a token gets the same behaviour from every feature.
 */
import { useCallback, useEffect, useState } from 'react'
import type { ChatPluginUiContext } from '../plugins'

export interface AuthedRequestInit {
    method?: string
    headers?: Record<string, string>
    body?: BodyInit | null
    /** Bound to the caller's lifetime (see `useRequestScope`); a response never lands after it aborts. */
    signal: AbortSignal
    /** The message of the error thrown for a non-2xx response — what the UI shows the user. */
    failure: string
}

export type AuthedFetch = (path: string, init: AuthedRequestInit) => Promise<Response>

/** Thrown for a non-2xx response; `status` lets a caller tell a 404 from a 409 without parsing text. */
export class AuthedFetchError extends Error {
    constructor(
        message: string,
        readonly status: number,
        readonly response: Response
    ) {
        super(message)
        this.name = 'AuthedFetchError'
    }
}

/** Trim one trailing slash so `${base}${path}` never doubles it — `apiUrl` arrives either way. */
export function apiBase(apiUrl: string): string {
    return apiUrl.replace(/\/$/, '')
}

/**
 * A fetch against the plugin's API origin. `path` starts at the origin (`/api/skills`), and the
 * returned function is identity-stable per (origin, headers, auth handler) so it can be an
 * effect dependency.
 */
export function useAuthedFetch(
    ctx: Pick<ChatPluginUiContext, 'apiUrl' | 'authHeaders' | 'onAuthError'>
): AuthedFetch {
    const { apiUrl, authHeaders, onAuthError } = ctx
    const base = apiBase(apiUrl)
    return useCallback(
        async (path, { failure, headers, ...init }) => {
            const response = await fetch(`${base}${path}`, {
                credentials: 'include',
                ...init,
                headers: headers ? { ...authHeaders, ...headers } : authHeaders,
            })
            if (init.signal.aborted) throw new DOMException('The request was aborted.', 'AbortError')
            if (response.status === 401) onAuthError()
            if (!response.ok) throw new AuthedFetchError(failure, response.status, response)
            return response
        },
        [base, authHeaders, onAuthError]
    )
}

/**
 * An abort controller spanning the component's mounted lifetime; `null` before the first commit.
 * Hand its `signal` to `useAuthedFetch` calls started from event handlers — a submit, a
 * delete — so an unmount (the user closed the panel) cancels them instead of letting a late
 * response update state that no longer exists.
 */
export function useRequestScope(): AbortController | null {
    const [scope, setScope] = useState<AbortController | null>(null)
    useEffect(() => {
        const controller = new AbortController()
        setScope(controller)
        return () => controller.abort()
    }, [])
    return scope
}
