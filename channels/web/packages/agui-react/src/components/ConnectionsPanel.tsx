/**
 * ConnectionsPanel — opt-in panel listing the server's connections and their status.
 *
 * Purely additive (like ConversationSidebar): apps that declare no connections render nothing.
 * Give it a ConnectionsClient and it lists each connection, shows connected/disconnected, and drives
 * the connect flow in a popup so the chat conversation underneath is never navigated away:
 *
 *   <ConnectionsPanel client={new ConnectionsClient({ baseUrl })} />
 *
 * Connect opens a popup during the click (before fetching the authorize URL — see `connect`), then
 * navigates it to the server's Google authorize URL. The server's callback page posts a
 * `ragbits:connection-result` message back — from the *API* origin, which is what we check it
 * against — and closes; we also poll `popup.closed` as a fallback for the "user just closed it"
 * case, and refetch on window focus. Styling follows the library contract: semantic
 * `agui-connections-*` classes, all visuals in styles/base.css.
 *
 * "Connect all" is the same flow over the server's `connectAll` set: one popup, one consent screen
 * covering every connection it names, and a result keyed on `CONNECT_ALL_ID` instead of a
 * connection. The server decides when the set exists (two or more it can merge); the panel only
 * shows the button when it does, so it never offers a consent the server would refuse.
 */
import { useCallback, useEffect, useRef, useState } from 'react'
import { CONNECT_ALL_ID } from '@ragbits/agui'
import type { ConnectionStatus, ConnectionsClient } from '@ragbits/agui'
import { Icon } from './Icon'

/** What the row's dot says. `unconfigured` covers the two states the user cannot act on: a
 *  connection the operator never finished wiring up, and one an administrator has not granted them
 *  the role for. Neither is "disconnected", which would invite a click that goes nowhere. */
function statusOf(connection: ConnectionStatus): 'connected' | 'disconnected' | 'unconfigured' {
    if (connection.connected) return 'connected'
    if (!connection.authorized) return 'unconfigured'
    return connection.connectable ? 'disconnected' : 'unconfigured'
}

export interface ConnectionsPanelProps {
    client: ConnectionsClient
    /** Change to force a refetch (e.g. after opening the panel). */
    refreshKey?: string
}

const RESULT_MESSAGE = 'ragbits:connection-result'
const POPUP_FEATURES = 'width=480,height=640,menubar=no,toolbar=no'
// Shown for the round-trip between opening the popup and having an authorize URL to send it to —
// the alternative is a blank white window the user is left staring at.
const CONNECTING_PAGE =
    '<!doctype html><meta charset="utf-8"><title>Connecting…</title>' +
    '<body style="font:14px system-ui;display:grid;place-items:center;height:90vh">Connecting…</body>'

export function ConnectionsPanel({ client, refreshKey }: ConnectionsPanelProps) {
    const [connections, setConnections] = useState<ConnectionStatus[]>([])
    const [connectAll, setConnectAll] = useState<string[]>([])
    const [error, setError] = useState<string | null>(null)
    const [pending, setPending] = useState<string | null>(null)
    // Sharing the bar with the conversation list means competing for its height; folding the
    // section away is how a user gives that height back. Deliberately not persisted — the rail
    // itself is already an explicit open/close, and a second remembered state confuses which one
    // is hiding the panel.
    const [collapsed, setCollapsed] = useState(false)
    const cleanupRef = useRef<(() => void) | null>(null)

    const refetch = useCallback(() => {
        let cancelled = false
        client
            .listing()
            .then(({ connections: rows, connectAll: mergeable }) => {
                if (!cancelled) {
                    setConnections(rows)
                    setConnectAll(mergeable)
                    setError(null)
                }
            })
            .catch((err: unknown) => {
                if (!cancelled) {
                    setError(err instanceof Error ? err.message : String(err))
                }
            })
        return () => {
            cancelled = true
        }
    }, [client])

    useEffect(() => refetch(), [refetch, refreshKey])

    // A completed flow in a background tab/window shows up when this one regains focus — cheap
    // coverage of the case where the postMessage path didn't fire.
    useEffect(() => {
        const onFocus = () => refetch()
        window.addEventListener('focus', onFocus)
        return () => window.removeEventListener('focus', onFocus)
    }, [refetch])

    // Tear down any in-flight popup listeners/interval if the panel unmounts mid-connect.
    useEffect(() => () => cleanupRef.current?.(), [])

    const connect = useCallback(
        async (id: string) => {
            if (pending) return // one popup at a time; also guards a double-click

            // Open the popup *before* the first `await`. An async function body runs synchronously
            // up to that point, so this still counts as inside the click's user activation —
            // fetching the authorize URL first would consume the activation, and browsers (Safari
            // especially) then block the popup outright, whatever the user's popup settings say.
            // It opens blank and gets navigated once the URL arrives.
            const popup = window.open('', `connect-${id}`, POPUP_FEATURES)
            if (!popup) {
                setError('Popup blocked — please allow popups for this site and try again.')
                return
            }
            popup.document.write(CONNECTING_PAGE)
            setPending(id)

            const cleanup = () => {
                window.removeEventListener('message', onMessage)
                window.clearInterval(interval)
                cleanupRef.current = null
                setPending(null)
            }
            const onMessage = (event: MessageEvent) => {
                // The callback page is served by the *API*, so its message arrives from the API's
                // origin — not this window's. Those routinely differ (`:8100` vs `:5173` in the dev
                // setup), so comparing against `window.location.origin` would discard every
                // legitimate result and leave only the `popup.closed` poll below.
                if (event.origin !== client.origin || event.source !== popup) return
                const data = event.data as {
                    type?: string
                    connectionId?: string
                } | null
                if (data?.type !== RESULT_MESSAGE || data.connectionId !== id) return
                cleanup()
                refetch()
            }
            // about:blank/closed-by-user popups don't reliably post before closing — poll too. This
            // also covers the user closing the placeholder while the authorize URL is still loading.
            const interval = window.setInterval(() => {
                if (popup.closed) {
                    cleanup()
                    refetch()
                }
            }, 500)

            window.addEventListener('message', onMessage)
            cleanupRef.current = cleanup

            let authorizeUrl: string
            try {
                authorizeUrl =
                    id === CONNECT_ALL_ID
                        ? await client.authorizeAllUrl(window.location.href)
                        : await client.authorizeUrl(id, window.location.href)
            } catch (err: unknown) {
                popup.close()
                cleanup()
                setError(err instanceof Error ? err.message : String(err))
                return
            }
            if (popup.closed) return // closed while we were fetching; the poll cleans up
            popup.location.href = authorizeUrl
        },
        [client, pending, refetch]
    )

    const disconnect = useCallback(
        async (id: string) => {
            try {
                await client.disconnect(id)
                refetch()
            } catch (err: unknown) {
                setError(err instanceof Error ? err.message : String(err))
            }
        },
        [client, refetch]
    )

    return (
        <nav className="agui-connections" aria-label="Connections">
            <button
                type="button"
                className="agui-connections-header"
                aria-expanded={!collapsed}
                onClick={() => setCollapsed((current) => !current)}
            >
                <span
                    className="agui-connections-chevron"
                    aria-hidden
                    data-open={!collapsed || undefined}
                >
                    <Icon name="chevron-right" />
                </span>
                <span className="agui-eyebrow">connections</span>
            </button>
            {!collapsed && (
                <>
                    {error !== null && (
                        <p className="agui-connections-error">{error}</p>
                    )}
                    {error === null && connections.length === 0 && (
                        <p className="agui-connections-empty">
                            No connections available.
                        </p>
                    )}
                    {connectAll.length > 0 && (
                        /* One consent screen for everything still to connect. Only offered when the
                           server says the set exists, and named by count so the user knows how many
                           permissions one approval is about to cover. */
                        <button
                            type="button"
                            className="agui-connections-all"
                            disabled={pending !== null}
                            onClick={() => void connect(CONNECT_ALL_ID)}
                        >
                            {pending === CONNECT_ALL_ID
                                ? 'connecting…'
                                : `Connect all (${connectAll.length})`}
                        </button>
                    )}
                    <ul className="agui-connections-list">
                        {connections.map((connection) => (
                            <li
                                key={connection.id}
                                className="agui-connections-item"
                            >
                                {/* Status at a glance, before the label is even read: live,
                                    available but not linked, or declared-but-unconfigured. */}
                                <span
                                    className="agui-connections-dot"
                                    data-state={statusOf(connection)}
                                    aria-hidden
                                />
                                <div className="agui-connections-item-text">
                                    <span className="agui-connections-item-title">
                                        {connection.displayName}
                                    </span>
                                    {connection.description && (
                                        <span className="agui-connections-item-desc">
                                            {connection.description}
                                        </span>
                                    )}
                                </div>
                                {!connection.authorized ? (
                                    /* An administrator has not granted this user the connection's
                                       role, so Connect would 403. Say that, rather than render a
                                       button whose refusal the user has no way to interpret — the
                                       fix is a person, not a retry. Checked before `connectable`:
                                       an unauthorized caller has no business being told whether the
                                       connection is interactive. */
                                    <span className="agui-connections-status">
                                        Not available
                                    </span>
                                ) : connection.connectable ? (
                                    <button
                                        type="button"
                                        className="agui-connections-action"
                                        data-connected={
                                            connection.connected || undefined
                                        }
                                        disabled={pending === connection.id}
                                        onClick={() =>
                                            connection.connected
                                                ? void disconnect(connection.id)
                                                : void connect(connection.id)
                                        }
                                    >
                                        {pending === connection.id
                                            ? 'connecting…'
                                            : connection.connected
                                              ? 'Disconnect'
                                              : 'Connect'}
                                    </button>
                                ) : (
                                    /* No consent flow to run: this connection is authenticated by
                                       server-side configuration, and its authorize/disconnect
                                       routes 404. Rendering a button here would offer the user an
                                       action the API refuses. */
                                    <span
                                        className="agui-connections-status"
                                        data-connected={
                                            connection.connected || undefined
                                        }
                                    >
                                        {connection.connected
                                            ? 'Available'
                                            : 'Not configured'}
                                    </span>
                                )}
                            </li>
                        ))}
                    </ul>
                </>
            )}
        </nav>
    )
}
