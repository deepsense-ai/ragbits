/**
 * The bugreports extension's frontend plugin: the header "report" button and
 * its flow (select turns on the transcript, review the excerpt, send), or the all-or-nothing
 * drawer against a server that cannot take a selection. Lives with the extension that owns the `/api/bug-reports` routes;
 * `ragbits-ui build` compiles it into the app bundle, and the server enables it
 * by listing `bugreports` in `ui.plugins`.
 */
import { useCallback, useMemo, useState } from 'react'
import { HistoryClient } from '@ragbits/agui'
import { HeaderAction, HeaderActionPortal, type ChatPlugin, type ChatPluginUiContext } from '@ragbits/chat'
import { BugReportDrawer, type BugReportDraft } from './BugReportModal'
import { ReportFlow } from './ReportFlow'

/** `features.bugreports` — the server owns the report-kind vocabulary (it validates it), the
 *  description cap, and the consent line's wording and default (the application's terms). */
export interface BugReportsConfig {
    enabled: boolean
    kinds: string[]
    maxChars: number | undefined
    consentLabel: string | undefined
    defaultIncludeConversation: boolean
    /** The server takes `message_ids`: the report may select the turns it shares. An older server
     *  does not (and refuses the field), so without this the all-or-nothing drawer stays. */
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

/** The all-or-nothing drawer, for a server that cannot take a selection. */
function LegacyBugReportsUi({ ctx, config }: { ctx: ChatPluginUiContext; config: BugReportsConfig }) {
    const client = useMemo(
        () => new HistoryClient({ baseUrl: ctx.apiUrl, headers: ctx.authHeaders }),
        [ctx.apiUrl, ctx.authHeaders]
    )
    // Non-null while the drawer is open. The draft snapshots the conversation/run in view at open
    // time — by the time the user finishes typing, the store may have moved on.
    const [draft, setDraft] = useState<BugReportDraft | null>(null)

    const open = useCallback(() => {
        const { threadId, runId } = ctx.store.getState().conversation
        setDraft({ conversationId: threadId, runId })
    }, [ctx.store])

    const submit = useCallback(
        async (report: {
            kind: string
            description: string
            includeConversation: boolean
        }) => {
            if (!draft) return
            const filed = (await client.reportBug({
                ...report,
                // Straight from the draft, with no `?? threadId` fallback: a null conversation here
                // means the user deliberately filed a report about the app itself, not that we failed
                // to look one up. Coalescing it would attach a conversation they never consented to.
                conversationId: draft.conversationId,
                // What makes a report triageable instead of just sad. The server keeps an allowlist
                // of these and strips the URL's query string, so nothing here can smuggle a token.
                diagnostics: {
                    run_id: draft.runId ?? undefined,
                    url: window.location.href,
                    user_agent: navigator.userAgent,
                    viewport: `${window.innerWidth}x${window.innerHeight}`,
                },
            })) as { id: number; external_ref?: string | null }
            // A delivery may have opened a tracker issue; the form links it in its acknowledgement.
            return { externalRef: filed.external_ref ?? null }
        },
        [client, draft]
    )

    const close = useCallback(() => setDraft(null), [])

    return (
        <>
            {/* A conversation action (ADR 0142): the report is about this conversation. */}
            <HeaderActionPortal ctx={ctx}>
                <HeaderAction icon="bug" label="Report" tone="danger" testId="bugreports-header-action" onPress={open} />
            </HeaderActionPortal>
            <BugReportDrawer
                shell={ctx.shell}
                draft={draft}
                kinds={config.kinds}
                maxLength={config.maxChars}
                consentLabel={config.consentLabel}
                defaultIncludeConversation={config.defaultIncludeConversation}
                onSubmit={submit}
                onClose={close}
            />
        </>
    )
}

function BugReportsUi({ ctx }: { ctx: ChatPluginUiContext }) {
    const config = useMemo(() => parseConfig(ctx.featureConfig), [ctx.featureConfig])
    if (!config.enabled) return null
    return config.selection ? <ReportFlow ctx={ctx} config={config} /> : <LegacyBugReportsUi ctx={ctx} config={config} />
}

const plugin: ChatPlugin = { name: 'bugreports', Ui: BugReportsUi }
export default plugin

export { ReportFlow, type ReportFlowProps } from './ReportFlow'
export { historyExcerptPreview, type ExcerptPreviewSource } from './excerpt'
export {
    BugReportDrawer,
    BugReportForm,
    BugReportModal,
    type BugReportDraft,
    type BugReportDrawerProps,
    type BugReportFormProps,
    type BugReportModalProps,
    type BugReportOutcome,
} from './BugReportModal'
