/**
 * The connections extension's frontend plugin: the header "connections"
 * toggle and the per-user connections side panel. The panel component and its
 * client are core library pieces (`ConnectionsPanel` / `ConnectionsClient`);
 * what lives here is the *wiring* — when the affordance exists, where it
 * mounts, and the open/closed preference. `ragbits-ui build` compiles it into
 * the bundle; the server enables it by listing `connections` in `ui.plugins`.
 */
import { useMemo, useState } from 'react'
import { createPortal } from 'react-dom'
import { ConnectionsClient } from '@ragbits/agui'
import { ConnectionsPanel } from '@ragbits/agui-react'
import type { ChatPlugin, ChatPluginUiContext } from '@ragbits/chat'

const PREF_KEY = 'agui.connections'

/** `localStorage` throws inside a sandboxed iframe; preferences degrade to "no preference". */
const safeStorage = {
    get(key: string): string | null {
        try {
            return localStorage.getItem(key)
        } catch {
            return null
        }
    },
    set(key: string, value: string): void {
        try {
            localStorage.setItem(key, value)
        } catch {
            /* sandboxed / storage disabled — preferences just don't persist */
        }
    },
}

function ConnectionsUi({ ctx }: { ctx: ChatPluginUiContext }) {
    const client = useMemo(
        () => new ConnectionsClient({ baseUrl: ctx.apiUrl, headers: ctx.authHeaders }),
        [ctx.apiUrl, ctx.authHeaders]
    )
    const [open, setOpen] = useState(() => safeStorage.get(PREF_KEY) === '1')
    const toggle = () =>
        setOpen((current) => {
            safeStorage.set(PREF_KEY, current ? '0' : '1')
            return !current
        })

    // Offered only in the full variant (the popup OAuth flow needs the cookie session) and only
    // when the server actually declares connections — an installed-but-empty catalog stays silent.
    if (ctx.variant !== 'full' || ctx.uiConfig.connections.length === 0) {
        return null
    }

    return (
        <>
            {ctx.slots.headerActions &&
                createPortal(
                    <button
                        type="button"
                        onClick={toggle}
                        aria-pressed={open}
                        title="Manage connections"
                        className={`hidden rounded-md border px-2.5 py-1 font-mono text-[11px] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent lg:block ${
                            open
                                ? 'border-accent/60 bg-surface text-accent'
                                : 'border-line bg-surface text-ink-muted hover:border-ink-faint hover:text-ink'
                        }`}
                    >
                        connections
                    </button>,
                    ctx.slots.headerActions
                )}
            {open &&
                ctx.slots.sidebar &&
                createPortal(
                    <aside className="hidden h-full w-64 shrink-0 overflow-y-auto border-r border-line px-4 py-4 lg:block">
                        <ConnectionsPanel
                            client={client}
                            refreshKey={open ? 'open' : 'closed'}
                        />
                    </aside>,
                    ctx.slots.sidebar
                )}
        </>
    )
}

const plugin: ChatPlugin = { name: 'connections', Ui: ConnectionsUi }
export default plugin
