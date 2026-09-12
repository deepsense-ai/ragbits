/**
 * MemoryPanel — the dialog behind the "Memory" workspace entry: what the assistant remembers
 * about this user across conversations, with the user's own switch, an add form, per-entry edit,
 * priority and delete, and a confirmed wipe.
 *
 * The panel owns the *state* (the listing, optimistic edits, the error line); it draws nothing the
 * widget's shared button and form classes do not already provide.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type { Memory, MemoryClient } from './api'
import { MAX_PRIORITY, byPriority, toConfidence, toPriority } from './priority'

const message = (error: unknown, fallback: string): string =>
    error instanceof Error && error.message ? error.message : fallback

function PriorityPicker({ confidence, onChange }: { confidence: number; onChange: (priority: number) => void }) {
    const current = toPriority(confidence)
    return (
        <div className="flex items-center gap-1" role="group" aria-label="Priority" data-priority={current}>
            <span className="mr-1 text-xs text-ink-muted">Priority</span>
            {Array.from({ length: MAX_PRIORITY }, (_, index) => index + 1).map((level) => (
                <button
                    key={level}
                    type="button"
                    aria-label={`Set priority ${level}`}
                    aria-pressed={level === current}
                    onClick={() => onChange(level)}
                    className="rounded-full p-0.5 focus-visible:outline-2 focus-visible:outline-accent"
                >
                    <span
                        className={
                            'block size-2 rounded-full transition-colors ' +
                            (level <= current ? 'bg-accent' : 'bg-line')
                        }
                    />
                </button>
            ))}
        </div>
    )
}

function MemoryForm({
    initial,
    maxChars,
    label,
    onSubmit,
    onCancel,
}: {
    initial: string
    maxChars: number
    label: string
    onSubmit: (content: string) => Promise<boolean>
    onCancel: () => void
}) {
    const [content, setContent] = useState(initial)
    const [saving, setSaving] = useState(false)
    const valid = content.trim().length > 0 && content.length <= maxChars
    return (
        <form
            className="space-y-2 rounded-md border border-line bg-surface p-2"
            onSubmit={(event) => {
                event.preventDefault()
                if (!valid) return
                setSaving(true)
                void onSubmit(content.trim()).finally(() => setSaving(false))
            }}
        >
            <label className="block text-sm font-medium">
                {label}
                <textarea
                    autoFocus
                    rows={3}
                    value={content}
                    maxLength={maxChars}
                    onChange={(event) => setContent(event.target.value)}
                    className="mt-1 w-full rounded-md border border-line bg-paper px-2 py-1 text-sm"
                />
            </label>
            <div className="flex items-center justify-between">
                <span className="text-xs text-ink-muted">
                    {content.length}/{maxChars}
                </span>
                <div className="flex gap-2">
                    <button type="button" className="agui-button" data-variant="light" data-size="sm" onClick={onCancel}>
                        Cancel
                    </button>
                    <button type="submit" className="agui-button" data-variant="solid" data-size="sm" disabled={!valid || saving}>
                        Save
                    </button>
                </div>
            </div>
        </form>
    )
}

function MemoryCard({
    memory,
    maxChars,
    onEdit,
    onDelete,
    onPriority,
}: {
    memory: Memory
    maxChars: number
    onEdit: (memory: Memory, content: string) => Promise<boolean>
    onDelete: (memory: Memory) => Promise<boolean>
    onPriority: (memory: Memory, priority: number) => void
}) {
    const [editing, setEditing] = useState(false)
    const [confirming, setConfirming] = useState(false)
    const recorded = new Date(memory.valid_from).toLocaleDateString()
    if (editing) {
        return (
            <MemoryForm
                initial={memory.content}
                maxChars={maxChars}
                label="Edit memory"
                onSubmit={async (content) => {
                    const ok = await onEdit(memory, content)
                    if (ok) setEditing(false)
                    return ok
                }}
                onCancel={() => setEditing(false)}
            />
        )
    }
    return (
        <div
            data-testid={`memory-card-${memory.id}`}
            data-inactive={memory.inactive}
            className={'rounded-md border border-line p-2 ' + (memory.inactive ? 'opacity-60' : '')}
        >
            <div className="flex items-start gap-2">
                <p className="min-w-0 flex-1 break-words text-sm">{memory.content}</p>
                <div className="flex shrink-0 items-center gap-1">
                    <button
                        type="button"
                        className="agui-button"
                        data-variant="light"
                        data-size="sm"
                        aria-label="Edit memory"
                        onClick={() => setEditing(true)}
                    >
                        Edit
                    </button>
                    {/* Confirmed before it fires: unlike the inline notice next to a message, nothing
                        here shows the entry in the context that produced it. */}
                    {confirming ? (
                        <span className="flex items-center gap-1 text-xs">
                            <span>Forget this?</span>
                            <button
                                type="button"
                                className="agui-button"
                                data-variant="solid"
                                data-tone="danger"
                                data-size="sm"
                                aria-label="Confirm delete"
                                onClick={() => {
                                    setConfirming(false)
                                    void onDelete(memory)
                                }}
                            >
                                Confirm
                            </button>
                            <button
                                type="button"
                                className="agui-button"
                                data-variant="light"
                                data-size="sm"
                                onClick={() => setConfirming(false)}
                            >
                                Cancel
                            </button>
                        </span>
                    ) : (
                        <button
                            type="button"
                            className="agui-button"
                            data-variant="light"
                            data-tone="danger"
                            data-size="sm"
                            aria-label="Delete memory"
                            onClick={() => setConfirming(true)}
                        >
                            Delete
                        </button>
                    )}
                </div>
            </div>
            <PriorityPicker confidence={memory.confidence} onChange={(priority) => onPriority(memory, priority)} />
            <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-ink-muted">
                <span className="rounded-md border border-line px-1.5">{memory.layer}</span>
                <span>{recorded}</span>
                {memory.inactive && (
                    <span className="rounded-md border border-line px-1.5">
                        unused since {new Date(memory.last_reinforced_at ?? memory.created_at).toLocaleDateString()}
                    </span>
                )}
                {memory.source_conversation_id && !memory.source_available && (
                    <span className="rounded-md border border-line px-1.5">source deleted</span>
                )}
            </div>
        </div>
    )
}

export function MemoryPanel({
    client,
    maxContentChars,
    onClose,
}: {
    client: MemoryClient
    maxContentChars: number
    onClose: () => void
}) {
    const [memories, setMemories] = useState<Memory[]>([])
    // Null until the listing answered: the switch renders disabled rather than asserting a state
    // nobody confirmed.
    const [enabled, setEnabled] = useState<boolean | null>(null)
    const [loading, setLoading] = useState(true)
    const [error, setError] = useState<string | null>(null)
    const [adding, setAdding] = useState(false)
    const [confirmingWipe, setConfirmingWipe] = useState(false)
    const dialogRef = useRef<HTMLDivElement>(null)

    useEffect(() => {
        const controller = new AbortController()
        client
            .list(controller.signal)
            .then((listing) => {
                setMemories(listing.memories)
                setEnabled(listing.enabled)
            })
            .catch((failure: unknown) => {
                if (!controller.signal.aborted) setError(message(failure, 'Failed to load memories'))
            })
            .finally(() => {
                if (!controller.signal.aborted) setLoading(false)
            })
        return () => controller.abort()
    }, [client])

    useEffect(() => {
        const onKey = (event: KeyboardEvent) => {
            if (event.key === 'Escape') onClose()
        }
        document.addEventListener('keydown', onKey)
        return () => document.removeEventListener('keydown', onKey)
    }, [onClose])

    const attempt = useCallback(async (work: () => Promise<void>, fallback: string): Promise<boolean> => {
        try {
            await work()
            setError(null)
            return true
        } catch (failure) {
            setError(message(failure, fallback))
            return false
        }
    }, [])

    const ordered = useMemo(() => [...memories].sort(byPriority), [memories])

    const add = (content: string) =>
        attempt(async () => {
            const created = await client.create(content)
            setMemories((current) => [created, ...current])
            setAdding(false)
        }, 'Failed to save memory')

    const edit = (memory: Memory, content: string) =>
        attempt(async () => {
            const updated = await client.update(memory.id, { content })
            setMemories((current) => current.map((m) => (m.id === memory.id ? updated : m)))
        }, 'Failed to update memory')

    const remove = (memory: Memory) =>
        attempt(async () => {
            await client.remove(memory.id)
            setMemories((current) => current.filter((m) => m.id !== memory.id))
        }, 'Failed to delete memory')

    const setPriority = (memory: Memory, priority: number) =>
        void attempt(async () => {
            const updated = await client.update(memory.id, { confidence: toConfidence(priority) })
            setMemories((current) => current.map((m) => (m.id === memory.id ? updated : m)))
        }, 'Failed to update memory')

    const toggle = (next: boolean) => {
        const previous = enabled
        setEnabled(next)
        void attempt(() => client.setEnabled(next), 'Failed to change the memory setting').then((ok) => {
            // Roll the switch back, so it never shows a state the server rejected.
            if (!ok) setEnabled(previous)
        })
    }

    const wipe = () =>
        void attempt(async () => {
            await client.clear()
            setMemories([])
            setConfirmingWipe(false)
        }, 'Failed to clear memories')

    return (
        <div
            className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-4"
            onClick={(event) => {
                if (event.target === event.currentTarget) onClose()
            }}
        >
            <div
                ref={dialogRef}
                role="dialog"
                aria-modal="true"
                aria-labelledby="memory-panel-title"
                className="flex max-h-[85dvh] w-full max-w-lg flex-col rounded-lg border border-line bg-paper shadow-lg"
            >
                <div className="flex items-start justify-between gap-3 border-b border-line px-5 py-4">
                    <div>
                        <h2 id="memory-panel-title" className="text-base font-semibold">
                            Memory
                        </h2>
                        <p className="text-xs text-ink-muted">What the assistant remembers about you across conversations.</p>
                    </div>
                    <button type="button" className="agui-button" data-variant="light" data-size="sm" onClick={onClose} aria-label="Close">
                        Close
                    </button>
                </div>

                <div className="flex-1 space-y-3 overflow-y-auto px-5 py-4">
                    <label className="flex items-center justify-between gap-3 rounded-md border border-line p-3 text-sm">
                        <span>Use memory in conversations</span>
                        <input
                            type="checkbox"
                            role="switch"
                            aria-checked={enabled ?? true}
                            checked={enabled ?? true}
                            disabled={enabled === null}
                            onChange={(event) => toggle(event.target.checked)}
                            className="size-4 accent-accent"
                        />
                    </label>

                    {error && (
                        <p role="alert" className="text-sm text-danger">
                            {error}
                        </p>
                    )}
                    {loading && <p className="text-sm text-ink-muted">Loading…</p>}
                    {!loading && memories.length === 0 && !adding && (
                        <p className="text-sm text-ink-muted">Nothing remembered yet. Ask the assistant to remember something, or add it here.</p>
                    )}
                    {adding && (
                        <MemoryForm
                            initial=""
                            maxChars={maxContentChars}
                            label="What should the assistant remember about you?"
                            onSubmit={add}
                            onCancel={() => setAdding(false)}
                        />
                    )}
                    <div className="space-y-2">
                        {ordered.map((memory) => (
                            <MemoryCard
                                key={memory.id}
                                memory={memory}
                                maxChars={maxContentChars}
                                onEdit={edit}
                                onDelete={remove}
                                onPriority={setPriority}
                            />
                        ))}
                    </div>
                </div>

                <div className="flex items-center justify-between gap-2 border-t border-line px-5 py-3">
                    {/* Names the count rather than asking "delete everything?": the list scrolls, so the
                        footer may be the only place the size of what is about to go is visible. */}
                    {confirmingWipe ? (
                        <span className="flex items-center gap-2 text-sm">
                            <span>
                                Forget all {memories.length} {memories.length === 1 ? 'memory' : 'memories'}?
                            </span>
                            <button type="button" className="agui-button" data-variant="solid" data-tone="danger" data-size="sm" onClick={wipe}>
                                Delete all
                            </button>
                            <button type="button" className="agui-button" data-variant="light" data-size="sm" onClick={() => setConfirmingWipe(false)}>
                                Cancel
                            </button>
                        </span>
                    ) : (
                        <button
                            type="button"
                            className="agui-button"
                            data-variant="light"
                            data-tone="danger"
                            data-size="sm"
                            disabled={memories.length === 0}
                            onClick={() => setConfirmingWipe(true)}
                        >
                            Delete all
                        </button>
                    )}
                    <button type="button" className="agui-button" data-variant="solid" data-size="sm" disabled={adding} onClick={() => setAdding(true)}>
                        Add memory
                    </button>
                </div>
            </div>
        </div>
    )
}
