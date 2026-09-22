/**
 * MemoryPanel — the shell panel behind the "Memory" workspace entry: what the assistant remembers
 * about this user across conversations, with the user's own switch, an add form, per-entry edit,
 * priority and delete, and a confirmed wipe.
 *
 * The panel owns the *state* (the listing, optimistic edits, the error line); the overlay, its
 * title, Escape and focus are `ShellSurface`'s (ADR 0105), so it draws nothing the widget's shared
 * shell, button and form classes do not already provide.
 */
import { useCallback, useEffect, useMemo, useState } from 'react'
import { ShellSurface, type ShellSurfaces } from '@ragbits/chat'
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
    shell,
    open,
    onClose,
}: {
    client: MemoryClient
    maxContentChars: number
    /** The widget's surface registry (`ctx.shell`), which arbitrates this panel against others. */
    shell: ShellSurfaces
    open: boolean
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

    // Listed afresh each time the panel opens — and never while it is shut, so a closed panel
    // costs no request. Closing also drops the transient forms, the last error and the stale
    // list, so reopening starts clean rather than flashing the previous visit under "Loading…".
    useEffect(() => {
        if (!open) {
            setAdding(false)
            setConfirmingWipe(false)
            setError(null)
            setMemories([])
            return
        }
        setLoading(true)
        const controller = new AbortController()
        client
            .list(controller.signal)
            .then((listing) => {
                setMemories(listing.memories)
                setEnabled(listing.enabled)
                setError(null)
            })
            .catch((failure: unknown) => {
                if (!controller.signal.aborted) setError(message(failure, 'Failed to load memories'))
            })
            .finally(() => {
                if (!controller.signal.aborted) setLoading(false)
            })
        return () => controller.abort()
    }, [client, open])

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

    const footer = (
        <div className="flex items-center justify-between gap-2">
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
    )

    return (
        <ShellSurface
            shell={shell}
            kind="panel"
            id="memory.panel"
            open={open}
            onClose={onClose}
            title="Memory"
            subtitle="What the assistant remembers about you across conversations."
            footer={footer}
            testId="memory-panel"
        >
            <div className="space-y-3">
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
                    <p role="alert" className="text-sm text-alert">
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
        </ShellSurface>
    )
}
