/**
 * The usage pulse behind the console's cards and project page: real numbers from each project's
 * `rb2-analytics` plugin, or an explicit "can't answer" — never an invented value.
 *
 * Discovery follows the analytics page's pattern: the launcher's per-project details route
 * reports the project's live `/api/config`, and a project with `rb2-analytics` installed
 * announces `features.analytics.pulse.endpoint` there — which is how the console tells a project
 * without the plugin from one that is simply unreachable. The pulse itself is read through the
 * launcher's own route, which signs the call the project requires (see `admin::relay_to_project`
 * on the launcher side); the public proxy path would reach the same handler with no credential.
 */
import { useEffect, useRef, useState } from 'react'

import { analyticsPath } from '../launcherAnalytics'

export interface PulseBucket {
    start: string
    turns: number
    total_tokens: number
}

/** What `/api/analytics/pulse` serves — see `ragbits_analytics.pulse` for the window semantics. */
export interface Pulse {
    generated_at: string
    window: { minutes: number; bucket_minutes: number; start: string; end: string }
    totals: {
        conversations: number | null
        turns: number | null
        messages: number | null
        total_tokens: number | null
        cost_usd: number | null
        complete: boolean | null
    }
    window_totals: { turns: number; total_tokens: number; failed_turns: number }
    buckets: PulseBucket[]
    recent: {
        agent: string
        at: string
        tenant_id?: string
        conversation_id: string
        status: string | null
    }[]
    /** False when the scan was truncated: the series may undercount and must say so. */
    exact: boolean
    /**
     * `"aggregate"` when the launcher answered from its own replicated copy, absent when it relayed
     * to a running instance. Only the first means a transcript can be opened from here: a relay
     * proves the project is up, not that this launcher keeps a copy of what was said.
     */
    source?: string
}

export type PulseState =
    | { kind: 'loading' }
    /** The project answered with real numbers. */
    | { kind: 'ok'; pulse: Pulse }
    /** Running, but no analytics plugin — there is no usage data to show, honestly. */
    | { kind: 'no-analytics' }
    /** Stopped, or the request failed — unknown is unknown, never rendered as zero. */
    | { kind: 'unavailable' }

/**
 * Where a project's pulse lives, if its live config announced one — the path the launcher relays to,
 * and here only evidence that the plugin is installed at all. The endpoint is the project's own
 * claim, so it may only address a path on that project — never another origin (`//host/...` is a
 * URL, not a path).
 */
export function pulseEndpoint(live: unknown): string | null {
    const features = (live as { features?: { analytics?: { pulse?: { endpoint?: unknown } } } } | null | undefined)
        ?.features
    const endpoint = features?.analytics?.pulse?.endpoint
    if (typeof endpoint === 'string' && endpoint.startsWith('/') && !endpoint.startsWith('//')) return endpoint
    return null
}

/** A pulse costs the project a database scan, so it refreshes far slower than the health poll. */
export const PULSE_INTERVAL_MS = 30_000

/**
 * One pulse per project. Refreshes every `PULSE_INTERVAL_MS` and when the set of healthy
 * projects changes — keyed on that set, not the array identity, because the console's fast poll
 * re-creates `agents` every 5s and an effect keyed on the array would turn that into a stampede.
 */
export function usePulses(agents: { name: string; state: string }[]): Record<string, PulseState> {
    const [pulses, setPulses] = useState<Record<string, PulseState>>({})
    const healthyKey = agents
        .filter((agent) => agent.state === 'healthy')
        .map((agent) => agent.name)
        .sort()
        .join('\n')
    const stoppedKey = agents
        .filter((agent) => agent.state !== 'healthy')
        .map((agent) => agent.name)
        .sort()
        .join('\n')
    const generation = useRef(0)

    useEffect(() => {
        const current = ++generation.current
        const healthy = healthyKey ? healthyKey.split('\n') : []
        const stopped = stoppedKey ? stoppedKey.split('\n') : []
        setPulses((old) => {
            const next: Record<string, PulseState> = {}
            for (const name of healthy) next[name] = old[name] ?? { kind: 'loading' }
            for (const name of stopped) next[name] = { kind: 'unavailable' }
            return next
        })
        const read = async (name: string): Promise<PulseState> => {
            const details = await fetch(`/ragbits/api/agents/${encodeURIComponent(name)}`)
            if (!details.ok) return { kind: 'unavailable' }
            const endpoint = pulseEndpoint(((await details.json()) as { live?: unknown }).live)
            if (!endpoint) return { kind: 'no-analytics' }
            const response = await fetch(analyticsPath(name, 'pulse'))
            if (!response.ok) return { kind: 'unavailable' }
            return { kind: 'ok', pulse: (await response.json()) as Pulse }
        }
        const load = () =>
            Promise.all(
                healthy.map(async (name) => {
                    const state = await read(name).catch((): PulseState => ({ kind: 'unavailable' }))
                    if (generation.current !== current) return
                    setPulses((old) => ({ ...old, [name]: state }))
                })
            )
        void load()
        const timer = setInterval(() => void load(), PULSE_INTERVAL_MS)
        return () => {
            generation.current += 1
            clearInterval(timer)
        }
    }, [healthyKey, stoppedKey])

    return pulses
}
