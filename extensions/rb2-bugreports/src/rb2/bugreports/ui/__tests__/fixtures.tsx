/**
 * A stand-in for the widget around the report flow: a transcript with the real selection seam, the
 * slots the flow portals into, and a store that can be told to stream. The preview source is a
 * fake that answers in `read_conversation` shape, the way the server's preview route will.
 */
import { useCallback, useMemo, useRef, useState } from 'react'
import { vi } from 'vitest'
import { foldLog, type AguiEvent, type LogEntry, type ReplayTurn } from '@ragbits/agui'
import { AguiProvider, ConversationView, useChatSelector } from '@ragbits/agui-react'
import { ShellSurfaces, type ChatPluginUiContext, type SelectionContribution } from '@ragbits/chat'
import { ReportFlow, type ReportFlowConfig } from '../src/ReportFlow'
import type { ExcerptPreviewSource } from '../src/excerpt'

export type StoreState = {
    conversation: { threadId: string | null; runId: string | null; items: ReturnType<typeof foldLog>['items'] }
    connection: 'idle' | 'streaming'
}

export class FakeStore {
    private listeners = new Set<() => void>()
    private snapshot: StoreState
    constructor(threadId: string | null, log: LogEntry[]) {
        this.snapshot = { conversation: { threadId, runId: 'r1', items: foldLog(log).items }, connection: 'idle' }
    }
    getState = () => this.snapshot
    subscribe = (listener: () => void) => {
        this.listeners.add(listener)
        return () => this.listeners.delete(listener)
    }
    set(patch: Partial<StoreState>) {
        this.snapshot = { ...this.snapshot, ...patch }
        this.listeners.forEach((listener) => listener())
    }
}

const run = (id: string, text: string): AguiEvent[] =>
    [
        { type: 'RUN_STARTED', threadId: 'c1', runId: `run-${id}` },
        { type: 'TEXT_MESSAGE_START', messageId: `a-${id}` },
        { type: 'TEXT_MESSAGE_CONTENT', messageId: `a-${id}`, delta: text },
        { type: 'TEXT_MESSAGE_END', messageId: `a-${id}` },
        { type: 'RUN_FINISHED', threadId: 'c1', runId: `run-${id}` },
    ] as AguiEvent[]

export const TRANSCRIPT: LogEntry[] = [
    { type: 'USER_MESSAGE', id: 'u1', content: 'question one' },
    ...run('1', 'answer one'),
    { type: 'USER_MESSAGE', id: 'u2', content: 'question two' },
    ...run('2', 'answer two'),
    { type: 'USER_MESSAGE', id: 'u3', content: 'question three' },
    ...run('3', 'answer three'),
]

/** What the preview route answers for a turn: the user message and the allowlisted events. */
export const previewTurn = (n: number): ReplayTurn => ({
    turn_index: n - 1,
    user: { message_id: `u${n}`, content: `question ${['', 'one', 'two', 'three'][n]}` },
    events: run(String(n), `answer ${['', 'one', 'two', 'three'][n]}`),
})

export function fakePreview(): ExcerptPreviewSource & { preview: ReturnType<typeof vi.fn> } {
    return {
        preview: vi.fn(async (_id: string, ids: readonly string[]) =>
            [1, 2, 3].filter((n) => ids.includes(`u${n}`)).map(previewTurn)
        ),
    }
}

export const CONFIG: ReportFlowConfig = {
    kinds: ['bug', 'feedback'],
    maxChars: 200,
    consentLabel: 'I agree to share these.',
    excerptPreview: true,
}

export interface HostProps {
    store: FakeStore
    source: ExcerptPreviewSource
    config?: ReportFlowConfig
    readOnly?: boolean
    sharedWithMe?: boolean
    openConversation?: (id: string) => Promise<boolean>
    onMessageActions?: (actions: unknown) => void
    /** Sees every selection contribution, as the widget does (to end one with its `onEnd`). */
    onSelection?: (contribution: SelectionContribution | undefined) => void
}

export function Host({
    store,
    source,
    config = CONFIG,
    readOnly = false,
    sharedWithMe = false,
    openConversation = async () => true,
    onMessageActions,
    onSelection,
}: HostProps) {
    const [header, setHeader] = useState<HTMLElement | null>(null)
    const [composer, setComposer] = useState<HTMLElement | null>(null)
    const [selection, setSelection] = useState<SelectionContribution | undefined>()
    const shell = useMemo(() => new ShellSurfaces(), [])
    const items = useChatSelector(store as never, (state: StoreState) => state.conversation.items)
    const onSelectionRef = useRef(onSelection)
    onSelectionRef.current = onSelection
    const setSelectionStable = useCallback((next: SelectionContribution | undefined) => {
        onSelectionRef.current?.(next)
        setSelection(next)
    }, [])
    const ctx = {
        apiUrl: 'http://api.test',
        authHeaders: { Authorization: 'Bearer t' },
        variant: 'full',
        store,
        uiConfig: {},
        scopes: null,
        featureConfig: { enabled: true, selection: true, excerpt_preview: config.excerptPreview },
        readOnly,
        sharedWithMe,
        openedConversation: null,
        slots: { headerActions: header, headerCenter: null, sidebar: null, menu: null, composerAbove: composer },
        setFeedback: () => {},
        setSelection: setSelectionStable,
        renderers: undefined,
        setSlashCommands: () => {},
        onAuthError: vi.fn(),
        shell,
        openConversation,
        setMessageActions: onMessageActions ?? (() => {}),
    } as unknown as ChatPluginUiContext
    return (
        <div className="relative">
            <div ref={setHeader} />
            <AguiProvider>
                <ConversationView items={items} selection={selection?.api} selected={selection?.selected} />
            </AguiProvider>
            <div ref={setComposer} />
            <ReportFlow ctx={ctx} config={config} previewSource={source} />
        </div>
    )
}
