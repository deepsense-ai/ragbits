/**
 * Embedded-chat showcase.
 *
 * A stand-in "host application" — its own header, nav, and content, none of it
 * ragbits — with the chat mounted the three ways a host can render it:
 *
 *   - full page:  `<ChatWidget variant="full">` (what apps/chat ships — linked,
 *     not mounted here);
 *   - docked panel: `<ChatWidget variant="embedded">` inside a host-sized
 *     column, toggled by host chrome;
 *   - messenger popup: `<ChatPopup>` pinned to a viewport corner over
 *     everything else.
 *
 * The instances are independent — each owns its store, conversation, theme,
 * and scroll. Nothing leaks onto the page.
 */
// A host page is what loads fonts — the widget library never injects one. This demo plays that
// part: it self-hosts the `deepsense` theme's Outfit alongside the Plex faces the other themes use.
import '@fontsource/outfit/400.css'
import '@fontsource/outfit/500.css'
import '@fontsource/outfit/600.css'
import '@fontsource/ibm-plex-sans/400.css'
import '@fontsource/ibm-plex-sans/500.css'
import '@fontsource/ibm-plex-sans/600.css'
import '@fontsource/ibm-plex-mono/400.css'
import '@fontsource/ibm-plex-mono/500.css'
import '@fontsource/ibm-plex-serif/400.css'
import '@fontsource/ibm-plex-serif/600.css'
import './index.css'

import { StrictMode, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { ChatPopup, ChatWidget } from '@ragbits/chat'

const CONFIGURED_URL: string | undefined = import.meta.env.VITE_AGUI_URL
// Dev defaults to localhost; a PRODUCTION build with no VITE_AGUI_URL must not ship silently
// pointing there (see apps/chat/src/App.tsx for the same guard).
const MISCONFIGURED = import.meta.env.PROD && !CONFIGURED_URL
const AGUI_URL: string = CONFIGURED_URL ?? 'http://localhost:8100/agui'

// A real host never mints this in the browser: its own backend calls
// `POST /api/auth/embed-token` with `Authorization: Bearer <EMBED_SIGNING_SECRET>`
// (a server-to-server secret that must never reach this page) and hands the
// resulting short-lived token to the widget. For this demo, pre-mint one and
// pass it in as VITE_EMBED_TOKEN, e.g.:
//   curl -s -X POST http://localhost:8100/api/auth/embed-token \
//     -H "Authorization: Bearer $EMBED_SIGNING_SECRET" \
//     -H 'content-type: application/json' \
//     -d '{"user_id":"acmedocs-demo-user","tenant_key":"acmedocs.example"}'
// NOTE: embed tokens are short-lived (~15 min). When it expires the widgets show a "session
// expired" banner (and fire onAuthError, wired below) — re-mint VITE_EMBED_TOKEN and reload.
const EMBED_TOKEN: string | undefined = import.meta.env.VITE_EMBED_TOKEN

/**
 * The host side of conversation sharing.
 *
 * A share link copied out of an embedded widget points at *this* page (`ShareModal` builds it from
 * the current location), because the host app is the only place the widget exists. So routing the
 * `?share=` param to the widget is the host's job, not the widget's: an embedded widget deliberately
 * never reads its host's query string — it would be consuming a param that may not be about chat at
 * all. The host reads the param, strips it from its own URL (a share token should not survive a
 * bookmark or a copied address bar), and hands it to one widget instance as `shareToken`.
 *
 * Read once at module scope, before React mounts: the read is destructive (it strips the param), so
 * it must not run per render — and under StrictMode's double-mount it would otherwise come up empty
 * the second time.
 */
function takeShareToken(): string | undefined {
    const params = new URLSearchParams(window.location.search)
    const token = params.get('share')
    if (!token) return undefined
    params.delete('share')
    const qs = params.toString()
    window.history.replaceState(
        {},
        '',
        `${window.location.pathname}${qs ? `?${qs}` : ''}${window.location.hash}`
    )
    return token
}

const SHARE_TOKEN = takeShareToken()

function Snippet({ code }: { code: string }) {
    return (
        <pre className="overflow-x-auto rounded-lg bg-slate-900 px-4 py-3 font-mono text-[13px] leading-6 text-slate-100">
            {code}
        </pre>
    )
}

function HostApp() {
    const [sidebarOpen, setSidebarOpen] = useState(true)
    const [tokenExpired, setTokenExpired] = useState(false)

    if (MISCONFIGURED) {
        return (
            <div className="flex h-dvh items-center justify-center bg-slate-100 p-6 text-center font-sans text-sm text-slate-700">
                <div className="max-w-md">
                    <strong>Demo not configured.</strong>
                    <p className="mt-2">
                        This build was produced without{' '}
                        <code>VITE_AGUI_URL</code>. Set it to the AG-UI endpoint
                        and rebuild.
                    </p>
                </div>
            </div>
        )
    }

    return (
        <div className="flex h-dvh flex-col bg-slate-100 font-sans text-slate-800 antialiased">
            {tokenExpired && (
                <div
                    role="alert"
                    className="shrink-0 bg-amber-100 px-6 py-2 text-center text-xs text-amber-900"
                >
                    The demo's pre-minted token expired (embed tokens live ~15
                    min). Re-mint <code>VITE_EMBED_TOKEN</code> (see the{' '}
                    <code>curl</code> in <code>main.tsx</code>) and reload.
                </div>
            )}
            {/* Host chrome the chat has no say over. */}
            <header className="flex shrink-0 items-center gap-4 border-b border-slate-200 bg-white px-6 py-3">
                <p className="text-sm font-semibold tracking-tight text-slate-900">
                    acme<span className="text-teal-600">docs</span>
                    <span className="ml-2 hidden text-xs font-normal text-slate-400 sm:inline">
                        — a host app embedding ragbits chat
                    </span>
                </p>
                <button
                    type="button"
                    onClick={() => setSidebarOpen((open) => !open)}
                    aria-pressed={sidebarOpen}
                    className="ml-auto rounded-md border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-600 hover:border-slate-400 hover:text-slate-900"
                >
                    {sidebarOpen ? 'Hide' : 'Show'} assistant sidebar
                </button>
            </header>

            <div className="flex min-h-0 flex-1">
                <main className="min-w-0 flex-1 overflow-y-auto px-8 py-10">
                    <div className="mx-auto max-w-2xl space-y-5">
                        <h1 className="text-2xl font-semibold text-slate-900">
                            One widget, three ways to render it
                        </h1>
                        <p className="leading-7">
                            Everything on this page except the two chat
                            instances is the <em>host</em> application. The
                            chat is{' '}
                            <code className="rounded bg-slate-200 px-1.5 py-0.5 font-mono text-[13px]">
                                @ragbits/chat
                            </code>
                            's{' '}
                            <code className="rounded bg-slate-200 px-1.5 py-0.5 font-mono text-[13px]">
                                &lt;ChatWidget&gt;
                            </code>{' '}
                            — the same component behind the standalone app —
                            mounted here in its embedded variants. Each
                            instance owns its own conversation, store, theme,
                            and scroll container; nothing touches{' '}
                            <code className="rounded bg-slate-200 px-1.5 py-0.5 font-mono text-[13px]">
                                window
                            </code>{' '}
                            or the document element.
                        </p>

                        <h2 className="pt-2 text-lg font-semibold text-slate-900">
                            1 · Full standalone app
                        </h2>
                        <p className="leading-7">
                            The chat as the whole page — viewport-filling, with
                            the history sidebar, theme switcher, and protocol
                            footer. That's the app running at{' '}
                            <a
                                className="text-teal-700 underline"
                                href="http://localhost:5173"
                            >
                                localhost:5173
                            </a>
                            .
                        </p>
                        <Snippet
                            code={`<ChatWidget url={AGUI_URL} variant="full" />`}
                        />

                        <h2 className="pt-2 text-lg font-semibold text-slate-900">
                            2 · Docked sidebar panel →
                        </h2>
                        <p className="leading-7">
                            The panel on the right is the embedded variant
                            inside a host-sized column. The host owns the box
                            (width, borders, when it shows); the widget fills
                            it and scrolls internally. Try "Hide assistant
                            sidebar" in the header — mount and unmount are the
                            host's call.
                        </p>
                        <Snippet
                            code={`<aside className="w-96 border-l">
    <ChatWidget
        url={AGUI_URL}
        variant="embedded"
        title="assistant"
    />
</aside>`}
                        />

                        <h2 className="pt-2 text-lg font-semibold text-slate-900">
                            3 · Messenger-style popup ↘
                        </h2>
                        <p className="leading-7">
                            The launcher button in the corner opens the same
                            embedded widget in a floating card. It stays
                            mounted while closed, so a conversation — even one
                            still streaming — survives closing and reopening
                            the popup.
                        </p>
                        <Snippet
                            code={`<ChatPopup url={AGUI_URL} position="bottom-right" />`}
                        />

                        <h2 className="pt-2 text-lg font-semibold text-slate-900">
                            4 · Opening a shared conversation
                        </h2>
                        <p className="leading-7">
                            A share link copied out of an embedded widget points
                            at <em>this page</em> — the host app is the only
                            place the widget exists. The widget never reads the
                            host's query string (that param may not be about
                            chat at all), so the host routes it: read{' '}
                            <code className="rounded bg-slate-200 px-1.5 py-0.5 font-mono text-[13px]">
                                ?share=
                            </code>
                            , strip it from the URL, pass it as{' '}
                            <code className="rounded bg-slate-200 px-1.5 py-0.5 font-mono text-[13px]">
                                shareToken
                            </code>
                            . The widget resolves it and opens the conversation
                            read-only; an expired or wrong-account link shows
                            the server's reason in its own banner.
                        </p>
                        <Snippet
                            code={`// once, at module scope — the read strips the param
const params = new URLSearchParams(window.location.search)
const SHARE_TOKEN = params.get('share') ?? undefined
// …history.replaceState(…) to drop it from the host's URL

<ChatWidget
    url={AGUI_URL}
    token={EMBED_TOKEN}
    variant="embedded"
    shareToken={SHARE_TOKEN}
/>`}
                        />
                        {SHARE_TOKEN && (
                            <p className="rounded-md border border-teal-200 bg-teal-50 px-3 py-2 text-sm text-teal-900">
                                This page loaded with a <code>?share=</code>{' '}
                                token — the sidebar widget is opening it now.
                            </p>
                        )}

                        <p className="leading-7 text-slate-500">
                            Ask both instances something at once (try{' '}
                            <em>"make a plan"</em> or <em>"think"</em>) and
                            scroll this column while they stream — three
                            scrollbars, zero interference.
                        </p>
                    </div>
                </main>

                {/* Variant 2: the widget docked in a host-owned sidebar. */}
                {sidebarOpen && (
                    <aside className="hidden w-96 shrink-0 border-l border-slate-200 bg-white md:block">
                        <ChatWidget
                            url={AGUI_URL}
                            token={EMBED_TOKEN}
                            variant="embedded"
                            title="assistant"
                            subtitle="/ sidebar"
                            // One instance opens the link. Handing the same token to the popup too
                            // would be harmless now that resolving is an idempotent GET, but it
                            // would still load the same conversation into two widgets.
                            shareToken={SHARE_TOKEN}
                            onAuthError={() => setTokenExpired(true)}
                        />
                    </aside>
                )}
            </div>

            {/* Variant 3: the messenger-style popup over everything. */}
            <ChatPopup
                url={AGUI_URL}
                token={EMBED_TOKEN}
                title="assistant"
                subtitle="/ popup"
                onAuthError={() => setTokenExpired(true)}
            />
        </div>
    )
}

createRoot(document.getElementById('root')!).render(
    <StrictMode>
        <HostApp />
    </StrictMode>
)
