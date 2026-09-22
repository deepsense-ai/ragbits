/**
 * The connections extension's frontend plugin: a *Connections* workspace entry and the panel it
 * opens. The panel component and its client are core library pieces (`ConnectionsPanel` /
 * `ConnectionsClient`); what lives here is the *wiring* — whether the affordance exists at all,
 * and where it mounts. `ragbits-ui build` compiles it into the bundle; the server enables it by
 * listing `connections` in `ui.plugins`.
 *
 * A connection is the person's, not one conversation's, so the way in is a workspace entry — the
 * rail foot while the rail is up, the header's overflow menu otherwise — and the list opens as a
 * shell panel over the conversation (ADR 0142). This replaced a whole panel portalled into the
 * rail, which existed only at ≥1024px with the rail open and was unreachable everywhere else.
 */
import { useMemo, useState } from 'react'
import { ConnectionsClient } from '@ragbits/agui'
import { ConnectionsPanel } from '@ragbits/agui-react'
import { ShellSurface, WorkspaceItem, WorkspacePortal, type ChatPlugin, type ChatPluginUiContext } from '@ragbits/chat'

function ConnectionsUi({ ctx }: { ctx: ChatPluginUiContext }) {
    const client = useMemo(
        () => new ConnectionsClient({ baseUrl: ctx.apiUrl, headers: ctx.authHeaders }),
        [ctx.apiUrl, ctx.authHeaders]
    )
    const [open, setOpen] = useState(false)
    // While a consent popup is up the panel must stay: Escape or the backdrop would unmount the
    // list and with it the listener the popup reports back to.
    const [connecting, setConnecting] = useState(false)

    // Offered only in the full variant (the popup OAuth flow needs the cookie session) and only
    // when the server actually declares connections — an installed-but-empty catalog stays silent.
    if (ctx.variant !== 'full' || ctx.uiConfig.connections.length === 0) return null

    return (
        <>
            <WorkspacePortal ctx={ctx}>
                <WorkspaceItem
                    icon="plug"
                    label="Connections"
                    testId="connections-workspace-item"
                    onPress={() => setOpen(true)}
                />
            </WorkspacePortal>
            {/* The panel mounts only while open, so the list is fetched when the user can see it
                and refetched afresh each time it opens. */}
            <ShellSurface
                shell={ctx.shell}
                kind="panel"
                id="connections.panel"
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

const plugin: ChatPlugin = { name: 'connections', Ui: ConnectionsUi }
export default plugin
