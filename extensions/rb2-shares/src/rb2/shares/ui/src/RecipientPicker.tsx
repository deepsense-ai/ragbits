/**
 * RecipientPicker — the "invite by email" field with, when the server has an address book, a
 * suggestion list under it. Without suggestions it is a plain email input, which is exactly what
 * the dialog offered before: the picker never *requires* a directory.
 *
 * A suggestion fills the field; it does not send. Choosing is cheap, inviting is a second act with
 * a permission attached, and folding the two together invites the wrong person one keystroke too
 * early.
 */
import { useEffect, useId, useRef, useState, type KeyboardEvent } from 'react'
import { suggestUsers, type ShareApiConfig, type SuggestedUser } from './api'

const DEBOUNCE_MS = 200

export interface RecipientPickerProps {
    value: string
    onChange: (next: string) => void
    onSubmit: () => void
    /** `null` disables suggestions altogether (no suggester on the server). */
    api: ShareApiConfig | null
    disabled?: boolean
    inputRef?: React.RefObject<HTMLInputElement | null>
}

export function RecipientPicker({ value, onChange, onSubmit, api, disabled, inputRef }: RecipientPickerProps) {
    const [suggestions, setSuggestions] = useState<SuggestedUser[]>([])
    const [open, setOpen] = useState(false)
    const [active, setActive] = useState(-1)
    const listId = useId()
    const abortRef = useRef<AbortController | null>(null)

    // Ask after a pause in typing, and drop an answer that arrives after the next keystroke: a
    // slow directory must not paint stale rows over a fresher query.
    useEffect(() => {
        if (!api) return
        const query = value.trim()
        if (!query) {
            setSuggestions([])
            setOpen(false)
            return
        }
        const timer = setTimeout(() => {
            abortRef.current?.abort()
            const controller = new AbortController()
            abortRef.current = controller
            void suggestUsers(api, query, controller.signal)
                .then((found) => {
                    if (controller.signal.aborted) return
                    setSuggestions(found)
                    setOpen(found.length > 0)
                    setActive(-1)
                })
                .catch(() => {
                    /* aborted, or the address book is down — the field still works */
                })
        }, DEBOUNCE_MS)
        return () => clearTimeout(timer)
    }, [api, value])

    useEffect(() => () => abortRef.current?.abort(), [])

    const choose = (user: SuggestedUser) => {
        onChange(user.email)
        setOpen(false)
        setSuggestions([])
        inputRef?.current?.focus()
    }

    const onKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
        if (open && suggestions.length > 0) {
            if (event.key === 'ArrowDown') {
                event.preventDefault()
                setActive((i) => (i + 1) % suggestions.length)
                return
            }
            if (event.key === 'ArrowUp') {
                event.preventDefault()
                setActive((i) => (i <= 0 ? suggestions.length - 1 : i - 1))
                return
            }
            if (event.key === 'Enter' && active >= 0) {
                event.preventDefault()
                choose(suggestions[active])
                return
            }
            if (event.key === 'Escape') {
                event.stopPropagation()
                setOpen(false)
                return
            }
        }
        if (event.key === 'Enter') onSubmit()
    }

    return (
        <div className="relative min-w-0 flex-1">
            <input
                ref={inputRef}
                type="email"
                value={value}
                disabled={disabled}
                onChange={(e) => onChange(e.target.value)}
                onKeyDown={onKeyDown}
                onBlur={() => setTimeout(() => setOpen(false), 120)}
                onFocus={() => suggestions.length > 0 && setOpen(true)}
                placeholder={api ? 'Invite by name or email…' : 'Invite by email…'}
                aria-label="Invite by email"
                role={api ? 'combobox' : undefined}
                aria-autocomplete={api ? 'list' : undefined}
                aria-expanded={api ? open : undefined}
                aria-controls={api ? listId : undefined}
                aria-activedescendant={open && active >= 0 ? `${listId}-${active}` : undefined}
                autoComplete="off"
                className="w-full rounded-md border border-line bg-surface px-3 py-2 text-sm text-ink placeholder:text-ink-faint focus-visible:outline-2 focus-visible:outline-offset-[-1px] focus-visible:outline-accent"
            />
            {api && open && suggestions.length > 0 && (
                <ul
                    id={listId}
                    role="listbox"
                    aria-label="Suggested people"
                    className="absolute left-0 right-0 z-10 mt-1 max-h-56 overflow-auto rounded-md border border-line bg-paper py-1 shadow-lg"
                >
                    {suggestions.map((user, index) => (
                        <li
                            key={user.email}
                            id={`${listId}-${index}`}
                            role="option"
                            aria-selected={index === active}
                            onMouseDown={(e) => {
                                e.preventDefault() // keep the input's focus; blur would close the list first
                                choose(user)
                            }}
                            onMouseEnter={() => setActive(index)}
                            className={`cursor-pointer px-3 py-1.5 text-sm ${
                                index === active ? 'bg-accent/10 text-accent' : 'text-ink'
                            }`}
                        >
                            <span className="block truncate">{user.name ?? user.email}</span>
                            {user.name && <span className="block truncate text-xs text-ink-faint">{user.email}</span>}
                        </li>
                    ))}
                </ul>
            )}
        </div>
    )
}
