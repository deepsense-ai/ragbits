/**
 * Widget plugins: one unit per extension id that can extend three seams of the
 * widget — the fold (an `EventPlugin` the store runs ahead of the built-in
 * fold), the rendering (`AguiRenderers` for what it folds), and the shell
 * (`Ui`, a component mounted inside the widget that portals into its slots).
 * Every half is optional.
 *
 * A plugin's `name` IS the serve extension's id: the server derives
 * `/api/config`'s `ui.plugins` from the installed extensions that ship UI, and
 * the deploy-time build (`ragbits-ui build`) compiles exactly those into the
 * bundle — so the names here are generated wiring, not a hand-kept registry.
 * A host can additionally register its own (`registerChatPlugin`) or pass
 * implementations to `<ChatWidget plugins>` to enable them unconditionally.
 */
import type { ComponentType } from 'react'
import type {
    ChatStore,
    ConversationReplay,
    EventPlugin,
    UiConfig,
} from '@ragbits/agui'
import type { MessageFeedback } from '@ragbits/agui'
import type { AguiRenderers, FeedbackApi } from '@ragbits/agui-react'
import type { ShellSurfaces } from './extension/surfaces'

/** What a plugin threads into the core timeline's per-message feedback seam (thumbs).
 *  The api object stays identity-stable per conversation; the maps travel separately so rating
 *  one message re-renders one row (see agui-react's FeedbackApi). */
export interface FeedbackContribution {
    api: FeedbackApi
    ratings: ReadonlyMap<string, MessageFeedback>
    pendingRatings: ReadonlySet<string>
}

/**
 * One entry of the composer's slash menu (ADR 0126): what `/name` the writer can type, shown
 * with its argument hint and a line of description while the name is being typed.
 */
export interface SlashCommand {
    name: string
    description: string
    hint?: string
}
/** A conversation opened from history — a fresh object per open, so effects keyed on its
 *  identity re-fire when the same conversation is re-opened. `null` = a fresh chat. */
export interface OpenedConversation {
    id: string
    replay: ConversationReplay
}

/**
 * What the widget hands a plugin's `Ui` component. Everything a plugin needs
 * to wire its feature: where the API lives, its own feature config, the
 * conversation state that gates affordances, and the slots it may portal into.
 */
export interface ChatPluginUiContext {
    /** API origin (`/api/*` lives here). */
    apiUrl: string
    /** Bearer-token headers in embedded mode; spread into plugin fetches. */
    authHeaders?: Record<string, string>
    variant: 'full' | 'embedded'
    store: ChatStore
    uiConfig: UiConfig
    /** The scopes the permissions extension reports for this caller (`/api/permissions/me`),
     *  read once per session by the widget so no plugin asks twice. `null` while unknown — the
     *  feature is off, nobody is signed in yet, or the read failed — which a gate reads as
     *  "not held". */
    scopes: readonly string[] | null
    /** This extension's `/api/config` `features[name]` payload; `undefined` = feature off. */
    featureConfig: unknown
    /** The open conversation may be read but not continued (a read-only share). */
    readOnly: boolean
    /** The open conversation belongs to someone else — owner-only affordances stay off. */
    sharedWithMe: boolean
    openedConversation: OpenedConversation | null
    /**
     * Portal targets — each is one of the homes of ADR 0142, and which one a control belongs
     * in follows from what it acts on. `headerActions` is the header's button row, for a
     * *conversation action*: something done to the open conversation from the outside (share,
     * report, the generated files). `sidebar` / `menu` are the two homes of a *workspace entry*:
     * something that acts on the person or the deployment, not on one conversation (skills,
     * memory, settings, connections). The composer is the third home, for what shapes the next
     * run; `composerAbove` is its notice strip.
     *
     * `sidebar` is a section at the FOOT of the widget's one sidebar rail, beneath the
     * conversation list — render a plain element (a `WorkspaceItem`) into it, not an `<aside>` or
     * a whole panel. The rail owns the column, its border and its scrolling; a plugin that draws
     * its own panel chrome produces a second bordered column beside the first, which is what this
     * replaced. A feature's view opens over the conversation through `ShellSurface`.
     *
     * Each is null while the slot isn't mounted, and a portal into null renders nothing. That is
     * the ordinary state for `sidebar`: the rail only exists in the full variant, at ≥1024px, and
     * while the user has it open — so mounting into it is also what scopes a plugin's fetches to
     * "the user can actually see this".
     */
    slots: {
        headerActions: HTMLElement | null
        /**
         * The centre of the widget header, between the brand/title and the action cluster —
         * for ONE compact, top-of-screen control such as the search plugin's trigger. Mounted
         * only in the full variant's header at ≥640px (never in the compact embedded header),
         * so a plugin renders into it when non-null and otherwise falls back to a workspace
         * entry (`sidebar ?? menu`) to stay reachable at every width. Keep what you render
         * short and single-line: the slot is capped at 28rem and centred, and the header's
         * own actions sit right of it.
         */
        headerCenter: HTMLElement | null
        sidebar: HTMLElement | null
        /**
         * The header's overflow menu — mounted only while the sidebar rail is NOT (narrow
         * viewports, the embedded variant, or the rail toggled shut), so a plugin that places a
         * workspace entry renders it into `sidebar ?? menu` and is reachable at every width.
         */
        menu: HTMLElement | null
        /** Notices above the composer/read-only notice in both widget variants. */
        composerAbove: HTMLElement | null
    }
    /** Thread a per-message feedback UI (thumbs) into the core timeline; `undefined` clears it.
     *  Single-slot by nature — the last plugin to set it wins. */
    setFeedback: (contribution: FeedbackContribution | undefined) => void
    /** Contribute this plugin's slash commands to the composer (ADR 0126); `undefined` withdraws
     *  them. Each plugin holds its own share and the menu offers every plugin's together; a name
     *  two plugins both contribute is the later plugin's (ADR 0158). */
    setSlashCommands: (commands: readonly SlashCommand[] | undefined) => void
    /** Route a rejected credential (HTTP 401) into the widget's auth-expiry flow. */
    onAuthError: () => void
    /**
     * The widget's arbitration of overlay surfaces (`ShellSurface`): one panel, one drawer, one
     * modal at a time across every plugin. Pass it to `<ShellSurface shell={ctx.shell} …>`.
     */
    shell: ShellSurfaces
    /**
     * Open a conversation from history through the widget's own controller — the authorized
     * path, with the replay folded and the access flags published (a search result, a share's
     * target). Resolves false when it could not be opened.
     */
    openConversation: (conversationId: string) => Promise<boolean>
}

/**
 * The plugin context before it is sliced for one plugin: the widget binds each plugin's own
 * feature config and its own share of the slash menu by the plugin's name. Widget-internal.
 */
export type SharedPluginContext = Omit<ChatPluginUiContext, 'featureConfig' | 'setSlashCommands'> & {
    contributeSlashCommands: (plugin: string, commands: readonly SlashCommand[] | undefined) => void
}

export interface ChatPlugin {
    /** The serve extension's id — the name `/api/config`'s `ui.plugins` enables this plugin by. */
    name: string
    /** Fold side: builds the store's EventPlugin (a fresh one per store). */
    events?: () => EventPlugin
    /** Render side: blocks / per-CUSTOM-name renderers merged into the AguiProvider. */
    renderers?: AguiRenderers
    /** Shell side: mounted inside the widget root while the plugin is active; portals into
     *  `ctx.slots` for placed UI, or renders overlays (modals) directly. */
    Ui?: ComponentType<{ ctx: ChatPluginUiContext }>
}

const REGISTRY = new Map<string, ChatPlugin>()
const WARNED_UNKNOWN_NAMES = new Set<string>()

/** Make a plugin resolvable by the server's `ui.plugins` names. Last registration per name wins. */
export function registerChatPlugin(plugin: ChatPlugin): void {
    REGISTRY.set(plugin.name, plugin)
}

/**
 * The plugins in force for the server's `ui.plugins` list. Unknown names keep
 * the visible fallback and warn once — the boot-time manifest check server-side
 * makes this a should-never-happen, not a supported path. Host `extra` plugins
 * are always on and win name collisions.
 */
export function activeChatPlugins(
    names: readonly string[],
    extra: ChatPlugin[] = []
): ChatPlugin[] {
    const extraNames = new Set(extra.map((plugin) => plugin.name))
    const named = names
        .map((name) => {
            const plugin = REGISTRY.get(name)
            if (
                plugin === undefined &&
                !extraNames.has(name) &&
                !WARNED_UNKNOWN_NAMES.has(name)
            ) {
                WARNED_UNKNOWN_NAMES.add(name)
                console.warn(
                    `[ragbits] server enabled unknown chat plugin "${name}"; ` +
                        'this frontend bundle was not built with it (ragbits-ui build)'
                )
            }
            return plugin
        })
        .filter((plugin): plugin is ChatPlugin => plugin !== undefined)
        .filter((plugin) => !extraNames.has(plugin.name))
    return [...named, ...extra]
}

/** The fold half: fresh EventPlugins for a new store. */
export function eventPluginsOf(plugins: ChatPlugin[]): EventPlugin[] {
    return plugins
        .map((plugin) => plugin.events?.())
        .filter((plugin): plugin is EventPlugin => plugin !== undefined)
}

/** The render half, merged for the AguiProvider — per key, a later plugin wins. */
export function renderersOf(plugins: ChatPlugin[]): AguiRenderers | undefined {
    const merged: AguiRenderers = {}
    for (const plugin of plugins) {
        if (plugin.renderers?.blocks) {
            merged.blocks = { ...merged.blocks, ...plugin.renderers.blocks }
        }
        if (plugin.renderers?.custom) {
            merged.custom = { ...merged.custom, ...plugin.renderers.custom }
        }
        if (plugin.renderers?.conversationTitle) {
            merged.conversationTitle = plugin.renderers.conversationTitle
        }
    }
    return merged.blocks || merged.custom || merged.conversationTitle ? merged : undefined
}

/**
 * The composer's slash menu from every plugin's share (ADR 0158): in plugin order, a later plugin's
 * entry replacing an earlier one of the same name in place. Undefined when no plugin contributes.
 */
export function mergeSlashCommands(
    order: readonly string[],
    contributions: Readonly<Record<string, readonly SlashCommand[]>>
): SlashCommand[] | undefined {
    const contributors = [
        ...order.filter((name) => name in contributions),
        ...Object.keys(contributions).filter((name) => !order.includes(name)),
    ]
    if (contributors.length === 0) return undefined
    const byName = new Map<string, SlashCommand>()
    for (const plugin of contributors) {
        for (const command of contributions[plugin]) byName.set(command.name, command)
    }
    return [...byName.values()]
}
