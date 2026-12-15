import { ChatPluginContext, usePluginContextFor } from './pluginContext'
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
 * (the connections panel) pin beneath, so one toggle in the rail's brand block
 * collapses the whole thing to an icon strip. Plugins portal a plain element into `slots.sidebar`; the rail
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
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import {
    type ChatStore,
    type DocumentSourceItem,
    EMPTY_UI_CONFIG,
    type HistoryClient,
    fetchUiConfig,
    signOut,
    type UiConfig,
} from '@ragbits/agui'
import {
    AguiProvider,
    ContextGauge,
    ConversationSidebar,
    ConversationView,
    FollowupChips,
    Icon,
    Presence,
    prefersReducedMotion,
    REVEAL_EVENT,
    UsageLine,
    useChatSelector,
    useMediaQuery,
    type AguiRenderers,
    type MessageActionItem,
    type RespondToConfirmation,
} from '@ragbits/agui-react'
import { ShareModal } from './components/ShareModal'
import { DocumentSourcePanel, type DocumentSourceRenderer } from './components/DocumentSourcePanel'
import { SubagentPanel } from './components/SubagentPanel'
import { SubagentTray } from './components/SubagentTray'
import {
    activeChatPlugins,
    mergeMessageActions,
    mergeSlashCommands,
    renderersOf,
    SHARE_CONVERSATION_REQUEST,
    type ChatPlugin,
    type FeedbackContribution,
    type NewConversationOptions,
    type OpenedConversation,
    type OpenConversationOptions,
    type SelectionContribution,
    type ShareConversationRequest,
    type SharedPluginContext,
    type SlashCommand,
} from './plugins'
import { ShellSurfaces } from './extension/surfaces'
import { PREFERS_DARK, linkThemeStylesheets, resolveTheme } from './theme'
import type { UserAttachment } from '@ragbits/agui'
import { ConversationRouteBinding } from './components/ConversationRouteBinding'
import { Composer, type UploadLimits } from './components/Composer'
import { EmptyState } from './components/EmptyState'
import { Header } from './components/Header'
import { useInert } from './components/useInert'
import { WorkspacePlaceholders } from './components/Placeholders'
import { ToastProvider } from './components/Toast'
import { ScopesLoader, ScopesProvider, type Scopes } from './scopes'
import { featureEnabled } from './extension/features'
import { HistoryPanel } from './components/HistoryPanel'
import { TurnNotice, useTurnNotice } from './components/TurnNotice'
import { SignInGate } from './components/SignInGate'
import { AccountRow, DesktopInstallSurface } from './components/AccountRow'
import { desktopDownloadUrl, readerPlatform } from './desktopDownload'
import { useConversationController } from './useConversationController'
import { useConversationRefresh } from './useConversationRefresh'
import { RAIL_MAX_PX, RAIL_MIN_PX, useRailWidth } from './useRailWidth'
import { safeStorage } from './safeStorage'
import { ANONYMOUS_TRANSCRIPT_USER } from './localTranscripts'

export type ChatWidgetVariant = 'full' | 'embedded'

export interface ChatWidgetProps {
    /** Load and display a cited document in the right-hand panel when its source is clicked. */
    renderDocumentSource?: DocumentSourceRenderer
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
     * the token resolves to a conversation and the read is what grants access — so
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
    /** Host route request: an ID opens authorized history; null selects a new conversation.
     *  Changes navigate once. Omit to leave navigation entirely to the widget. Initial null
     *  preserves an incoming share link. The host owns path parsing and browser history. */
    conversationId?: string | null
    /** Reports successful selection, a new chat, or the first server-assigned thread ID.
     *  Failed loads retain the existing conversation and do not rewrite the host route. */
    onConversationChange?: (id: string | null) => void
    /** The host's address of a conversation, for a plugin to hand out (a share dialog's "Copy
     *  link"). Omit where conversations have no address of their own. */
    conversationHref?: (id: string) => string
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
    /** Optional host bootstrap, awaited before plugin resolution and event replay. */
    preparePlugins?: (config: UiConfig, baseUrl: string) => Promise<void>
    /** Client metadata for each send/resume. Changing the callback preserves the conversation. */
    /** Show protocol details in the footer; product hosts can turn these off. */
    showProtocol?: boolean
    /**
     * Overrides the server's published attachment caps (`/api/config` `ui.upload_limits`), which
     * the composer uses when this is omitted; `null` offers no uploads. Uploads also need the
     * server's `supports_upload`.
     */
    uploadLimits?: UploadLimits | null
    /** Product mark for the sidebar rail's brand block (a square image URL). Omitted, the
     *  server's (`WebChannel.set_logo`, `/api/config` `ui.logo_url`) is shown. */
    logoUrl?: string
    getForwardedProps?: (run: { resume: boolean }) => Record<string, unknown>
    /**
     * Keep the turns this browser streams, as they streamed, in its IndexedDB, and show them in
     * place of the server's stored copy when a conversation is opened here again — for
     * an application whose persistence policy rewrites what it saves (redaction, say), so the
     * writer keeps seeing their own answers in full on this browser while every other device sees
     * the saved record. Nothing kept is ever sent to the server.
     *
     * Titles too: the title a conversation started here got (its first run's summary, else its
     * first message, as the server titles it), or the name the writer types in a rename here,
     * is kept, and the sidebar, history panel and share modal show it in place of the server's
     * stored title. The server's list still decides which conversations exist; one this browser
     * kept no title for shows the server's, and a rename made on another device shows here only
     * while this browser keeps no title of its own for that conversation.
     *
     * Kept per user: the sign-in gate's verified user (full variant), or one anonymous user when
     * the server has sign-in off. A change of account or a sign-out deletes the previous user's
     * copy; conversations unused for 30 days, past the 200 most recent or past ~50 MB are dropped;
     * deleting a conversation deletes its copy. Kept per server too: widgets on one page talking to
     * different servers keep separate copies. An embedded widget authenticated with `token` keeps
     * none, and neither does an embedded widget on the server's sign-in cookie with sign-in on: it
     * has no sign-in gate, so nothing names a user to keep them for. Any storage failure leaves
     * the server replay alone. Off by default.
     */
    localTranscripts?: boolean
}

/** How long an open at one message waits for that message to render before giving up. */
const REVEAL_WINDOW_MS = 8000
/** How long the revealed message stays marked. */
const REVEAL_MARK_MS = 2000
const SIDEBAR_PREF_KEY = 'agui.sidebar'
const THEME_PREF_KEY = 'agui.theme'

/** Where the rail stops fitting beside the conversation. The single definition of the breakpoint:
 *  the widget gates the rail's *mount* on it rather than letting CSS hide a mounted column, so a
 *  narrow viewport does no work for a panel it will never show. */
const RAIL_MIN_WIDTH = '(min-width: 1024px)'

/** Where the header has room for a centred control between the title and the action cluster
 *  (the search plugin's trigger). Below it the `headerCenter` slot is not mounted, so a plugin
 *  falls back to its workspace entry — the rail foot or the overflow menu. */
const HEADER_CENTER_MIN_WIDTH = '(min-width: 640px)'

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
const FALLBACK_THEMES = ['deepsense', 'deepsense-dark', 'deepsense-system', 'default']

/** Mounts one active plugin's shell UI with its own slice of the context (its feature config).
 *  A component (not a map body) so the `Ui` subtree gets a stable identity per plugin name. */
function PluginUiHost({
    plugin,
    ctx,
}: {
    plugin: ChatPlugin
    ctx: SharedPluginContext
}) {
    const pluginCtx = usePluginContextFor(ctx, plugin.name)
    const Ui = plugin.Ui
    if (!Ui || !pluginCtx) return null
    return <Ui ctx={pluginCtx} />
}

export function ChatWidget(props: ChatWidgetProps) {
    // A credential may identify another principal. Never reuse its predecessor's conversation,
    // permissions, web-surface state or pending requests, even for an in-place host token change.
    return (
        <ChatWidgetSession
            key={JSON.stringify([props.url, props.apiUrl, props.token, props.variant ?? 'full'])}
            {...props}
        />
    )
}

function ChatWidgetSession({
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
    conversationId,
    onConversationChange,
    conversationHref,
    onClose,
    className = '',
    onAuthError,
    plugins: hostPlugins = NO_PLUGINS,
    preparePlugins,
    getForwardedProps,
    uploadLimits,
    showProtocol = true,
    logoUrl,
    localTranscripts = false,
    renderDocumentSource,
}: ChatWidgetProps) {
    // The history API lives on the same origin as the run endpoint.
    const baseUrl = apiUrl ?? url.replace(/\/agui\/?$/, '')

    const owner = useConversationController({
        url, baseUrl, token, variant, hostPlugins, onAuthError, getForwardedProps, localTranscripts,
    })
    const controller = owner?.controller
    // Whose turns this browser keeps: the gate's verified user, reported straight into
    // the controller rather than through an effect, so the open that follows admission already
    // reads the right user's copy. Remembered for a controller that is replaced afterwards.
    // Re-applied in a layout effect: those all run before any passive one, so it lands before the
    // route binding's `open` below, whose passive effect would otherwise run first (child before
    // parent) and read nobody's copy.
    const transcriptUser = useRef<string | null | undefined>(undefined)
    const reportIdentity = useCallback(
        (user: string | null) => {
            transcriptUser.current = user
            controller?.setTranscriptUser(user)
        },
        [controller]
    )
    useLayoutEffect(() => {
        if (controller && transcriptUser.current !== undefined) controller.setTranscriptUser(transcriptUser.current)
    }, [controller])
    const [uiConfig, setUiConfig] = useState<UiConfig>(EMPTY_UI_CONFIG)
    // A theme the reader picked outlives the reload that follows it. Persisted only by the full
    // variant and only when the host has not forced one, for the reason the sidebar preference
    // below gives: an embedded popup writing a shared key would repaint the standalone app.
    const remembersTheme = variant === 'full' && !forcedTheme
    // Until /api/config lands its `defaultTheme`, render the remembered pick, else the product look
    // rather than the console one — otherwise every load flashes a different palette for a frame.
    const [theme, setTheme] = useState(
        () =>
            forcedTheme ??
            (remembersTheme ? safeStorage.get(THEME_PREF_KEY) : null) ??
            'deepsense'
    )
    // Whether the theme on screen is the reader's choice rather than a default. Starts true when a
    // stored pick was restored above, which is what stops the server's `defaultTheme` — arriving a
    // moment later — from overwriting it. A ref, not state: the config effect reads it after an
    // await, where a value captured at render time would be the one from before the click.
    const picked = useRef(remembersTheme && safeStorage.get(THEME_PREF_KEY) !== null)
    const themeRef = useRef(theme)

    /** Switch themes. `remember` marks it as the reader's own pick, which is what gets stored. */
    const applyTheme = useCallback(
        (next: string, remember: boolean) => {
            themeRef.current = next
            setTheme(next)
            picked.current = remember
            if (!remembersTheme) return
            if (remember) safeStorage.set(THEME_PREF_KEY, next)
            else safeStorage.remove(THEME_PREF_KEY)
        },
        [remembersTheme]
    )
    // Until /api/config resolves, we don't yet know whether the full variant should be
    // auth-gated — hold a loading state rather than risk flashing the unauthenticated chat chrome.
    const [pluginError, setPluginError] = useState(false)
    const [configReady, setConfigReady] = useState(false)

    const themes = uiConfig.themes.length ? uiConfig.themes : FALLBACK_THEMES
    const cycleTheme = () => {
        const index = themes.indexOf(theme)
        const next = themes[(index + 1) % themes.length]
        // The full app cross-fades into the new theme where the browser can (View Transitions)
        // rather than every surface snapping at once. Only the full app: a transition snapshots the
        // whole document, so an embedded widget would fade its host's page too.
        const startViewTransition = (
            document as Document & { startViewTransition?: (update: () => void) => unknown }
        ).startViewTransition
        if (variant === 'full' && startViewTransition && !prefersReducedMotion())
            startViewTransition.call(document, () => flushSync(() => applyTheme(next, true)))
        else applyTheme(next, true)
    }

    // The server decides the UI shell: welcome copy, starters, themes, enabled plugins.
    useEffect(() => {
        if (!controller) return
        let cancelled = false
        let retryTimer: ReturnType<typeof setTimeout> | undefined

        const load = () => {
            fetchUiConfig(baseUrl)
                .then(async (config) => {
                    if (cancelled) return
                    if (preparePlugins) {
                        try {
                            await preparePlugins(config, baseUrl)
                        } catch (error) {
                            if (!cancelled) {
                                console.error('[ragbits] Plugin bootstrap failed', error)
                                setPluginError(true)
                            }
                            return
                        }
                        if (cancelled) return
                        setPluginError(false)
                    }
                    // Install the fold before newly enabled plugin UIs can start a turn.
                    controller.setPlugins(activeChatPlugins(config.plugins, hostPlugins))
                    setUiConfig(config)
                    setConfigReady(true)
                    if (!forcedTheme) {
                        // The server's default applies to a reader who has not chosen — and to one
                        // whose stored choice this deployment no longer offers, which would
                        // otherwise leave them on a theme whose stylesheet is gone. Forgetting it
                        // is part of that: a dead preference must not outlive the answer.
                        const offered = config.themes.length
                            ? config.themes
                            : FALLBACK_THEMES
                        const stale =
                            picked.current && !offered.includes(themeRef.current)
                        if ((!picked.current || stale) && config.defaultTheme) {
                            applyTheme(config.defaultTheme, false)
                        } else if (stale) {
                            applyTheme(offered[0], false)
                        }
                    }
                })
                .catch((error: unknown) => {
                    // Network/parse failure — whether auth is enabled is genuinely unknown here,
                    // so retry rather than falling back to a config that would fail the
                    // sign-in gate open (see fetchUiConfig's docstring). Warn on every attempt:
                    // a CORS-rejected origin looks exactly like this (the server even logs 200s,
                    // the page sees nothing), and a silent retry loop cost a debugging session
                    // once.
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
    }, [baseUrl, forcedTheme, controller, hostPlugins, applyTheme, preparePlugins])

    // The conversations panel is opt-in. Only the full variant persists the preference —
    // it belongs to the standalone app's sidebar; an embedded popup toggling a shared key
    // would pop the full app's sidebar open on its next mount.
    //
    // ...and only at a width where that preference means what it says. Below the breakpoint the
    // history is a panel that *replaces* the conversation rather than a column beside it, so honouring
    // a stored "sidebar open" there would open a narrow window onto the conversation list instead of
    // the conversation. Read here rather than in `Chat` so the seed can see it; `Chat` takes it as a
    // prop, keeping one call and one definition of the breakpoint.
    const wideEnoughForRail = useMediaQuery(RAIL_MIN_WIDTH)
    const [showHistory, setShowHistory] = useState(
        () =>
            variant === 'full' &&
            wideEnoughForRail &&
            safeStorage.get(SIDEBAR_PREF_KEY) === '1'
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

    useEffect(() => {
        controller?.setPlugins(activePlugins)
    }, [controller, activePlugins])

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
    // The composer's slash menu, filled by plugins (rb2-skills, an app's own commands) through
    // `ctx.setSlashCommands`. Each plugin holds its own share, keyed by its name, and the
    // menu offers them merged; the widget renders the contributions and owns none.
    const [slashContributions, setSlashContributions] = useState<
        Readonly<Record<string, readonly SlashCommand[]>>
    >({})
    const contributeSlashCommands = useCallback(
        (plugin: string, commands: readonly SlashCommand[] | undefined) =>
            setSlashContributions((previous) => {
                if (commands !== undefined) return { ...previous, [plugin]: commands }
                if (!(plugin in previous)) return previous
                const { [plugin]: _withdrawn, ...rest } = previous
                return rest
            }),
        []
    )
    // A plugin that leaves the active list loses its share even if it never withdrew it.
    const previousPlugins = useRef(activePlugins)
    useEffect(() => {
        const active = new Set(activePlugins.map((plugin) => plugin.name))
        const left = previousPlugins.current
            .map((plugin) => plugin.name)
            .filter((name) => !active.has(name))
        previousPlugins.current = activePlugins
        for (const name of left) contributeSlashCommands(name, undefined)
    }, [activePlugins, contributeSlashCommands])
    const slashCommands = useMemo(
        () => mergeSlashCommands(activePlugins.map((plugin) => plugin.name), slashContributions),
        [activePlugins, slashContributions]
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
        if (variant !== 'full' || !configReady || !controller || shareOpenedRef.current) return
        const params = new URLSearchParams(window.location.search)
        const urlToken = params.get('share')
        if (!urlToken) return
        shareOpenedRef.current = true
        const strip = () => {
            params.delete('share')
            const qs = params.toString()
            window.history.replaceState(
                window.history.state,
                '',
                `${window.location.pathname}${qs ? `?${qs}` : ''}${window.location.hash}`
            )
        }
        void controller.openShare(urlToken).then((result) => {
            if (result === 'unauthenticated') {
                shareOpenedRef.current = false
            } else if (result !== 'superseded') {
                strip()
            }
        })
    }, [variant, configReady, controller])

    // Host-driven trigger: the embedded widget opens only what its host explicitly hands it (see
    // ChatWidgetProps.shareToken). Keyed on the token *value*, not on mount, so a host that swaps in
    // a new share link opens it while ordinary re-renders don't re-fetch the same one. Waits for
    // `configReady` like the full app does: opening a conversation before the server's plugin list
    // arrives would pin the store to the default plugins (the config effect only swaps an empty one).
    const openedShareTokenRef = useRef<string | null>(null)
    useEffect(() => {
        if (variant === 'full' || !configReady || !shareToken || !controller) return
        if (openedShareTokenRef.current === shareToken) return
        openedShareTokenRef.current = shareToken
        void controller.openShare(shareToken)
    }, [variant, configReady, shareToken, controller])

    // The embedded-widget case authenticates via `token` (host-owned auth) and is never gated
    // here; the full variant is gated only once the server confirms it can sign someone in. Which
    // providers it offers is `uiConfig.authProviders`, read by the gate itself — a button per
    // redirect provider, a username/password form, or both.
    const authGate = variant === 'full' && uiConfig.authEnabled && !token
    // With sign-in off there is one user, and nothing for the gate to report; with a host token the
    // widget never learns who it is, so it keeps nothing — nor does an embedded widget on
    // cookie sign-in, which has no gate to report the user. A layout effect, for the reason above.
    const anonymous = configReady && !token && !uiConfig.authEnabled
    useLayoutEffect(() => {
        if (anonymous) reportIdentity(ANONYMOUS_TRANSCRIPT_USER)
    }, [anonymous, reportIdentity])

    if (pluginError) {
        return (
            <div role="alert">
                Could not load a chat extension. <button onClick={() => location.reload()}>Reload</button>
            </div>
        )
    }

    if (!owner || !controller || (variant === 'full' && !token && !configReady)) {
        return (
            <div className={`flex items-center justify-center bg-paper ${variant === 'full' ? 'h-dvh' : 'h-full'}`}>
                <span
                    aria-hidden
                    className="size-2 animate-pulse rounded-full bg-ink-faint"
                />
            </div>
        )
    }

    const { state, historyClient, headers } = owner
    const { store, openedConversation, readOnly, sharedWithMe, shareNotice, authExpired, liveConversationIds } = state

    return (
        <Chat
            store={store}
            historyClient={historyClient}
            showProtocol={showProtocol}
            uploadLimits={uploadLimits}
            logoUrl={logoUrl ?? uiConfig.logoUrl ?? undefined}
            uiConfig={uiConfig}
            activePlugins={activePlugins}
            pluginRenderers={pluginRenderers}
            renderDocumentSource={renderDocumentSource}
            url={url}
            apiUrl={baseUrl}
            authHeaders={headers}
            authGate={authGate}
            variant={variant}
            title={title}
            subtitle={subtitle}
            serverTitle={uiConfig.title}
            showHeader={showHeader}
            onClose={onClose}
            className={className}
            onNewConversation={controller.newConversation}
            onResetSession={controller.resetSession}
            onIdentity={reportIdentity}
            onForgetConversation={controller.forgetTranscript}
            onOpenConversation={controller.open}
            conversationId={conversationId}
            onConversationChange={onConversationChange}
            conversationHref={conversationHref}
            onReloadConversation={controller.reload}
            onRefreshConversation={controller.refresh}
            showHistory={showHistory}
            onToggleHistory={toggleHistory}
            wideEnoughForRail={wideEnoughForRail}
            theme={theme}
            onCycleTheme={
                (themeSwitcher ?? variant === 'full') && themes.length > 1
                    ? cycleTheme
                    : undefined
            }
            feedbackContribution={feedbackContribution}
            onFeedbackContribution={setFeedbackContribution}
            slashCommands={slashCommands}
            onSlashCommands={contributeSlashCommands}
            openedConversation={openedConversation}
            readOnly={readOnly}
            sharedWithMe={sharedWithMe}
            liveConversationIds={liveConversationIds}
            // Two conditions, and both are the server's. Sharing needs real per-user auth (it's
            // 503'd under the dev escape hatch), and it needs the `rb2-shares` extension to be
            // installed at all — without it every share route 404s, so offering the affordance
            // would hand the user a button that cannot work. Key presence in `features` is how a
            // surface learns an extension is on.
            sharingEnabled={(!!token || uiConfig.authEnabled) && 'shares' in uiConfig.features}
            shareNotice={shareNotice}
            onDismissShareNotice={controller.dismissNotice}
            authExpired={authExpired}
            onAuthErrorSignal={controller.authError}
        />
    )
}

function Chat({
    store,
    historyClient,
    uiConfig,
    uploadLimits,
    showProtocol,
    logoUrl,
    activePlugins,
    pluginRenderers,
    renderDocumentSource,
    url,
    apiUrl,
    authHeaders,
    authGate,
    variant,
    title,
    subtitle,
    serverTitle,
    showHeader,
    onClose,
    className,
    onNewConversation,
    onResetSession,
    onIdentity,
    onForgetConversation,
    onOpenConversation,
    conversationId,
    onConversationChange,
    conversationHref,
    onReloadConversation,
    onRefreshConversation,
    showHistory,
    onToggleHistory,
    wideEnoughForRail,
    theme,
    onCycleTheme,
    feedbackContribution,
    onFeedbackContribution,
    slashCommands,
    onSlashCommands,
    openedConversation,
    liveConversationIds,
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
    showProtocol: boolean
    uploadLimits?: UploadLimits | null
    logoUrl?: string
    uiConfig: UiConfig
    /** The plugins in force (server-enabled + host); their `Ui` components are mounted below. */
    activePlugins: ChatPlugin[]
    /** Renderers the active plugins bring (see plugins.ts); merged into the AguiProvider. */
    pluginRenderers?: AguiRenderers
    renderDocumentSource?: DocumentSourceRenderer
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
    /** What the server calls this deployment (`/api/config`'s `ui.title`) — the agent's own name.
     *  Used when the host passed no `title` of its own. */
    serverTitle: string | null
    showHeader: boolean
    onClose?: () => void
    className: string
    conversationId?: string | null
    onConversationChange?: (id: string | null) => void
    conversationHref?: (id: string) => string
    onNewConversation: (options?: NewConversationOptions) => void
    onResetSession: () => void
    /** The sign-in gate's verified user (null once nobody is admitted), for local transcripts. */
    onIdentity: (userId: string | null) => void
    /** A conversation was deleted; forget this browser's copy of it. */
    onForgetConversation: (conversationId: string) => void
    // Promise-returning so the embedded HistoryPanel can close only after the load succeeds.
    onOpenConversation: (conversationId: string) => Promise<boolean>
    /** Re-read the open conversation from the server after a transport error; resolves whether it
     *  landed, so the prompt can stay up when the reload itself failed. */
    onReloadConversation: (conversationId: string) => Promise<boolean>
    /** Fold a turn written elsewhere into the conversation on screen, keeping scroll and draft. */
    onRefreshConversation: (conversationId: string) => Promise<boolean>
    showHistory: boolean
    onToggleHistory?: () => void
    /** Whether the rail fits beside the conversation — the session reads it, so the stored
     *  preference and this agree. */
    wideEnoughForRail: boolean
    theme: string
    onCycleTheme?: () => void
    /** The plugin-contributed per-message feedback seam; undefined → no thumbs render. */
    feedbackContribution?: FeedbackContribution
    onFeedbackContribution: (
        contribution: FeedbackContribution | undefined
    ) => void
    /** The plugin-contributed slash menu; undefined → a leading `/` is just text. */
    slashCommands?: readonly SlashCommand[]
    /** One plugin's share of the slash menu, by plugin name. */
    onSlashCommands: (plugin: string, commands: readonly SlashCommand[] | undefined) => void
    openedConversation: OpenedConversation | null
    /** Conversations answering off-screen — marked in the rail so a writer who started several
     *  can see which are still working. */
    liveConversationIds: readonly string[]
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
    const liveTitle = useChatSelector(store, (s) => s.conversation.title)
    const contextUsage = useChatSelector(store, (s) => s.conversation.contextUsage)
    const connection = useChatSelector(store, (s) => s.connection)
    const phase = useChatSelector(store, (s) => s.phase)
    const replyFinished = useChatSelector(store, (s) => s.replyFinished)
    const answersQueued = useChatSelector(store, (s) => s.answersQueued)
    const waitingReason = useChatSelector(store, (s) => s.conversation.waitingReason)

    const streaming = connection === 'streaming'
    // The turn has ended but the stream is still open while the server commits it and streams its
    // after-reply work. There is nothing left to stop, and offering Stop for work the user never
    // asked about reads as a run that will not end.
    const finishing = phase === 'finishing'
    // What a send would interrupt: a run still producing its reply. Once its RUN_FINISHED has
    // folded the server commits the turn regardless, so the composer (and the chips) are live
    // again and a send closes the old stream first (`ChatStore.sendMessage`).
    // Also while some of the run's cards are answered and wait for the rest: a send would
    // drop those answers, so the rest are answered first.
    const sendBlocked = (streaming && !replyFinished) || answersQueued
    const refreshTick = useConversationRefresh({
        client: historyClient,
        threadId,
        idle: !streaming && !finishing,
        onRefresh: onRefreshConversation,
    })
    // A host override wins; otherwise the caps the server publishes, or none.
    const composerLimits = uploadLimits !== undefined ? uploadLimits : uiConfig.uploadLimits
    const compact = variant === 'embedded'
    // Which of the two history surfaces this width and variant get. The rail is a column beside the
    // conversation; the panel replaces it. Named once so no branch below has to re-derive it — the
    // full variant on a narrow window used to match neither, and had no way to reach its
    // conversations at all.
    const historyAsPanel = compact || !wideEnoughForRail
    // Wherever it fits, the rail is mounted: expanded it holds the conversations, collapsed it is
    // an icon strip. The header's brand, compose button and overflow menu all key off
    // whether it is mounted; only the conversation list and the labels key off whether it is open.
    const railMounted = !historyAsPanel
    const railExpanded = railMounted && showHistory
    // The header's centre slot exists only where the full header has room for it and no rail
    // carries the search instead: never in the compact (embedded) header, nor on a phone-width app.
    const wideEnoughForHeaderCenter = useMediaQuery(HEADER_CENTER_MIN_WIDTH)
    const headerCenterMounted = showHeader && !compact && !railMounted && wideEnoughForHeaderCenter
    const {
        width: railWidth,
        resizing: railResizing,
        handleProps: railHandleProps,
    } = useRailWidth()

    // Watched here rather than inside the banner: the compact variant swaps the whole timeline out
    // for the history panel, and a divergence must not be forgotten just because the user glanced
    // at their conversation list.
    const { notice, dismiss: dismissNotice } = useTurnNotice(store, threadId)

    // A refused message waiting to go back to the composer, and the writer's request to take it.
    // The nonce is the whole handshake: the notice cannot reach into the composer's state, so
    // "Restore it" bumps a counter the composer watches.
    const refusedDraft = useChatSelector(store, (s) => s.refusedDraft)
    const [restoreNonce, setRestoreNonce] = useState(0)

    // The conversation whose share modal is open (its id + title for the heading), if any.
    const [sharing, setSharing] = useState<{ id: string; title: string | null } | null>(null)
    // A plugin that owns sharing (the shares extension) answers the request with its own dialog, so
    // the row's Share and the header's open the same one; the built-in modal is the fallback.
    const onShare = sharingEnabled
        ? (id: string, title: string | null) => {
              const detail: ShareConversationRequest = { conversationId: id, title }
              if (!shell.requestOpen(SHARE_CONVERSATION_REQUEST, detail)) setSharing({ id, title })
          }
        : undefined

    // Slot targets for plugin shell UI. State (not refs), so plugins re-render with the element
    // once it mounts — a portal into a null target renders nothing.
    const [headerSlot, setHeaderSlot] = useState<HTMLElement | null>(null)
    const [headerCenterSlot, setHeaderCenterSlot] = useState<HTMLElement | null>(null)
    const [navigationSlot, setNavigationSlot] = useState<HTMLElement | null>(null)
    const [sidebarSlot, setSidebarSlot] = useState<HTMLElement | null>(null)
    const [menuSlot, setMenuSlot] = useState<HTMLElement | null>(null)
    const [composerSlot, setComposerSlot] = useState<HTMLElement | null>(null)
    const [composerBarSlot, setComposerBarSlot] = useState<HTMLElement | null>(null)
    const [dockSlot, setDockSlot] = useState<HTMLElement | null>(null)
    const [conversationTopSlot, setConversationTopSlot] = useState<HTMLElement | null>(null)
    const [conversationColumn, setConversationColumn] = useState<HTMLElement | null>(null)
    // Bumped by a plugin that changed what the conversation list shows (`refreshConversations`).
    const [listNonce, setListNonce] = useState(0)
    const refreshConversations = useCallback(() => setListNonce((n) => n + 1), [])
    // One surface registry per mounted widget: plugins' panels, drawers and modals arbitrate
    // through it, so two features never stack two panels (see extension/surfaces.tsx).
    const shell = useMemo(() => new ShellSurfaces(), [])
    const [documentSource, setDocumentSource] = useState<{
        source: DocumentSourceItem
        store: ChatStore
        threadId: string | null
    } | null>(null)
    const openDocumentSource = useCallback((source: DocumentSourceItem) => {
        setDocumentSource({ source, store, threadId })
    }, [store, threadId])
    useEffect(() => { setDocumentSource(null) }, [store, threadId, openedConversation])
    // The sub-agent run open in the panel, by run id, with the runs that called it before it (the
    // panel's way back). Held for the conversation it was opened in, like a document source.
    const [subagentPanel, setSubagentPanel] = useState<{
        runIds: string[]
        store: ChatStore
        threadId: string | null
    } | null>(null)
    const openSubagent = useCallback((runId: string) => {
        setSubagentPanel({ runIds: [runId], store, threadId })
    }, [store, threadId])
    useEffect(() => { setSubagentPanel(null) }, [store, threadId, openedConversation])

    // Whether a plugin's contribution still counts: given by an active plugin for the conversation on
    // screen. Both seams below (selection, message actions) remember who gave theirs and for which
    // store, and hand the timeline only what this says is live.
    const activePluginNames = useMemo(
        () => new Set(activePlugins.map((plugin) => plugin.name)),
        [activePlugins]
    )
    const isLiveContribution = useCallback(
        (plugin: string, givenFor: ChatStore) => givenFor === store && activePluginNames.has(plugin),
        [store, activePluginNames]
    )

    // The turn-selection seam (a checkbox per turn), filled by a plugin through `ctx.setSelection`.
    // The slot remembers who set it and for which conversation: what the timeline is handed is
    // derived, so a switch of conversation, a plugin leaving the active list or a read-only
    // conversation ends it on that very render — no effect has to win a race against the plugin's
    // own effects, which run first.
    const [selectionSlot, setSelectionSlot] = useState<{
        plugin: string
        store: ChatStore
        contribution: SelectionContribution
    }>()
    const contributeSelection = useCallback(
        (plugin: string, contribution: SelectionContribution | undefined) =>
            setSelectionSlot((held) => {
                if (contribution !== undefined) return { plugin, store, contribution }
                return held?.plugin === plugin ? undefined : held
            }),
        [store]
    )
    const slotLive =
        selectionSlot !== undefined && isLiveContribution(selectionSlot.plugin, selectionSlot.store)
    const selectionLive = slotLive && !readOnly
    const selection = selectionLive ? selectionSlot.contribution : undefined
    // While turns are being selected the rail and the composer take no input (the header does the
    // same for itself); the transcript and the plugin's own bar are what is left to act on.
    const railInertRef = useInert<HTMLElement>(selection !== undefined)
    const composerInertRef = useInert<HTMLDivElement>(selection !== undefined)
    // The widget ends a selection on its own account (switch, sign-out, plugin gone, read-only):
    // forget the slot, so a plugin that comes back does not resurrect it, and tell the plugin, whose
    // own bar would otherwise stay up with no checkboxes behind it. Read through a ref so the
    // handlers below, which end it outside a render, notify the same way.
    const selectionSlotRef = useRef(selectionSlot)
    useEffect(() => {
        selectionSlotRef.current = selectionSlot
    }, [selectionSlot])
    const endSelection = useCallback(() => {
        const held = selectionSlotRef.current
        if (held === undefined) return
        selectionSlotRef.current = undefined
        setSelectionSlot(undefined)
        held.contribution.onEnd?.()
    }, [])
    useEffect(() => {
        if (selectionSlot !== undefined && !selectionLive) endSelection()
    }, [selectionSlot, selectionLive, endSelection])

    // The message-actions seam (extra buttons beside the thumbs), filled by every plugin through
    // `ctx.setMessageActions`: one list per plugin, shown together in plugin order. Derived like the
    // selection above — an entry remembers the conversation it was given for, and what the timeline
    // is handed leaves out another conversation's, a plugin that left, and a read-only view.
    const [actionSlots, setActionSlots] = useState<
        Readonly<Record<string, { store: ChatStore; actions: readonly MessageActionItem[] }>>
    >({})
    const contributeMessageActions = useCallback(
        (plugin: string, actions: readonly MessageActionItem[] | undefined) =>
            setActionSlots((held) => {
                if (actions !== undefined) return { ...held, [plugin]: { store, actions } }
                if (!Object.hasOwn(held, plugin)) return held
                const { [plugin]: _withdrawn, ...rest } = held
                return rest
            }),
        [store]
    )
    const liveActionSlots = useMemo(
        () =>
            Object.fromEntries(
                Object.entries(actionSlots)
                    .filter(([plugin, slot]) => isLiveContribution(plugin, slot.store))
                    .map(([plugin, slot]) => [plugin, slot.actions])
            ),
        [actionSlots, isLiveContribution]
    )
    const messageActions = useMemo(
        () =>
            readOnly
                ? undefined
                : mergeMessageActions(
                      activePlugins.map((plugin) => plugin.name),
                      liveActionSlots
                  ),
        [activePlugins, liveActionSlots, readOnly]
    )
    // Forget dead entries too, so a plugin that comes back does not resurrect them. Liveness is
    // judged on the state the updater is given, not on a snapshot from this render: a plugin's own
    // effect runs first and may already have contributed for the new conversation. `actionSlots` is
    // a dependency on purpose: a plugin can still call a setter it kept from the last conversation
    // (a request that resolved after the switch), and that conversation's store comes back on
    // screen if it was retained mid-run — the entry must go when it lands, not when we switch back.
    useEffect(() => {
        setActionSlots((held) => {
            const kept = Object.entries(held).filter(([plugin, slot]) => isLiveContribution(plugin, slot.store))
            return kept.length === Object.keys(held).length ? held : Object.fromEntries(kept)
        })
    }, [actionSlots, isLiveContribution])

    // The context every active plugin's Ui gets (minus its per-plugin featureConfig, which
    // PluginUiHost slices off uiConfig.features).
    // The caller's scopes (`/api/permissions/me`), read once the sign-in gate admits them and
    // again after a session change; `null` until then, or when the permissions feature is off.
    const [scopes, setScopes] = useState<Scopes>(null)
    const permissionsOn = featureEnabled(uiConfig.features.permissions)

    // A plugin may open a conversation at one message (a search hit): the open is the controller's
    // as ever, and the transcript scrolls to the message once the fold has rendered it — see the
    // effect beside the follow logic below. A request that finds nothing in time is dropped.
    const pendingReveal = useRef<{ messageId: string } | null>(null)
    const [revealNonce, setRevealNonce] = useState(0)
    const openConversationAt = useCallback(
        async (conversationId: string, options?: OpenConversationOptions) => {
            const pending = options?.messageId ? { messageId: options.messageId } : null
            pendingReveal.current = pending
            if (pending) {
                window.setTimeout(() => {
                    if (pendingReveal.current === pending) pendingReveal.current = null
                }, REVEAL_WINDOW_MS)
            }
            // The conversation on screen is not opened again — that would fold its replay anew and
            // close what is docked beside it (the document the reader is looking at); it scrolls.
            const opened =
                options?.messageId && conversationId === threadId ? true : await onOpenConversation(conversationId)
            if (!opened) pendingReveal.current = null
            setRevealNonce((n) => n + 1)
            return opened
        },
        [onOpenConversation, threadId]
    )
    const listConversations = useCallback(() => historyClient.listWithSections(), [historyClient])

    const pluginCtx = useMemo<SharedPluginContext>(
        () => ({
            apiUrl,
            authHeaders,
            variant,
            store,
            uiConfig,
            scopes,
            readOnly,
            sharedWithMe,
            openedConversation,
            slots: {
                headerActions: headerSlot,
                headerCenter: headerCenterSlot,
                navigation: navigationSlot,
                sidebar: sidebarSlot,
                menu: menuSlot,
                composerAbove: composerSlot,
                composerBar: composerBarSlot,
                conversationTop: conversationTopSlot,
                dock: dockSlot,
            },
            conversationColumn,
            setFeedback: onFeedbackContribution,
            contributeSelection,
            contributeMessageActions,
            renderers: pluginRenderers,
            contributeSlashCommands: onSlashCommands,
            onAuthError: onAuthErrorSignal,
            shell,
            openConversation: openConversationAt,
            listConversations,
            refreshConversations,
            newConversation: onNewConversation,
            conversationHref: conversationHref ?? null,
        }),
        [
            apiUrl,
            authHeaders,
            variant,
            store,
            uiConfig,
            scopes,
            readOnly,
            sharedWithMe,
            openedConversation,
            headerSlot,
            headerCenterSlot,
            navigationSlot,
            sidebarSlot,
            menuSlot,
            composerSlot,
            composerBarSlot,
            conversationTopSlot,
            dockSlot,
            conversationColumn,
            onFeedbackContribution,
            contributeSelection,
            contributeMessageActions,
            pluginRenderers,
            onSlashCommands,
            onAuthErrorSignal,
            shell,
            openConversationAt,
            listConversations,
            refreshConversations,
            onNewConversation,
            conversationHref,
        ]
    )

    // Stable identity, or `memo(Row)` is defeated for EVERY row on every render — which would throw
    // away the whole reason ratings are indexed per-row rather than handed down as one map.
    const respondToConfirmation = useCallback<RespondToConfirmation>(
        (id, confirmed, editedArgs, answer) =>
            store.respondToConfirmation(id, confirmed, editedArgs, answer),
        [store]
    )

    // Bumped after sign-out to force SignInGate to remount (via `key`) and re-check `/api/auth/user`.
    const [authNonce, setAuthNonce] = useState(0)
    const handleSessionChange = useCallback(() => {
        setSharing(null)
        setScopes(null)
        onFeedbackContribution(undefined)
        endSelection()
        // No wipe of the message actions: resetSession puts a new store on screen, which retires
        // every plugin's list on its own.
        onResetSession()
    }, [onResetSession, onFeedbackContribution, endSelection])
    const handleSignOut = useCallback(async () => {
        shell.closeAll()
        setSharing(null)
        onFeedbackContribution(undefined)
        endSelection()
        // Now, not once the store is replaced after the request below: no action may be pressed
        // for the session being ended while it is in flight.
        setActionSlots({})
        const signOutUrl = await signOut(apiUrl)
        handleSessionChange()
        setAuthNonce((n) => n + 1)
        if (signOutUrl) {
            // A full navigation, not a fetch: ending a session at the issuer means the browser
            // presenting its cookie to the issuer, which is what a redirect does and what a
            // cross-origin fetch cannot. Local private state is already cleared even if the
            // browser cannot complete this navigation.
            window.location.assign(signOutUrl)
            return
        }
    }, [apiUrl, endSelection, handleSessionChange, shell])
    // Who the account row names; reported by the sign-in gate, so only the auth-gated full variant has one.
    const [username, setUsername] = useState<string | null>(null)
    const desktopUrl = desktopDownloadUrl(uiConfig.features, apiUrl, readerPlatform())
    const [desktopInstallOpen, setDesktopInstallOpen] = useState(false)
    const accountRow = (
        <AccountRow
            username={authGate ? username : null}
            theme={theme}
            onCycleTheme={onCycleTheme}
            onSignOut={authGate ? handleSignOut : undefined}
            accountLinksUrl={authGate ? uiConfig.accountLinksUrl : undefined}
            desktopDownloadUrl={desktopUrl}
            onOpenDesktopInstall={() => setDesktopInstallOpen(true)}
        />
    )

    // The widget scrolls its own container so it can live inside any box.
    const scrollRef = useRef<HTMLDivElement | null>(null)
    // The container mounts after the sign-in gate admits the reader and remounts when the history
    // panel closes, so the scroll listener follows the element rather than the first render.
    const [scrollEl, setScrollEl] = useState<HTMLDivElement | null>(null)
    const attachScroll = useCallback((el: HTMLDivElement | null) => {
        scrollRef.current = el
        setScrollEl(el)
    }, [])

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
        const el = scrollEl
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
        // A docked panel (or a resize) narrows the transcript and reflows it taller without a
        // scroll event: a reader following the stream stays at the bottom.
        const resized =
            typeof ResizeObserver === 'undefined'
                ? null
                : new ResizeObserver(() => {
                      if (followRef.current) el.scrollTo({ top: el.scrollHeight })
                  })
        resized?.observe(el)
        return () => {
            el.removeEventListener('scroll', onScroll)
            resized?.disconnect()
        }
    }, [scrollEl])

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

    // …unless it was opened at one message: once that message is on screen, centre it, mark it for
    // a moment, and stop following so the stream does not pull the reader away from it.
    useEffect(() => {
        const pending = pendingReveal.current
        const el = scrollRef.current
        if (!pending || !el) return
        const row = Array.from(el.querySelectorAll<HTMLElement>('[data-message-id]')).find(
            (node) => node.dataset.messageId === pending.messageId
        )
        if (!row) return
        pendingReveal.current = null
        followRef.current = false
        detachedAtCount.current = itemCountRef.current
        setFollow(false)
        const show = () => {
            row.scrollIntoView?.({ block: 'center' })
            // Not cleared with the effect: the next render (a streamed delta) must not cut the mark short.
            row.dataset.revealed = 'true'
            window.setTimeout(() => delete row.dataset.revealed, REVEAL_MARK_MS)
        }
        // A message folded into a run's earlier steps: the trail opens, and the row is scrolled to
        // once that has been laid out.
        const folded = !row.dispatchEvent(new Event(REVEAL_EVENT, { bubbles: true, cancelable: true }))
        if (folded) window.requestAnimationFrame(() => window.requestAnimationFrame(show))
        else show()
    }, [items, store, revealNonce])

    const newBlocks = follow
        ? 0
        : Math.max(0, items.length - detachedAtCount.current)

    const sendMessage = (text: string, attachments?: UserAttachment[]) => {
        store.sendMessage(text, attachments)
        forceFollow()
    }

    // Compacting now is a `/compact` message through the ordinary send, so the transcript shows
    // it — offered only where an app contributed that command, i.e. its server takes it.
    // Never in a read-only share, which cannot send at all.
    const canCompact =
        !readOnly && (slashCommands?.some((command) => command.name === 'compact') ?? false)

    // Theming is scoped to this subtree: `data-agui-theme` picks the token
    // set, a `dark` class picks its dark half — same contract as <html>. A `-system` theme
    // takes the half from the OS and follows it live; a host that mirrors this root's
    // `dark` class onto <html> for its portals sees the same flips (see theme.ts).
    const prefersDark = useMediaQuery(PREFERS_DARK)
    const { base: themeBase, theme: themeId, dark } = resolveTheme(theme, prefersDark, uiConfig.customThemes)
    useEffect(() => linkThemeStylesheets(uiConfig.customThemes), [uiConfig.customThemes])

    const column = compact ? 'w-full px-4' : 'mx-auto w-full max-w-3xl px-4 sm:px-6'

    // What the header calls this deployment. The host's `title` wins; else the name the server
    // publishes itself under, which under the launcher is the project's own. `ragbits / ag-ui
    // console` is the fallback *pair* — an empty subtitle rather than `undefined` when a server
    // name is in force, because Header's own default is the console half, and a deployment with a
    // name of its own is not the protocol console.
    const headerTitle = title ?? serverTitle ?? undefined
    // The open conversation's name for the header: the live one a first turn streams, else the
    // stored one its replay carried. Shown through the host's title renderer (redaction chips).
    const ConversationTitle = pluginRenderers?.conversationTitle
    const conversationName = liveTitle ?? openedConversation?.replay.title ?? null
    const headerConversationTitle =
        conversationName === null ? undefined : ConversationTitle ? (
            <ConversationTitle title={conversationName} />
        ) : (
            conversationName
        )
    const headerSubtitle =
        title === undefined && serverTitle !== null ? (subtitle ?? '') : subtitle

    // Deleting the open conversation resets to a fresh chat — its server-side record is
    // gone, so the store must not linger. Shared by the full aside and the compact panel.
    const handleDeleted = (id: string) => {
        // Remembered as forgotten, so a run the deletion leaves answering is not kept when it ends.
        onForgetConversation(id)
        if (id === threadId) onNewConversation()
    }

    // The composer and everything that rides with it: the plugin slot above it, the read-only
    // and shared-with-you notices, the follow-up chips. One JSX value, placed in one of two
    // spots — inside the empty state for a fresh chat, in the footer once a turn exists.
    const composerBlock = (
        <div className="space-y-2.5">
            <div ref={setComposerSlot} data-chat-slot="composer-above" />
            {/* The latest turn's sub-agents stay in sight on the input — in a read-only render
                too, where they are part of the transcript. */}
            <SubagentTray store={store} onOpen={openSubagent} />
            {readOnly ? (
                // Held for viewing only: no composer at all. Sending would be refused
                // server-side (someone else's conversation, or one the app made read-only
                // for its owner). Only say "shared with you" when it is.
                <p
                    role="note"
                    className="rounded-md border border-line bg-surface px-3 py-2 text-center text-xs text-ink-muted"
                >
                    {sharedWithMe ? 'Shared with you · read-only' : 'Read-only'}
                </p>
            ) : (
                <div ref={composerInertRef} className="agui-recede space-y-2.5">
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
                    {!sendBlocked && followups.length > 0 && (
                        <FollowupChips
                            suggestions={followups}
                            onPick={sendMessage}
                        />
                    )}
                    <Composer
                        sendBlocked={sendBlocked}
                        finishing={finishing}
                        onSend={sendMessage}
                        onStop={() => store.stop()}
                        allowUploads={uiConfig.supportsUpload && composerLimits !== null}
                        uploadLimits={composerLimits ?? undefined}
                        draft={refusedDraft}
                        restoreNonce={restoreNonce}
                        onDraftRestored={() =>
                            store.markRefusedDraftTaken()
                        }
                        slashCommands={slashCommands}
                        barSlotRef={setComposerBarSlot}
                    />
                </div>
            )}
        </div>
    )

    const content = (
        <ScopesProvider value={scopes}>
            {permissionsOn && (
                <ScopesLoader
                    apiUrl={apiUrl}
                    authHeaders={authHeaders}
                    onAuthError={onAuthErrorSignal}
                    sessionKey={authNonce}
                    onLoaded={setScopes}
                />
            )}
            <ConversationRouteBinding
                store={store}
                openedId={openedConversation?.id ?? null}
                requestedId={conversationId}
                onChange={onConversationChange}
                open={onOpenConversation}
                newConversation={onNewConversation}
            />
            {/* One bar, not two columns: conversations fill it and the workspace entries pin
                to its foot, so a single toggle governs the whole thing. Collapsed, it is an icon
                strip — brand, new conversation, search, the workspace entries, the account —
                with the conversation list and the labels gone.
                Visibility is CSS, not a `hidden` utility — `.agui-rail` sets `display` from
                unlayered CSS, which outranks Tailwind's layered utilities. */}
            {railMounted && (
                <aside
                    ref={railInertRef}
                    className="agui-rail agui-recede"
                    aria-label="Sidebar"
                    data-collapsed={railExpanded ? undefined : ''}
                    style={railExpanded ? { width: railWidth } : undefined}
                >
                    {/* The brand lives here while the rail is up (the header names the
                        conversation instead), with the rail's own collapse control beside it.
                        Collapsed, the mark itself is the control that opens the rail again. */}
                    <div className="agui-rail-brand">
                        {railExpanded ? (
                            <>
                                {logoUrl && <img src={logoUrl} alt="" className="agui-rail-logo" />}
                                <div className="agui-rail-brand-text">
                                    {/* The same name the header would show — the host's, else the server's
                                        (`set_title`, or the name the launcher serves the agent under). */}
                                    <span className="agui-rail-title">{headerTitle}</span>
                                    {headerSubtitle && <span className="agui-rail-subtitle">{headerSubtitle}</span>}
                                </div>
                                <button
                                    type="button"
                                    onClick={onToggleHistory}
                                    aria-expanded
                                    aria-label="Collapse sidebar"
                                    title="Collapse sidebar"
                                    className="agui-button agui-rail-toggle"
                                    data-variant="light"
                                    data-icon-only
                                >
                                    <Icon name="panel-left" />
                                </button>
                            </>
                        ) : (
                            <button
                                type="button"
                                onClick={onToggleHistory}
                                aria-expanded={false}
                                aria-label="Expand sidebar"
                                title="Expand sidebar"
                                className="agui-rail-expand"
                            >
                                {logoUrl && <img src={logoUrl} alt="" className="agui-rail-logo" />}
                                <Icon name="panel-left" />
                            </button>
                        )}
                    </div>
                    <button
                        type="button"
                        onClick={() => onNewConversation()}
                        aria-label="New chat"
                        title="New conversation"
                        className="agui-button agui-rail-new"
                        data-variant="solid"
                    >
                        <Icon name="plus" />
                        <span className="agui-rail-label">New conversation</span>
                    </button>
                    {/* A navigation control under the primary action (the search trigger). */}
                    <div ref={setNavigationSlot} data-chat-slot="navigation" className="agui-rail-nav" />
                    <div className="agui-rail-main">
                        {railExpanded && (
                            <ConversationSidebar
                                client={historyClient}
                                activeId={threadId}
                                refreshKey={`${threadId ?? ''}:${streaming}:${refreshTick}:${listNonce}`}
                                busyIds={liveConversationIds}
                                onSelect={onOpenConversation}
                                // The rail carries the one "New conversation" button above the list;
                                // the sidebar's own "+ New" would be a second, whatever the theme.
                                onDeleted={handleDeleted}
                                onRenamed={noopOnRenamed}
                                onShare={onShare}
                                describeDependents={pluginRenderers?.describeDependents}
                                Title={pluginRenderers?.conversationTitle}
                            />
                        )}
                    </div>
                    {/* The workspace list: the plugins' entries first, then the
                        widget's own. The header's overflow menu mirrors it where there is no
                        rail. */}
                    <div className="agui-rail-foot">
                        <div className="agui-rail-workspace">
                            <p className="agui-eyebrow agui-rail-foot-title">Workspace</p>
                            <div ref={setSidebarSlot} className="agui-rail-slot" />
                            <WorkspacePlaceholders />
                        </div>
                    </div>
                    {accountRow}
                    {/* The seam itself is the control: drag it, or focus it and use the arrow
                        keys / Home / End. Double-click restores the default width. */}
                    {railExpanded && (
                        <div
                            className="agui-rail-handle"
                            role="separator"
                            aria-orientation="vertical"
                            aria-label="Resize sidebar"
                            aria-valuenow={railWidth}
                            aria-valuemin={RAIL_MIN_PX}
                            aria-valuemax={RAIL_MAX_PX}
                            tabIndex={0}
                            data-resizing={railResizing || undefined}
                            {...railHandleProps}
                        />
                    )}
                </aside>
            )}

            <div className="flex h-full min-w-0 flex-1 flex-col">
                {showHeader && (
                    <Header
                        recede={selection !== undefined}
                        title={headerTitle}
                        subtitle={headerSubtitle}
                        compact={compact}
                        brandInRail={railMounted}
                        conversationTitle={headerConversationTitle}
                        viewOnly={readOnly}
                        threadId={threadId}
                        status={status}
                        streaming={streaming}
                        // The rail carries "New conversation" while it is up; the header's
                        // compose button is for every other layout.
                        onNewConversation={
                            railMounted
                                ? undefined
                                : () => {
                                      onNewConversation()
                                      // The panel replaces the conversation area — starting a
                                      // new chat from the header must land you in it, not leave
                                      // the list up.
                                      if (historyAsPanel && showHistory) onToggleHistory?.()
                                  }
                        }
                        historyOpen={showHistory}
                        // Where there is no rail: the panel in place of the conversation. With a
                        // rail, its own brand block carries the toggle.
                        onToggleHistory={railMounted ? undefined : onToggleHistory}
                        onClose={onClose}
                        actionsSlotRef={setHeaderSlot}
                        centerSlotRef={headerCenterMounted ? setHeaderCenterSlot : undefined}
                        menuSlotRef={railMounted ? undefined : setMenuSlot}
                        menuFoot={accountRow}
                    />
                )}

                {/* Below the header: the transcript, and beside it the dock slot a plugin portals a
                    panel into (a document canvas). The header keeps the full width, the transcript
                    shrinks to make room, and an empty slot takes no space at all. */}
                <div className="flex min-h-0 flex-1">
                    <div ref={setConversationColumn} className="flex min-h-0 min-w-[min(20rem,100%)] flex-1 flex-col">
                        {showHistory && historyAsPanel ? (
                            <HistoryPanel
                                client={historyClient}
                                activeId={threadId}
                                refreshKey={`${threadId ?? ''}:${streaming}:${refreshTick}:${listNonce}`}
                                busyIds={liveConversationIds}
                                onOpen={onOpenConversation}
                                onNew={() => onNewConversation()}
                                onDeleted={handleDeleted}
                                onRenamed={noopOnRenamed}
                                onShare={onShare}
                                onDone={() => onToggleHistory?.()}
                                describeDependents={pluginRenderers?.describeDependents}
                                Title={pluginRenderers?.conversationTitle}
                            />
                        ) : (
                            <>
                        <div ref={setConversationTopSlot} data-chat-slot="conversation-top" className="shrink-0" />
                        <div className="relative min-h-0 flex-1">
                            <div
                                ref={attachScroll}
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
                                        >
                                            {/* A fresh chat puts the composer between the greeting and
                                                the starters — the page is the prompt. Once the first turn
                                                lands it moves to the footer for good. */}
                                            {composerBlock}
                                        </EmptyState>
                                    ) : (
                                        <ChatPluginContext.Provider value={pluginCtx}>
                                            <AguiProvider
                                                renderers={pluginRenderers}
                                                onOpenDocumentSource={renderDocumentSource ? openDocumentSource : undefined}
                                                onOpenSubagent={openSubagent}
                                                assetBaseUrl={apiUrl}
                                                assetHeaders={authHeaders}
                                            >
                                                <ConversationView
                                                    items={items}
                                                    onRespondToConfirmation={
                                                        // A read-only (shared) conversation must not offer live
                                                        // tool-confirmation buttons — clicking would POST /agui
                                                        // against the owner's conversation (refused server-side).
                                                        // While a reply streams the store drops a click, so the
                                                        // buttons must not look live then either.
                                                        // Absent callback => ConfirmationBlock renders disabled.
                                                        readOnly || streaming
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
                                                    // Every plugin's message actions, merged and derived above.
                                                    messageActions={messageActions}
                                                    // Contributed by a plugin that owns the set; derived above
                                                    // so it is never live for another conversation.
                                                    selection={selection?.api}
                                                    selected={selection?.selected}
                                                    // Someone else's conversation is a transcript, not a
                                                    // turn in flight: a read-only render never waits.
                                                    phase={readOnly ? undefined : phase}
                                                    waitingReason={waitingReason}
                                                />
                                            </AguiProvider>
                                        </ChatPluginContext.Provider>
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
                                        data-round
                                        data-icon-only={newBlocks > 0 ? undefined : true}
                                        aria-label={newBlocks > 0 ? `Scroll to bottom, ${newBlocks} new` : 'Scroll to bottom'}
                                    >
                                        <Icon name="arrow-down" />
                                        {newBlocks > 0 && <span aria-hidden="true">{newBlocks} new</span>}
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
                                {items.length > 0 && composerBlock}
                                <div className="flex items-center justify-between gap-3">
                                    {/* Always shown once the server sent a reading, not only near the budget. */}
                                    {/* The owner's spend and context are theirs: not part of what a share hands over. */}
                                    {!sharedWithMe && (
                                        <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1">
                                            <ContextGauge
                                                usage={contextUsage}
                                                onCompact={canCompact ? () => sendMessage('/compact') : undefined}
                                                compactDisabled={sendBlocked}
                                            />
                                            <UsageLine usage={usage} />
                                        </div>
                                    )}
                                    {!compact && showProtocol && (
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
                    <div
                        ref={setDockSlot}
                        data-chat-slot="dock"
                        className={
                            // The history panel takes the transcript's place; a docked document would sit beside it.
                            showHistory && historyAsPanel
                                ? 'hidden'
                                : 'flex min-h-0 max-w-[calc(100%-min(20rem,100%))] shrink-0 empty:hidden'
                        }
                    />
                </div>
            </div>
            {/* Effects and overlays belong to the authenticated subtree, not just their portals. */}
            {desktopUrl && (
                <DesktopInstallSurface
                    shell={shell}
                    open={desktopInstallOpen}
                    onClose={() => setDesktopInstallOpen(false)}
                    desktopDownloadUrl={desktopUrl}
                />
            )}
            {documentSource && documentSource.store === store && documentSource.threadId === threadId && renderDocumentSource && (
                <DocumentSourcePanel
                    key={documentSource.source.key}
                    source={documentSource.source}
                    renderDocumentSource={renderDocumentSource}
                    shell={shell}
                    apiUrl={apiUrl}
                    authHeaders={authHeaders}
                    onClose={() => setDocumentSource(null)}
                />
            )}
            {subagentPanel && subagentPanel.store === store && subagentPanel.threadId === threadId && (
                <ChatPluginContext.Provider value={pluginCtx}>
                    <SubagentPanel
                        store={store}
                        runIds={subagentPanel.runIds}
                        shell={shell}
                        renderers={pluginRenderers}
                        onOpenDocumentSource={renderDocumentSource ? openDocumentSource : undefined}
                        assetBaseUrl={apiUrl}
                        assetHeaders={authHeaders}
                        onOpenNested={(runId) =>
                            setSubagentPanel((open) => open && { ...open, runIds: [...open.runIds, runId] })
                        }
                        onBack={() =>
                            setSubagentPanel((open) => open && { ...open, runIds: open.runIds.slice(0, -1) })
                        }
                        onClose={() => setSubagentPanel(null)}
                    />
                </ChatPluginContext.Provider>
            )}
            {activePlugins.map((plugin) =>
                plugin.Ui ? (
                    <PluginUiHost
                        key={plugin.name}
                        plugin={plugin}
                        ctx={pluginCtx}
                    />
                ) : null
            )}
            <Presence show={sharing !== null}>
                {sharing && (
                    <ShareModal
                        client={historyClient}
                        conversationId={sharing.id}
                        conversationTitle={sharing.title}
                        Title={pluginRenderers?.conversationTitle}
                        orgLinks={(uiConfig.features.shares as { org_links?: boolean } | undefined)?.org_links !== false}
                        allowReplyGrants={
                            (uiConfig.features.shares as { allow_reply_grants?: boolean } | undefined)?.allow_reply_grants === true
                        }
                        onClose={() => setSharing(null)}
                    />
                )}
            </Presence>
        </ScopesProvider>
    )

    // `overflow-clip`, not `-hidden`: a hidden box still scrolls when focus lands on something past
    // its edge, as it does in an overlay sliding in from the right, and the whole app stayed shifted.
    return (
        <div
            data-agui-theme={themeBase ?? undefined}
            data-ragbits-theme={themeId ?? undefined}
            data-selecting={selection ? '' : undefined}
            className={`relative flex overflow-clip bg-paper font-sans text-[15px] text-ink antialiased ${
                variant === 'full' ? 'h-dvh' : 'h-full'
            } ${dark ? 'dark' : ''} ${className}`}
        >
            <ToastProvider>
                {authGate ? (
                    <SignInGate
                        key={authNonce}
                        apiUrl={apiUrl}
                        authProviders={uiConfig.authProviders}
                        onSessionChange={handleSessionChange}
                        onIdentity={onIdentity}
                        onUsername={setUsername}
                    >
                        {content}
                    </SignInGate>
                ) : (
                    content
                )}
                {shareNotice && (
                    <div className="pointer-events-none absolute inset-x-0 top-0 z-30 flex justify-center p-3">
                        <div
                            role="alert"
                            className="pointer-events-auto flex items-center gap-3 rounded-md border border-line bg-paper px-3 py-2 text-xs text-ink shadow-lg"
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
                    <div className="pointer-events-none absolute inset-x-0 top-0 z-40 flex justify-center p-3">
                        <div
                            role="alert"
                            className="pointer-events-auto rounded-md border border-line bg-paper px-3 py-2 text-xs text-ink shadow-lg"
                        >
                            Your session has expired. Refresh the page to continue.
                        </div>
                    </div>
                )}
            </ToastProvider>
        </div>
    )
}
