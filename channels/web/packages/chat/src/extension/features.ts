/**
 * Feature availability, read from `/api/config`'s `features` map.
 *
 * The rule: a feature is *available* when its extension is enabled on the server —
 * `features[id]` must be an object without an explicit `enabled: false`. An empty object
 * represents an active feature without settings. Inert features publish `enabled: false`.
 */
import { useMemo } from 'react'
import type { UiConfig } from '@ragbits/agui'
import type { ChatPluginUiContext } from '../plugins'

/** Whether one feature payload says the feature is on. */
export function featureEnabled(featureConfig: unknown): boolean {
    if (featureConfig === undefined || featureConfig === null) return false
    if (typeof featureConfig !== 'object' || Array.isArray(featureConfig)) return false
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
        const enabled = featureEnabled(raw)
        return { enabled, config: parse(enabled ? (raw as Record<string, unknown>) : {}) }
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
            return featureEnabled(raw) ? (raw as Record<string, unknown>) : {}
        },
    }
}

export function useFeatureAvailability(ctx: Pick<ChatPluginUiContext, 'uiConfig'>): FeatureAvailability {
    const features = ctx.uiConfig.features
    return useMemo(() => featureAvailability({ features }), [features])
}
