/**
 * useConversationRefresh — picks up turns written outside this tab (scheduled tasks, other
 * devices) without a page reload.
 *
 * Polls only the open conversation's activity (`GET /api/conversations/activity`, a single row
 * read) every minute while the tab is visible, never the whole conversation list. The baseline is
 * taken the moment a conversation opens and again when this tab's own turn ends, so a change seen
 * later is someone else's: the conversation is refreshed in place and the returned counter bumps,
 * which refreshes the rail. Returning to the tab also bumps it, so the rail catches up once.
 */
import { useEffect, useRef, useState } from 'react'
import type { HistoryClient } from '@ragbits/agui'

export const CONVERSATION_POLL_MS = 60_000

export function useConversationRefresh({
    client,
    threadId,
    idle,
    onRefresh,
}: {
    client: Pick<HistoryClient, 'activity'>
    threadId: string | null
    idle: boolean
    onRefresh: (conversationId: string) => Promise<boolean>
}): number {
    const [tick, setTick] = useState(0)
    const baseline = useRef<string | null | undefined>(undefined)
    const sequence = useRef(0)
    // An adoption still owed: a later check that overtakes it (and so discards its answer) adopts
    // in its place, rather than reading this tab's own turn as someone else's.
    const adoptOwed = useRef(false)
    const latest = useRef({ threadId, idle, onRefresh })
    latest.current = { threadId, idle, onRefresh }

    const check = useRef(async (_adopt: boolean) => {})
    check.current = async (adopt: boolean) => {
        const open = latest.current.threadId
        // Adopting runs whatever the tab's visibility: a writer who waits for an answer in another
        // window would otherwise come back to their own turn read as someone else's change, and the
        // conversation reloaded from the stored, redacted record over the answer they just got.
        if (!open || (!adopt && document.visibilityState !== 'visible')) return
        if (adopt) adoptOwed.current = true
        const asked = ++sequence.current
        let updatedAt: string | null
        try {
            updatedAt = (await client.activity(open)).updatedAt
        } catch {
            return
        }
        if (asked !== sequence.current || latest.current.threadId !== open) return
        if (adoptOwed.current || baseline.current === undefined) {
            baseline.current = updatedAt
            adoptOwed.current = false
            return
        }
        if (updatedAt === baseline.current || !latest.current.idle) return
        if (await latest.current.onRefresh(open)) {
            baseline.current = updatedAt
            setTick((t) => t + 1)
        }
    }

    useEffect(() => {
        baseline.current = undefined
        void check.current(true)
    }, [client, threadId])

    // This tab's own turn moved the conversation; adopt that as the new baseline once it ends.
    const wasIdle = useRef(idle)
    useEffect(() => {
        if (idle && !wasIdle.current) void check.current(true)
        wasIdle.current = idle
    }, [idle])

    useEffect(() => {
        const timer = window.setInterval(() => void check.current(false), CONVERSATION_POLL_MS)
        const onVisible = () => {
            if (document.visibilityState !== 'visible') return
            setTick((t) => t + 1)
            void check.current(false)
        }
        document.addEventListener('visibilitychange', onVisible)
        return () => {
            window.clearInterval(timer)
            document.removeEventListener('visibilitychange', onVisible)
        }
    }, [])

    return tick
}
