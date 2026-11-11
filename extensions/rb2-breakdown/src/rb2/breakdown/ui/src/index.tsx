/**
 * The breakdown's frontend plugin: the breakdown canvas docked beside the chat (the widget's `dock`
 * slot, a full-screen overlay below 1024px), a card in the transcript for every turn that changed a
 * breakdown, and a header action to bring a closed canvas back.
 *
 * The canvas shows the breakdown the open conversation is tied to — the one it is home to, or the one
 * whose section it deep-dives — so it follows the person into each deep dive and back. The home
 * conversation fills the sections; the person edits any of them on the canvas (every edit carries the
 * revision it was made against, so it never silently overwrites a newer version). A structured section
 * is drawn by the AG-UI widget its template names (`renderers.custom[widget]`), so the application's
 * own plugin supplies it. "Deep dive" on a section opens a child conversation of the breakdown's home —
 * nested under it in the sidebar — and sends the launch message the server wrote for it
 * (`/deep-dive <id>` and the brief); that turn binds the conversation to the section.
 *
 * When the person may start a breakdown, the plugin offers `/breakdown` in the composer's menu
 * (ADR 0126) from the entry the server publishes in `features.breakdown.command`; the server reads the
 * command off the message itself.
 */
import './style.css'
import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react'
import { createPortal } from 'react-dom'
import type { CustomItem } from '@ragbits/agui'
import { useChatSelector } from '@ragbits/agui-react'
import { HeaderActionPortal, type ChatPlugin, type ChatPluginUiContext, type SlashCommand } from '@ragbits/chat'
import {
    BREAKDOWN_EVENT,
    BreakdownConflict,
    BreakdownRefused,
    addSection,
    editBreakdown,
    editSection,
    launchDeepDive,
    readConversationBreakdown,
    removeSection,
    setStatus as putStatus,
    type Breakdown,
    type ConversationBreakdown,
    type Section,
    type Status,
} from './api'
import { BreakdownCanvas, type CanvasActions, type SaveResult } from './BreakdownCanvas'
import { BreakdownCard, BreakdownIcon } from './BreakdownCard'
import { getCanvasState, openCanvas, setCanvasState, useCanvasState } from './canvasState'
import { breakdownEvents } from './events'

const WIDE = '(min-width: 1024px)'

function subscribeWide(listener: () => void): () => void {
    if (typeof window === 'undefined' || !window.matchMedia) return () => {}
    const query = window.matchMedia(WIDE)
    query.addEventListener('change', listener)
    return () => query.removeEventListener('change', listener)
}

function useWide(): boolean {
    return useSyncExternalStore(
        subscribeWide,
        () => (typeof window === 'undefined' || !window.matchMedia ? true : window.matchMedia(WIDE).matches),
        () => true
    )
}

/** The newest breakdown change folded into the open conversation, as one comparable string. */
function lastChange(items: readonly { kind: string }[]): string {
    for (let index = items.length - 1; index >= 0; index -= 1) {
        const item = items[index] as CustomItem
        if (item.kind === 'custom' && item.name === BREAKDOWN_EVENT) {
            const data = item.data as { breakdown_id?: string; revision?: number; changes?: string[] }
            return `${data.breakdown_id}:${data.revision}:${data.changes?.length ?? 0}`
        }
    }
    return ''
}

/** `features.breakdown.enabled`: false while breakdowns are installed but off (`ragbits_breakdown.extension`). */
function enabled(featureConfig: unknown): boolean {
    return (featureConfig as { enabled?: unknown } | null | undefined)?.enabled === true
}

/** `features.breakdown.command`: the `/breakdown` menu entry, or none when no mode is user-startable. */
function command(featureConfig: unknown): SlashCommand | null {
    const entry = (featureConfig as { command?: unknown } | null | undefined)?.command
    if (typeof entry !== 'object' || entry === null) return null
    const { name, description, hint } = entry as Record<string, unknown>
    if (typeof name !== 'string' || !name) return null
    return {
        name,
        description: typeof description === 'string' ? description : '',
        hint: typeof hint === 'string' && hint ? hint : undefined,
    }
}

function BreakdownUi({ ctx }: { ctx: ChatPluginUiContext }) {
    const on = enabled(ctx.featureConfig)
    const entry = on ? command(ctx.featureConfig) : null
    const { setSlashCommands } = ctx
    const name = entry?.name
    const description = entry?.description
    const hint = entry?.hint
    useEffect(() => {
        if (!name) return
        setSlashCommands([{ name, description: description ?? '', hint }])
        return () => setSlashCommands(undefined)
    }, [setSlashCommands, name, description, hint])
    return on ? <BreakdownCanvasUi ctx={ctx} /> : null
}

function BreakdownCanvasUi({ ctx }: { ctx: ChatPluginUiContext }) {
    const threadId = useChatSelector(ctx.store, (state) => state.conversation.threadId)
    const connection = useChatSelector(ctx.store, (state) => state.connection)
    const change = useChatSelector(ctx.store, (state) => lastChange(state.conversation.items))
    const empty = useChatSelector(ctx.store, (state) => state.conversation.items.length === 0)
    const closedIn = useCanvasState((state) => state.closedIn)
    const tick = useCanvasState((state) => state.tick)
    const pendingLaunch = useCanvasState((state) => state.pendingLaunch)
    const wide = useWide()
    const [data, setData] = useState<ConversationBreakdown | null>(null)
    // The breakdown a just-started deep dive shows until its first turn binds it on the server.
    const [launched, setLaunched] = useState<ConversationBreakdown | null>(null)
    const launchedThread = useRef<string | null>(null)
    const [busy, setBusy] = useState(false)
    const api = useMemo(
        () => ({ apiUrl: ctx.apiUrl, authHeaders: ctx.authHeaders, onAuthError: ctx.onAuthError }),
        [ctx.apiUrl, ctx.authHeaders, ctx.onAuthError]
    )
    const shared = ctx.sharedWithMe

    // Read the open conversation's breakdown: on opening it, after every run, on every change.
    useEffect(() => {
        if (!threadId || shared) {
            setData(null)
            return
        }
        let cancelled = false
        readConversationBreakdown(api, threadId)
            .then((value) => !cancelled && setData(value))
            .catch(() => !cancelled && setData(null))
        return () => {
            cancelled = true
        }
    }, [api, threadId, shared, connection === 'idle', change, tick])

    // A launch shows its breakdown until the server has bound the conversation, or the reader moves on.
    useEffect(() => {
        if (!launched) return
        if (threadId && launchedThread.current === null) launchedThread.current = threadId
        if (data || (threadId && launchedThread.current !== threadId)) {
            setLaunched(null)
            launchedThread.current = null
        }
    }, [launched, threadId, data])

    // The breakdown changed live in this conversation: bring the canvas back if it was closed.
    useEffect(() => {
        if (change && connection === 'streaming') openCanvas()
    }, [change, connection])

    // The child conversation a launch asked for is up: send its first message.
    useEffect(() => {
        if (!pendingLaunch || !empty || threadId) return
        if (ctx.store.sendMessage(pendingLaunch)) setCanvasState({ pendingLaunch: null })
    }, [ctx.store, pendingLaunch, empty, threadId])

    const shown = data ?? launched
    const visible = !!shown && closedIn !== (threadId ?? '')
    useEffect(() => {
        if (getCanvasState().open !== visible) setCanvasState({ open: visible })
    }, [visible])

    const start = useCallback(
        async (section: Section) => {
            if (!shown || !ctx.newConversation) return
            setBusy(true)
            try {
                const launch = await launchDeepDive(api, shown.breakdown.breakdown_id, section.id)
                setLaunched({ breakdown: shown.breakdown, role: 'deep_dive', section_id: section.id })
                launchedThread.current = null
                setCanvasState({ pendingLaunch: launch.message, closedIn: null })
                // A child of the breakdown's home: the sidebar nests it there (ADR 0261).
                ctx.newConversation({ parentConversationId: launch.parentConversationId })
            } catch {
                // The canvas stays as it was; the next read shows the breakdown as the server has it.
            } finally {
                setBusy(false)
            }
        },
        [api, ctx, shown]
    )

    const show = useCallback((breakdown: Breakdown) => {
        setData((current) => (current ? { ...current, breakdown } : current))
        setLaunched((current) => (current ? { ...current, breakdown } : current))
    }, [])

    /** One edit against the breakdown as shown: the server's on success; on a conflict, read it again. */
    const save = useCallback(
        async (edit: (breakdown: Breakdown) => Promise<Breakdown>): Promise<SaveResult> => {
            if (!shown) return 'failed'
            try {
                show(await edit(shown.breakdown))
                return 'saved'
            } catch (error) {
                if (error instanceof BreakdownRefused) return { refused: error.message }
                setCanvasState({ tick: getCanvasState().tick + 1 })
                return error instanceof BreakdownConflict ? 'conflict' : 'failed'
            }
        },
        [shown, show]
    )

    const actions: CanvasActions = useMemo(
        () => ({
            deepDive: (section) => void start(section),
            openConversation: (conversationId) => void ctx.openConversation(conversationId),
            setStatus: (section: Section, status: Status) => {
                if (!shown) return
                void putStatus(api, shown.breakdown.breakdown_id, section.id, status)
                    .then(show)
                    .catch(() => setCanvasState({ tick: getCanvasState().tick + 1 }))
            },
            editBreakdown: (fields) => save((breakdown) => editBreakdown(api, breakdown, fields)),
            editSection: (section, fields) => save((breakdown) => editSection(api, breakdown, section.id, fields)),
            addSection: (title, brief) => save((breakdown) => addSection(api, breakdown, title, brief)),
            removeSection: (section) => save((breakdown) => removeSection(api, breakdown, section.id)),
            close: () => setCanvasState({ closedIn: threadId ?? '' }),
        }),
        [api, ctx, save, show, shown, start, threadId]
    )

    if (!shown) return null
    const panel = visible ? (
        <BreakdownCanvas
            data={shown}
            openConversationId={threadId}
            busy={busy || connection === 'streaming' || !ctx.newConversation}
            readOnly={ctx.readOnly}
            overlay={!wide}
            actions={actions}
        />
    ) : null
    return (
        <>
            {!visible && (
                <HeaderActionPortal ctx={ctx}>
                    <button
                        type="button"
                        className="agui-button"
                        data-variant="light"
                        data-testid="breakdown-header-action"
                        onClick={openCanvas}
                        title={`Show the breakdown “${shown.breakdown.title}”`}
                        aria-label="Show the breakdown"
                    >
                        <BreakdownIcon />
                    </button>
                </HeaderActionPortal>
            )}
            {panel && (wide ? ctx.slots.dock && createPortal(panel, ctx.slots.dock) : createPortal(panel, document.body))}
        </>
    )
}

/** The breakdown plugin, registered under the extension's id (`breakdown`). */
export const breakdownPlugin: ChatPlugin = {
    name: 'breakdown',
    events: breakdownEvents,
    renderers: { custom: { [BREAKDOWN_EVENT]: BreakdownCard } },
    Ui: BreakdownUi,
}

export default breakdownPlugin
export * from './api'
export { BreakdownCanvas } from './BreakdownCanvas'
export { BreakdownCard } from './BreakdownCard'
