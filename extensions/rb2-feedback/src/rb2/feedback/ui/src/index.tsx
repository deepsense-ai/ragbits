/**
 * The feedback extension's frontend plugin: message thumbs, and — when the application opts in —
 * the owner's 0–5 rating of the whole conversation (`ConversationRating.tsx`, ADR 0287).
 *
 * It renders nothing of its own — the timeline's `MessageActions` already
 * knows how to draw thumbs against a `FeedbackApi`. What lives here is the
 * feature's *state*: the optimistic ratings map, the pending set, the server
 * writes, and the gating (owner-only, server-enabled) — threaded into the
 * core timeline through `ctx.setFeedback`. Lives with the extension that owns
 * the `/api/feedback` routes; `ragbits-ui build` compiles it into the bundle.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
    HistoryClient,
    HistoryApiError,
    type FeedbackDetail,
    type MessageFeedback,
    type Rating,
} from '@ragbits/agui'
import type { FeedbackApi } from '@ragbits/agui-react'
import type { ChatPlugin, ChatPluginUiContext } from '@ragbits/chat'
import { ConversationRatingControl, parseConversationRatingConfig } from './ConversationRating'

/** `features.feedback` — which thumbs the server enabled, and the reason vocabulary it will
 *  accept (the server validates what it advertises; a second hardcoded copy would drift). */
function parseConfig(featureConfig: unknown): {
    allowUp: boolean
    allowDown: boolean
    categories: string[]
} {
    const raw = (featureConfig ?? {}) as {
        like?: { enabled?: unknown }
        dislike?: { enabled?: unknown }
        categories?: unknown
    }
    return {
        allowUp: raw.like?.enabled === true,
        allowDown: raw.dislike?.enabled === true,
        categories: Array.isArray(raw.categories)
            ? raw.categories.filter(
                  (category): category is string => typeof category === 'string'
              )
            : [],
    }
}

function is401(err: unknown): boolean {
    return err instanceof HistoryApiError && err.status === 401
}

function FeedbackUi({ ctx }: { ctx: ChatPluginUiContext }) {
    const config = useMemo(() => parseConfig(ctx.featureConfig), [ctx.featureConfig])
    const client = useMemo(
        () => new HistoryClient({ baseUrl: ctx.apiUrl, headers: ctx.authHeaders }),
        [ctx.apiUrl, ctx.authHeaders]
    )

    // What the SERVER holds for each message, mirrored in a ref so `rate` can read the pre-update
    // value without listing `ratings` as a dependency — a callback that changed identity on every
    // vote would re-render every row in the timeline instead of the one that was rated.
    const ratingsRef = useRef<ReadonlyMap<string, MessageFeedback>>(new Map())
    const [ratings, setRatingsState] = useState<ReadonlyMap<string, MessageFeedback>>(
        ratingsRef.current
    )
    const [pendingRatings, setPendingRatings] = useState<ReadonlySet<string>>(new Set())
    const setRatings = useCallback((next: ReadonlyMap<string, MessageFeedback>) => {
        ratingsRef.current = next
        setRatingsState(next)
    }, [])

    // Which conversation the ratings state currently describes. An in-flight rating that resolves
    // after the user has moved on must not write itself into the conversation they moved TO.
    const activeConversationRef = useRef<string | null>(null)

    // Re-seed whenever a conversation is opened from history (the replay carries the thumbs the
    // user already gave, so they stay lit after a reload) or reset for a fresh chat. Keyed on the
    // OpenedConversation object's identity: re-opening the same conversation is a fresh seed.
    const opened = ctx.openedConversation
    useEffect(() => {
        activeConversationRef.current = opened?.id ?? null
        setRatings(opened?.replay.feedback ?? new Map())
        setPendingRatings(new Set())
    }, [opened, setRatings])

    /**
     * Rate a message (`null` un-rates), optimistically.
     *
     * The optimistic write is reverted if the server rejects it: a thumb that stays lit after the
     * save failed is a lie, and the user has no way to discover it.
     */
    const store = ctx.store
    const onAuthError = ctx.onAuthError
    const rate = useCallback(
        async (
            messageId: string,
            rating: Rating | null,
            detail?: FeedbackDetail
        ) => {
            const conversationId = store.getState().conversation.threadId
            if (!conversationId) return
            activeConversationRef.current = conversationId

            const previous = ratingsRef.current.get(messageId)
            const next = new Map(ratingsRef.current)
            if (rating === null) {
                next.delete(messageId)
            } else {
                next.set(messageId, {
                    // A bare thumb press keeps whatever note is already stored — the server does the
                    // same, so the optimistic view matches what the write will actually do.
                    category: detail?.category ?? (detail ? null : previous?.category ?? null),
                    comment: detail?.comment ?? (detail ? null : previous?.comment ?? null),
                    rating,
                })
            }
            setRatings(next)
            setPendingRatings((current) => new Set(current).add(messageId))

            try {
                if (rating === null) {
                    await client.clearRating(conversationId, messageId)
                } else {
                    await client.rate(conversationId, messageId, rating, detail)
                }
            } catch (err: unknown) {
                if (is401(err)) onAuthError()
                // Only revert if we are still looking at the conversation this write belonged to.
                // Otherwise the rollback would inject a rating from the OLD conversation into the
                // map of the one the user has since opened.
                if (activeConversationRef.current === conversationId) {
                    const reverted = new Map(ratingsRef.current)
                    if (previous) reverted.set(messageId, previous)
                    else reverted.delete(messageId)
                    setRatings(reverted)
                }
            } finally {
                setPendingRatings((current) => {
                    if (!current.has(messageId)) return current
                    const remaining = new Set(current)
                    remaining.delete(messageId)
                    return remaining
                })
            }
        },
        [client, store, setRatings, onAuthError]
    )

    const api = useMemo<FeedbackApi | undefined>(() => {
        if (!config.allowUp && !config.allowDown) {
            return undefined // the server offers no rating endpoint — render no thumbs
        }
        return {
            allowUp: config.allowUp,
            allowDown: config.allowDown,
            categories: config.categories,
            onRate: rate,
        }
    }, [config, rate])

    // Thread the seam into the core timeline. Ratings stay owner-private: a grantee who may reply
    // still doesn't get thumbs, so this gates on ownership rather than the composer's read-only flag.
    const setFeedback = ctx.setFeedback
    const sharedWithMe = ctx.sharedWithMe
    useEffect(() => {
        if (api === undefined || sharedWithMe) {
            setFeedback(undefined)
            return
        }
        setFeedback({ api, ratings, pendingRatings })
    }, [api, ratings, pendingRatings, sharedWithMe, setFeedback])

    // On unmount (plugin disabled, widget torn down), leave no orphaned thumbs behind.
    useEffect(() => () => setFeedback(undefined), [setFeedback])

    const conversationRating = useMemo(() => parseConversationRatingConfig(ctx.featureConfig), [ctx.featureConfig])
    return conversationRating ? <ConversationRatingControl ctx={ctx} config={conversationRating} /> : null
}

const plugin: ChatPlugin = { name: 'feedback', Ui: FeedbackUi }
export default plugin
