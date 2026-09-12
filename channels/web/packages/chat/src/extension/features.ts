/**
 * Feature availability, read from `/api/config`'s `features` map.
 *
 * The rule (ADR 0104): a feature is *available* when its extension is enabled on the server —
 * `features[id]` is present — and the payload does not say `enabled: false`. An installed but
 * undeclared extension (one the main file never registered through `use(...)` / `register(...)`)
 * publishes `enabled: false` or an empty payload, and its UI renders nothing. A plugin gates its
 * whole UI on this, so an affordance never appears for an endpoint that would 404.
 */
import { useMemo } from 'react'
import type { UiConfig } from '@ragbits/agui'
import type { ChatPluginUiContext } from '../plugins'

/** Whether one feature payload says the feature is on. */
export function featureEnabled(featureConfig: unknown): boolean {
    if (featureConfig === undefined || featureConfig === null) return false
    if (typeof featureConfig !== 'object') return false
    return (featureConfig as { enabled?: unknown }).enabled !== false
}

export interface Feature<T> {
    /** The extension is enabled server-side and did not switch itself off. */
    enabled: boolean
    /** The parsed payload; `parse` runs over `{}` when the feature is off, so it always has a shape. */
    config: T
}

/**
 * This plugin's own feature — `ctx.featureConfig`, parsed once per config change. `parse` is
 * defensive by contract: it receives raw JSON and returns the plugin's typed view of it, with
 * defaults for anything missing.
 */
export function useFeature<T>(
    ctx: Pick<ChatPluginUiContext, 'featureConfig'>,
    parse: (raw: Record<string, unknown>) => T
): Feature<T> {
    const raw = ctx.featureConfig
    return useMemo(() => {
        const payload = raw !== null && typeof raw === 'object' ? (raw as Record<string, unknown>) : {}
        return { enabled: featureEnabled(raw), config: parse(payload) }
    }, [raw, parse])
}

/** Cross-feature reads — a reports UI that offers "include this conversation" only when sharing is on. */
export interface FeatureAvailability {
    has(id: string): boolean
    config(id: string): Record<string, unknown>
}

export function featureAvailability(uiConfig: Pick<UiConfig, 'features'>): FeatureAvailability {
    const features = uiConfig.features ?? {}
    return {
        has: (id) => featureEnabled(features[id]),
        config: (id) => {
            const raw = features[id]
            return raw !== null && typeof raw === 'object' ? (raw as Record<string, unknown>) : {}
        },
    }
}

export function useFeatureAvailability(ctx: Pick<ChatPluginUiContext, 'uiConfig'>): FeatureAvailability {
    const features = ctx.uiConfig.features
    return useMemo(() => featureAvailability({ features }), [features])
}
