/**
 * Pick one thing from a list you can type into.
 *
 * Every list on the console's access screens used to be a fixed set of three: three role pills,
 * three radio buttons. Roles are now built by an operator and permissions are a catalogue that
 * grows with the routes, so every one of those places is a list with no bound on its length — and
 * a radio group or a bare `<select>` stops being usable somewhere around a dozen entries. A
 * `<select>` in particular only type-aheads on the first characters of an option, which is useless
 * when the thing you remember is in the middle of the label.
 *
 * One component for all of them, so the gesture is the same wherever you meet it: a button showing
 * what is chosen, and — once open — a filter over a listbox. Closing on an outside pointerdown or
 * Escape closes it, as it does every popover in the console.
 *
 * The list is **portalled to the body and positioned fixed**, which looks like overkill until you
 * put one in a table: `.accessTable` is `display:block; overflow-x:auto`, and an absolutely
 * positioned child of a scroll container is clipped by it. The dropdown rendered inline was cut
 * off at the row's edge — visible only as a sliver, or not at all.
 */
import { useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'

export interface PickerOption {
    id: string
    label: string
    /** The dim second line — an id, a group, whatever tells two similar labels apart. */
    hint?: string
    /** Tooltip on the option and, when chosen, on the trigger. */
    title?: string
}

export function SearchPicker({
    options, value, label, placeholder, disabled, empty, onPick,
}: {
    options: PickerOption[]
    /** The chosen id, or '' for none. */
    value: string
    /** The accessible name of the control — "Console role for ada@corp". */
    label: string
    /** What the trigger reads when nothing is chosen. */
    placeholder?: string
    disabled?: boolean
    /** What to say when the filter matches nothing. */
    empty?: string
    onPick: (id: string) => void
}) {
    const [open, setOpen] = useState(false)
    const [filter, setFilter] = useState('')
    const [active, setActive] = useState(0)
    const [at, setAt] = useState<{ top: number; left: number; width: number } | null>(null)
    const box = useRef<HTMLSpanElement>(null)
    const list = useRef<HTMLUListElement>(null)
    const listId = useId()

    // Measured before paint, from the anchor's own rect: the list is fixed, so it has to be told
    // where the control is rather than inheriting it.
    useLayoutEffect(() => {
        if (!open || !box.current) return
        const rect = box.current.getBoundingClientRect()
        setAt({ top: rect.bottom + 4, left: rect.left, width: Math.max(rect.width, 220) })
    }, [open])

    useEffect(() => {
        if (!open) return
        const away = (event: PointerEvent) => {
            const target = event.target as Node
            if (!box.current?.contains(target) && !list.current?.contains(target)) setOpen(false)
        }
        // Fixed coordinates go stale the moment anything scrolls under them, and a dropdown that
        // has drifted off its control is worse than one that closed. Capture phase, so a scroll
        // inside the table counts too — but not the picker's own scrolls (the list, or a filter
        // longer than its input), which move nothing under it.
        const shut = () => setOpen(false)
        const scrolled = (event: Event) => {
            const target = event.target as Node
            if (!box.current?.contains(target) && !list.current?.contains(target)) setOpen(false)
        }
        document.addEventListener('pointerdown', away)
        window.addEventListener('scroll', scrolled, true)
        window.addEventListener('resize', shut)
        return () => {
            document.removeEventListener('pointerdown', away)
            window.removeEventListener('scroll', scrolled, true)
            window.removeEventListener('resize', shut)
        }
    }, [open])

    const chosen = options.find((option) => option.id === value)
    const needle = filter.trim().toLowerCase()
    const shown = needle
        ? options.filter((option) =>
            option.label.toLowerCase().includes(needle) ||
            option.id.toLowerCase().includes(needle) ||
            (option.hint ?? '').toLowerCase().includes(needle))
        : options

    const choose = (id: string) => { setOpen(false); setFilter(''); onPick(id) }

    if (!open) {
        return <button
            type="button"
            className="pickerTrigger"
            disabled={disabled}
            title={chosen?.title ?? label}
            aria-label={label}
            onClick={() => { setFilter(''); setActive(0); setOpen(true) }}
        >{chosen?.label ?? placeholder ?? 'choose…'}<i aria-hidden="true">▾</i></button>
    }

    // Arrow keys and Enter live on the input rather than on each option: the input keeps focus the
    // whole time, so typing and choosing are one gesture instead of a tab out and back.
    const onKey = (event: React.KeyboardEvent) => {
        if (event.key === 'Escape') { setOpen(false); return }
        if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
            event.preventDefault()
            if (!shown.length) return
            const step = event.key === 'ArrowDown' ? 1 : -1
            setActive((current) => (current + step + shown.length) % shown.length)
        }
        if (event.key === 'Enter') {
            event.preventDefault()
            if (shown[active]) choose(shown[active].id)
        }
    }

    return <span className="picker" ref={box}>
        <input
            type="text"
            autoFocus
            role="combobox"
            aria-expanded="true"
            aria-controls={listId}
            aria-label={label}
            value={filter}
            placeholder="search…"
            onChange={(e) => { setFilter(e.target.value); setActive(0) }}
            onKeyDown={onKey}
        />
        {at && createPortal(
            <ul
                className="pickerList"
                ref={list}
                role="listbox"
                id={listId}
                aria-label={label}
                style={{ top: at.top, left: at.left, minWidth: at.width }}
                onKeyDown={onKey}
            >
                {!shown.length && <li className="accessUnknown">{empty ?? 'nothing matches'}</li>}
                {shown.map((option, index) => (
                    <li key={option.id}>
                        <button
                            type="button"
                            role="option"
                            aria-selected={option.id === value}
                            className={index === active ? 'active' : undefined}
                            title={option.title}
                            onMouseEnter={() => setActive(index)}
                            onClick={() => choose(option.id)}
                        >{option.label}{option.hint && <small>{option.hint}</small>}</button>
                    </li>
                ))}
            </ul>,
            document.body,
        )}
    </span>
}
