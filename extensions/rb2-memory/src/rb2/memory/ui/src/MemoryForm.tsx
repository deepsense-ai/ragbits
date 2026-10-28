import { useState } from 'react'
import type { Category, MemoryType } from './api'
import { CategoryPicker } from './CategoryPicker'
import { COPY } from './copy'

/**
 * The text of a memory being added or edited. `onSubmit` answers `null` once the text is stored, or
 * the message to show beside it, such as the server's reason for refusing it.
 */
export function MemoryForm({
    initial,
    maxChars,
    label,
    categories,
    category,
    onSubmit,
    onCancel,
}: {
    initial: string
    maxChars: number
    label: string
    categories: Category[]
    /** The category asked for when adding; `null` for an edit, whose row changes the category. */
    category: MemoryType | null
    onSubmit: (content: string, type: MemoryType | null) => Promise<string | null>
    onCancel: () => void
}) {
    const [content, setContent] = useState(initial)
    const [type, setType] = useState(category)
    const [saving, setSaving] = useState(false)
    const [error, setError] = useState<string | null>(null)
    const valid = content.trim().length > 0 && content.length <= maxChars
    return (
        <form
            className="flex flex-col gap-2"
            onSubmit={(event) => {
                event.preventDefault()
                if (!valid) return
                setSaving(true)
                void onSubmit(content.trim(), type)
                    .then(setError)
                    .finally(() => setSaving(false))
            }}
        >
            <label className="block text-[12.5px] font-medium text-ink-muted">
                {label}
                <textarea
                    autoFocus
                    rows={2}
                    value={content}
                    maxLength={maxChars}
                    onChange={(event) => setContent(event.target.value)}
                    className={
                        'mt-1.5 block w-full resize-none rounded-md border bg-paper px-2.5 py-2 text-[14.5px] leading-[22px] ' +
                        'text-ink focus:border-accent focus:outline-none ' +
                        (error ? 'border-alert' : 'border-line')
                    }
                />
            </label>
            {error && (
                <p role="alert" className="rounded-md border border-alert bg-alert-soft px-2.5 py-2 text-[13px] text-ink">
                    {error}
                </p>
            )}
            <div className="flex min-h-[30px] items-center gap-2.5">
                {type !== null && <CategoryPicker type={type} categories={categories} disabled={saving} onChange={setType} />}
                <span className="text-[12.5px] text-ink-muted">
                    {content.length}/{maxChars}
                </span>
                <span className="flex-1" />
                <button type="button" className="agui-button" data-variant="light" data-size="sm" onClick={onCancel}>
                    {COPY.panel.cancel}
                </button>
                <button type="submit" className="agui-button" data-variant="solid" data-size="sm" disabled={!valid || saving}>
                    {COPY.panel.save}
                </button>
            </div>
        </form>
    )
}
