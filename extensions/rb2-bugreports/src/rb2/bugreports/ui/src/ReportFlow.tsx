/**
 * The report flow: select turns on the real transcript, see exactly what the reviewers will
 * receive, send, and get a receipt.
 *
 *   idle --Report--> selecting --Next--> composing --Send--> sent
 *                      |  ^                |  ^
 *                      |  +----Back--------+  +-- failure: the draft stays
 *                      +--Cancel--> idle
 *
 * `selecting` puts the widget's own transcript in selection mode (`ctx.setSelection`) and shows
 * a bar above the composer; `composing` and `sent` live in one wide `panel` surface. The draft
 * (kind, description, selection) is held per conversation, so closing the panel or leaving
 * selection mode loses nothing; it is cleared by a successful send or an explicit cancel.
 */
import { useCallback, useEffect, useMemo, useState } from 'react'
import { createPortal } from 'react-dom'
import { HistoryApiError, HistoryClient, turnOfMessage, type BugReportFiled } from '@ragbits/agui'
import { useChatSelector } from '@ragbits/agui-react'
import { HeaderAction, HeaderActionPortal, ShellSurface, type ChatPluginUiContext } from '@ragbits/chat'
import { ComposeView } from './ComposeView'
import { draftKey, withSelection, type ReportDraft } from './draft'
import { historyExcerptPreview, type ExcerptPreviewSource } from './excerpt'
import { describeFailure } from './failure'
import { ReportReceipt } from './ReportReceipt'
import { orderedSelection, useTurnSelection, MAX_SELECTED } from './selection'
import { SelectionBar } from './SelectionBar'

type Phase = 'idle' | 'selecting' | 'composing' | 'sent'

const DEFAULT_CONSENT = 'I agree to share these messages with the people who review reports.'
const DEFAULT_KINDS = ['bug', 'feedback']
const DEFAULT_MAX_CHARS = 10000
/** The id this plugin's "report this answer" entry holds in the widget's message actions. */
export const MESSAGE_ACTION_ID = 'bugreports.report'

export interface ReportFlowConfig {
    kinds: string[]
    maxChars: number | undefined
    consentLabel: string | undefined
    /** The server previews the excerpt a selection would share (`features.bugreports.excerpt_preview`). */
    excerptPreview: boolean
    /** *Report this answer* under each answer (`features.bugreports.message_action`); on unless false. */
    messageAction?: boolean
}

export interface ReportFlowProps {
    ctx: ChatPluginUiContext
    config: ReportFlowConfig
    /** Where the preview comes from, where the server has one; the default calls its preview route. */
    previewSource?: ExcerptPreviewSource
}

interface Started {
    phase: Phase
    /** The conversation the flow was started in; `null` is a report about the app itself. */
    conversationId: string | null
    /** The run in flight when it started: a report is triageable by it. */
    runId: string | null
}

const IDLE: Started = { phase: 'idle', conversationId: null, runId: null }

export function ReportFlow({ ctx, config, previewSource }: ReportFlowProps) {
    const client = useMemo(
        () => new HistoryClient({ baseUrl: ctx.apiUrl, headers: ctx.authHeaders }),
        [ctx.apiUrl, ctx.authHeaders]
    )
    // No preview route without `excerpt_preview`: asking it would 404 and block every selection.
    const source = useMemo(
        () => (config.excerptPreview ? (previewSource ?? historyExcerptPreview(client, ctx.onAuthError)) : null),
        [config.excerptPreview, previewSource, client, ctx.onAuthError]
    )
    const kinds = config.kinds.length ? config.kinds : DEFAULT_KINDS
    const maxChars = config.maxChars ?? DEFAULT_MAX_CHARS

    const threadId = useChatSelector(ctx.store, (state) => state.conversation.threadId)
    const items = useChatSelector(ctx.store, (state) => state.conversation.items)
    const streaming = useChatSelector(ctx.store, (state) => state.connection === 'streaming')
    const available = !ctx.readOnly && !ctx.sharedWithMe

    const [started, setStarted] = useState<Started>(IDLE)
    const [drafts, setDrafts] = useState<Record<string, ReportDraft>>({})
    const [submitting, setSubmitting] = useState(false)
    const [failure, setFailure] = useState<string | null>(null)
    const [filed, setFiled] = useState<BugReportFiled | null>(null)

    // The flow belongs to the conversation it started in, and to a conversation that can be reported
    // from: anything else ends it (the draft stays).
    const live = started.phase !== 'idle' && available && started.conversationId === threadId
    const phase: Phase = live ? started.phase : 'idle'
    const key = draftKey(started.conversationId)
    const emptyDraft: ReportDraft = useMemo(
        () => ({ kind: kinds[0], description: '', consent: false, selected: new Set() }),
        [kinds]
    )
    const draft = drafts[key] ?? emptyDraft

    const patchDraft = useCallback(
        (patch: Partial<ReportDraft>) => setDrafts((held) => ({ ...held, [key]: { ...(held[key] ?? emptyDraft), ...patch } })),
        [key, emptyDraft]
    )
    const setSelected = useCallback(
        (selected: ReadonlySet<string>) =>
            setDrafts((held) => ({ ...held, [key]: withSelection(held[key] ?? emptyDraft, selected) })),
        [key, emptyDraft]
    )

    const selection = useTurnSelection({
        items,
        active: phase === 'selecting',
        selected: draft.selected,
        onChange: setSelected,
    })
    const selectedIds = useMemo(() => orderedSelection(selection.order, draft.selected), [selection.order, draft.selected])

    // The transcript's checkboxes, for as long as the flow is selecting. When the widget ends the
    // selection itself (a session change, sign-out, read-only), the flow ends with it, so the bar
    // does not stay up with no checkboxes behind it; the draft stays.
    const selecting = phase === 'selecting'
    const { setSelection } = ctx
    useEffect(() => {
        if (selecting) setSelection({ api: selection.api, selected: draft.selected, onEnd: () => setStarted(IDLE) })
    }, [selecting, setSelection, selection.api, draft.selected])
    useEffect(() => {
        if (!selecting) return
        return () => setSelection(undefined)
    }, [selecting, setSelection])

    // A run starting would move the transcript under the reader's selection.
    useEffect(() => {
        if (streaming && started.phase === 'selecting') setStarted(IDLE)
    }, [streaming, started.phase])

    const start = useCallback(
        (fromMessageId?: string) => {
            if (!available || streaming) return
            const { threadId: conversationId, runId } = ctx.store.getState().conversation
            setFailure(null)
            setFiled(null)
            const withTranscript = conversationId !== null && selection.order.length > 0
            if (withTranscript && fromMessageId !== undefined) {
                // Reporting one answer selects its whole turn: the answer and the request it answers.
                const turn = turnOfMessage(items, fromMessageId)
                const turnId = turn?.stored ? turn.id : null
                if (turnId !== null && selection.order.includes(turnId)) {
                    setDrafts((held) => {
                        const current = held[draftKey(conversationId)] ?? emptyDraft
                        return { ...held, [draftKey(conversationId)]: withSelection(current, new Set([...current.selected, turnId])) }
                    })
                }
            }
            setStarted({ phase: withTranscript ? 'selecting' : 'composing', conversationId, runId })
        },
        [available, streaming, ctx.store, selection.order, items, emptyDraft]
    )

    // "Report this answer" beside each answer, where the widget offers per-message actions and the
    // application has not turned it off.
    const { setMessageActions } = ctx
    const messageAction = config.messageAction !== false
    useEffect(() => {
        if (!messageAction) return
        setMessageActions([
            {
                id: MESSAGE_ACTION_ID,
                label: 'Report this answer',
                icon: 'flag',
                onSelect: (messageId: string) => start(messageId),
                isVisible: () => available && !streaming,
            },
        ])
        return () => setMessageActions(undefined)
    }, [messageAction, setMessageActions, start, available, streaming])

    const end = useCallback(() => setStarted(IDLE), [])
    const discard = useCallback(() => {
        setDrafts(({ [key]: _gone, ...rest }) => rest)
        setFailure(null)
        end()
    }, [key, end])
    const closePanel = useCallback(() => {
        setFailure(null)
        end()
    }, [end])

    const choose = useCallback(() => {
        setFailure(null)
        setStarted((held) => ({ ...held, phase: 'selecting' }))
    }, [])

    const send = useCallback(async () => {
        setSubmitting(true)
        setFailure(null)
        try {
            const result = await client.reportBug({
                kind: draft.kind,
                description: draft.description.trim(),
                // Straight from the flow, with no `?? threadId` fallback: a null conversation means
                // the user filed a report about the app itself, and nothing is attached.
                conversationId: started.conversationId,
                includeConversation: selectedIds.length > 0,
                messageIds: selectedIds,
                diagnostics: {
                    run_id: started.runId ?? undefined,
                    url: window.location.href,
                    user_agent: navigator.userAgent,
                    viewport: `${window.innerWidth}x${window.innerHeight}`,
                },
            })
            setDrafts(({ [key]: _sent, ...rest }) => rest)
            setFiled(result)
            setStarted((held) => ({ ...held, phase: 'sent' }))
        } catch (error) {
            if (error instanceof HistoryApiError && error.status === 401) ctx.onAuthError()
            setFailure(describeFailure(error, { turns: selection.turns, selected: selectedIds }))
        } finally {
            setSubmitting(false)
        }
    }, [client, ctx, draft, key, selectedIds, selection.turns, started.conversationId, started.runId])

    const view = useCallback(
        async (conversationId: string) => {
            const opened = await ctx.openConversation(conversationId)
            if (opened) end()
            return opened
        },
        [ctx, end]
    )

    const removeTurns = useCallback(
        (ids: string[]) => setSelected(new Set([...draft.selected].filter((id) => !ids.includes(id)))),
        [draft.selected, setSelected]
    )

    const all = useCallback(
        () => setSelected(new Set(selection.order.slice(-MAX_SELECTED))),
        [selection.order, setSelected]
    )
    const last = useCallback(() => setSelected(new Set(selection.order.slice(-1))), [selection.order, setSelected])
    const none = useCallback(() => setSelected(new Set()), [setSelected])

    return (
        <>
            {/* A conversation action (ADR 0142): the report is about this conversation. */}
            {available && (
                <HeaderActionPortal ctx={ctx}>
                    <HeaderAction
                        icon="bug"
                        label="Report"
                        tone="danger"
                        testId="bugreports-header-action"
                        disabled={streaming}
                        onPress={() => start()}
                    />
                </HeaderActionPortal>
            )}
            {selecting &&
                ctx.slots.composerAbove &&
                createPortal(
                    <SelectionBar
                        count={selectedIds.length}
                        hasUnselectable={selection.turns.some((turn) => !turn.selectable)}
                        onAll={all}
                        onLast={last}
                        onNone={none}
                        onCancel={discard}
                        onNext={() => setStarted((held) => ({ ...held, phase: 'composing' }))}
                    />,
                    ctx.slots.composerAbove
                )}
            <ShellSurface
                shell={ctx.shell}
                kind="panel"
                id="bugreports.report"
                open={phase === 'composing' || phase === 'sent'}
                onClose={phase === 'sent' ? discard : closePanel}
                title={phase === 'sent' ? 'Report sent' : 'Report a bug or share feedback'}
                subtitle={phase === 'sent' ? undefined : 'Tell the team what went wrong or what you would like to see.'}
                dismissable={!submitting}
                testId="bugreports-panel"
            >
                {phase === 'sent' && filed ? (
                    <ReportReceipt
                        externalRef={filed.external_ref}
                        sharedConversationId={filed.shared_conversation_id}
                        onView={view}
                        onTakeBack={(id) => client.delete(id)}
                        onClose={discard}
                    />
                ) : (
                    <ComposeView
                        kinds={kinds}
                        maxLength={maxChars}
                        consentLabel={config.consentLabel ?? DEFAULT_CONSENT}
                        draft={draft}
                        onChange={(patch) => (patch.selected ? setSelected(patch.selected) : patchDraft(patch))}
                        conversationId={started.conversationId}
                        selectedIds={selectedIds}
                        turns={selection.turns}
                        source={source}
                        renderers={ctx.renderers}
                        assetBaseUrl={ctx.apiUrl}
                        assetHeaders={ctx.authHeaders}
                        submitting={submitting}
                        failure={failure}
                        onBack={started.conversationId !== null && selection.order.length > 0 ? choose : undefined}
                        onSend={send}
                        onDiscard={discard}
                        onRemove={removeTurns}
                    />
                )}
            </ShellSurface>
        </>
    )
}
