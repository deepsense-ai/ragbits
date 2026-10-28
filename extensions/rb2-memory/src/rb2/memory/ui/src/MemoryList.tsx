import { Icon } from '@ragbits/agui-react'
import type { Category, Memory, MemoryPatch, MemoryType } from './api'
import { SectionHeading } from './controls'
import { COPY } from './copy'
import { MemoryForm } from './MemoryForm'
import { MemoryRow } from './MemoryRow'

function EmptyMemories() {
    return (
        <div className="flex flex-col items-center gap-2 rounded-lg border border-dashed border-line px-6 py-10 text-center">
            <span className="flex size-10 items-center justify-center rounded-full bg-surface-sunken text-ink-muted">
                <Icon name="sparkles" />
            </span>
            <p className="mt-1 text-[14.5px] font-medium text-ink">{COPY.panel.emptyTitle}</p>
            <p className="max-w-md text-[13px] text-ink-muted">{COPY.panel.emptyHint}</p>
        </div>
    )
}

/** The "Memories" section: the entries in one list, with the add form as its first row while open. */
export function MemoryList({
    memories,
    loading,
    adding,
    defaultCategory,
    maxChars,
    categories,
    busy,
    onAdd,
    onCancelAdd,
    onEdit,
    onDelete,
    onPatch,
}: {
    /** In the order the panel shows them. */
    memories: Memory[]
    loading: boolean
    adding: boolean
    defaultCategory: MemoryType
    maxChars: number
    categories: Category[]
    busy: ReadonlySet<string>
    onAdd: (content: string, type: MemoryType) => Promise<string | null>
    onCancelAdd: () => void
    onEdit: (memory: Memory, content: string) => Promise<string | null>
    onDelete: (memory: Memory) => void
    onPatch: (memory: Memory, patch: MemoryPatch) => void
}) {
    const listed = adding || memories.length > 0
    return (
        <section>
            <SectionHeading title={COPY.panel.memories} count={loading ? null : memories.length} />
            {loading && <p className="text-[13px] text-ink-muted">{COPY.panel.loading}</p>}
            {!loading && !listed && <EmptyMemories />}
            {listed && (
                <div className="divide-y divide-line overflow-hidden rounded-lg border border-line bg-surface">
                    {adding && (
                        <div className="bg-surface-sunken px-4 py-3">
                            <MemoryForm
                                initial=""
                                maxChars={maxChars}
                                label={COPY.panel.addLabel}
                                categories={categories}
                                category={defaultCategory}
                                onSubmit={(content, type) => onAdd(content, type ?? defaultCategory)}
                                onCancel={onCancelAdd}
                            />
                        </div>
                    )}
                    {memories.map((memory) => (
                        <MemoryRow
                            key={memory.id}
                            memory={memory}
                            maxChars={maxChars}
                            categories={categories}
                            busy={busy.has(memory.id)}
                            onEdit={onEdit}
                            onDelete={onDelete}
                            onPatch={onPatch}
                        />
                    ))}
                </div>
            )}
        </section>
    )
}
