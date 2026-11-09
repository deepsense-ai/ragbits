/**
 * The planner's frontend plugin: the plan canvas docked beside the chat (the widget's `dock` slot,
 * a full-screen overlay below 1024px), a card in the transcript for every turn that changed a plan,
 * and a header action to bring a closed canvas back.
 *
 * The canvas shows the plan the open conversation is tied to — the plan it is home to, or the plan
 * whose section it deep-dives — so it follows the person from the plan into each deep dive and back.
 * The plan's conversation fills the sections; the person edits any of them on the canvas (every
 * edit carries the revision it was made against, so it never silently overwrites a newer version).
 * "Deep dive" on a section opens a fresh conversation and sends the launch message the server wrote
 * for it (`/workstream <id>` and the brief); that turn binds the conversation to the section.
 */
import './style.css'
import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react'
import { createPortal } from 'react-dom'
import type { CustomItem } from '@ragbits/agui'
import { useChatSelector } from '@ragbits/agui-react'
import { HeaderActionPortal, type ChatPlugin, type ChatPluginUiContext } from '@ragbits/chat'
import {
    PLAN_EVENT,
    PlanConflict,
    addSection,
    editPlan,
    editSection,
    launchMessage,
    readConversationPlan,
    removeSection,
    setStatus as putStatus,
    type ConversationPlan,
    type Plan,
    type Status,
    type Workstream,
} from './api'
import { getCanvasState, openCanvas, setCanvasState, useCanvasState } from './canvasState'
import { plannerEvents } from './events'
import { PlanCanvas, type CanvasActions, type SaveResult } from './PlanCanvas'
import { PlanCard, PlanIcon } from './PlanCard'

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

/** The newest plan change folded into the open conversation, as one comparable string. */
function lastChange(items: readonly { kind: string }[]): string {
    for (let index = items.length - 1; index >= 0; index -= 1) {
        const item = items[index] as CustomItem
        if (item.kind === 'custom' && item.name === PLAN_EVENT) {
            const data = item.data as { plan_id?: string; revision?: number; changes?: string[] }
            return `${data.plan_id}:${data.revision}:${data.changes?.length ?? 0}`
        }
    }
    return ''
}

/** `features.planner.enabled`: false while the planner is installed but off (`ragbits_planner.extension`). */
function enabled(featureConfig: unknown): boolean {
    return (featureConfig as { enabled?: unknown } | null | undefined)?.enabled === true
}

function PlannerUi({ ctx }: { ctx: ChatPluginUiContext }) {
    return enabled(ctx.featureConfig) ? <PlannerCanvasUi ctx={ctx} /> : null
}

function PlannerCanvasUi({ ctx }: { ctx: ChatPluginUiContext }) {
    const threadId = useChatSelector(ctx.store, (state) => state.conversation.threadId)
    const connection = useChatSelector(ctx.store, (state) => state.connection)
    const change = useChatSelector(ctx.store, (state) => lastChange(state.conversation.items))
    const empty = useChatSelector(ctx.store, (state) => state.conversation.items.length === 0)
    const closedIn = useCanvasState((state) => state.closedIn)
    const tick = useCanvasState((state) => state.tick)
    const pendingLaunch = useCanvasState((state) => state.pendingLaunch)
    const wide = useWide()
    const [data, setData] = useState<ConversationPlan | null>(null)
    // The plan a just-started workstream conversation shows until its first turn binds it on the server.
    const [launched, setLaunched] = useState<ConversationPlan | null>(null)
    const launchedThread = useRef<string | null>(null)
    const [busy, setBusy] = useState(false)
    const api = useMemo(
        () => ({ apiUrl: ctx.apiUrl, authHeaders: ctx.authHeaders, onAuthError: ctx.onAuthError }),
        [ctx.apiUrl, ctx.authHeaders, ctx.onAuthError]
    )
    const shared = ctx.sharedWithMe

    // Read the open conversation's plan: on opening it, after every run, on every plan change.
    useEffect(() => {
        if (!threadId || shared) {
            setData(null)
            return
        }
        let cancelled = false
        readConversationPlan(api, threadId)
            .then((value) => !cancelled && setData(value))
            .catch(() => !cancelled && setData(null))
        return () => {
            cancelled = true
        }
    }, [api, threadId, shared, connection === 'idle', change, tick])

    // A launch shows its plan until the server has bound the conversation, or the reader moves on.
    useEffect(() => {
        if (!launched) return
        if (threadId && launchedThread.current === null) launchedThread.current = threadId
        if (data || (threadId && launchedThread.current !== threadId)) {
            setLaunched(null)
            launchedThread.current = null
        }
    }, [launched, threadId, data])

    // A plan changed live in this conversation: bring the canvas back if it was closed.
    useEffect(() => {
        if (change && connection === 'streaming') openCanvas()
    }, [change, connection])

    // The fresh conversation a launch asked for is up: send its first message.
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
        async (workstream: Workstream) => {
            if (!shown || !ctx.newConversation) return
            setBusy(true)
            try {
                const message = await launchMessage(api, shown.plan.plan_id, workstream.id)
                setLaunched({ plan: shown.plan, role: 'workstream', workstream_id: workstream.id })
                launchedThread.current = null
                setCanvasState({ pendingLaunch: message, closedIn: null })
                ctx.newConversation()
            } catch {
                // The canvas stays as it was; the next read shows the plan as the server has it.
            } finally {
                setBusy(false)
            }
        },
        [api, ctx, shown]
    )

    const show = useCallback((plan: Plan) => {
        setData((current) => (current ? { ...current, plan } : current))
        setLaunched((current) => (current ? { ...current, plan } : current))
    }, [])

    /** One edit against the plan as shown: the server's plan on success; on a conflict, read it again. */
    const save = useCallback(
        async (edit: (plan: Plan) => Promise<Plan>): Promise<SaveResult> => {
            if (!shown) return 'failed'
            try {
                show(await edit(shown.plan))
                return 'saved'
            } catch (error) {
                setCanvasState({ tick: getCanvasState().tick + 1 })
                return error instanceof PlanConflict ? 'conflict' : 'failed'
            }
        },
        [shown, show]
    )

    const actions: CanvasActions = useMemo(
        () => ({
            deepDive: (workstream) => void start(workstream),
            openConversation: (conversationId) => void ctx.openConversation(conversationId),
            setStatus: (workstream: Workstream, status: Status) => {
                if (!shown) return
                void putStatus(api, shown.plan.plan_id, workstream.id, status)
                    .then(show)
                    .catch(() => setCanvasState({ tick: getCanvasState().tick + 1 }))
            },
            editPlan: (fields) => save((plan) => editPlan(api, plan, fields)),
            editSection: (workstream, fields) => save((plan) => editSection(api, plan, workstream.id, fields)),
            addSection: (title, brief) => save((plan) => addSection(api, plan, title, brief)),
            removeSection: (workstream) => save((plan) => removeSection(api, plan, workstream.id)),
            close: () => setCanvasState({ closedIn: threadId ?? '' }),
        }),
        [api, ctx, save, show, shown, start, threadId]
    )

    if (!shown) return null
    const panel = visible ? (
        <PlanCanvas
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
                        data-testid="planner-header-action"
                        onClick={openCanvas}
                        title={`Show the plan “${shown.plan.title}”`}
                        aria-label="Show the plan"
                    >
                        <PlanIcon />
                    </button>
                </HeaderActionPortal>
            )}
            {panel && (wide ? ctx.slots.dock && createPortal(panel, ctx.slots.dock) : createPortal(panel, document.body))}
        </>
    )
}

/** The planner plugin, registered under the extension's id (`planner`). */
export const plannerPlugin: ChatPlugin = {
    name: 'planner',
    events: plannerEvents,
    renderers: { custom: { [PLAN_EVENT]: PlanCard } },
    Ui: PlannerUi,
}

export default plannerPlugin
export * from './api'
export { PlanCanvas } from './PlanCanvas'
export { PlanCard } from './PlanCard'
