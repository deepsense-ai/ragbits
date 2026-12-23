/**
 * The skill page's small modals: a confirm (Pull, Delete) and the Fork form. Both are the shell's
 * `modal` surface, so Esc, the focus trap and focus return are the shell's.
 */
import { useId, useState, type FormEvent } from 'react'
import { ShellSurface, type ShellSurfaces } from '@ragbits/chat'
import { CONTROL_BORDER, FOCUS_RING, WithTip } from './controls'

export function ConfirmDialog({
    shell,
    id,
    open,
    title,
    text,
    action,
    actionLabel,
    danger = false,
    busy = false,
    onConfirm,
    onClose,
    testId,
}: {
    shell: ShellSurfaces
    id: string
    open: boolean
    title: string
    text: string
    action: string
    actionLabel?: string
    danger?: boolean
    busy?: boolean
    onConfirm: () => void
    onClose: () => void
    testId: string
}) {
    return (
        <ShellSurface
            shell={shell}
            kind="modal"
            id={id}
            open={open}
            onClose={onClose}
            title={title}
            dismissable={!busy}
            testId={testId}
            footer={
                <div className="flex items-center justify-end gap-2">
                    <button type="button" onClick={onClose} disabled={busy} className="agui-button" data-variant="bordered" data-testid={`${testId}-cancel`}>
                        Cancel
                    </button>
                    <button
                        type="button"
                        onClick={onConfirm}
                        disabled={busy}
                        aria-label={actionLabel}
                        className="agui-button"
                        data-variant="solid"
                        data-tone={danger ? 'danger' : undefined}
                        data-testid={`${testId}-confirm`}
                    >
                        {action}
                    </button>
                </div>
            }
        >
            <p className="text-sm text-ink-muted">{text}</p>
        </ShellSurface>
    )
}

/** The name a fork starts with: the original's, plus `-copy`, kept within the 64 characters a name may have. */
export const forkName = (name: string): string => `${name.slice(0, 59)}-copy`

/**
 * Fork a skill you do not own: a new personal skill under a name you choose. The server applies
 * the rules of a new skill's name and says why it refuses one; the reason shows here.
 */
export function ForkDialog({
    shell,
    open,
    name,
    busy = false,
    onFork,
    onClose,
}: {
    shell: ShellSurfaces
    open: boolean
    name: string
    busy?: boolean
    /** Resolves once the fork exists; rejects with the reason it was refused. */
    onFork: (newName: string) => Promise<void>
    onClose: () => void
}) {
    const [newName, setNewName] = useState(() => forkName(name))
    const [error, setError] = useState<string | null>(null)
    const formId = useId()
    const inputId = useId()
    const empty = newName.trim() === ''

    const submit = (event: FormEvent) => {
        event.preventDefault()
        if (empty || busy) return
        setError(null)
        onFork(newName.trim()).then(onClose, (caught: unknown) => setError(caught instanceof Error ? caught.message : String(caught)))
    }

    return (
        <ShellSurface
            shell={shell}
            kind="modal"
            id="skills.fork"
            open={open}
            onClose={onClose}
            title={`Fork ${name}`}
            dismissable={!busy}
            testId="skill-fork"
            footer={
                <div className="flex items-center justify-end gap-2">
                    <button type="button" onClick={onClose} disabled={busy} className="agui-button" data-variant="bordered" data-testid="skill-fork-cancel">
                        Cancel
                    </button>
                    {empty ? (
                        <WithTip text="Nothing to fork yet: give your fork a name." testId="skill-fork-reason">
                            {(describedBy) => (
                                <button
                                    type="button"
                                    aria-disabled="true"
                                    aria-describedby={describedBy}
                                    onClick={(event) => event.preventDefault()}
                                    className="agui-button cursor-not-allowed opacity-50"
                                    data-variant="solid"
                                    data-testid="skill-fork-confirm"
                                >
                                    Fork
                                </button>
                            )}
                        </WithTip>
                    ) : (
                        <button type="submit" form={formId} disabled={busy} className="agui-button" data-variant="solid" data-testid="skill-fork-confirm">
                            Fork
                        </button>
                    )}
                </div>
            }
        >
            <form id={formId} onSubmit={submit} className="space-y-1.5">
                <label htmlFor={inputId} className="block text-sm font-medium">
                    Name of your fork
                </label>
                <input
                    id={inputId}
                    type="text"
                    value={newName}
                    onChange={(event) => setNewName(event.target.value)}
                    disabled={busy}
                    aria-describedby={`${inputId}-hint`}
                    className={`w-full rounded-md border ${CONTROL_BORDER} bg-surface px-2.5 py-1.5 text-sm ${FOCUS_RING}`}
                    data-testid="skill-fork-name"
                />
                <p id={`${inputId}-hint`} className="text-xs text-ink-muted">
                    Your own copy, linked to the original. It cannot have a marketplace or Core name. It goes to Personal, where you can change it and submit it as a new
                    skill.
                </p>
                {error && (
                    <p role="alert" className="rounded-md border border-alert bg-alert-soft px-2.5 py-1.5 text-xs text-alert" data-testid="skill-fork-error">
                        {error}
                    </p>
                )}
            </form>
        </ShellSurface>
    )
}
