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
 */
import { useCallback, useEffect, useRef, useState } from 'react'
import type { ConnectionStatus, ConnectionsClient } from '@ragbits/agui'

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
    const [error, setError] = useState<string | null>(null)
    const [pending, setPending] = useState<string | null>(null)
    const cleanupRef = useRef<(() => void) | null>(null)

    const refetch = useCallback(() => {
        let cancelled = false
        client
            .list()
            .then((rows) => {
                if (!cancelled) {
                    setConnections(rows)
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
                authorizeUrl = await client.authorizeUrl(id, window.location.href)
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
            <div className="agui-connections-header">
                <span className="agui-eyebrow">connections</span>
            </div>
            {error !== null && <p className="agui-connections-error">{error}</p>}
            {error === null && connections.length === 0 && (
                <p className="agui-connections-empty">No connections available.</p>
            )}
            <ul className="agui-connections-list">
                {connections.map((connection) => (
                    <li key={connection.id} className="agui-connections-item">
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
                        {connection.connectable ? (
                            <button
                                type="button"
                                className="agui-connections-action"
                                data-connected={connection.connected || undefined}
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
                            /* No consent flow to run: this connection is authenticated by server-side
                               configuration, and its authorize/disconnect routes 404. Rendering a
                               button here would offer the user an action the API refuses. */
                            <span
                                className="agui-connections-status"
                                data-connected={connection.connected || undefined}
                            >
                                {connection.connected ? 'Available' : 'Not configured'}
                            </span>
                        )}
                    </li>
                ))}
            </ul>
        </nav>
    )
}
