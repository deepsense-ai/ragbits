/**
 * What the filer is told once the report is in: that it landed, what was shared (a read-only copy
 * of the selected turns, which is also listed under Reports by you in the sidebar), and how to
 * take that copy back. Taking it back deletes the copy, so reviewers lose access; the report stays filed.
 */
import { useEffect, useRef, useState } from 'react'
import { safeExternalRef } from './reportPresentation'

export interface ReportReceiptProps {
    externalRef: string | null | undefined
    /** The conversation the delivery shared for this report; `null` when none did. */
    sharedConversationId: string | null | undefined
    /** Open it; false when it could not be opened. */
    onView: (conversationId: string) => Promise<boolean>
    /** Delete it. */
    onTakeBack: (conversationId: string) => Promise<void>
    onClose: () => void
}

type TakeBack = 'idle' | 'confirming' | 'deleting' | 'deleted' | 'failed'

export function ReportReceipt({ externalRef, sharedConversationId, onView, onTakeBack, onClose }: ReportReceiptProps) {
    const [takeBack, setTakeBack] = useState<TakeBack>('idle')
    const [viewFailed, setViewFailed] = useState(false)
    const headingRef = useRef<HTMLParagraphElement>(null)
    useEffect(() => headingRef.current?.focus(), [])
    const link = safeExternalRef(externalRef)

    const view = async () => {
        if (!sharedConversationId) return
        setViewFailed(!(await onView(sharedConversationId)))
    }
    const confirm = async () => {
        if (!sharedConversationId) return
        setTakeBack('deleting')
        try {
            await onTakeBack(sharedConversationId)
            setTakeBack('deleted')
        } catch {
            setTakeBack('failed')
        }
    }

    return (
        <div className="text-sm text-ink-muted" data-testid="bugreports-receipt">
            <p ref={headingRef} tabIndex={-1} role="status" className="text-base font-semibold text-ink outline-none">
                Report sent. Thanks, the team can see it now.
            </p>
            {link && (
                <p className="mt-2">
                    <a href={link} target="_blank" rel="noreferrer" className="text-accent underline">
                        View the issue that was opened
                    </a>
                </p>
            )}
            {sharedConversationId && takeBack !== 'deleted' && (
                <div className="mt-4 rounded-md border border-line bg-surface px-3 py-3">
                    <p>
                        The reviewers can read a copy of the messages you selected. You will also find it under Reports by
                        you in the sidebar.
                    </p>
                    {takeBack === 'confirming' || takeBack === 'deleting' || takeBack === 'failed' ? (
                        <div className="mt-3">
                            <p className="text-ink">
                                Delete the shared copy? Reviewers will no longer be able to open it. Your report stays
                                filed.
                            </p>
                            {takeBack === 'failed' && (
                                <p role="alert" className="mt-2 text-alert">
                                    Could not delete the copy. Try again in a moment.
                                </p>
                            )}
                            <div className="mt-3 flex gap-2">
                                <button
                                    type="button"
                                    onClick={confirm}
                                    disabled={takeBack === 'deleting'}
                                    className="agui-button"
                                    data-variant="solid"
                                    data-tone="danger"
                                    data-size="sm"
                                >
                                    {takeBack === 'deleting' ? 'Deleting…' : 'Delete the copy'}
                                </button>
                                <button
                                    type="button"
                                    onClick={() => setTakeBack('idle')}
                                    disabled={takeBack === 'deleting'}
                                    className="agui-button"
                                    data-variant="bordered"
                                    data-size="sm"
                                >
                                    Keep it
                                </button>
                            </div>
                        </div>
                    ) : (
                        <div className="mt-3 flex gap-2">
                            <button type="button" onClick={view} className="agui-button" data-variant="bordered" data-size="sm">
                                View what was shared
                            </button>
                            <button
                                type="button"
                                onClick={() => setTakeBack('confirming')}
                                className="agui-button"
                                data-variant="light"
                                data-tone="danger"
                                data-size="sm"
                            >
                                Take it back
                            </button>
                        </div>
                    )}
                    {viewFailed && (
                        <p role="alert" className="mt-2 text-alert">
                            Could not open it. Look for it under Reports by you in the sidebar.
                        </p>
                    )}
                </div>
            )}
            {takeBack === 'deleted' && (
                <p role="status" className="mt-4 text-ink">
                    The shared copy is deleted. Reviewers can no longer open it.
                </p>
            )}
            <div className="mt-4 flex justify-end">
                <button type="button" onClick={onClose} className="agui-button" data-variant="solid" data-size="sm">
                    Done
                </button>
            </div>
        </div>
    )
}
