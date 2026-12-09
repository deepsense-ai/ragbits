/**
 * ConnectionsPanel — opt-in panel listing the server's connections and their status.
 *
 * Purely additive (like ConversationSidebar): apps that declare no connections render nothing.
 * Give it a ConnectionsClient and it lists each connection, shows connected/disconnected, and drives
 * the connect flow in a popup so the chat conversation underneath is never navigated away:
 *
 *   <ConnectionsPanel client={new ConnectionsClient({ baseUrl })} />
 *
 * The listing and the popup connect flow are `useConnections`, shared with every other surface that
 * offers a connection (the widget's Connections entry, a connect card in the conversation).
 * Styling follows the library contract: semantic `agui-connections-*` classes, all visuals in
 * styles/base.css.
 *
 * "Connect all" is the same flow over the server's `connectAll` set: one popup, one consent screen
 * covering every connection it names, and a result keyed on `CONNECT_ALL_ID` instead of a
 * connection. The server decides when the set exists (two or more it can merge); the panel only
 * shows the button when it does, so it never offers a consent the server would refuse.
 */
import { useState } from 'react'
import { CONNECT_ALL_ID } from '@ragbits/agui'
import type { ConnectionStatus, ConnectionsClient } from '@ragbits/agui'
import { HoverTip, useHoverTip } from './HoverTip'
import { Icon } from './Icon'
import { useConnections } from './useConnections'

/** What the row's dot says. Three of these are states the user cannot act on, and they are kept
 *  apart because the person who can fix them differs: `unauthorized` needs an administrator to
 *  grant access, `unconfigured` needs the operator to finish wiring the connection up, and
 *  `disconnected` needs nothing but a click. None of them is "disconnected", which would invite a
 *  click that goes nowhere.
 *
 *  Derived from the `authorized` flag alone — every gated connection reports it the same way, so no
 *  part of this panel knows which connections exist or what they are called. */
export function connectionState(
    connection: ConnectionStatus
): 'connected' | 'disconnected' | 'unauthorized' | 'unconfigured' {
    if (connection.connected) return 'connected'
    if (!connection.authorized) return 'unauthorized'
    return connection.connectable ? 'disconnected' : 'unconfigured'
}

/** The tooltip on a Connect button this user may not use.
 *
 *  Deliberately says nothing about which scope grants access: the required scope is not
 *  published to the client at all (naming it would tell any visitor how a deployment
 *  carves up its access), so the panel can only report that access is missing. One string for every
 *  connection, gated or not, which is what keeps a newly declared gated connection from needing a
 *  line of UI of its own. */
const NO_ACCESS_HINT = 'Access not granted'

/** The text a row's hover tip carries.
 *
 *  A refused connection explains the refusal; every other one describes what it is for. One slot,
 *  because the refusal is the more useful of the two — a user who cannot use a connection is not
 *  helped by being told what it would have done. */
function hintFor(connection: ConnectionStatus): string | null {
    if (!connection.authorized) return NO_ACCESS_HINT
    return connection.description
}

export interface ConnectionsPanelProps {
    client: ConnectionsClient
    /** Change to force a refetch (e.g. after opening the panel). */
    refreshKey?: string
    /** Offer the fold-away header. Off when the list is the whole of a surface that already has
     *  its own title and close (the chat widget's Connections panel), where a second heading
     *  that hides the only content would be noise. Default on. */
    collapsible?: boolean
    /** A consent popup is open and this panel is listening for its result — the caller keeps the
     *  panel mounted meanwhile, since unmounting it would drop the listener with the popup still
     *  up and its outcome lost. */
    onPendingChange?: (pending: boolean) => void
}

export function ConnectionsPanel({ client, refreshKey, collapsible = true, onPendingChange }: ConnectionsPanelProps) {
    const { connections, connectAll, loaded, error, pending, popupOpen, showWindow, cancel, connect, disconnect } =
        useConnections(client, { refreshKey, onPendingChange })
    // Sharing the bar with the conversation list means competing for its height; folding the
    // section away is how a user gives that height back. Deliberately not persisted — the rail
    // itself is already an explicit open/close, and a second remembered state confuses which one
    // is hiding the panel.
    const [collapsed, setCollapsed] = useState(false)
    // The hover tip a row opens beside itself — one mechanism, shared with the sidebar.
    const { tip, bind: bindTip, close: closeTip } = useHoverTip()

    return (
        <nav className="agui-connections" aria-label="Connections">
            {collapsible && (
                <button
                    type="button"
                    className="agui-connections-header"
                    aria-expanded={!collapsed}
                    onClick={() => {
                        // Collapsing unmounts every row, and a tip pinned beside one of them would
                        // outlive the list it was explaining.
                        closeTip()
                        setCollapsed((current) => !current)
                    }}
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
            )}
            {(!collapsible || !collapsed) && (
                <>
                    {error !== null && (
                        <p className="agui-connections-error">{error}</p>
                    )}
                    {/* Only once the listing has answered: an empty list before then is not "none". */}
                    {loaded && error === null && connections.length === 0 && (
                        <p className="agui-connections-empty">
                            No connections available.
                        </p>
                    )}
                    {popupOpen && pending === CONNECT_ALL_ID && (
                        <div className="agui-connections-waiting" role="status">
                            <span>Waiting for the consent window…</span>
                            <WaitingActions onShow={showWindow} onCancel={cancel} />
                        </div>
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
                                {...bindTip(hintFor(connection))}
                            >
                                {/* Status at a glance, before the label is even read: live,
                                    available but not linked, or declared-but-unconfigured. */}
                                <span
                                    className="agui-connections-dot"
                                    data-state={connectionState(connection)}
                                    aria-hidden
                                />
                                {/* The name, and — where the control beside it refuses — the reason
                                    in words. The description itself stays on the hover tip: it is
                                    prose about a connection that works, wanted occasionally, and
                                    revealing it inside the row grew the row under the cursor and
                                    moved the button out from under the pointer mid-click.

                                    "Not available" is a different kind of fact. It says why the
                                    button next to it looks dead, so it cannot be something only a
                                    pointer that hovers can find — a reader tapping the red button
                                    got no answer at all. */}
                                <div className="agui-connections-item-text">
                                    <span className="agui-connections-item-title">
                                        {connection.displayName}
                                    </span>
                                    {!connection.authorized && (
                                        <span className="agui-connections-item-desc">
                                            Not available
                                        </span>
                                    )}
                                    {popupOpen && pending === connection.id && (
                                        <span className="agui-connections-item-desc" role="status">
                                            Waiting for {connection.displayName}…
                                        </span>
                                    )}
                                </div>
                                {!connection.authorized ? (
                                    /* An administrator has not granted this user the connection's
                                       role, so `authorize` would 403. The button keeps its shape
                                       and its place in the row — a column of buttons stays a column
                                       — but is red, refuses the click, and explains itself on
                                       hover. Checked before `connectable`: an unauthorized caller
                                       has no business being told whether the connection is
                                       interactive.

                                       `aria-disabled` rather than `disabled`: a disabled button
                                       leaves the tab order and, in several browsers, fires none of
                                       the mouse events a `title` tooltip needs — so the one
                                       explanation on offer would be unreachable by keyboard and
                                       unreliable by mouse, for exactly the people who need it. */
                                    <button
                                        type="button"
                                        className="agui-connections-action"
                                        data-refused
                                        aria-disabled="true"
                                        aria-label={`Connect — ${NO_ACCESS_HINT}`}
                                        onClick={(event) =>
                                            event.preventDefault()
                                        }
                                    >
                                        Connect
                                    </button>
                                ) : popupOpen && pending === connection.id ? (
                                    /* The consent window is open somewhere — often behind this one.
                                       Bring it back, or give up on it. */
                                    <WaitingActions onShow={showWindow} onCancel={cancel} />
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
            <HoverTip tip={tip} />
        </nav>
    )
}

/** Bring an open consent popup back, or stop waiting for it. */
export function WaitingActions({ onShow, onCancel }: { onShow: () => void; onCancel: () => void }) {
    return (
        <span className="agui-connections-waiting-actions">
            <button type="button" className="agui-connections-action" onClick={onShow}>
                Show window
            </button>
            <button type="button" className="agui-connections-action" onClick={onCancel}>
                Cancel
            </button>
        </span>
    )
}
