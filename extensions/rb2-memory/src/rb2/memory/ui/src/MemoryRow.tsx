import { useState } from 'react'
import { Icon } from '@ragbits/agui-react'
import type { Category, Memory, MemoryPatch } from './api'
import { CategoryPicker } from './CategoryPicker'
import { DangerButton, IconButton } from './controls'
import { COPY } from './copy'
import { shortDate } from './dates'
import { MemoryForm } from './MemoryForm'
import { MAX_PRIORITY, toConfidence, toPriority } from './priority'

/** Private (a lock) until the owner lets group conversations use the entry (people): one fixed icon
    button, its tooltip saying what the current setting means. */
function SharingToggle({
    shareable,
    disabled,
    onChange,
}: {
    shareable: boolean
    disabled: boolean
    onChange: (shareable: boolean) => void
}) {
    return (
        <button
            type="button"
            role="switch"
            aria-checked={shareable}
            aria-label={COPY.panel.sharing.share}
            title={shareable ? COPY.panel.sharing.shared : COPY.panel.sharing.private}
            disabled={disabled}
            onClick={() => onChange(!shareable)}
            className={
                'agui-button ' +
                (shareable ? 'bg-accent-soft text-accent' : 'text-ink-muted hover:bg-ink/[0.07] hover:text-ink')
            }
            data-size="sm"
            data-icon-only
        >
            <Icon name={shareable ? 'users' : 'lock'} />
        </button>
    )
}

function PriorityDots({
    confidence,
    disabled,
    onChange,
}: {
    confidence: number
    disabled: boolean
    onChange: (priority: number) => void
}) {
    const current = toPriority(confidence)
    return (
        <div
            className="flex items-center"
            role="group"
            aria-label={COPY.panel.priority}
            title={COPY.panel.priorityOf(current, MAX_PRIORITY)}
            data-priority={current}
        >
            {Array.from({ length: MAX_PRIORITY }, (_, index) => index + 1).map((level) => (
                <button
                    key={level}
                    type="button"
                    aria-label={COPY.panel.setPriority(level)}
                    aria-pressed={level === current}
                    disabled={disabled}
                    onClick={() => onChange(level)}
                    className="flex size-3.5 cursor-pointer items-center justify-center rounded-full focus-visible:outline-2 focus-visible:outline-accent disabled:cursor-default"
                >
                    <span className={'size-1.5 rounded-full ' + (level <= current ? 'bg-accent' : 'bg-ink-faint/40')} />
                </button>
            ))}
        </div>
    )
}

function origin(memory: Memory): string {
    if (memory.provenance === 'user_edit') return COPY.panel.origin.typed
    return memory.layer === 'explicit' ? COPY.panel.origin.asked : COPY.panel.origin.learned
}

function MemoryDetails({
    memory,
    categories,
    busy,
    onPatch,
}: {
    memory: Memory
    categories: Category[]
    busy: boolean
    onPatch: (memory: Memory, patch: MemoryPatch) => void
}) {
    return (
        <div className="mt-1.5 flex min-h-[30px] flex-wrap items-center gap-x-3.5 gap-y-1 text-[12.5px] text-ink-muted">
            <CategoryPicker
                type={memory.type}
                categories={categories}
                disabled={busy}
                onChange={(type) => onPatch(memory, { type })}
            />
            <PriorityDots
                confidence={memory.confidence}
                disabled={busy}
                onChange={(priority) => onPatch(memory, { confidence: toConfidence(priority) })}
            />
            <span>{COPY.panel.dated(origin(memory), shortDate(memory.valid_from))}</span>
            {memory.inactive && (
                <span>{COPY.panel.unusedSince(shortDate(memory.last_reinforced_at ?? memory.created_at))}</span>
            )}
            {memory.source_conversation_id && !memory.source_available && <span>{COPY.panel.sourceDeleted}</span>}
        </div>
    )
}

/**
 * One memory in the panel's list. Its actions keep their size and place in every state: a change on
 * its way disables them, and a delete asks for confirmation in the details line, at the same height.
 * Editing the text is the one mode that gives the row the room of a form.
 */
export function MemoryRow({
    memory,
    maxChars,
    categories,
    busy,
    onEdit,
    onDelete,
    onPatch,
}: {
    memory: Memory
    maxChars: number
    categories: Category[]
    /** A change to this entry is on its way; its controls wait for the server's answer. */
    busy: boolean
    /** Answers `null` once the new text is stored, or the message to show in the form. */
    onEdit: (memory: Memory, content: string) => Promise<string | null>
    onDelete: (memory: Memory) => void
    onPatch: (memory: Memory, patch: MemoryPatch) => void
}) {
    const [editing, setEditing] = useState(false)
    const [confirming, setConfirming] = useState(false)
    return (
        <div data-testid={`memory-card-${memory.id}`} data-inactive={memory.inactive} className="px-4 py-3">
            {editing ? (
                <MemoryForm
                    initial={memory.content}
                    maxChars={maxChars}
                    label={COPY.panel.editLabel}
                    categories={categories}
                    category={null}
                    onSubmit={async (content) => {
                        const failure = await onEdit(memory, content)
                        if (failure === null) setEditing(false)
                        return failure
                    }}
                    onCancel={() => setEditing(false)}
                />
            ) : (
                <>
                    <div className="flex items-start gap-3">
                        <p className="min-w-0 flex-1 break-words pt-[3px] text-[14.5px] leading-[22px] text-ink">{memory.content}</p>
                        <div className="flex shrink-0 gap-0.5">
                            <SharingToggle
                                shareable={memory.shareable}
                                disabled={busy}
                                onChange={(shareable) => onPatch(memory, { shareable })}
                            />
                            <IconButton
                                icon="pencil"
                                label={COPY.panel.editLabel}
                                title={COPY.panel.edit}
                                danger={false}
                                disabled={busy}
                                onClick={() => setEditing(true)}
                            />
                            <IconButton
                                icon="trash"
                                label={COPY.panel.deleteMemory}
                                title={COPY.panel.delete}
                                danger
                                disabled={busy}
                                onClick={() => setConfirming(true)}
                            />
                        </div>
                    </div>
                    {confirming ? (
                        <div className="mt-1.5 flex h-[30px] items-center gap-2">
                            <span className="text-[13px] font-medium text-ink">{COPY.panel.forgetThis}</span>
                            <span className="flex-1" />
                            <button
                                type="button"
                                className="agui-button"
                                data-variant="light"
                                data-size="sm"
                                onClick={() => setConfirming(false)}
                            >
                                {COPY.panel.cancel}
                            </button>
                            <DangerButton
                                filled
                                label={COPY.panel.confirmDelete}
                                disabled={busy}
                                onClick={() => {
                                    setConfirming(false)
                                    onDelete(memory)
                                }}
                            >
                                {COPY.panel.delete}
                            </DangerButton>
                        </div>
                    ) : (
                        <MemoryDetails memory={memory} categories={categories} busy={busy} onPatch={onPatch} />
                    )}
                </>
            )}
        </div>
    )
}
