/**
 * The `connections.required` event's face (ADR 0176): the agent tried a tool of a connection this
 * user has not connected, so the conversation asks them to connect it, right where it happened.
 *
 * The button runs the same popup flow as the Connections panel (`useConnections`), so it opens
 * inside the click. Once the connection reads as connected the card says so and offers
 * *Continue*, which sends a follow-up message so the agent tries again with the real tools. A card
 * that renders already connected (a replay, or a connection made elsewhere before it mounted) only
 * says so: there is nothing left to click.
 *
 * With `autoContinue` (ADR 0229), connecting from *this* card continues by itself: the follow-up
 * goes once, as soon as the store takes a message (`ChatStore.sendMessage` says whether it did),
 * and the card settles once that reply is complete. A connection made elsewhere still offers
 * Continue, and a consent from the card that ends without connecting sends nothing later.
 */
import { useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react'
import { ConnectionsClient, type ChatState, type ChatStore, type ConnectionStatus, type CustomItem } from '@ragbits/agui'
import { forgetConsent, returnedFromConsent, useConnections, WaitingActions } from '@ragbits/agui-react'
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
    /** Continue by itself once the person connected from this card and the reply in flight has
     *  finished, instead of waiting for *Continue*. Off by default. */
    autoContinue?: boolean
    /** Added to the card's root, for an app that styles the card as its own. */
    className?: string
}

/** Remembers, across a same-tab consent's reload (ADR 0225), that Connect was pressed on this card. */
const PRESSED_MARK = 'ragbits.connections.card.'

function pressedHere(key: string): boolean {
    try {
        return window.sessionStorage.getItem(PRESSED_MARK + key) !== null
    } catch {
        return false
    }
}

function markPressed(key: string, pressed: boolean): void {
    try {
        if (pressed) window.sessionStorage.setItem(PRESSED_MARK + key, '1')
        else window.sessionStorage.removeItem(PRESSED_MARK + key)
    } catch {
        // No storage: a same-tab consent returns to a card that offers Continue instead.
    }
}

/** Whether the store would take a message now — the rule `ChatStore.sendMessage` applies. */
function sendable(state: ChatState): boolean {
    return !state.answersQueued && (state.connection !== 'streaming' || state.replyFinished)
}

/** The reply in flight, until its text is complete: after-reply work (follow-ups) does not count. */
function replying(state: ChatState): boolean {
    return state.connection === 'streaming' && !state.replyFinished
}

const noStore = () => () => {}

/** `useChatSelector` for a card that may have no chat behind it: `false` without a store. */
function useStoreFlag(store: ChatStore | null, selector: (state: ChatState) => boolean): boolean {
    return useSyncExternalStore(store?.subscribe ?? noStore, () => (store ? selector(store.getState()) : false))
}

export function ConnectionRequiredCard({ item, ctx: suppliedCtx, autoContinue = false, className }: ConnectionRequiredCardProps) {
    const widgetCtx = useChatPluginContext('connections')
    const ctx = suppliedCtx ?? widgetCtx
    const request = useMemo(() => parseConnectionRequest(item.data), [item.data])
    const client = useMemo(
        () => (ctx && ctx.variant === 'full' ? new ConnectionsClient({ baseUrl: ctx.apiUrl, headers: ctx.authHeaders }) : null),
        [ctx?.variant, ctx?.apiUrl, ctx?.authHeaders]
    )
    const { connections, loaded, error, pending, popupOpen, showWindow, cancel, connect, refetch } = useConnections(client, {
        enabled: request !== null,
    })
    const row = request ? connections.find((connection) => connection.id === request.connectionId) : undefined
    const connected = row?.connected === true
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

    // Connect pressed on this card, kept across a same-tab consent's reload: the connection it makes
    // continues by itself. A consent that ends without connecting forgets it once the listing read
    // after it arrives (or, back from a same-tab consent, the first listing), so connecting later
    // elsewhere sends nothing unasked.
    const [pressed, setPressed] = useState(() => autoContinue && pressedHere(item.key))
    const outcome = useRef<'open' | 'first' | ConnectionStatus[] | null>(pressed ? 'first' : null)
    const press = (value: boolean) => {
        setPressed(value)
        markPressed(item.key, value)
    }
    useEffect(() => {
        if (!pressed || !request) return
        if (pending !== null) {
            if (pending === request.connectionId) outcome.current = 'open'
            return
        }
        if (outcome.current === 'open') {
            outcome.current = connections
            refetch({ keepError: true })
            return
        }
        if (outcome.current === null || outcome.current === connections || (outcome.current === 'first' && !loaded)) return
        outcome.current = null
        if (!connected) press(false)
    })

    const store = ctx?.store ?? null
    const canSend = useStoreFlag(store, sendable) && !!ctx && !ctx.readOnly
    const inFlight = useStoreFlag(store, replying)
    const send = () => {
        if (!request || !store || continued || !store.sendMessage(continueMessage(request.displayName))) return
        press(false)
        setContinued(true)
    }
    // Tried again whenever the store can take a message again, until it has taken this one.
    useEffect(() => {
        if (autoContinue && pressed && connected && canSend) send()
    })

    if (!request) return null
    const name = request.displayName
    const waiting = popupOpen && pending === request.connectionId
    const settled = continued && !inFlight
    const continuing = connected && !settled && (continued || (autoContinue && pressed))
    const state = settled ? 'continued' : continuing ? 'continuing' : connected ? 'connected' : 'required'

    return (
        <div
            className={`agui-card agui-connection-request my-1 flex w-full flex-col gap-2 px-3 py-2 text-sm${className ? ` ${className}` : ''}`}
            data-testid="connection-required-card"
            data-state={state}
            role="group"
            aria-label={`Connect ${name}`}
        >
            <div className="agui-connection-request-row flex items-center gap-2">
                <span className="agui-connections-dot" data-state={connected ? 'connected' : 'disconnected'} aria-hidden />
                <span className="agui-connection-request-text min-w-0 flex-1">
                    {connected
                        ? continuing
                            ? `${name} is connected. Continuing…`
                            : `${name} is connected.`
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
                        onClick={() => {
                            if (autoContinue) press(true)
                            void connect(request.connectionId)
                        }}
                    >
                        {pending === request.connectionId ? 'Connecting…' : 'Connect'}
                    </button>
                )}
                {connected && askedHere && !continued && !(autoContinue && pressed) && ctx && !ctx.readOnly && (
                    // A send mid-reply would race the run in flight; the button waits for it to finish.
                    <button type="button" className="agui-button" data-size="sm" disabled={!canSend} onClick={send}>
                        Continue
                    </button>
                )}
            </div>
            {!connected && loaded && row && !row.authorized && (
                <p className="agui-connection-request-note text-xs text-ink-muted">
                    {name} is not available to you. Ask an administrator for access.
                </p>
            )}
            {!connected && loaded && !row && error === null && (
                <p className="agui-connection-request-note text-xs text-ink-muted">{name} is no longer offered here.</p>
            )}
            {error !== null && <p className="agui-connections-error agui-connection-request-note text-xs">{error}</p>}
            {ctx && <ManageLink shell={ctx.shell} />}
        </div>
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
