/**
 * The `connections.required` event's face (ADR 0176): the agent tried a tool of a connection this
 * user has not connected, so the conversation asks them to connect it, right where it happened.
 *
 * The button runs the same popup flow as the Connections panel (`useConnections`), so it opens
 * inside the click. Once the connection reads as connected the card says so and offers
 * *Continue*, which sends a follow-up message so the agent tries again with the real tools. A card
 * that renders already connected (a replay, or a connection made elsewhere before it mounted) only
 * says so: there is nothing left to click.
 */
import { useEffect, useMemo, useState } from 'react'
import { ConnectionsClient, type ChatStore, type CustomItem } from '@ragbits/agui'
import { forgetConsent, returnedFromConsent, useChatSelector, useConnections, WaitingActions } from '@ragbits/agui-react'
import { useCanOpen, useChatPluginContext, type ChatPluginUiContext, type ShellSurfaces } from '@ragbits/chat'

/** The CUSTOM event a placeholder tool emits — `CONNECTION_REQUIRED_EVENT` in `ragbits_connections.tools`. */
export const CONNECTION_REQUIRED_EVENT = 'connections.required'

/** The id the plugin's panel answers `shell.requestOpen` under. */
export const CONNECTIONS_PANEL_ID = 'connections.panel'

export interface ConnectionRequest {
    connectionId: string
    displayName: string
    toolName: string | null
}

/** The event's value, or null when it is not one this card can act on. */
export function parseConnectionRequest(data: unknown): ConnectionRequest | null {
    if (typeof data !== 'object' || data === null) return null
    const value = data as { connection_id?: unknown; display_name?: unknown; tool_name?: unknown }
    if (typeof value.connection_id !== 'string' || value.connection_id === '') return null
    return {
        connectionId: value.connection_id,
        displayName: typeof value.display_name === 'string' && value.display_name ? value.display_name : value.connection_id,
        toolName: typeof value.tool_name === 'string' ? value.tool_name : null,
    }
}

/** What *Continue* sends: the user's word that the agent may try again. */
export function continueMessage(displayName: string): string {
    return `I've connected ${displayName}. Please continue.`
}

export interface ConnectionRequiredCardProps {
    item: CustomItem
    /** The plugin context; read from the widget when omitted. Without either the card only
     *  names the connection — there is no API to connect through. */
    ctx?: ChatPluginUiContext | null
}

export function ConnectionRequiredCard({ item, ctx: suppliedCtx }: ConnectionRequiredCardProps) {
    const widgetCtx = useChatPluginContext('connections')
    const ctx = suppliedCtx ?? widgetCtx
    const request = useMemo(() => parseConnectionRequest(item.data), [item.data])
    const client = useMemo(
        () => (ctx && ctx.variant === 'full' ? new ConnectionsClient({ baseUrl: ctx.apiUrl, headers: ctx.authHeaders }) : null),
        [ctx?.variant, ctx?.apiUrl, ctx?.authHeaders]
    )
    const { connections, loaded, error, pending, popupOpen, showWindow, cancel, connect } = useConnections(client, {
        enabled: request !== null,
    })
    const row = request ? connections.find((connection) => connection.id === request.connectionId) : undefined
    // Continue is for a connection made while this card was up — the user's answer to it. One that
    // was already connected when the card first read the listing is history, not a question.
    // A same-tab consent (ADR 0225) reloads the page, so a card it returns to reads the connection
    // as already connected; the mark it left says the connection is the answer to this card.
    const [askedHere, setAskedHere] = useState(() => (request ? returnedFromConsent(request.connectionId) : false))
    const [continued, setContinued] = useState(false)
    useEffect(() => {
        if (request) forgetConsent(request.connectionId)
    }, [request])
    useEffect(() => {
        if (row && !row.connected) setAskedHere(true)
    }, [row])

    if (!request) return null
    const name = request.displayName
    const connected = row?.connected === true
    const waiting = popupOpen && pending === request.connectionId

    return (
        <div
            className="agui-card agui-connection-request my-1 flex w-full flex-col gap-2 px-3 py-2 text-sm"
            data-testid="connection-required-card"
            data-state={connected ? 'connected' : 'required'}
            role="group"
            aria-label={`Connect ${name}`}
        >
            <div className="flex items-center gap-2">
                <span className="agui-connections-dot" data-state={connected ? 'connected' : 'disconnected'} aria-hidden />
                <span className="min-w-0 flex-1">
                    {connected
                        ? `${name} is connected.`
                        : waiting
                          ? `Waiting for ${name}…`
                          : `Connect ${name} to let the assistant use it.`}
                </span>
                {waiting && <WaitingActions onShow={showWindow} onCancel={cancel} />}
                {!connected && !waiting && row?.authorized && row.connectable && client && (
                    <button
                        type="button"
                        className="agui-button"
                        data-size="sm"
                        disabled={pending !== null}
                        onClick={() => void connect(request.connectionId)}
                    >
                        {pending === request.connectionId ? 'Connecting…' : 'Connect'}
                    </button>
                )}
                {connected && askedHere && !continued && ctx && !ctx.readOnly && (
                    <ContinueButton store={ctx.store} onSent={() => setContinued(true)} name={name} />
                )}
            </div>
            {!connected && loaded && row && !row.authorized && (
                <p className="text-xs text-ink-muted">{name} is not available to you. Ask an administrator for access.</p>
            )}
            {!connected && loaded && !row && error === null && (
                <p className="text-xs text-ink-muted">{name} is no longer offered here.</p>
            )}
            {error !== null && <p className="agui-connections-error text-xs">{error}</p>}
            {ctx && <ManageLink shell={ctx.shell} />}
        </div>
    )
}

function ContinueButton({ store, name, onSent }: { store: ChatStore; name: string; onSent: () => void }) {
    // A send mid-stream would race the run in flight; the button waits for it to finish.
    const streaming = useChatSelector(store, (state) => state.connection === 'streaming')
    return (
        <button
            type="button"
            className="agui-button"
            data-size="sm"
            disabled={streaming}
            onClick={() => {
                store.sendMessage(continueMessage(name))
                onSent()
            }}
        >
            Continue
        </button>
    )
}

/** Opens the Connections panel, for the user who wants to see everything first — offered only
 *  while the panel's owner is mounted to answer. */
function ManageLink({ shell }: { shell: ShellSurfaces }) {
    if (!useCanOpen(shell, CONNECTIONS_PANEL_ID)) return null
    return (
        <button
            type="button"
            className="self-start text-xs text-ink-muted underline"
            onClick={() => shell.requestOpen(CONNECTIONS_PANEL_ID)}
        >
            Manage connections
        </button>
    )
}
