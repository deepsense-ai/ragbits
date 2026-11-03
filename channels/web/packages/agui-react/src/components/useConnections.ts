/**
 * useConnections — this user's connections and the connect flow, for any UI that offers one.
 *
 * Extracted from `ConnectionsPanel` so the panel, the widget's Connections entry (its count) and a
 * card in the conversation asking for one connection (ADR 0176) run the same flow instead of three
 * copies of a popup dance whose every line exists because a browser broke the simpler version.
 *
 * Connect opens a popup during the click (before fetching the authorize URL — see `connect`), then
 * navigates it to the server's authorize URL. A blocked popup, or a narrow screen, runs the consent in
 * this tab instead, and the provider sends the person back here (ADR 0225). The server's callback page — or the app's result page
 * it hands the outcome to (ADR 0224) — posts a `ragbits:connection-result` message back — from the
 * *API* origin, which is what we check it against — and closes on success; we also poll
 * `popup.closed` as a fallback for the "user just closed it"
 * case, and refetch on window focus.
 *
 * Every mounted instance hears every other's outcome: a connect or disconnect finishing in one
 * (the card in the conversation) makes the rest (the entry's count, an open panel) read the listing
 * again, so no surface goes on showing a state the user just changed somewhere else.
 */
import { useCallback, useEffect, useRef, useState } from 'react'
import { CONNECT_ALL_ID } from '@ragbits/agui'
import type { ConnectionStatus, ConnectionsClient } from '@ragbits/agui'

const RESULT_MESSAGE = 'ragbits:connection-result'
const POPUP_FEATURES = 'width=480,height=640,menubar=no,toolbar=no'
// A phone opens a "popup" as a tab the person must find their way back from; the consent runs in
// this tab there instead (ADR 0225).
const NARROW_SCREEN = '(max-width: 640px)'

function prefersSameTab(): boolean {
    return window.matchMedia?.(NARROW_SCREEN).matches ?? false
}

const RETURN_MARK = 'ragbits.connections.same-tab.'

/**
 * Whether this page is the one a same-tab consent for `id` returned to (ADR 0225): the reload loses
 * the state that said a connect card asked for it, so the consent leaves a mark in this tab's
 * session storage on its way out. Reading it changes nothing; `forgetConsent` clears it.
 */
export function returnedFromConsent(id: string): boolean {
    try {
        return window.sessionStorage.getItem(RETURN_MARK + id) !== null
    } catch {
        return false
    }
}

/** Clear the mark `returnedFromConsent` reads, once the page has taken it in. */
export function forgetConsent(id: string): void {
    try {
        window.sessionStorage.removeItem(RETURN_MARK + id)
    } catch {
        // No storage, no mark.
    }
}

function markConsent(id: string): void {
    try {
        window.sessionStorage.setItem(RETURN_MARK + id, '1')
    } catch {
        // No storage: the card shows the connection as connected, without Continue.
    }
}

/** Every mounted instance's refetch, so one instance's outcome refreshes the others. */
const instances = new Set<() => void>()

/** Tell every mounted `useConnections` to read the listing again. */
export function notifyConnectionsChanged(): void {
    for (const refetch of Array.from(instances)) refetch()
}

export interface UseConnectionsOptions {
    /** Off: nothing is fetched and the state stays empty (the surface is not on screen). Default on. */
    enabled?: boolean
    /** Change to force a refetch. */
    refreshKey?: string
    /** A consent popup is open and this instance is listening for its result — the caller keeps
     *  itself mounted meanwhile, since unmounting would drop the listener with the popup still up. */
    onPendingChange?: (pending: boolean) => void
}

export interface ConnectionsState {
    connections: ConnectionStatus[]
    /** Which connections one "Connect all" consent would cover (see `ConnectionsListing`). */
    connectAll: string[]
    /** The listing has been read at least once. */
    loaded: boolean
    error: string | null
    /** The connection id (or `CONNECT_ALL_ID`) whose consent is under way, else null. */
    pending: string | null
    /** A consent popup is open (not a consent running in this tab): `showWindow` and `cancel` apply. */
    popupOpen: boolean
    /** Bring the open consent popup to the front, if one is open. */
    showWindow: () => void
    /** Close the open consent popup and stop waiting for it. */
    cancel: () => void
    /** Run the consent flow for `id` — call it from the click handler, so the popup may open. */
    connect: (id: string) => Promise<void>
    disconnect: (id: string) => Promise<void>
    /** Read the listing again. `keepError` leaves the message on screen. */
    refetch: (options?: { keepError?: boolean }) => void
}

export function useConnections(
    client: ConnectionsClient | null,
    { enabled = true, refreshKey, onPendingChange }: UseConnectionsOptions = {}
): ConnectionsState {
    const [connections, setConnections] = useState<ConnectionStatus[]>([])
    const [connectAll, setConnectAll] = useState<string[]>([])
    const [loaded, setLoaded] = useState(false)
    const [error, setError] = useState<string | null>(null)
    const [pending, setPending] = useState<string | null>(null)
    const [popupOpen, setPopupOpen] = useState(false)
    const cleanupRef = useRef<(() => void) | null>(null)
    const popupRef = useRef<Window | null>(null)
    // The latest read wins: an older response landing after a newer one must not undo it.
    const generation = useRef(0)
    const live = client !== null && enabled
    useEffect(() => onPendingChange?.(pending !== null), [pending, onPendingChange])

    /** Re-read the listing. `keepError` refreshes the rows *without* clearing the message on screen
     *  — a refused Connect wants both halves: the reason it was refused, and a corrected row that
     *  stops offering the button. Clearing on success is right everywhere else, where a list that
     *  loads is itself the evidence the previous failure is over. */
    const refetch = useCallback(
        ({ keepError = false }: { keepError?: boolean } = {}) => {
            if (!client || !live) return
            const mine = ++generation.current
            client
                .listing()
                .then(({ connections: rows, connectAll: mergeable }) => {
                    if (mine !== generation.current) return
                    setConnections(rows)
                    setConnectAll(mergeable)
                    setLoaded(true)
                    if (!keepError) setError(null)
                })
                .catch((err: unknown) => {
                    if (mine !== generation.current) return
                    setError(err instanceof Error ? err.message : String(err))
                })
        },
        [client, live]
    )

    useEffect(() => {
        refetch()
        // Invalidate whatever is in flight when the client changes or the instance goes away.
        return () => {
            generation.current++
        }
    }, [refetch, refreshKey])

    useEffect(() => {
        if (!live) return
        const onChange = () => refetch()
        instances.add(onChange)
        // A completed flow in a background tab/window shows up when this one regains focus — cheap
        // coverage of the case where the postMessage path didn't fire.
        window.addEventListener('focus', onChange)
        return () => {
            instances.delete(onChange)
            window.removeEventListener('focus', onChange)
        }
    }, [live, refetch])

    // Tear down any in-flight popup listeners/interval if the caller unmounts mid-connect.
    useEffect(() => () => cleanupRef.current?.(), [])

    // Back from the provider's consent screen can restore this page from the back/forward cache with
    // a same-tab consent still marked pending, every Connect button disabled. Nothing is pending then.
    useEffect(() => {
        const restored = (event: PageTransitionEvent) => {
            if (!event.persisted) return
            setPending(null)
            setPopupOpen(false)
            refetch()
        }
        window.addEventListener('pageshow', restored)
        return () => window.removeEventListener('pageshow', restored)
    }, [refetch])

    const connect = useCallback(
        async (id: string) => {
            if (!client || pending) return // one consent at a time; also guards a double-click

            const authorizeUrl = () =>
                id === CONNECT_ALL_ID
                    ? client.authorizeAllUrl(window.location.href)
                    : client.authorizeUrl(id, window.location.href)
            const refused = (err: unknown) => {
                setError(err instanceof Error ? err.message : String(err))
                // The row this button was drawn from may simply be out of date: the listing is read
                // once, and a role revoked (or an account disabled) since then leaves a Connect
                // button on screen that the server now refuses. Refetching turns the stale row into
                // the "Not available" the list already knows how to render, so a second click
                // cannot repeat the first one's failure.
                refetch({ keepError: true })
            }

            // Open the popup *before* the first `await`. An async function body runs synchronously
            // up to that point, so this still counts as inside the click's user activation —
            // fetching the authorize URL first would consume the activation, and browsers (Safari
            // especially) then block the popup outright, whatever the user's popup settings say.
            // It opens on the server's connecting page — the app's own when it has one (ADR 0224),
            // rather than a blank window — and is navigated once the URL arrives.
            const popup = prefersSameTab() ? null : window.open(client.connectingUrl, `connect-${id}`, POPUP_FEATURES)
            if (!popup) {
                // Blocked, or a narrow screen: the consent runs in this tab and the provider sends
                // the person back to this page (ADR 0225). Navigating needs no user activation.
                setPending(id)
                try {
                    const url = await authorizeUrl()
                    markConsent(id)
                    window.location.assign(url)
                } catch (err: unknown) {
                    setPending(null)
                    refused(err)
                }
                return
            }
            popupRef.current = popup
            setPending(id)
            setPopupOpen(true)

            const finish = () => {
                window.removeEventListener('message', onMessage)
                window.clearInterval(interval)
                cleanupRef.current = null
                popupRef.current = null
                setPending(null)
                setPopupOpen(false)
            }
            const settled = () => {
                finish()
                notifyConnectionsChanged()
            }
            const onMessage = (event: MessageEvent) => {
                // The callback page is served by the *API*, so its message arrives from the API's
                // origin — not this window's. Those routinely differ (`:8100` vs `:5173` in the dev
                // setup), so comparing against `window.location.origin` would discard every
                // legitimate result and leave only the `popup.closed` poll below.
                if (event.origin !== client.origin || event.source !== popup) return
                const data = event.data as { type?: string; connectionId?: string } | null
                if (data?.type !== RESULT_MESSAGE || data.connectionId !== id) return
                settled()
            }
            // Popups the person closes don't reliably post before closing — poll too. This
            // also covers the user closing the placeholder while the authorize URL is still loading.
            const interval = window.setInterval(() => {
                if (popup.closed) settled()
            }, 500)

            window.addEventListener('message', onMessage)
            cleanupRef.current = finish

            let url: string
            try {
                url = await authorizeUrl()
            } catch (err: unknown) {
                const cancelled = popup.closed
                popup.close()
                finish()
                if (!cancelled) refused(err) // a consent the person already gave up on needs no error
                return
            }
            if (popup.closed) return // closed while we were fetching; the poll cleans up
            popup.location.href = url
        },
        [client, pending, refetch]
    )

    const showWindow = useCallback(() => popupRef.current?.focus(), [])

    const cancel = useCallback(() => {
        popupRef.current?.close()
        if (!cleanupRef.current) return
        cleanupRef.current()
        // As closing the popup by hand would: what it did before being closed shows in the list.
        notifyConnectionsChanged()
    }, [])

    const disconnect = useCallback(
        async (id: string) => {
            if (!client) return
            try {
                await client.disconnect(id)
                notifyConnectionsChanged()
            } catch (err: unknown) {
                setError(err instanceof Error ? err.message : String(err))
            }
        },
        [client]
    )

    return {
        connections,
        connectAll,
        loaded,
        error,
        pending,
        popupOpen,
        showWindow,
        cancel,
        connect,
        disconnect,
        refetch,
    }
}
