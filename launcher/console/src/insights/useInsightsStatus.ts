/**
 * The Insights status the shell shows, read while an Insights page is open.
 *
 * The console polls `/api/me` and `/api/plugins` every five seconds and hands fresh objects each
 * time, so the read is keyed on what actually decides it — the project, the enabled extensions and
 * the operator's relevant permissions — not on object identity: a status read costs each module a
 * describe answer, and it is made again only when one of those changes, when an Insights page is
 * entered, or when the operator asks.
 */
import { useCallback, useEffect, useMemo, useState } from 'react'
import { allows } from '../permissions'
import type { InsightsFeatureId } from './contract'
import { describeRequests, fetchDescribeAnswers, FEATURE_ACCESS, insightsStatus, ANALYTICS_READ, type DescribeAnswers, type FeatureStatus, type InsightsContext } from './status'

const RELEVANT = [...new Set([ANALYTICS_READ, ...Object.values(FEATURE_ACCESS).flat()])]

export interface InsightsStatusRead {
    statuses: FeatureStatus[]
    /** Features whose describe answer has been asked for and not yet come back. */
    pending: ReadonlySet<InsightsFeatureId>
    refresh: () => void
}

export function useInsightsStatus(project: string, ctx: InsightsContext, active: boolean): InsightsStatusRead {
    const enabledKey = ctx.enabled === null ? '' : [...ctx.enabled].sort().join(',')
    const heldKey = RELEVANT.map((permission) => (allows(ctx.held, permission) ? '1' : '0')).join('')
    const key = `${project}\u0000${ctx.enabled === null ? 'unknown' : enabledKey}\u0000${heldKey}`
    const [answers, setAnswers] = useState<{ key: string; answers: DescribeAnswers }>({ key, answers: {} })
    const [pending, setPending] = useState<ReadonlySet<InsightsFeatureId>>(new Set())
    const [generation, setGeneration] = useState(0)
    const refresh = useCallback(() => setGeneration((n) => n + 1), [])

    // `ctx` is read through the key: the effect re-runs exactly when the key does.
    const requests = useMemo(() => describeRequests(project, ctx), [key])
    useEffect(() => {
        if (!active) return
        const controller = new AbortController()
        setPending(new Set(requests.map((request) => request.feature)))
        fetchDescribeAnswers(requests, controller.signal)
            .then((fresh) => {
                setAnswers({ key, answers: fresh })
                setPending(new Set())
            })
            .catch(() => {
                // Aborted: a newer read replaces this one.
            })
        return () => controller.abort()
    }, [active, key, generation, requests])

    const current = answers.key === key ? answers.answers : {}
    const statuses = useMemo(() => insightsStatus(ctx, current), [key, current])
    return { statuses, pending, refresh }
}
