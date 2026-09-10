/**
 * The bugreports extension's frontend plugin: the header "report" button and
 * its modal. Lives with the extension that owns the `/api/bug-reports` routes;
 * `ragbits-ui build` compiles it into the app bundle, and the server enables it
 * by listing `bugreports` in `ui.plugins`.
 */
import { useCallback, useMemo, useState } from 'react'
import { createPortal } from 'react-dom'
import { Icon } from '@ragbits/agui-react'
import { HistoryClient } from '@ragbits/agui'
import type { ChatPlugin, ChatPluginUiContext } from '@ragbits/chat'
import { BugReportModal, type BugReportDraft } from './BugReportModal'

/** `features.bugreports` — the server owns the report-kind vocabulary (it validates it). */
function parseConfig(featureConfig: unknown): { enabled: boolean; kinds: string[] } {
    const raw = (featureConfig ?? {}) as { enabled?: unknown; kinds?: unknown }
    return {
        enabled: raw.enabled === true,
        kinds: Array.isArray(raw.kinds)
            ? raw.kinds.filter((kind): kind is string => typeof kind === 'string')
            : [],
    }
}

function BugReportsUi({ ctx }: { ctx: ChatPluginUiContext }) {
    const config = useMemo(() => parseConfig(ctx.featureConfig), [ctx.featureConfig])
    const client = useMemo(
        () => new HistoryClient({ baseUrl: ctx.apiUrl, headers: ctx.authHeaders }),
        [ctx.apiUrl, ctx.authHeaders]
    )
    // Non-null while the modal is open. The draft snapshots the conversation/run in view at open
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
            await client.reportBug({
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
            })
        },
        [client, draft]
    )

    if (!config.enabled) return null
    return (
        <>
            {ctx.slots.headerActions &&
                createPortal(
                    <button
                        type="button"
                        onClick={open}
                        title="Report a problem"
                        aria-label="Report a problem"
                        className="agui-button"
                        data-variant="light"
                        data-tone="danger"
                        data-icon-only
                    >
                        <Icon name="bug" />
                    </button>,
                    ctx.slots.headerActions
                )}
            {draft && (
                <BugReportModal
                    draft={draft}
                    kinds={config.kinds}
                    onSubmit={submit}
                    onClose={() => setDraft(null)}
                />
            )}
        </>
    )
}

const plugin: ChatPlugin = { name: 'bugreports', Ui: BugReportsUi }
export default plugin

export { BugReportForm, BugReportModal } from "./BugReportModal"
