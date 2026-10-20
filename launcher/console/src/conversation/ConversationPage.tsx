/**
 * One conversation, read from the project's host through the launcher and rendered with the web
 * channel's own timeline.
 *
 * The console reuses `ConversationView` rather than growing a second renderer: the launcher answers
 * in the same replay shape the agent serves, so `replayEntries` → `foldLog` → `ConversationView` is
 * the same path the chat app takes, minus every affordance that writes. No composer, no thumbs, no
 * confirmation buttons — an operator reads a conversation, they do not join it.
 *
 * Two screens, as the review asked for: the conversation, or what is left of a conversation whose
 * content this copy cannot show. Which one is always the server's answer (`content.state`), never
 * an inference from an empty timeline — the difference between a purged conversation and one
 * nobody used is a marker on the record (ADR 0061), and guessing at it here would put words in the
 * record's mouth. A conversation purged and then used again is both screens at once.
 */
import { useEffect, useState } from 'react'
import { foldLog, replayEntries } from '@ragbits/agui'
import { AguiProvider, ConversationView } from '@ragbits/agui-react'
// The channel's own stylesheet, so the transcript renders as the user saw it. Imported by source
// path rather than by the package's `./base.css` export: this app reaches the channel packages
// through a Vite alias (see vite.config.ts), which resolves paths, not export maps.
import '@ragbits/agui-react/styles/base.css'
import './conversation.css'
import { ownerLabel } from './listState'
import {
    type ConversationPayload,
    type ConversationTarget,
    type RemovalRecord,
    conversationEndpoint,
    stateNotice,
} from './conversationState'

type Load =
    | { kind: 'loading' }
    | { kind: 'failed'; message: string }
    | { kind: 'loaded'; payload: ConversationPayload }

/** The launcher answers a refusal in plain text; it is written for an operator, so it is shown. */
async function fetchConversation(target: ConversationTarget): Promise<ConversationPayload> {
    const response = await fetch(conversationEndpoint(target))
    if (!response.ok) {
        throw new Error((await response.text()).trim() || `${response.status}`)
    }
    return (await response.json()) as ConversationPayload
}

function Field({ label, value, title }: { label: string; value: string | null; title?: string }) {
    if (!value) return null
    return (
        <span className="conversationField">
            <small>{label}</small>
            {/* The id in the title where the label is a name: what an operator reads, and what they
                paste into a query, are two different strings. */}
            <b title={title}>{value}</b>
        </span>
    )
}

function when(raw: string | null): string | null {
    if (!raw) return null
    const at = new Date(raw)
    return Number.isNaN(at.getTime()) ? raw : at.toLocaleString()
}

export function ConversationPage({
    target,
    onBack,
    backLabel,
}: {
    target: ConversationTarget
    onBack: () => void
    /** Where leaving goes — named, so the button says it rather than making the operator guess. */
    backLabel: string
}) {
    const [load, setLoad] = useState<Load>({ kind: 'loading' })
    const { agent, tenantId, conversationId } = target

    useEffect(() => {
        let cancelled = false
        setLoad({ kind: 'loading' })
        fetchConversation({ agent, tenantId, conversationId }).then(
            (payload) => {
                if (!cancelled) setLoad({ kind: 'loaded', payload })
            },
            (error: unknown) => {
                if (!cancelled) {
                    setLoad({ kind: 'failed', message: (error as Error).message })
                }
            }
        )
        return () => {
            cancelled = true
        }
    }, [agent, tenantId, conversationId])

    const payload = load.kind === 'loaded' ? load.payload : null
    const state = payload?.content.state
    // `partial` is both at once: the turns that survived a purge, under a line saying the earlier
    // ones did not. Showing them alone would read as a conversation that began where it resumes.
    const replays = state === 'readable' || state === 'partial'
    const notice = payload && state !== 'readable'
    return (
        <main>
            <button className="back" onClick={onBack}>
                ← {backLabel}
            </button>
            <header>
                <div>
                    <p className="eyebrow">Project · Conversation</p>
                    <h1>{payload?.title || conversationId}</h1>
                    <p>
                        Read from this launcher’s replicated copy, so it opens whether or not the
                        project is running. Read-only: the console never writes to a conversation.
                    </p>
                </div>
            </header>

            <section className="panel">
                <div className="conversationFacts">
                    <Field label="Conversation" value={conversationId} />
                    <Field label="Tenant" value={tenantId} />
                    <Field
                        label="Owner"
                        value={payload ? ownerLabel(payload) : null}
                        title={payload?.user_id ?? undefined}
                    />
                    <Field label="SDK" value={payload?.sdk ?? null} />
                    <Field label="Channel" value={payload?.channel ?? null} />
                    <Field label="Started" value={when(payload?.created_at ?? null)} />
                    <Field label="Last activity" value={when(payload?.updated_at ?? null)} />
                    <Field label="Turns" value={payload ? String(payload.turns.length) : null} />
                </div>

                {load.kind === 'loading' && <div className="empty">loading…</div>}

                {load.kind === 'failed' && (
                    <div className="empty">
                        <b>Cannot read this conversation</b>
                        <p>{load.message}</p>
                    </div>
                )}

                {notice && (
                    <Unavailable
                        state={payload.content.state}
                        removed={payload.content}
                        banner={replays}
                    />
                )}

                {payload && replays && (
                    <AguiProvider assetBaseUrl={payload.asset_base}>
                        <ConversationView
                            items={foldLog(replayEntries(payload.turns)).items}
                        />
                    </AguiProvider>
                )}
            </section>
        </main>
    )
}

/** The notice: the whole panel when there is nothing to show, a line above the turns when there is. */
function Unavailable({
    state,
    removed,
    banner,
}: {
    state: string
    removed: RemovalRecord
    banner: boolean
}) {
    const notice = stateNotice(state, removed)
    return (
        <div className={banner ? 'conversationBanner' : 'empty'}>
            <b>{notice.heading}</b>
            <p>{notice.detail}</p>
        </div>
    )
}
