/**
 * RecipientBanner — the line above a conversation someone shared with you: who, when, and that new
 * replies keep arriving as they add them. "Remove from my list" drops the grant addressed to you
 * (`DELETE /api/conversations/shared`); it takes nothing from the owner or anyone else.
 */
import { useState } from 'react'
import { Avatar, shortDate } from './people'

export function RecipientBanner({
    sharedBy,
    sharedAt,
    canReply,
    compact,
    onLeave,
}: {
    /** Who granted it; `null` when the directory cannot name them. */
    sharedBy: string | null
    sharedAt: string
    canReply: boolean
    compact: boolean
    onLeave: () => Promise<void>
}) {
    const [leaving, setLeaving] = useState(false)
    const [failed, setFailed] = useState(false)
    const when = ` on ${shortDate(sharedAt)}`
    const who = sharedBy ?? 'Someone'
    const column = compact ? 'w-full px-4' : 'mx-auto w-full max-w-3xl px-4 sm:px-6'
    return (
        <div className={`${column} py-3`}>
            <div
                role="note"
                className="flex flex-wrap items-center gap-3 rounded-lg border border-line bg-paper px-3 py-2.5"
            >
                <Avatar label={who} size={32} />
                <span className="flex min-w-0 flex-1 flex-col">
                    <span className="text-sm text-ink">
                        <b className="font-semibold">{who}</b> shared this with you{when}
                    </span>
                    <span className="text-xs text-ink-muted">
                        {failed
                            ? 'Couldn’t remove it — try again in a moment.'
                            : canReply
                              ? 'You can reply here; everyone with access sees what you write.'
                              : `New replies show up here as ${sharedBy ?? 'the owner'} adds them.`}
                    </span>
                </span>
                <button
                        type="button"
                        disabled={leaving}
                        onClick={async () => {
                            setLeaving(true)
                            setFailed(false)
                            try {
                                await onLeave()
                            } catch {
                                setFailed(true)
                                setLeaving(false)
                            }
                        }}
                        className="agui-button"
                        data-variant="bordered"
                        data-size="sm"
                    >
                        Remove from my list
                    </button>
            </div>
        </div>
    )
}
