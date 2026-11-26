/**
 * The compose step of a report, inside the wide panel: what happened, what the reviewers will
 * receive (the server's own excerpt of the selected turns), and the consent that covers exactly
 * that. With no turns selected there is nothing to preview or consent to, and the report goes
 * without a conversation. An app that shares no excerpt has no preview to ask for: the selected
 * turns go to its deliveries as text, so they are listed by what the filer asked.
 */
import { useEffect, useRef } from 'react'
import { Icon, type AguiRenderers } from '@ragbits/agui-react'
import type { ReportDraft } from './draft'
import { label } from './reportPresentation'
import { describeExcerpt, useExcerptPreview, type ExcerptPreviewSource } from './excerpt'
import { ExcerptPreview } from './ExcerptPreview'
import { describePreviewFailure } from './failure'
import type { ReportTurn } from './selection'

export interface ComposeViewProps {
    kinds: string[]
    maxLength: number
    consentLabel: string
    draft: ReportDraft
    onChange: (patch: Partial<ReportDraft>) => void
    /** The open conversation; `null` is a report about the app itself. */
    conversationId: string | null
    /** The selected turns that can be named, oldest first. */
    selectedIds: string[]
    turns: ReportTurn[]
    /** `null` where the server previews no excerpt (`excerpt_preview` off). */
    source: ExcerptPreviewSource | null
    renderers: AguiRenderers | undefined
    assetBaseUrl?: string
    assetHeaders?: Record<string, string>
    submitting: boolean
    /** Why the last send failed; the draft is intact. */
    failure: string | null
    /** Back to choosing turns (there is a transcript to choose from). */
    onBack?: () => void
    onSend: () => void
    onDiscard: () => void
    /** Take turns out of the selection (and so out of the preview). */
    onRemove: (turnIds: string[]) => void
}

export function ComposeView({
    kinds,
    maxLength,
    consentLabel,
    draft,
    onChange,
    conversationId,
    selectedIds,
    turns,
    source,
    renderers,
    assetBaseUrl,
    assetHeaders,
    submitting,
    failure,
    onBack,
    onSend,
    onDiscard,
    onRemove,
}: ComposeViewProps) {
    const textRef = useRef<HTMLTextAreaElement>(null)
    useEffect(() => textRef.current?.focus(), [])

    const { state, retry } = useExcerptPreview(source, conversationId, selectedIds)
    const hasSelection = selectedIds.length > 0
    const previewed = state.status === 'ready' ? new Set(state.turns.map((turn) => turn.id)) : null
    // A selected turn the server's excerpt does not hold would be shared as nothing: the filer
    // would consent to a preview that is not what they picked, so it blocks the send.
    const missing = previewed ? selectedIds.filter((id) => !previewed.has(id)) : []
    // Without a preview route the consent covers the selected turns as listed: nothing to wait for.
    const previewReady = source === null || (state.status === 'ready' && missing.length === 0)

    const text = draft.description.trim()
    const tooLong = text.length > maxLength
    const canSend = text.length > 0 && !tooLong && !submitting && (!hasSelection || (previewReady && draft.consent))
    const dirty = draft.description !== '' || hasSelection

    return (
        <div className="agui-bugreport-form flex min-h-full flex-col">
            <div className="flex flex-wrap gap-1.5">
                {kinds.map((option) => (
                    <button
                        key={option}
                        type="button"
                        aria-pressed={draft.kind === option}
                        onClick={() => onChange({ kind: option })}
                        className={`rounded-full border px-2.5 py-0.5 text-xs ${
                            draft.kind === option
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
                aria-describedby="bugreports-count"
                ref={textRef}
                rows={5}
                maxLength={maxLength}
                value={draft.description}
                onChange={(event) => onChange({ description: event.target.value })}
                placeholder={
                    draft.kind === 'feedback' ? 'What would you like to see?' : 'What happened? What did you expect instead?'
                }
                className="mt-3 w-full resize-y rounded-md border border-line bg-surface px-3 py-2 text-sm text-ink placeholder:text-ink-faint focus-visible:outline-2 focus-visible:outline-offset-[-1px] focus-visible:outline-accent"
            />
            <p
                id="bugreports-count"
                className={`mt-1 text-right text-xs ${tooLong ? 'text-alert' : 'text-ink-faint'}`}
            >
                {text.length} / {maxLength}
            </p>

            <section className="mt-4" aria-labelledby="bugreports-shared">
                <h3 id="bugreports-shared" className="text-sm font-semibold">
                    What the reviewers will receive
                </h3>
                {!hasSelection && (
                    <p className="mt-1 text-sm text-ink-muted">
                        {conversationId === null
                            ? 'Just this report: there is no conversation to attach.'
                            : 'No messages are shared. The report goes to the team without a conversation.'}
                        {onBack && (
                            <>
                                {' '}
                                <button type="button" onClick={onBack} className="text-accent underline">
                                    Choose messages to include
                                </button>
                            </>
                        )}
                    </p>
                )}
                {hasSelection && source === null && (
                    <>
                        <p className="mt-1 text-sm text-ink-muted" data-testid="bugreports-shared-note">
                            The text of these turns is shared: your messages and the assistant’s answers, nothing
                            else from the conversation.
                        </p>
                        <ol className="mt-3 flex flex-col gap-2" aria-label="What will be shared" data-testid="bugreports-selected">
                            {turns
                                .filter((turn) => selectedIds.includes(turn.id))
                                .map((turn) => (
                                    <li
                                        key={turn.id}
                                        className="flex items-center gap-2 rounded-md border border-line bg-surface px-3 py-1.5"
                                    >
                                        <span className="shrink-0 text-xs font-medium text-ink-muted">Turn {turn.number}</span>
                                        <span className="min-w-0 flex-1 truncate text-sm text-ink">{turn.text}</span>
                                        <button
                                            type="button"
                                            onClick={() => onRemove([turn.id])}
                                            aria-label={`Remove turn ${turn.number} from the report`}
                                            className="agui-button"
                                            data-variant="light"
                                            data-size="sm"
                                            data-icon-only
                                        >
                                            <Icon name="x" />
                                        </button>
                                    </li>
                                ))}
                        </ol>
                    </>
                )}
                {hasSelection && state.status === 'loading' && (
                    <p role="status" className="mt-2 text-sm text-ink-muted">
                        Loading what would be shared…
                    </p>
                )}
                {hasSelection && state.status === 'error' && (
                    <div role="alert" className="mt-2 text-sm text-alert">
                        <p>{describePreviewFailure(state.error)}</p>
                        <button type="button" onClick={retry} className="agui-button mt-2" data-variant="bordered" data-size="sm">
                            Try again
                        </button>
                    </div>
                )}
                {state.status === 'ready' && (
                    <>
                        <p className="mt-1 text-sm text-ink-muted" data-testid="bugreports-shared-note">
                            {describeExcerpt(state.items)}
                        </p>
                        {missing.length > 0 && (
                            <div role="alert" className="mt-2 text-sm text-alert">
                                <p>
                                    {missing.length === 1
                                        ? 'One selected message cannot be shared and is not in the preview.'
                                        : `${missing.length} selected messages cannot be shared and are not in the preview.`}
                                </p>
                                <button
                                    type="button"
                                    onClick={() => onRemove(missing)}
                                    className="agui-button mt-2"
                                    data-variant="bordered"
                                    data-size="sm"
                                >
                                    Remove {missing.length === 1 ? 'it' : 'them'}
                                </button>
                            </div>
                        )}
                        <ExcerptPreview
                            turns={state.turns}
                            labels={turns}
                            renderers={renderers}
                            assetBaseUrl={assetBaseUrl}
                            assetHeaders={assetHeaders}
                            onRemove={(id) => onRemove([id])}
                        />
                    </>
                )}
            </section>

            {failure && (
                <p role="alert" className="mt-4 text-sm text-alert">
                    {failure}
                </p>
            )}

            <div className="sticky bottom-[-1rem] z-10 -mx-5 -mb-4 mt-auto border-t border-line bg-paper px-5 py-3 shadow-[0_-8px_12px_-8px_rgb(0_0_0/0.18)]">
                {hasSelection && (
                    <label className="mb-3 flex items-start gap-2 text-xs text-ink-muted">
                        <input
                            type="checkbox"
                            checked={draft.consent}
                            disabled={!previewReady}
                            onChange={(event) => onChange({ consent: event.target.checked })}
                            className="mt-0.5"
                        />
                        <span>{consentLabel}</span>
                    </label>
                )}
                <div className="flex items-center gap-2">
                    {onBack && (
                        <button type="button" onClick={onBack} className="agui-button" data-variant="bordered" data-size="sm">
                            Back
                        </button>
                    )}
                    {dirty && (
                        <button type="button" onClick={onDiscard} className="agui-button" data-variant="light" data-size="sm">
                            Discard draft
                        </button>
                    )}
                    <button
                        type="button"
                        onClick={onSend}
                        disabled={!canSend}
                        className="agui-button ml-auto"
                        data-variant="solid"
                        data-size="sm"
                    >
                        {submitting ? 'Sending…' : failure ? 'Try sending again' : 'Send report'}
                    </button>
                </div>
            </div>
        </div>
    )
}
