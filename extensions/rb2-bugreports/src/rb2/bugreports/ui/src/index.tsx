import { useMemo } from 'react'
import type { ChatPlugin, ChatPluginUiContext } from '@ragbits/chat'
import { ReportFlow } from './ReportFlow'

/** `features.bugreports` — the server owns the report-kind vocabulary (it validates it), the
 *  description cap, and the consent line's wording and default (the application's terms). */
export interface BugReportsConfig {
    enabled: boolean
    kinds: string[]
    maxChars: number | undefined
    consentLabel: string | undefined
    defaultIncludeConversation: boolean
    /** The server accepts a selection of message ids. */
    selection: boolean
    /** The server answers `POST /api/bug-reports/excerpt-preview`, which it does only where an
     *  excerpt is shared (a `ReviewerShare`). Without it a selection goes to the deliveries as the
     *  selected turns' text, and there is no server excerpt to preview. */
    excerptPreview: boolean
    /** *Report this answer* under each answer; the application can turn it off (ADR 0248). */
    messageAction: boolean
}

export function parseConfig(featureConfig: unknown): BugReportsConfig {
    const raw = (featureConfig ?? {}) as {
        enabled?: unknown
        kinds?: unknown
        max_chars?: unknown
        consent_label?: unknown
        default_include_conversation?: unknown
        selection?: unknown
        excerpt_preview?: unknown
        message_action?: unknown
    }
    return {
        enabled: raw.enabled === true,
        kinds: Array.isArray(raw.kinds)
            ? raw.kinds.filter((kind): kind is string => typeof kind === 'string')
            : [],
        maxChars: typeof raw.max_chars === 'number' && raw.max_chars > 0 ? raw.max_chars : undefined,
        consentLabel: typeof raw.consent_label === 'string' && raw.consent_label.trim() ? raw.consent_label : undefined,
        defaultIncludeConversation: raw.default_include_conversation !== false,
        selection: raw.selection === true,
        excerptPreview: raw.excerpt_preview === true,
        messageAction: raw.message_action !== false,
    }
}

function BugReportsUi({ ctx }: { ctx: ChatPluginUiContext }) {
    const config = useMemo(() => parseConfig(ctx.featureConfig), [ctx.featureConfig])
    if (!config.enabled || !config.selection) return null
    return <ReportFlow ctx={ctx} config={config} />
}

const plugin: ChatPlugin = { name: 'bugreports', Ui: BugReportsUi }
export default plugin

export { ReportFlow, type ReportFlowProps } from './ReportFlow'
export { historyExcerptPreview, type ExcerptPreviewSource } from './excerpt'
