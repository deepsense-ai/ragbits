/**
 * The connections extension's frontend plugin: the per-user connections panel, mounted at the foot
 * of the widget's sidebar rail. The panel component and its client are core library pieces
 * (`ConnectionsPanel` / `ConnectionsClient`); what lives here is the *wiring* — whether the
 * affordance exists at all, and where it mounts. `ragbits-ui build` compiles it into the bundle; the
 * server enables it by listing `connections` in `ui.plugins`.
 *
 * The plugin owns no open/closed state. Connections share the one bar the conversation list lives
 * in, under the one toggle that governs it — two independent panel toggles produced two bordered
 * columns side by side, which is the thing this replaced. Collapsing the section within the bar is
 * `ConnectionsPanel`'s own affordance.
 */
import { useMemo } from 'react'
import { createPortal } from 'react-dom'
import { ConnectionsClient } from '@ragbits/agui'
import { ConnectionsPanel } from '@ragbits/agui-react'
import type { ChatPlugin, ChatPluginUiContext } from '@ragbits/chat'

function ConnectionsUi({ ctx }: { ctx: ChatPluginUiContext }) {
    const client = useMemo(
        () => new ConnectionsClient({ baseUrl: ctx.apiUrl, headers: ctx.authHeaders }),
        [ctx.apiUrl, ctx.authHeaders]
    )

    // Offered only in the full variant (the popup OAuth flow needs the cookie session) and only
    // when the server actually declares connections — an installed-but-empty catalog stays silent.
    // The slot itself only exists while the rail is open, so mounting here is also what scopes the
    // fetch to "the user can actually see this".
    if (
        ctx.variant !== 'full' ||
        ctx.uiConfig.connections.length === 0 ||
        !ctx.slots.sidebar
    ) {
        return null
    }

    return createPortal(<ConnectionsPanel client={client} />, ctx.slots.sidebar)
}

const plugin: ChatPlugin = { name: 'connections', Ui: ConnectionsUi }
export default plugin
