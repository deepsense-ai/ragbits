/**
 * The connections extension's frontend plugin: a *Connections* workspace entry, the panel it
 * opens, and the card a turn shows when the agent needs a connection the user has not made. The
 * panel component, its client and the connect flow are core library pieces (`ConnectionsPanel` /
 * `ConnectionsClient` / `useConnections`); what lives here is the *wiring* — whether the
 * affordance exists at all, and where it mounts. `ragbits-ui build` compiles it into the bundle;
 * the server enables it by listing `connections` in `ui.plugins`.
 *
 * A connection is the person's, not one conversation's, so the way in is a workspace entry — the
 * rail foot while the rail is up, the header's overflow menu otherwise — and the list opens as a
 * shell panel over the conversation (ADR 0142). The entry counts the connections the user could
 * connect with one click, so an unconnected one is visible without opening anything.
 *
 * The conversation half (ADR 0176): a placeholder tool emits `connections.required`, rendered by
 * `ConnectionRequiredCard` with its own Connect button. The panel answers
 * `ctx.shell.requestOpen('connections.panel')`, so the card — or any other plugin — can open it, and
 * a link to the app with `?open=connections` opens it on arrival.
 */
import { useEffect, useMemo, useState } from 'react'
import { awaitingConnection, ConnectionsClient } from '@ragbits/agui'
import { ConnectionsPanel, useConnections } from '@ragbits/agui-react'
import {
    ShellSurface,
    useOpenRequest,
    WorkspaceItem,
    WorkspacePortal,
    workspaceSlot,
    type ChatPlugin,
    type ChatPluginUiContext,
} from '@ragbits/chat'
import { CONNECTION_REQUIRED_EVENT, CONNECTIONS_PANEL_ID, ConnectionRequiredCard } from './ConnectionRequiredCard'

const OPEN_PARAM = 'open'
const CONNECTIONS_PARAM_VALUE = 'connections'

/** `features.connections.workspace_entry`: on unless the server says false. */
export function workspaceEntry(featureConfig: unknown): boolean {
    return (featureConfig as { workspace_entry?: unknown } | null | undefined)?.workspace_entry !== false
}

function ConnectionsUi({ ctx }: { ctx: ChatPluginUiContext }) {
    const client = useMemo(
        () => new ConnectionsClient({ baseUrl: ctx.apiUrl, headers: ctx.authHeaders }),
        [ctx.apiUrl, ctx.authHeaders]
    )
    const [open, setOpen] = useState(false)
    // While a consent popup is up the panel must stay: Escape or the backdrop would unmount the
    // list and with it the listener the popup reports back to.
    const [connecting, setConnecting] = useState(false)
    // Offered only in the full variant (the popup OAuth flow needs the cookie session), only
    // when the server actually declares connections — an installed-but-empty catalog stays silent —
    // and only while the application has not turned the entry off to offer the list itself (ADR
    // 0248): then the panel, its open request and `?open=connections` are the application's too.
    const offered =
        ctx.variant === 'full' && ctx.uiConfig.connections.length > 0 && workspaceEntry(ctx.featureConfig)
    useOpenRequest(ctx.shell, offered ? CONNECTIONS_PANEL_ID : null, () => setOpen(true))
    // `?open=connections` (where the Slack bot's *Connect Slack* points) opens the panel once.
    useEffect(() => {
        if (!offered) return
        const params = new URLSearchParams(window.location.search)
        if (params.get(OPEN_PARAM) !== CONNECTIONS_PARAM_VALUE) return
        params.delete(OPEN_PARAM)
        const qs = params.toString()
        window.history.replaceState(
            window.history.state,
            '',
            `${window.location.pathname}${qs ? `?${qs}` : ''}${window.location.hash}`
        )
        setOpen(true)
    }, [offered])
    // The entry's count is read while the entry is placed — the user can reach it — and kept
    // current by every other surface's connect or disconnect (`useConnections`).
    const { connections } = useConnections(client, { enabled: offered && workspaceSlot(ctx) !== null })
    const awaiting = awaitingConnection(connections).length

    if (!offered) return null

    return (
        <>
            <WorkspacePortal ctx={ctx}>
                <WorkspaceItem
                    icon="plug"
                    label="Connections"
                    badge={awaiting > 0 ? <span title={`${awaiting} not connected`}>{awaiting}</span> : undefined}
                    testId="connections-workspace-item"
                    onPress={() => setOpen(true)}
                />
            </WorkspacePortal>
            {/* The panel mounts only while open, so the list is fetched when the user can see it
                and refetched afresh each time it opens. */}
            <ShellSurface
                shell={ctx.shell}
                kind="panel"
                id={CONNECTIONS_PANEL_ID}
                open={open}
                onClose={() => setOpen(false)}
                title="Connections"
                subtitle="External services this assistant can act through on your behalf."
                dismissable={!connecting}
                testId="connections-panel"
            >
                <ConnectionsPanel client={client} collapsible={false} onPendingChange={setConnecting} />
            </ShellSurface>
        </>
    )
}

const plugin: ChatPlugin = {
    name: 'connections',
    renderers: { custom: { [CONNECTION_REQUIRED_EVENT]: ConnectionRequiredCard } },
    Ui: ConnectionsUi,
}
export default plugin

export {
    CONNECTION_REQUIRED_EVENT,
    CONNECTIONS_PANEL_ID,
    ConnectionRequiredCard,
    continueMessage,
    type ConnectionRequiredCardProps,
    parseConnectionRequest,
    type ConnectionRequest,
} from './ConnectionRequiredCard'

