/**
 * MessageActions — the actions under a finished assistant message: the thumbs, the note a
 * thumbs-down can carry, and any further actions a host adds (`messageActions`).
 *
 * Two deliberate shapes here:
 *
 * - **The rating is saved on the first click.** Pressing 👎 records the rating immediately and only
 *   *then* offers the optional note — the signal is worth having on its own, and a form that must
 *   be completed before anything is recorded loses most of the people who started filling it in.
 * - **The buttons are always in the DOM**, dimmed until hover/focus. Revealing them on hover only
 *   would hide the whole feature on touch devices, which have no hover to give.
 *
 * `pending` disables both thumbs while a write is in flight, so a double-click can't race itself.
 * The lit state is owned by the caller (it reflects what the *server* holds), so an optimistic
 * update that fails is reverted by the caller and the button honestly goes back out.
 *
 * Feedback and extra actions are independent: with no `feedback` there are no thumbs, with no
 * `actions` the area is exactly the thumbs, and the caller renders this only when it has one.
 */
import { useEffect, useRef, useState } from 'react'
import type { MessageFeedback, Rating } from '@ragbits/agui'
import type { FeedbackApi } from '../../feedback'
import type { MessageActionItem } from '../../messageActions'
import { Icon } from '../Icon'

const CATEGORY_LABELS: Record<string, string> = {
    incorrect: 'Incorrect',
    incomplete: 'Incomplete',
    unsafe: 'Unsafe',
    unhelpful: 'Unhelpful',
    slow: 'Too slow',
    other: 'Other',
}

const label = (category: string) => CATEGORY_LABELS[category] ?? category

export function MessageActions({
    messageId,
    feedback,
    rating,
    pending = false,
    actions,
}: {
    messageId: string
    feedback?: FeedbackApi
    /** The rating the server currently holds for this message, if any. */
    rating?: MessageFeedback
    pending?: boolean
    /** Further actions for this message, already filtered to the ones visible on it. */
    actions?: readonly MessageActionItem[]
}) {
    // The note form opens when the user just pressed 👎 — not on a down-rating restored from the
    // server (they already had their chance to elaborate; re-opening it on every reload is nagging).
    const [noteOpen, setNoteOpen] = useState(false)
    const [comment, setComment] = useState('')
    const [category, setCategory] = useState<string>('')
    const noteRef = useRef<HTMLTextAreaElement>(null)

    useEffect(() => {
        if (noteOpen) noteRef.current?.focus()
    }, [noteOpen])

    const press = (next: Rating) => {
        if (feedback === undefined) return
        if (rating?.rating === next) {
            // Pressing the lit thumb again takes the rating back.
            setNoteOpen(false)
            feedback.onRate(messageId, null)
            return
        }
        feedback.onRate(messageId, next)
        setNoteOpen(next === 'down')
        setComment(rating?.comment ?? '')
        setCategory(rating?.category ?? '')
    }

    const saveNote = () => {
        feedback?.onRate(messageId, 'down', {
            category: category || null,
            comment: comment.trim() || null,
        })
        setNoteOpen(false)
    }

    return (
        <div className="agui-actions">
            <div className="agui-actions-row">
                {feedback?.allowUp && (
                    <button
                        type="button"
                        className="agui-action"
                        aria-label="Good response"
                        aria-pressed={rating?.rating === 'up'}
                        disabled={pending}
                        onClick={() => press('up')}
                    >
                        <ThumbIcon />
                    </button>
                )}
                {feedback?.allowDown && (
                    <button
                        type="button"
                        className="agui-action"
                        aria-label="Bad response"
                        aria-pressed={rating?.rating === 'down'}
                        disabled={pending}
                        onClick={() => press('down')}
                    >
                        <ThumbIcon down />
                    </button>
                )}
                {actions?.map((action) => (
                    <button
                        key={action.id}
                        type="button"
                        className={action.icon ? 'agui-action' : 'agui-action agui-action-text'}
                        aria-label={action.icon ? action.label : undefined}
                        title={action.label}
                        onClick={() => action.onSelect(messageId)}
                    >
                        {typeof action.icon === 'string' ? <Icon name={action.icon} /> : (action.icon ?? action.label)}
                    </button>
                ))}
                {feedback !== undefined && rating?.comment && !noteOpen && (
                    <span className="agui-action-note" title={rating.comment}>
                        note saved
                    </span>
                )}
            </div>

            {feedback !== undefined && noteOpen && (
                <div className="agui-note">
                    {feedback.categories.length > 0 && (
                        <div className="agui-note-categories">
                            {feedback.categories.map((option) => (
                                <button
                                    key={option}
                                    type="button"
                                    className="agui-note-category"
                                    aria-pressed={category === option}
                                    onClick={() =>
                                        setCategory((current) =>
                                            current === option ? '' : option
                                        )
                                    }
                                >
                                    {label(option)}
                                </button>
                            ))}
                        </div>
                    )}
                    <textarea
                        ref={noteRef}
                        className="agui-note-text"
                        rows={2}
                        maxLength={4000}
                        value={comment}
                        placeholder="What went wrong? (optional)"
                        onChange={(event) => setComment(event.target.value)}
                        onKeyDown={(event) => {
                            if (event.key === 'Escape') setNoteOpen(false)
                            if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) {
                                saveNote()
                            }
                        }}
                    />
                    <div className="agui-note-actions">
                        <button
                            type="button"
                            className="agui-note-cancel"
                            onClick={() => setNoteOpen(false)}
                        >
                            Skip
                        </button>
                        <button
                            type="button"
                            className="agui-note-submit"
                            disabled={pending}
                            onClick={saveNote}
                        >
                            Send
                        </button>
                    </div>
                </div>
            )}
        </div>
    )
}

function ThumbIcon({ down = false }: { down?: boolean }) {
    return (
        <svg
            aria-hidden
            viewBox="0 0 16 16"
            width="14"
            height="14"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.4"
            strokeLinejoin="round"
            style={down ? { transform: 'rotate(180deg)' } : undefined}
        >
            <path d="M5.5 14V6.5l3-5a1.6 1.6 0 0 1 2.3 1.9L10 6.5h3.2a1.4 1.4 0 0 1 1.35 1.8l-1.3 4.6A1.4 1.4 0 0 1 11.9 14H5.5Z" />
            <path d="M5.5 6.5h-3v7.5h3" />
        </svg>
    )
}
