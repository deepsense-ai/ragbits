/**
 * BugReportDrawer — the header "Report" button's drawer: file a bug, or share a feature idea, about
 * anything you can't flag from a chat message (a broken page, a connection, an idea). Message-level
 * quality complaints live on the thumbs-down, not here.
 *
 * "Share this conversation" sends CONSENT, not a transcript. The event log already is the
 * conversation and the report points at it; copying it into the report would duplicate the source
 * of truth and outlive any later purge of the original.
 *
 * The overlay is the widget's shell surface (a `drawer`, like any form opened from a header action),
 * so Esc, the focus trap, returning focus to the button and one-drawer-at-a-time are the shell's.
 * `BugReportModal` is the same form as a centred modal, kept for hosts that mount it themselves.
 */
import { useEffect, useRef, useState } from 'react'
import { ShellSurface, ShellSurfaces } from '@ragbits/chat'

const KIND_LABELS: Record<string, string> = {
    bug: '🐞 Bug',
    feedback: '💡 Feedback',
}

/** The label a report kind is offered under. */
export const label = (kind: string) => KIND_LABELS[kind] ?? kind

/** A tracker link is server-supplied but rendered as a navigation: only http(s) may be followed. */
export function safeExternalRef(ref: string | null | undefined): string | null {
    if (typeof ref !== 'string' || !/^https?:\/\//i.test(ref.trim())) return null
    return ref.trim()
}

export interface BugReportDraft {
    /** The conversation open when the drawer was launched; null → a report about the app itself. */
    conversationId: string | null
    /** The run in flight when the drawer opened. Snapshotted here, not re-read at submit: by the time
     *  the user finishes typing, the store may have moved on to a different run. */
    runId: string | null
}

/** What a submission may answer with: the tracker's copy, when a delivery opened one. */
export interface BugReportOutcome {
    externalRef?: string | null
}

export interface BugReportFormProps {
    consentLabel?: string
    maxLength?: number
    defaultIncludeConversation?: boolean
    draft: BugReportDraft
    kinds: string[]
    onSubmit: (report: {
        kind: string
        description: string
        includeConversation: boolean
    }) => Promise<BugReportOutcome | void>
    onClose: () => void
}

/**
 * The report form alone — kind toggle, description, consent, Cancel/Send — for hosts with their
 * own shell (a side drawer). Acknowledges a sent report in place, then closes itself after a
 * beat. `BugReportDrawer` is this inside the widget's shell surface.
 */
export function BugReportForm({
    draft,
    kinds,
    onSubmit,
    onClose,
    consentLabel = "Include this conversation",
    maxLength = 10000,
    defaultIncludeConversation = true,
}: BugReportFormProps) {
    // The server owns the vocabulary, but bug/feedback are fixed and few — fall back so the toggle
    // always renders, even against an older server that sends no kinds.
    const options = kinds.length ? kinds : ['bug', 'feedback']
    const [kind, setKind] = useState(options[0])
    const [description, setDescription] = useState('')
    const [includeConversation, setIncludeConversation] = useState(defaultIncludeConversation && draft.conversationId !== null)
    const [submitting, setSubmitting] = useState(false)
    const [sent, setSent] = useState(false)
    const [externalRef, setExternalRef] = useState<string | null>(null)
    const [error, setError] = useState<string | null>(null)

    const textRef = useRef<HTMLTextAreaElement>(null)

    // Acknowledge the report before closing. Someone who took the trouble to write one deserves to
    // know it landed — a form that just vanishes reads exactly like a form that lost it. When a
    // delivery opened a tracker issue, the acknowledgement links it and stays until dismissed:
    // a link that disappears after two seconds is a link nobody clicked.
    useEffect(() => {
        if (!sent || externalRef) return
        const timer = setTimeout(onClose, 2200)
        return () => clearTimeout(timer)
    }, [sent, externalRef, onClose])

    useEffect(() => {
        textRef.current?.focus()
    }, [])

    const submit = async () => {
        const text = description.trim()
        if (!text || text.length > maxLength || submitting) return
        setSubmitting(true)
        setError(null)
        try {
            const outcome = await onSubmit({
                kind,
                description: text,
                includeConversation,
            })
            setExternalRef(safeExternalRef(outcome?.externalRef))
            setSent(true)
        } catch {
            // Keep the form open with the text intact — a report that silently vanished is worse
            // than one that says it failed, and retyping it is the last thing an annoyed user wants.
            setError("Couldn't send that. Try again in a moment.")
            setSubmitting(false)
        }
    }

    if (sent)
        return (
            <div role="status" className="text-sm text-ink-muted">
                <p>Report sent. Thanks — the team can see it now.</p>
                {externalRef && (
                    <p className="mt-2">
                        <a href={externalRef} target="_blank" rel="noreferrer" className="text-accent underline">
                            View the issue that was opened
                        </a>
                    </p>
                )}
            </div>
        )

    return (
        <div className="agui-bugreport-form">
            <div className="flex flex-wrap gap-1.5">
                {options.map((option) => (
                    <button
                        key={option}
                        type="button"
                        aria-pressed={kind === option}
                        onClick={() => setKind(option)}
                        className={`rounded-full border px-2.5 py-0.5 text-xs ${
                            kind === option
                                ? 'border-accent bg-accent/10 text-accent'
                                : 'border-line text-ink-muted hover:border-ink-faint hover:text-ink'
                        }`}
                    >
                        {label(option)}
                    </button>
                ))}
            </div>

            <textarea
                aria-label="Description"
                ref={textRef}
                rows={5}
                maxLength={maxLength}
                value={description}
                onChange={(event) =>
                    setDescription(event.target.value)
                }
                placeholder={
                    kind === 'feedback'
                        ? 'What would you like to see?'
                        : 'What happened? What did you expect instead?'
                }
                className="mt-3 w-full resize-y rounded-md border border-line bg-surface px-3 py-2 text-sm text-ink placeholder:text-ink-faint focus-visible:outline-2 focus-visible:outline-offset-[-1px] focus-visible:outline-accent"
            />

            {draft.conversationId && (
                <label className="mt-3 flex items-start gap-2 text-xs text-ink-muted">
                    <input
                        type="checkbox"
                        checked={includeConversation}
                        onChange={(event) =>
                            setIncludeConversation(
                                event.target.checked
                            )
                        }
                        className="mt-0.5"
                    />
                    <span>
                        {consentLabel}
                    </span>
                </label>
            )}

            {error && (
                <p role="alert" className="mt-3 text-xs text-alert">
                    {error}
                </p>
            )}

            <div className="mt-4 flex justify-end gap-2">
                <button
                    type="button"
                    onClick={onClose}
                    className="agui-button"
                    data-variant="bordered"
                    data-size="sm"
                >
                    Cancel
                </button>
                <button
                    type="button"
                    onClick={submit}
                    disabled={!description.trim() || submitting}
                    className="agui-button"
                    data-variant="solid"
                    data-size="sm"
                >
                    {submitting ? 'Sending…' : 'Send report'}
                </button>
            </div>
        </div>
    )
}

interface SurfaceProps {
    /** The widget's surface registry, `ctx.shell`. Without one (a host mounting the form outside a
     *  widget) the component arbitrates only itself. */
    shell?: ShellSurfaces
}

function BugReportSurface({
    kind,
    shell,
    draft,
    ...form
}: SurfaceProps & Omit<BugReportFormProps, 'draft'> & { kind: 'drawer' | 'modal'; draft: BugReportDraft | null }) {
    const [local] = useState(() => new ShellSurfaces())
    return (
        <ShellSurface
            shell={shell ?? local}
            kind={kind}
            id="bugreports.form"
            open={draft !== null}
            onClose={form.onClose}
            title="Report a bug or share feedback"
            testId={`bugreport-${kind}`}
        >
            {draft && <BugReportForm {...form} draft={draft} />}
        </ShellSurface>
    )
}

export interface BugReportDrawerProps extends SurfaceProps, Omit<BugReportFormProps, 'draft'> {
    /** Non-null while open: the conversation and run the report is about, snapshotted at open. */
    draft: BugReportDraft | null
}

export function BugReportDrawer(props: BugReportDrawerProps) {
    return <BugReportSurface kind="drawer" {...props} />
}

export type BugReportModalProps = SurfaceProps & BugReportFormProps

/** The report form as a centred modal, open while mounted. */
export function BugReportModal(props: BugReportModalProps) {
    return <BugReportSurface kind="modal" {...props} />
}
