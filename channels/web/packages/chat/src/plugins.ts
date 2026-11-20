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
 * implementations to `<ChatWidget plugins>` to enable them unconditionally, or while the
 * feature a plugin names in `feature` is on (ADR 0248).
 */
import type { ComponentType } from 'react'
import type {
    ChatStore,
    ConversationListing,
    ConversationReplay,
    EventPlugin,
    UiConfig,
} from '@ragbits/agui'
import type { MessageFeedback } from '@ragbits/agui'
import type {
    AguiRenderers,
    FeedbackApi,
    MessageActionItem,
    TurnSelectionApi,
} from '@ragbits/agui-react'
import type { ShellSurfaces } from './extension/surfaces'

/** What a plugin threads into the core timeline's per-message feedback seam (thumbs).
 *  The api object stays identity-stable per conversation; the maps travel separately so rating
 *  one message re-renders one row (see agui-react's FeedbackApi). */
export interface FeedbackContribution {
    api: FeedbackApi
    ratings: ReadonlyMap<string, MessageFeedback>
    pendingRatings: ReadonlySet<string>
}

/** What a plugin threads into the core timeline's turn-selection seam (a checkbox per turn).
 *  Keep `api`'s identity stable while the mode lasts; `selected` is the set, by user item id
 *  (`groupTurns` in `@ragbits/agui`), and changes as the reader toggles. */
export interface SelectionContribution {
    api: TurnSelectionApi
    selected: ReadonlySet<string>
    /**
     * The widget ended the selection — the conversation or session changed, the user signed out,
     * the plugin left the active list, or the conversation is read-only. Drop the plugin's own
     * selection UI (its bar) here. Not called when the plugin ends it itself with
     * `setSelection(undefined)`, nor when it replaces the contribution with a new one. Keep it
     * stable or not: the latest contribution's `onEnd` is the one called.
     */
    onEnd?: () => void
}

/**
 * One entry of the composer's slash menu (ADR 0126): what `/name` the writer can type, shown
 * with its argument hint and a line of description while the name is being typed.
 */
export interface SlashCommand {
    name: string
    description: string
    hint?: string
    /** A skill rather than a command the application's server runs itself: listed below the
     *  commands, and hidden by a command of the same name, which is the one the server runs. */
    skill?: boolean
}
/** How {@link ChatPluginUiContext.openConversation} lands in the conversation it opens. */
export interface OpenConversationOptions {
    /** Scroll to this message (a user message id or an assistant `messageId`) and mark it briefly,
     *  instead of landing at the latest message; ignored when the conversation has no such message. */
    messageId?: string
}

/** How {@link ChatPluginUiContext.newConversation} starts the fresh conversation (ADR 0261). */
export interface NewConversationOptions {
    /** The conversation the new one is started from — its parent. The fresh conversation's runs
     *  send it to the server (`forwardedProps.parent_conversation_id`), which keeps it when the
     *  conversation is created only if it is the writer's own live conversation, and the sidebar
     *  then lists the new one under it. */
    parentConversationId?: string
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
     * the ordinary state for `sidebar`: the rail only exists in the full variant, at ≥1024px — so
     * mounting into it is also what scopes a plugin's fetches to "the user can actually see this".
     * While the rail is collapsed to its icon strip the slot stays mounted and its entries show
     * their icons only (ADR 0230), so an entry should keep its icon meaningful on its own.
     */
    slots: {
        headerActions: HTMLElement | null
        /**
         * The centre of the widget header, between the brand/title and the action cluster —
         * for ONE compact, top-of-screen control such as the search plugin's trigger. Mounted
         * only in the full variant's header at ≥640px while no rail is (never in the compact
         * embedded header): where the rail is up, `navigation` takes this role. A plugin renders
         * into `navigation ?? headerCenter` and otherwise falls back to a workspace entry
         * (`sidebar ?? menu`) to stay reachable at every width. Keep what you render
         * short and single-line: the slot is capped at 28rem and centred, and the header's
         * own actions sit right of it.
         */
        headerCenter: HTMLElement | null
        /**
         * The rail's head, under "New conversation" — for ONE navigation control such as the
         * search trigger (ADR 0230). Mounted with the rail (full variant, ≥1024px), expanded or
         * collapsed; collapsed it is an icon strip, so what is portalled here should read as its
         * icon when `.agui-rail[data-collapsed]` hides `.agui-rail-label`.
         */
        navigation?: HTMLElement | null
        sidebar: HTMLElement | null
        /**
         * The header's overflow menu — mounted only while the sidebar rail is NOT (narrow
         * viewports, the embedded variant), so a plugin that places a
         * workspace entry renders it into `sidebar ?? menu` and is reachable at every width.
         */
        menu: HTMLElement | null
        /** Notices above the composer/read-only notice in both widget variants. */
        composerAbove: HTMLElement | null
        /**
         * Inside the composer's bar, beside Attach and before Send — for a compact *turn control*
         * (ADR 0142) that should sit next to the text box rather than above it: the skills
         * picker in its `composer` placement. Mounted only while the composer is (never in a
         * read-only conversation). Keep what goes here button-sized: the bar wraps on a narrow
         * column, and a popover it opens should open upward (`bottom-full`), over the transcript.
         */
        composerBar?: HTMLElement | null
        /**
         * Above the transcript, below the header, in both variants: it does not scroll with the
         * conversation, so what it holds stays in view (who shared a conversation with you). Takes
         * no space while empty; keep it to one short line.
         */
        conversationTop?: HTMLElement | null
        /**
         * A docked panel right of the transcript and below the header, in both variants: the transcript
         * shrinks to make room, so the conversation stays usable beside it (a document canvas,
         * an inspector). The slot has no width of its own — what a plugin portals in sets it —
         * and takes no space while empty. One plugin at a time should use it; on a narrow
         * viewport a plugin should prefer an overlay (`ShellSurface`) instead. While the history
         * panel replaces the transcript the slot stays mounted but hidden, so a portalled panel
         * keeps its state.
         */
        dock: HTMLElement | null
    }
    /**
     * The conversation column — the transcript (or the history panel in its place) and the
     * composer, between the rail and the dock — for an overlay to line up with rather than
     * render into: a dialog centred on the conversation instead of the viewport (the search
     * palette). Not a portal target. Null until mounted.
     */
    conversationColumn?: HTMLElement | null
    /** Thread a per-message feedback UI (thumbs) into the core timeline; `undefined` clears it.
     *  Single-slot by nature — the last plugin to set it wins. */
    setFeedback: (contribution: FeedbackContribution | undefined) => void
    /**
     * Put the timeline into selection mode (a checkbox at the head of every turn, the whole turn
     * clickable) and own the selected set; `undefined` ends it. One slot, the last plugin to set
     * it wins, and only the plugin that holds it can end it. The widget also ends it when the
     * conversation or session changes, the user signs out, or the plugin leaves the active list,
     * and refuses it in a read-only conversation (`readOnly`), whatever is contributed; each of
     * those calls the contribution's `onEnd`, so the plugin can take its own bar down.
     */
    setSelection: (contribution: SelectionContribution | undefined) => void
    /**
     * Add actions beside the thumbs under every finished assistant answer ("report this", "pin");
     * `undefined` or `[]` withdraws this plugin's. Unlike feedback it is not single-slot: each
     * plugin holds its own list and the widget shows every plugin's, in plugin order. Keep each
     * action's identity stable (build them once, not per render): a row re-renders when its own
     * visible actions change, not for the others'. `isVisible` is asked only when the timeline
     * renders, which your plugin's own state does not cause: when what it reads changes (a pin,
     * a report sent), call `setMessageActions` again — the same list is fine — and only the rows
     * whose answer changed re-render. The widget drops a plugin's list when the conversation
     * or session changes, on sign-out and when the plugin leaves; a plugin that wants its actions
     * on every conversation contributes again when `ctx` changes. Inert while `readOnly`.
     */
    setMessageActions: (actions: readonly MessageActionItem[] | undefined) => void
    /**
     * The merged renderers of every active plugin (the app's own blocks and custom-event cards).
     * A plugin's `Ui` is mounted outside the widget's `AguiProvider`, so a view that shows
     * timeline items — a preview of what will be sent — wraps them itself:
     * `<AguiProvider renderers={ctx.renderers} assetBaseUrl={ctx.apiUrl} assetHeaders={ctx.authHeaders}>`.
     * `undefined` when no plugin brings any, which `AguiProvider` reads as the built-ins.
     */
    renderers: AguiRenderers | undefined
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
    openConversation: (conversationId: string, options?: OpenConversationOptions) => Promise<boolean>
    /** The conversation listing exactly as the sidebar shows it — the titles this browser kept
     *  (ADR 0159) in place of the stored ones — for a plugin that offers conversations by title. */
    listConversations?: () => Promise<ConversationListing>
    /** Reload the conversation list, after a plugin changed something its rows show (a share). */
    refreshConversations?: () => void
    /** Leave the open conversation for a fresh one, as the header's compose button does; with
     *  `parentConversationId`, the fresh one is started as that conversation's child (ADR 0261). */
    newConversation?: (options?: NewConversationOptions) => void
    /** The host's address of a conversation (`ChatWidgetProps.conversationHref`); `null` when
     *  conversations have none. */
    conversationHref?: ((id: string) => string) | null
}

/**
 * The plugin context before it is sliced for one plugin: the widget binds each plugin's own
 * feature config, its own share of the slash menu and its claim on the selection slot by the
 * plugin's name. Widget-internal.
 */
export type SharedPluginContext = Omit<
    ChatPluginUiContext,
    'featureConfig' | 'setSlashCommands' | 'setSelection' | 'setMessageActions'
> & {
    contributeSlashCommands: (plugin: string, commands: readonly SlashCommand[] | undefined) => void
    contributeSelection: (plugin: string, contribution: SelectionContribution | undefined) => void
    contributeMessageActions: (
        plugin: string,
        actions: readonly MessageActionItem[] | undefined
    ) => void
}

/**
 * The `shell.requestOpen` id a sharing plugin answers with its share dialog for one conversation —
 * how the conversation list's Share reaches the same dialog as the plugin's own header action.
 * `detail` is a {@link ShareConversationRequest}.
 */
export const SHARE_CONVERSATION_REQUEST = 'shares.conversation'

export interface ShareConversationRequest {
    conversationId: string
    title: string | null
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
    /**
     * The extension id this plugin follows: it is active only while `ui.plugins` lists that id
     * (ADR 0248). For a host plugin that replaces an extension's UI (`name` and `feature` both its
     * id) or depends on one; a host plugin without it is always on.
     */
    feature?: string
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
 * are always on unless they name a `feature` the list leaves out, and an active
 * one wins a name collision; one that is off displaces nothing.
 */
export function activeChatPlugins(
    names: readonly string[],
    extra: ChatPlugin[] = []
): ChatPlugin[] {
    const followed = (plugin: ChatPlugin) => plugin.feature === undefined || names.includes(plugin.feature)
    const hosted = extra.filter(followed)
    const extraNames = new Set(extra.map((plugin) => plugin.name))
    const hostedNames = new Set(hosted.map((plugin) => plugin.name))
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
        .filter((plugin) => followed(plugin) && !hostedNames.has(plugin.name))
    return [...named, ...hosted]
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
        if (plugin.renderers?.describeDependents) {
            merged.describeDependents = plugin.renderers.describeDependents
        }
        if (plugin.renderers?.codeCopyLabels) {
            merged.codeCopyLabels = plugin.renderers.codeCopyLabels
        }
    }
    return merged.blocks ||
        merged.custom ||
        merged.conversationTitle ||
        merged.describeDependents ||
        merged.codeCopyLabels
        ? merged
        : undefined
}

/**
 * The composer's slash menu from every plugin's share (ADR 0158): commands first, then skills, each
 * in plugin order, a later plugin's entry replacing an earlier one of the same name in place. A
 * skill named like a command is left out: the server runs the command. Undefined when no plugin
 * contributes.
 */
export function mergeSlashCommands(
    order: readonly string[],
    contributions: Readonly<Record<string, readonly SlashCommand[]>>
): SlashCommand[] | undefined {
    const contributors = [
        ...order.filter((name) => Object.hasOwn(contributions, name)),
        ...Object.keys(contributions).filter((name) => !order.includes(name)),
    ]
    if (contributors.length === 0) return undefined
    const commands = new Map<string, SlashCommand>()
    const skills = new Map<string, SlashCommand>()
    for (const plugin of contributors) {
        for (const command of contributions[plugin]) (command.skill ? skills : commands).set(command.name, command)
    }
    return [...commands.values(), ...[...skills.values()].filter((skill) => !commands.has(skill.name))]
}

/** The namespaced copy of each contributed action, so merging again (another plugin contributed,
 *  the list was handed in again) hands the timeline the same objects and no row re-renders. */
const NAMESPACED = new WeakMap<MessageActionItem, MessageActionItem>()

function namespaced(plugin: string, action: MessageActionItem): MessageActionItem {
    const id = `${plugin}:${action.id}`
    const held = NAMESPACED.get(action)
    if (held?.id === id) return held
    const copy = { ...action, id }
    NAMESPACED.set(action, copy)
    return copy
}

/**
 * Every plugin's message actions as one list, in plugin order. An action's id is namespaced with
 * its plugin's name, so two plugins that both call theirs `report` do not collide; an action
 * merged again comes back as the same object. `undefined` when there is none, which the timeline
 * reads as no seam at all.
 */
export function mergeMessageActions(
    order: readonly string[],
    contributions: Readonly<Record<string, readonly MessageActionItem[]>>
): MessageActionItem[] | undefined {
    const merged = order
        .filter((name) => Object.hasOwn(contributions, name))
        .flatMap((name) => contributions[name].map((action) => namespaced(name, action)))
    return merged.length > 0 ? merged : undefined
}
