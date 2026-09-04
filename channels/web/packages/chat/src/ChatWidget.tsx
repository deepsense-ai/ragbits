/**
 * ChatWidget — the complete ragbits chat experience as one React component.
 *
 * Renders in two variants:
 *
 *   - `variant="full"` (default): a standalone app — fills the viewport
 *     (`h-dvh`), wide reading column, header with thread id, an opt-in
 *     sidebar rail, the theme switcher, and the protocol footer line.
 *
 *   - `variant="embedded"`: fills whatever box the host gives it (`h-full`) —
 *     a sidebar panel, a popup, a dashboard card. Compact header, history as
 *     an overlay panel rather than a rail, no protocol chrome. The host owns
 *     the sizing; the widget owns everything inside.
 *
 * The rail is ONE column: the conversation list fills it and plugin sections
 * (the connections panel) pin beneath, so a single header toggle governs the
 * whole thing. Plugins portal a plain element into `slots.sidebar`; the rail
 * owns the column, its border and its scrolling.
 *
 * Both variants scroll their own container (never `window`) and theme their
 * own subtree (never `document.documentElement`), so any number of widgets
 * can coexist inside a host app without leaking state into the page.
 *
 * Feature UI (thumbs, bug reports, connections, …) is not wired here: each
 * serve extension ships a ChatPlugin whose `Ui` component the widget mounts
 * while the server enables it (`ui.plugins`), handing it a
 * `ChatPluginUiContext` — slots to portal into, the store, and its own
 * feature config. The widget owns only the conversation itself.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
    ChatStore,
    EMPTY_UI_CONFIG,
    HistoryClient,
    fetchUiConfig,
    signOut,
    HistoryApiError,
    type EventPlugin,
    type UiConfig,
} from '@ragbits/agui'
import {
    AguiProvider,
    ConversationSidebar,
    ConversationView,
    FollowupChips,
    Icon,
    UsageLine,
    useChatSelector,
    useMediaQuery,
    type AguiRenderers,
} from '@ragbits/agui-react'
import { ShareModal } from './components/ShareModal'
import {
    activeChatPlugins,
    eventPluginsOf,
    renderersOf,
    type ChatPlugin,
    type ChatPluginUiContext,
    type FeedbackContribution,
    type OpenedConversation,
} from './plugins'
import type { UserAttachment } from '@ragbits/agui'
import { Composer } from './components/Composer'
import { EmptyState } from './components/EmptyState'
import { Header } from './components/Header'
import { HistoryPanel } from './components/HistoryPanel'
import { TurnNotice, useTurnNotice } from './components/TurnNotice'
import { SignInGate } from './components/SignInGate'

export type ChatWidgetVariant = 'full' | 'embedded'

export interface ChatWidgetProps {
    /** The AG-UI run endpoint (POST, text/event-stream). */
    url: string
    /** Origin of the history/config API; defaults to `url` minus `/agui`. */
    apiUrl?: string
    /**
     * Bearer token for the embedded case (a host page that already
     * authenticated its own user and minted this via the host's own backend
     * calling `POST /api/auth/embed-token`) — sent as `Authorization: Bearer
     * <token>` on every request. The widget cannot run a login flow itself;
     * this is its only auth surface. Omit for the full/standalone variant,
     * which authenticates via the `session_id` cookie instead.
     */
    token?: string
    variant?: ChatWidgetVariant
    /** Header branding; defaults to the ragbits console wordmark. */
    title?: string
    subtitle?: string
    showHeader?: boolean
    /** Force a theme (e.g. "deepsense-dark"); otherwise the server default. */
    theme?: string
    /** Offer the theme-cycling button. Default: only in the full variant. */
    themeSwitcher?: boolean
    /**
     * A conversation share token to open on mount, showing the shared conversation.
     *
     * This is the **embedded** variant's entry point into sharing, and the host drives it. A widget
     * embedded in a host page reads that page's `window.location`, whose `?share=` (if any) is not
     * the widget's to consume — so the widget never sniffs the URL when embedded. The host does:
     *
     * ```tsx
     * const params = new URLSearchParams(window.location.search)
     * const shareToken = params.get('share') ?? undefined
     * // …strip it from the host's own URL (history.replaceState), then:
     * <ChatWidget url={AGUI_URL} token={embedToken} variant="embedded" shareToken={shareToken} />
     * ```
     *
     * `ShareModal` builds share links against the *current page*, so a link copied from an embedded
     * widget already points back at the host page — the host only has to route its own `?share=`
     * param here. Redemption runs once per distinct token value: passing a new token later (an SPA
     * route change) opens it; a re-render with the same token does not. Nothing is consumed —
     * the token resolves to a conversation and the read is what grants access (ADR 0017) — so
     * handing the same token twice is harmless rather than a double-spend.
     *
     * Embedded-only: the full/standalone variant owns its URL and picks `?share=` up from it, so it
     * ignores this prop. There is exactly one trigger per variant.
     *
     * Failures surface exactly as they do in the full app: a 404 (revoked, unknown, or another
     * organization's link) shows the server's reason in the share-notice banner. A 401 means the
     * embed `token` was rejected, which the widget cannot recover from on its own, so it routes to
     * the session-expired banner and `onAuthError` instead.
     *
     * Note for `ChatPopup`: a closed popup still loads the conversation, so a host passing
     * `shareToken` should also open it (`defaultOpen`) — otherwise the share lands behind the
     * launcher.
     */
    shareToken?: string
    /** Renders an ✕ in the header — for dismissible hosts like the popup. */
    onClose?: () => void
    className?: string
    /**
     * Called when the server rejects the embed `token` (HTTP 401) — it likely expired (embed tokens
     * are short-lived, ~15 min). The widget shows a "session expired" banner; the host should re-mint
     * a token (`POST /api/auth/embed-token` via its own backend) and re-mount the widget with the
     * fresh `token`. Fired at most once per expiry.
     */
    onAuthError?: () => void
    /**
     * Host plugins, enabled unconditionally (no server opt-in needed): each can fold events into
     * its own timeline items, ship renderers, and/or mount shell UI through the same
     * `ChatPluginUiContext` a server-enabled plugin gets. Plugins registered via
     * `registerChatPlugin` instead are enabled by the server's `ui.plugins` id list. Pass a
     * stable array (module constant or memo), not an inline literal.
     */
    plugins?: ChatPlugin[]
}

const SIDEBAR_PREF_KEY = 'agui.sidebar'

/** Where the rail stops fitting beside the conversation. The single definition of the breakpoint:
 *  the widget gates the rail's *mount* on it rather than letting CSS hide a mounted column, so a
 *  narrow viewport does no work for a panel it will never show. */
const RAIL_MIN_WIDTH = '(min-width: 1024px)'

/** `localStorage` throws (`SecurityError`) inside a sandboxed iframe without `allow-same-origin`;
 *  a preference read/write must degrade to "no preference" rather than crash the widget on mount. */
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

/** A history call that failed with HTTP 401 — the caller's auth (embed token / cookie) was rejected. */
function is401(err: unknown): boolean {
    return err instanceof HistoryApiError && err.status === 401
}

/** What to tell the user when a share link won't open. The server's own reason (403 "meant for
 *  another account", 404 "expired") rides on `HistoryApiError.message` and is the useful one. */
function shareFailureMessage(err: unknown): string {
    return err instanceof Error
        ? err.message
        : 'This share link could not be opened.'
}

// ConversationSidebar's rename button is opt-in via callback presence (same convention as
// onDeleted/onNew) — nothing in ChatWidget today needs to react to a rename (no per-conversation
// title is displayed outside the sidebar row itself), so this just switches the button on.
// Revisit if that changes.
const noopOnRenamed = () => {}

// Host-supplied plugins default: stable identity, so effect/memo deps don't churn.
const NO_PLUGINS: ChatPlugin[] = []

/** Themability: tokens + theme stylesheets, switched via attributes on the
 *  widget root. The server's `/api/config` decides which themes the
 *  switcher offers. */
const FALLBACK_THEMES = ['deepsense', 'deepsense-dark', 'default']

/** Mounts one active plugin's shell UI with its own slice of the context (its feature config).
 *  A component (not a map body) so the `Ui` subtree gets a stable identity per plugin name. */
function PluginUiHost({
    plugin,
    ctx,
}: {
    plugin: ChatPlugin
    ctx: Omit<ChatPluginUiContext, 'featureConfig'>
}) {
    const pluginCtx = useMemo<ChatPluginUiContext>(
        () => ({ ...ctx, featureConfig: ctx.uiConfig.features[plugin.name] }),
        [ctx, plugin.name]
    )
    const Ui = plugin.Ui
    if (!Ui) return null
    return <Ui ctx={pluginCtx} />
}

export function ChatWidget({
    url,
    apiUrl,
    token,
    variant = 'full',
    title,
    subtitle,
    showHeader = true,
    theme: forcedTheme,
    themeSwitcher,
    shareToken,
    onClose,
    className = '',
    onAuthError,
    plugins: hostPlugins = NO_PLUGINS,
}: ChatWidgetProps) {
    // The history API lives on the same origin as the run endpoint.
    const baseUrl = apiUrl ?? url.replace(/\/agui\/?$/, '')

    // Auth-expiry recovery: a rejected embed token (401) sets a banner and signals the host once so it
    // can re-mint + re-mount. `handleAuthError` is stable (reads the prop via a ref) so wiring it into
    // the store config below never rebuilds the store — which would drop the live conversation.
    const [authExpired, setAuthExpired] = useState(false)
    const onAuthErrorRef = useRef(onAuthError)
    onAuthErrorRef.current = onAuthError
    const authSignalledRef = useRef(false)
    const handleAuthError = useCallback(() => {
        setAuthExpired(true)
        if (!authSignalledRef.current) {
            authSignalledRef.current = true
            onAuthErrorRef.current?.()
        }
    }, [])
    const headers = useMemo(
        () => (token ? { Authorization: `Bearer ${token}` } : undefined),
        [token]
    )
    const historyClient = useMemo(
        () => new HistoryClient({ baseUrl, headers }),
        [baseUrl, headers]
    )

    const newStore = useCallback(
        (plugins?: EventPlugin[]): ChatStore =>
            new ChatStore({
                // Until the server config arrives, only host plugins fold; the core fold (plan
                // cards etc.) is built into the store itself.
                plugins: plugins ?? eventPluginsOf(activeChatPlugins([], hostPlugins)),
                url,
                headers,
                onAuthError: handleAuthError,
            }),
        [url, headers, handleAuthError, hostPlugins]
    )

    const [store, setStore] = useState(() => newStore())
    const [uiConfig, setUiConfig] = useState<UiConfig>(EMPTY_UI_CONFIG)
    // Until /api/config lands its `defaultTheme`, render in the product look rather than the
    // console one — otherwise every load flashes a different palette for a frame.
    const [theme, setTheme] = useState(forcedTheme ?? 'deepsense')
    // Until /api/config resolves, we don't yet know whether the full variant should be
    // auth-gated — hold a loading state rather than risk flashing the unauthenticated chat chrome.
    const [configReady, setConfigReady] = useState(false)

    const themes = uiConfig.themes.length ? uiConfig.themes : FALLBACK_THEMES
    const cycleTheme = () => {
        const index = themes.indexOf(theme)
        setTheme(themes[(index + 1) % themes.length])
    }

    // The server decides the UI shell: welcome copy, starters, themes, enabled plugins.
    useEffect(() => {
        let cancelled = false
        let retryTimer: ReturnType<typeof setTimeout> | undefined

        const load = () => {
            fetchUiConfig(baseUrl)
                .then((config) => {
                    if (cancelled) return
                    setUiConfig(config)
                    setConfigReady(true)
                    if (!forcedTheme && config.defaultTheme) {
                        setTheme(config.defaultTheme)
                    }
                    // Config arrives at boot; only swap the store while nothing happened yet.
                    setStore((current) =>
                        current.getState().conversation.items.length === 0
                            ? (current.dispose(),
                              newStore(
                                  eventPluginsOf(
                                      activeChatPlugins(config.plugins, hostPlugins)
                                  )
                              ))
                            : current
                    )
                })
                .catch((error: unknown) => {
                    // Network/parse failure — whether auth is enabled is genuinely unknown here,
                    // so retry rather than falling back to a config that would fail the
                    // sign-in gate open (see fetchUiConfig's docstring). Warn on every attempt:
                    // a CORS-rejected origin looks exactly like this (the server even logs 200s,
                    // the page sees nothing), and a silent retry loop cost a debugging session
                    // once (#37).
                    if (cancelled) return
                    console.warn(
                        `[ragbits] /api/config unreachable from ${baseUrl} — retrying in 3s. ` +
                            'If the server is up and logs 200s, its AGUI_ALLOWED_ORIGINS is ' +
                            'likely missing the origin of this page (CORS).',
                        error
                    )
                    retryTimer = setTimeout(load, 3000)
                })
        }
        load()

        return () => {
            cancelled = true
            if (retryTimer) clearTimeout(retryTimer)
        }
    }, [baseUrl, forcedTheme, newStore, hostPlugins])

    // The conversations panel is opt-in. Only the full variant persists the preference —
    // it belongs to the standalone app's sidebar; an embedded popup toggling a shared key
    // would pop the full app's sidebar open on its next mount.
    const [showHistory, setShowHistory] = useState(
        () => variant === 'full' && safeStorage.get(SIDEBAR_PREF_KEY) === '1'
    )
    const toggleHistory = () =>
        setShowHistory((open) => {
            if (variant === 'full') {
                safeStorage.set(SIDEBAR_PREF_KEY, open ? '0' : '1')
            }
            return !open
        })

    const activePlugins = useMemo(
        () => activeChatPlugins(uiConfig.plugins, hostPlugins),
        [uiConfig.plugins, hostPlugins]
    )

    const makeStore = useCallback(
        () => newStore(eventPluginsOf(activePlugins)),
        [newStore, activePlugins]
    )

    // The render half of the plugins in force: blocks and custom-event renderers, merged for the
    // provider (undefined when no active plugin brings any — the built-ins then render everything).
    const pluginRenderers = useMemo(
        () => renderersOf(activePlugins),
        [activePlugins]
    )

    // The per-message feedback seam (thumbs), filled by a plugin (rb2-feedback's UI) through
    // `ctx.setFeedback`. The widget renders whatever is contributed and owns none of the state.
    const [feedbackContribution, setFeedbackContribution] = useState<
        FeedbackContribution | undefined
    >(undefined)

    // The conversation last opened from history, as plugins need it: identity per open (a
    // re-open of the same conversation is a new object) plus the raw replay for seeding
    // plugin state (e.g. stored ratings).
    const [openedConversation, setOpenedConversation] =
        useState<OpenedConversation | null>(null)

    // True while the open conversation is one this user may read but not continue — either shared
    // read-only, or reachable through a view-only org link (ADR 0017). The composer and
    // rename are gated on it. Keyed off the *permission*, not ownership: a write grantee doesn't
    // own the conversation but must still be able to reply. A fresh conversation is always your own,
    // so this clears on New.
    const [readOnly, setReadOnly] = useState(false)
    // True while the open conversation belongs to someone else — the owner-only affordances (rename,
    // delete, plugin-owned ratings) stay off even for a grantee who may reply.
    const [sharedWithMe, setSharedWithMe] = useState(false)
    // A message shown when a share link couldn't be opened (revoked, or from another organization).
    const [shareNotice, setShareNotice] = useState<string | null>(null)

    const newConversation = useCallback(() => {
        setOpenedConversation(null)
        setReadOnly(false) // a conversation you start is your own
        setSharedWithMe(false)
        setStore((current) => {
            current.dispose()
            return makeStore()
        })
    }, [makeStore])

    const openConversation = useCallback(
        async (conversationId: string) => {
            const replay = await historyClient.load(conversationId)
            // A share that grants `write` opens with a live composer; anything less is view-only.
            setReadOnly(replay.permission !== 'write')
            setSharedWithMe(!replay.owned)
            // A fresh object per open — plugin effects keyed on its identity re-seed (e.g. the
            // thumbs the user already gave stay lit after a reload).
            setOpenedConversation({ id: conversationId, replay })
            setStore((current) => {
                current.dispose()
                const next = makeStore()
                next.loadLog(replay.entries)
                return next
            })
        },
        [historyClient, makeStore]
    )

    // `openConversation` throws (deleted elsewhere, network, expired auth) and stays throwing so the
    // `?share=` open keeps its own handling — every *UI-triggered* open goes through this instead,
    // which surfaces the failure the one way the widget has: a 401 routes to the auth-expiry banner,
    // anything else to a dismissible notice. Returns whether the conversation was actually replaced.
    const tryOpenConversation = useCallback(
        async (
            conversationId: string,
            fallbackMessage: string
        ): Promise<boolean> => {
            try {
                await openConversation(conversationId)
                return true
            } catch (err: unknown) {
                if (is401(err)) {
                    handleAuthError()
                    return false
                }
                setShareNotice(
                    err instanceof Error ? err.message : fallbackMessage
                )
                return false
            }
        },
        [openConversation, handleAuthError]
    )

    // The sidebar's open path: the full variant wires it directly to `onSelect`, so without this a
    // failed open is a silent unhandled rejection — the old conversation just stays.
    const selectConversation = useCallback(
        async (conversationId: string) => {
            await tryOpenConversation(
                conversationId,
                'This conversation could not be opened.'
            )
        },
        [tryOpenConversation]
    )

    // The divergence-recovery path: after a transport RUN_ERROR the client holds
    // deltas the server never persisted, so re-reading the server's log is what reconciles them.
    // Same refetch-and-rebuild as the sidebar open — deliberately not a second reload mechanism.
    const reloadConversation = useCallback(
        (conversationId: string) =>
            tryOpenConversation(
                conversationId,
                'This conversation could not be reloaded.'
            ),
        [tryOpenConversation]
    )

    // The one share-opening flow, shared by both triggers below: resolve the token to the
    // conversation it points at, then open it — `openConversation` renders it read-only unless the
    // link grants write. Only the *trigger* differs between the variants.
    //
    // Nothing is consumed or redeemed (ADR 0017): the link is a standing grant to the
    // organization, so opening it twice, or by two people, is the ordinary case rather than a race —
    // which is also why a token swapped in later can simply be opened again.
    const openShare = useCallback(
        async (token: string) => {
            const { conversationId } = await historyClient.resolveShareLink(token)
            await openConversation(conversationId)
        },
        [historyClient, openConversation]
    )

    // Full-app trigger: open a `?share=<token>` link on load and strip the param. Runs per page load
    // (guarded once), which is also how the full OAuth flow arrives — the login redirect reloads this
    // page with the token still in the URL and a valid session, so the second load succeeds. A
    // pre-login 401 is expected: keep the token, don't warn, let the reload retry. A 404 (revoked, or
    // another organization's) strips the param and surfaces the reason.
    const shareOpenedRef = useRef(false)
    useEffect(() => {
        // Only the full/standalone app owns its URL — an embedded widget reads its host's location,
        // whose `?share=` (if any) is not ours to consume. Embedded hosts pass `shareToken` instead.
        if (variant !== 'full' || !configReady || shareOpenedRef.current) return
        const params = new URLSearchParams(window.location.search)
        const urlToken = params.get('share')
        if (!urlToken) return
        shareOpenedRef.current = true
        const strip = () => {
            params.delete('share')
            const qs = params.toString()
            window.history.replaceState(
                {},
                '',
                `${window.location.pathname}${qs ? `?${qs}` : ''}${window.location.hash}`
            )
        }
        void (async () => {
            try {
                await openShare(urlToken)
                strip()
            } catch (err: unknown) {
                if (err instanceof HistoryApiError && err.status === 401) {
                    // Not signed in yet — leave the token for the post-login reload to retry.
                    shareOpenedRef.current = false
                    return
                }
                strip()
                setShareNotice(shareFailureMessage(err))
            }
        })()
    }, [variant, configReady, openShare])

    // Host-driven trigger: the embedded widget opens only what its host explicitly hands it (see
    // ChatWidgetProps.shareToken). Keyed on the token *value*, not on mount, so a host that swaps in
    // a new share link opens it while ordinary re-renders don't re-fetch the same one. Waits for
    // `configReady` like the full app does: opening a conversation before the server's plugin list
    // arrives would pin the store to the default plugins (the config effect only swaps an empty one).
    const openedShareTokenRef = useRef<string | null>(null)
    useEffect(() => {
        if (variant === 'full' || !configReady || !shareToken) return
        if (openedShareTokenRef.current === shareToken) return
        openedShareTokenRef.current = shareToken
        setShareNotice(null) // a fresh link deserves a fresh verdict
        void (async () => {
            try {
                await openShare(shareToken)
            } catch (err: unknown) {
                // Unlike the full app, an embedded widget can't run a login to recover from a 401 —
                // its embed token was rejected, so hand that to the host (banner + onAuthError).
                if (is401(err)) {
                    handleAuthError()
                    return
                }
                setShareNotice(shareFailureMessage(err))
            }
        })()
    }, [variant, configReady, shareToken, openShare, handleAuthError])

    // The embedded-widget case authenticates via `token` (host-owned auth) and is never gated
    // here; the full variant is gated only once the server confirms it can sign someone in. Which
    // providers it offers is `uiConfig.authProviders`, read by the gate itself — a button per
    // redirect provider, a username/password form, or both. `authTypes` rides along as the
    // fallback for a server that predates the provider list.
    const authGate = variant === 'full' && uiConfig.authEnabled && !token

    if (variant === 'full' && !token && !configReady) {
        return (
            <div className="flex h-dvh items-center justify-center bg-paper">
                <span
                    aria-hidden
                    className="size-2 animate-pulse rounded-full bg-ink-faint"
                />
            </div>
        )
    }

    return (
        <Chat
            store={store}
            historyClient={historyClient}
            uiConfig={uiConfig}
            activePlugins={activePlugins}
            pluginRenderers={pluginRenderers}
            url={url}
            apiUrl={baseUrl}
            authHeaders={headers}
            authGate={authGate}
            variant={variant}
            title={title}
            subtitle={subtitle}
            showHeader={showHeader}
            onClose={onClose}
            className={className}
            onNewConversation={newConversation}
            onOpenConversation={selectConversation}
            onReloadConversation={reloadConversation}
            showHistory={showHistory}
            onToggleHistory={toggleHistory}
            theme={theme}
            onCycleTheme={
                (themeSwitcher ?? variant === 'full') && themes.length > 1
                    ? cycleTheme
                    : undefined
            }
            feedbackContribution={feedbackContribution}
            onFeedbackContribution={setFeedbackContribution}
            openedConversation={openedConversation}
            readOnly={readOnly}
            sharedWithMe={sharedWithMe}
            // Two conditions, and both are the server's. Sharing needs real per-user auth (it's
            // 503'd under the dev escape hatch), and it needs the `rb2-shares` extension to be
            // installed at all — without it every share route 404s, so offering the affordance
            // would hand the user a button that cannot work. Key presence in `features` is how a
            // surface learns an extension is on (ADR 0059).
            sharingEnabled={(!!token || uiConfig.authEnabled) && 'shares' in uiConfig.features}
            shareNotice={shareNotice}
            onDismissShareNotice={() => setShareNotice(null)}
            authExpired={authExpired}
            onAuthErrorSignal={handleAuthError}
        />
    )
}

function Chat({
    store,
    historyClient,
    uiConfig,
    activePlugins,
    pluginRenderers,
    url,
    apiUrl,
    authHeaders,
    authGate,
    variant,
    title,
    subtitle,
    showHeader,
    onClose,
    className,
    onNewConversation,
    onOpenConversation,
    onReloadConversation,
    showHistory,
    onToggleHistory,
    theme,
    onCycleTheme,
    feedbackContribution,
    onFeedbackContribution,
    openedConversation,
    readOnly,
    sharedWithMe,
    sharingEnabled,
    shareNotice,
    onDismissShareNotice,
    authExpired,
    onAuthErrorSignal,
}: {
    store: ChatStore
    historyClient: HistoryClient
    uiConfig: UiConfig
    /** The plugins in force (server-enabled + host); their `Ui` components are mounted below. */
    activePlugins: ChatPlugin[]
    /** Renderers the active plugins bring (see plugins.ts); merged into the AguiProvider. */
    pluginRenderers?: AguiRenderers
    url: string
    /** Origin `SignInGate`/sign-out call `/api/auth/*` against. */
    apiUrl: string
    /** Auth headers (bearer token in embedded mode) for server asset fetches. */
    authHeaders?: Record<string, string>
    /** Whether the full variant is gated behind a cookie login (Google, local password, or both). */
    authGate: boolean
    variant: ChatWidgetVariant
    title?: string
    subtitle?: string
    showHeader: boolean
    onClose?: () => void
    className: string
    onNewConversation: () => void
    // Promise-returning so the embedded HistoryPanel can close only after the load succeeds.
    onOpenConversation: (conversationId: string) => Promise<void> | void
    /** Re-read the open conversation from the server after a transport error; resolves whether it
     *  landed, so the prompt can stay up when the reload itself failed. */
    onReloadConversation: (conversationId: string) => Promise<boolean>
    showHistory: boolean
    onToggleHistory?: () => void
    theme: string
    onCycleTheme?: () => void
    /** The plugin-contributed per-message feedback seam; undefined → no thumbs render. */
    feedbackContribution?: FeedbackContribution
    onFeedbackContribution: (
        contribution: FeedbackContribution | undefined
    ) => void
    openedConversation: OpenedConversation | null
    /** The open conversation may be read but not continued — no composer, no tool confirmations. */
    readOnly: boolean
    /** The open conversation belongs to someone else. Independent of `readOnly`: a write grantee can
     *  reply (`readOnly: false`) yet must not rename, delete or rate it. */
    sharedWithMe: boolean
    /** Whether to offer the per-conversation share action (real auth only). */
    sharingEnabled: boolean
    /** A message to show when a share link couldn't be opened; null when there's nothing to say. */
    shareNotice: string | null
    onDismissShareNotice: () => void
    authExpired: boolean
    /** Route a plugin-detected 401 into the widget's auth-expiry banner + host signal. */
    onAuthErrorSignal: () => void
}) {
    const items = useChatSelector(store, (s) => s.conversation.items)
    const status = useChatSelector(store, (s) => s.conversation.status)
    const threadId = useChatSelector(store, (s) => s.conversation.threadId)
    const followups = useChatSelector(store, (s) => s.conversation.followups)
    const usage = useChatSelector(store, (s) => s.conversation.usage)
    const connection = useChatSelector(store, (s) => s.connection)

    const streaming = connection === 'streaming'
    const compact = variant === 'embedded'
    // Gates the rail's mount, not just its visibility: a rail hidden with `display: none` still
    // mounts the plugin sections inside it, and a mounted connections panel fetches
    // `/api/connections` — an authenticated round-trip for a column a phone will never show.
    const wideEnoughForRail = useMediaQuery(RAIL_MIN_WIDTH)

    // Watched here rather than inside the banner: the compact variant swaps the whole timeline out
    // for the history panel, and a divergence must not be forgotten just because the user glanced
    // at their conversation list.
    const { notice, dismiss: dismissNotice } = useTurnNotice(store, threadId)

    // A refused message waiting to go back to the composer, and the writer's request to take it.
    // The nonce is the whole handshake: the notice cannot reach into the composer's state, so
    // "Restore it" bumps a counter the composer watches (ADR 0056).
    const refusedDraft = useChatSelector(store, (s) => s.refusedDraft)
    const [restoreNonce, setRestoreNonce] = useState(0)

    // The conversation whose share modal is open (its id + title for the heading), if any.
    const [sharing, setSharing] = useState<{ id: string; title: string | null } | null>(null)
    const onShare = sharingEnabled
        ? (id: string, title: string | null) => setSharing({ id, title })
        : undefined

    // Slot targets for plugin shell UI. State (not refs), so plugins re-render with the element
    // once it mounts — a portal into a null target renders nothing.
    const [headerSlot, setHeaderSlot] = useState<HTMLElement | null>(null)
    const [sidebarSlot, setSidebarSlot] = useState<HTMLElement | null>(null)

    // The context every active plugin's Ui gets (minus its per-plugin featureConfig, which
    // PluginUiHost slices off uiConfig.features).
    const pluginCtx = useMemo<Omit<ChatPluginUiContext, 'featureConfig'>>(
        () => ({
            apiUrl,
            authHeaders,
            variant,
            store,
            uiConfig,
            readOnly,
            sharedWithMe,
            openedConversation,
            slots: { headerActions: headerSlot, sidebar: sidebarSlot },
            setFeedback: onFeedbackContribution,
            onAuthError: onAuthErrorSignal,
        }),
        [
            apiUrl,
            authHeaders,
            variant,
            store,
            uiConfig,
            readOnly,
            sharedWithMe,
            openedConversation,
            headerSlot,
            sidebarSlot,
            onFeedbackContribution,
            onAuthErrorSignal,
        ]
    )

    // Stable identity, or `memo(Row)` is defeated for EVERY row on every render — which would throw
    // away the whole reason ratings are indexed per-row rather than handed down as one map.
    const respondToConfirmation = useCallback(
        (id: string, confirmed: boolean) =>
            store.respondToConfirmation(id, confirmed),
        [store]
    )

    // Bumped after sign-out to force SignInGate to remount (via `key`) and re-check `/api/auth/user`.
    const [authNonce, setAuthNonce] = useState(0)
    const handleSignOut = useCallback(async () => {
        const signOutUrl = await signOut(apiUrl)
        if (signOutUrl) {
            // A full navigation, not a fetch: ending a session at the issuer means the browser
            // presenting its cookie to the issuer, which is what a redirect does and what a
            // cross-origin fetch cannot. The issuer sends it back to `BASE_URL` afterwards, so the
            // gate remounts on the way in rather than here.
            window.location.assign(signOutUrl)
            return
        }
        setAuthNonce((n) => n + 1)
    }, [apiUrl])

    // The widget scrolls its own container so it can live inside any box.
    const scrollRef = useRef<HTMLDivElement>(null)

    // Follow the stream unless the reader scrolled up to inspect something;
    // while detached, count the blocks that arrive below the fold.
    const [follow, setFollow] = useState(true)
    const followRef = useRef(true)
    const itemCountRef = useRef(items.length)
    const detachedAtCount = useRef(0)

    const forceFollow = useCallback((behavior: ScrollBehavior = 'auto') => {
        followRef.current = true
        setFollow(true)
        scrollRef.current?.scrollTo({
            top: scrollRef.current.scrollHeight,
            behavior,
        })
    }, [])

    useEffect(() => {
        const el = scrollRef.current
        if (!el) return
        const onScroll = () => {
            const nearBottom =
                el.scrollHeight - el.scrollTop - el.clientHeight < 160
            if (nearBottom === followRef.current) return
            followRef.current = nearBottom
            if (!nearBottom) detachedAtCount.current = itemCountRef.current
            setFollow(nearBottom)
        }
        el.addEventListener('scroll', onScroll, { passive: true })
        return () => el.removeEventListener('scroll', onScroll)
    }, [])

    useEffect(() => {
        itemCountRef.current = items.length
        if (followRef.current) {
            scrollRef.current?.scrollTo({
                top: scrollRef.current.scrollHeight,
            })
        }
    }, [items])

    // Switching conversations always lands at the latest message.
    useEffect(() => forceFollow(), [store, forceFollow])

    const newBlocks = follow
        ? 0
        : Math.max(0, items.length - detachedAtCount.current)

    const sendMessage = (text: string, attachments?: UserAttachment[]) => {
        store.sendMessage(text, attachments)
        forceFollow()
    }

    // Theming is scoped to this subtree: `data-agui-theme` picks the token
    // set, a `dark` class picks its dark half — same contract as <html>.
    const themeBase = theme.replace(/-dark$/, '')
    const dark = theme.endsWith('-dark')

    const column = compact ? 'w-full px-4' : 'mx-auto w-full max-w-3xl px-4 sm:px-6'

    // Deleting the open conversation resets to a fresh chat — its server-side record is
    // gone, so the store must not linger. Shared by the full aside and the compact panel.
    const handleDeleted = (id: string) => {
        if (id === threadId) onNewConversation()
    }

    const content = (
        <>
            {/* One bar, not two columns: conversations fill it and plugin sections (the
                connections panel) pin to its foot, so a single toggle governs the whole thing.
                Visibility is CSS, not a `hidden` utility — `.agui-rail` sets `display` from
                unlayered CSS, which outranks Tailwind's layered utilities. */}
            {showHistory && !compact && wideEnoughForRail && (
                <aside className="agui-rail" aria-label="Sidebar">
                    <div className="agui-rail-main">
                        <ConversationSidebar
                            client={historyClient}
                            activeId={threadId}
                            refreshKey={`${threadId ?? ''}:${streaming}`}
                            onSelect={onOpenConversation}
                            onNew={onNewConversation}
                            onDeleted={handleDeleted}
                            onRenamed={noopOnRenamed}
                            onShare={onShare}
                        />
                    </div>
                    {/* Plugins portal a bare section in. Stays collapsed (`:empty`) until one
                        does, so an app with no sidebar plugins shows no stray divider. */}
                    <div ref={setSidebarSlot} className="agui-rail-foot" />
                </aside>
            )}

            <div className="flex h-full min-w-0 flex-1 flex-col">
                {showHeader && (
                    <Header
                        title={title}
                        subtitle={subtitle}
                        compact={compact}
                        threadId={threadId}
                        status={status}
                        streaming={streaming}
                        onNewConversation={() => {
                            onNewConversation()
                            // The compact panel replaces the conversation area — starting a new
                            // chat from the header must land you in it, not leave the list up.
                            if (compact && showHistory) onToggleHistory?.()
                        }}
                        historyOpen={showHistory}
                        // Offered only where it does something: the compact variant swaps the
                        // whole timeline for its history panel at any width, the full variant
                        // needs room for the rail beside the conversation.
                        onToggleHistory={
                            compact || wideEnoughForRail ? onToggleHistory : undefined
                        }
                        theme={theme}
                        onCycleTheme={onCycleTheme}
                        onClose={onClose}
                        onSignOut={authGate ? handleSignOut : undefined}
                        actionsSlotRef={setHeaderSlot}
                    />
                )}

                {compact && showHistory ? (
                    <HistoryPanel
                        client={historyClient}
                        activeId={threadId}
                        refreshKey={`${threadId ?? ''}:${streaming}`}
                        onOpen={onOpenConversation}
                        onNew={onNewConversation}
                        onDeleted={handleDeleted}
                        onRenamed={noopOnRenamed}
                        onShare={onShare}
                        onDone={() => onToggleHistory?.()}
                    />
                ) : (
                    <>
                <div className="relative min-h-0 flex-1">
                    <div
                        ref={scrollRef}
                        className="h-full overflow-y-auto overscroll-contain"
                    >
                        <main
                            className={`flex min-h-full flex-col ${column} ${
                                compact ? 'pt-4 pb-4' : 'pt-8 pb-6'
                            }`}
                        >
                            {items.length === 0 ? (
                                <EmptyState
                                    welcome={uiConfig.welcome}
                                    starters={uiConfig.conversationStarters}
                                    compact={compact}
                                    onPick={sendMessage}
                                />
                            ) : (
                                <AguiProvider
                                    renderers={pluginRenderers}
                                    assetBaseUrl={apiUrl}
                                    assetHeaders={authHeaders}
                                >
                                    <ConversationView
                                        items={items}
                                        onRespondToConfirmation={
                                            // A read-only (shared) conversation must not offer live
                                            // tool-confirmation buttons — clicking would POST /agui
                                            // against the owner's conversation (refused server-side).
                                            // Absent callback => ConfirmationBlock renders disabled.
                                            readOnly
                                                ? undefined
                                                : respondToConfirmation
                                        }
                                        // Contributed by the feedback plugin, which owns the gating
                                        // (owner-only, feature config) — absent seam, no thumbs.
                                        feedback={feedbackContribution?.api}
                                        ratings={feedbackContribution?.ratings}
                                        pendingRatings={
                                            feedbackContribution?.pendingRatings
                                        }
                                    />
                                </AguiProvider>
                            )}
                        </main>
                    </div>

                    {!follow && (
                        <div className="absolute inset-x-0 bottom-3 flex justify-center">
                            <button
                                type="button"
                                onClick={() => forceFollow('smooth')}
                                className="agui-button"
                                data-variant="bordered"
                                data-size="sm"
                                data-floating
                            >
                                <Icon name="arrow-down" />
                                Scroll to bottom
                                {newBlocks > 0 &&
                                    ` · ${newBlocks} new block${newBlocks === 1 ? '' : 's'}`}
                            </button>
                        </div>
                    )}
                </div>

                <footer className="shrink-0 bg-paper pb-3">
                    <div className={`space-y-2.5 ${column}`}>
                        {/* Sits with the error it follows (the timeline's last item) rather than in
                            a page-level toast: the divergence belongs to THIS conversation, and the
                            action that fixes it reloads THIS conversation. */}
                        <TurnNotice
                            notice={notice}
                            onReload={onReloadConversation}
                            onRestore={() => setRestoreNonce((n) => n + 1)}
                            onDismiss={dismissNotice}
                            suppressed={authExpired}
                        />
                        {readOnly ? (
                            // Shared for viewing only: no composer at all. Sending would target
                            // someone else's conversation and be refused server-side.
                            <p
                                role="note"
                                className="rounded-md border border-line bg-surface px-3 py-2 text-center text-xs text-ink-muted"
                            >
                                Shared with you · read-only
                            </p>
                        ) : (
                            <>
                                {sharedWithMe && (
                                    // Replying in someone else's conversation is not the usual case,
                                    // and the composer alone looks identical to your own thread —
                                    // say so, so nobody types into a shared transcript unaware.
                                    <p
                                        role="note"
                                        className="text-center text-xs text-ink-faint"
                                    >
                                        Shared with you · your replies are visible to everyone with
                                        access
                                    </p>
                                )}
                                {!streaming && followups.length > 0 && (
                                    <FollowupChips
                                        suggestions={followups}
                                        onPick={sendMessage}
                                    />
                                )}
                                <Composer
                                    streaming={streaming}
                                    onSend={sendMessage}
                                    onStop={() => store.stop()}
                                    allowUploads={uiConfig.supportsUpload}
                                    draft={refusedDraft}
                                    restoreNonce={restoreNonce}
                                    onDraftRestored={() =>
                                        store.markRefusedDraftTaken()
                                    }
                                />
                            </>
                        )}
                        <div className="flex items-center justify-between">
                            <UsageLine usage={usage} />
                            {!compact && (
                                <p className="font-mono text-[11px] text-ink-faint">
                                    POST {url}
                                </p>
                            )}
                        </div>
                    </div>
                </footer>
                    </>
                )}
            </div>
        </>
    )

    return (
        <div
            data-agui-theme={themeBase === 'default' ? undefined : themeBase}
            className={`relative flex overflow-hidden bg-paper font-sans text-[15px] text-ink antialiased ${
                variant === 'full' ? 'h-dvh' : 'h-full'
            } ${dark ? 'dark' : ''} ${className}`}
        >
            {authGate ? (
                <SignInGate
                    key={authNonce}
                    apiUrl={apiUrl}
                    authTypes={uiConfig.authTypes}
                    authProviders={uiConfig.authProviders}
                >
                    {content}
                </SignInGate>
            ) : (
                content
            )}
            {/* Active plugins' shell UI, mounted outside the auth gate (their placed UI portals
                into slots that only exist once the gate opens; overlays they render directly are
                scoped to the widget root, not the page). */}
            {activePlugins.map((plugin) =>
                plugin.Ui ? (
                    <PluginUiHost
                        key={plugin.name}
                        plugin={plugin}
                        ctx={pluginCtx}
                    />
                ) : null
            )}
            {sharing && (
                <ShareModal
                    client={historyClient}
                    conversationId={sharing.id}
                    conversationTitle={sharing.title}
                    onClose={() => setSharing(null)}
                />
            )}
            {shareNotice && (
                <div className="absolute inset-x-0 top-0 z-30 flex justify-center p-3">
                    <div
                        role="alert"
                        className="flex items-center gap-3 rounded-md border border-line bg-paper px-3 py-2 text-xs text-ink shadow-lg"
                    >
                        <span>{shareNotice}</span>
                        <button
                            type="button"
                            onClick={onDismissShareNotice}
                            aria-label="Dismiss"
                            className="text-ink-muted hover:text-ink"
                        >
                            ✕
                        </button>
                    </div>
                </div>
            )}
            {authExpired && (
                // Persistent (not dismissible): the token is rejected, so the widget can't recover on
                // its own — the host must re-mint + re-mount (see ChatWidgetProps.onAuthError).
                <div className="absolute inset-x-0 top-0 z-40 flex justify-center p-3">
                    <div
                        role="alert"
                        className="rounded-md border border-line bg-paper px-3 py-2 text-xs text-ink shadow-lg"
                    >
                        Your session has expired. Refresh the page to continue.
                    </div>
                </div>
            )}
        </div>
    )
}
