/**
 * The optional 0–5 rating of a whole conversation, offered to its owner once an
 * assistant has answered — a quiet strip above the composer, never a dialog. Five stars and an
 * explicit zero (0 is a rating, distinct from "unrated"), a separate "Clear" that makes the
 * conversation unrated again, and a polite status line for saving / saved / failed.
 *
 * The server is the gate: it refuses every write while the application has not opted in, and
 * answers a share recipient as if the conversation did not exist. This control only mirrors that
 * (rendered for the owner, while `features.feedback.conversation_rating.enabled`).
 */
import { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { createApiTransport, requireApiSuccess, type ConversationRating } from '@ragbits/agui'
import { useChatSelector } from '@ragbits/agui-react'
import type { ChatPluginUiContext } from '@ragbits/chat'

export interface ConversationRatingConfig {
    min: number
    max: number
}

/** `features.feedback.conversation_rating` — `undefined` unless the server says it is enabled. */
export function parseConversationRatingConfig(featureConfig: unknown): ConversationRatingConfig | undefined {
    const raw = (featureConfig ?? {}) as { conversation_rating?: { enabled?: unknown; min?: unknown; max?: unknown } }
    const entry = raw.conversation_rating
    if (!entry || entry.enabled !== true) return undefined
    const min = Number.isInteger(entry.min) ? (entry.min as number) : 0
    const max = Number.isInteger(entry.max) ? (entry.max as number) : 5
    return max > min ? { min, max } : undefined
}

type Status = 'idle' | 'saving' | 'saved' | 'cleared' | 'error'

function ratingPath(conversationId: string): string {
    // The server routes the id as a path segment; encoding keeps a `/` inside it one segment.
    return `/api/feedback/conversations/${encodeURIComponent(conversationId)}/rating`
}

function choiceLabel(value: number, max: number): string {
    return value === 0 ? `0 out of ${max} — no stars` : `${value} out of ${max} star${value === 1 ? '' : 's'}`
}

const STATUS_TEXT: Record<Status, string> = {
    idle: '',
    saving: 'Saving your rating…',
    saved: 'Rating saved.',
    cleared: 'Rating cleared.',
    error: "Couldn't save your rating. Try again.",
}

export function ConversationRatingControl({
    ctx,
    config,
}: {
    ctx: ChatPluginUiContext
    config: ConversationRatingConfig
}) {
    const threadId = useChatSelector(ctx.store, (state) => state.conversation.threadId ?? null)
    const conversationId = ctx.openedConversation?.id ?? threadId
    // Offered after an assistant response: at least one finished assistant text in the timeline.
    const answered = useChatSelector(ctx.store, (state) =>
        state.conversation.items.some((item) => item.kind === 'text' && !item.streaming)
    )
    const transport = useMemo(
        () => createApiTransport({ apiUrl: ctx.apiUrl, headers: ctx.authHeaders, onAuthError: ctx.onAuthError }),
        [ctx.apiUrl, ctx.authHeaders, ctx.onAuthError]
    )

    const [current, setCurrent] = useState<ConversationRating | null>(null)
    const [status, setStatus] = useState<Status>('idle')
    const [collapsed, setCollapsed] = useState(false)
    const activeRef = useRef<string | null>(conversationId)
    activeRef.current = conversationId

    // Re-seed whenever a conversation is opened (the replay carries the rating already given) or a
    // fresh chat starts: a rating never carries over from one conversation to the next.
    const opened = ctx.openedConversation
    useEffect(() => {
        setCurrent(opened?.replay.conversationRating ?? null)
        setStatus('idle')
        setCollapsed(false)
    }, [opened, ctx.store])

    const saving = status === 'saving'
    const send = useCallback(
        async (rating: number | null) => {
            if (!conversationId || saving) return
            const previous = current
            setStatus('saving')
            setCurrent(rating === null ? null : { rating, ratedAt: previous?.ratedAt ?? null })
            try {
                const response = await transport(ratingPath(conversationId), {
                    method: rating === null ? 'DELETE' : 'PUT',
                    ...(rating === null
                        ? {}
                        : { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ rating }) }),
                })
                await requireApiSuccess(response, `HTTP ${response.status}`)
                const body = (await response.json()) as { rating?: unknown; rated_at?: unknown }
                if (activeRef.current !== conversationId) return
                setCurrent(
                    typeof body.rating === 'number'
                        ? { rating: body.rating, ratedAt: typeof body.rated_at === 'string' ? body.rated_at : null }
                        : null
                )
                setStatus(rating === null ? 'cleared' : 'saved')
            } catch {
                // A star that stays lit after the save failed is a lie: put back what the server holds.
                if (activeRef.current !== conversationId) return
                setCurrent(previous)
                setStatus('error')
            }
        },
        [conversationId, current, saving, transport]
    )

    const labelId = useId()
    const target = ctx.slots.composerAbove
    if (!target || !conversationId || !answered || ctx.sharedWithMe) return null

    const values = Array.from({ length: config.max - config.min + 1 }, (_, index) => config.min + index)
    const selected = current?.rating ?? null

    if (collapsed) {
        return createPortal(
            <div className="flex w-full justify-end" data-testid="feedback-conversation-rating">
                <button
                    type="button"
                    className="agui-button"
                    data-variant="light"
                    data-size="sm"
                    aria-expanded={false}
                    onClick={() => setCollapsed(false)}
                >
                    {selected === null ? 'Rate this conversation' : `Your rating: ${selected} of ${config.max}`}
                </button>
            </div>,
            target
        )
    }

    return createPortal(
        <section
            aria-labelledby={labelId}
            className="flex w-full flex-wrap items-center gap-x-3 gap-y-1 rounded-md border border-line bg-surface px-3 py-1.5 text-sm"
            data-testid="feedback-conversation-rating"
        >
            <span id={labelId} className="text-ink-muted">
                How was this conversation?
            </span>
            <div role="group" aria-labelledby={labelId} aria-busy={saving} className="flex items-center gap-0.5">
                {values.map((value) => {
                    const pressed = selected === value
                    const lit = selected !== null && value > 0 && value <= selected
                    return (
                        <button
                            key={value}
                            type="button"
                            className="agui-button"
                            data-variant="light"
                            data-size="sm"
                            data-icon-only
                            aria-pressed={pressed}
                            aria-label={choiceLabel(value, config.max)}
                            aria-disabled={saving || undefined}
                            title={choiceLabel(value, config.max)}
                            data-testid={`feedback-conversation-rating-${value}`}
                            onClick={() => void send(value)}
                        >
                            <span aria-hidden="true">{value === 0 ? '0' : lit ? '★' : '☆'}</span>
                        </button>
                    )
                })}
            </div>
            {selected !== null && (
                <button
                    type="button"
                    className="agui-button"
                    data-variant="light"
                    data-size="sm"
                    aria-disabled={saving || undefined}
                    data-testid="feedback-conversation-rating-clear"
                    onClick={() => void send(null)}
                >
                    Clear rating
                </button>
            )}
            <span role="status" aria-live="polite" className={status === 'error' ? 'text-alert' : 'text-ink-muted'}>
                {STATUS_TEXT[status]}
            </span>
            <button
                type="button"
                className="agui-button ml-auto"
                data-variant="light"
                data-size="sm"
                aria-label="Hide the conversation rating"
                onClick={() => setCollapsed(true)}
            >
                Not now
            </button>
        </section>,
        target
    )
}
