import type { Category, MemoryType } from './api'
import { COPY } from './copy'

const BOX = 'box-border inline-flex h-[26px] w-[148px] shrink-0 items-center rounded-agui border border-line text-[12.5px]'

/** The entry's category among those the deployment offers, each with its lifetime; any other, such
    as an `instruction` set through the API, is shown as it is, in a box of the same size. */
export function CategoryPicker({
    type,
    categories,
    disabled,
    onChange,
}: {
    type: MemoryType
    categories: Category[]
    disabled: boolean
    onChange: (type: MemoryType) => void
}) {
    if (!categories.some((category) => category.type === type)) {
        return <span className={`${BOX} px-2 text-ink-muted`}>{COPY.panel.types[type]}</span>
    }
    return (
        <select
            aria-label={COPY.panel.category}
            value={type}
            disabled={disabled}
            onChange={(event) => onChange(event.target.value as MemoryType)}
            className={`${BOX} cursor-pointer bg-paper px-1.5 text-ink disabled:cursor-default disabled:opacity-50`}
        >
            {categories.map((category) => (
                <option key={category.type} value={category.type}>
                    {COPY.panel.categoryLabel(COPY.panel.types[category.type], category.lifetimeDays)}
                </option>
            ))}
        </select>
    )
}
