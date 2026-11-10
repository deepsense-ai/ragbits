/**
 * RecipientPicker — the "add people" field of the share dialog: the people picked so far as chips,
 * and, when the server has an address book, suggestions under what is typed. Without suggestions a
 * typed address becomes a chip on Enter, comma or space; the picker never *requires* a directory.
 *
 * Picking only collects. Sharing is a second act — the dialog's Share button — so a suggestion
 * clicked by mistake costs a chip, not an invitation.
 */
import { useEffect, useId, useRef, useState, type KeyboardEvent } from 'react'
import { Icon } from '@ragbits/agui-react'
import { suggestUsers, type ShareApiConfig, type SuggestedUser } from './api'
import { Avatar } from './people'

const DEBOUNCE_MS = 200

// Mirrors the server's liberal check: a local part, an `@`, a dotted domain, no whitespace.
export const EMAIL_RE = /^[^@\s]+@[^@\s]+\.[^@\s]+$/

/** Whether `email` is at one of `domains` — the server's exact-domain rule; `null` allows any. */
export function domainAllowed(email: string, domains: readonly string[] | null): boolean {
    return domains === null || domains.includes(email.slice(email.lastIndexOf('@') + 1).toLowerCase())
}

export interface RecipientPickerProps {
    /** The people picked so far. */
    picked: SuggestedUser[]
    onPick: (user: SuggestedUser) => void
    onUnpick: (email: string) => void
    /** What is typed but not yet a chip — the dialog shares it too, if it is an address. */
    query: string
    onQueryChange: (next: string) => void
    /** Enter on an empty field: share with who is picked. */
    onSubmit: () => void
    /** `null` disables suggestions altogether (no suggester on the server). */
    api: ShareApiConfig | null
    /** Lower-cased addresses that already have access: suggested, but not pickable again. */
    haveAccess: ReadonlySet<string>
    /** The domains a recipient must be at (`features.shares.recipient_domains`); `null` allows any. */
    recipientDomains?: readonly string[] | null
    disabled?: boolean
    inputRef?: React.RefObject<HTMLInputElement | null>
}

export function RecipientPicker({
    picked,
    onPick,
    onUnpick,
    query,
    onQueryChange,
    onSubmit,
    api,
    haveAccess,
    recipientDomains = null,
    disabled,
    inputRef,
}: RecipientPickerProps) {
    const [suggestions, setSuggestions] = useState<SuggestedUser[]>([])
    const [open, setOpen] = useState(false)
    const [active, setActive] = useState(-1)
    const listId = useId()
    const abortRef = useRef<AbortController | null>(null)
    const pickedEmails = new Set(picked.map((user) => user.email.toLowerCase()))
    const selectable = (user: SuggestedUser) =>
        !haveAccess.has(user.email.toLowerCase()) && domainAllowed(user.email, recipientDomains)
    const shown = suggestions.filter(
        (user) => !pickedEmails.has(user.email.toLowerCase()) && domainAllowed(user.email, recipientDomains)
    )
    // A complete address typed at a domain no one can be invited at: said under the field, never a chip.
    const typedAddress = query.trim().replace(/[,;]$/, '')
    const refused =
        !!recipientDomains?.length && EMAIL_RE.test(typedAddress) && !domainAllowed(typedAddress, recipientDomains)

    useEffect(() => {
        if (!api) return
        const trimmed = query.trim()
        if (!trimmed) {
            setSuggestions([])
            setOpen(false)
            return
        }
        const timer = setTimeout(() => {
            abortRef.current?.abort()
            const controller = new AbortController()
            abortRef.current = controller
            void suggestUsers(api, trimmed, controller.signal)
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
    }, [api, query])

    useEffect(() => () => abortRef.current?.abort(), [])

    const choose = (user: SuggestedUser, refocus = true): boolean => {
        if (!selectable(user)) return false
        onPick(user)
        onQueryChange('')
        setOpen(false)
        setSuggestions([])
        if (refocus) inputRef?.current?.focus()
        return true
    }

    // A typed address becomes a chip of its own, named by the address — unless it already has access.
    const commitTyped = (refocus = true): boolean => {
        const address = query.trim().replace(/[,;]$/, '')
        return EMAIL_RE.test(address) && choose({ email: address, name: null, userId: null }, refocus)
    }

    const onKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
        if (open && shown.length > 0) {
            if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
                event.preventDefault()
                const step = event.key === 'ArrowDown' ? 1 : -1
                setActive((i) => (i + step + shown.length) % shown.length)
                return
            }
            if (event.key === 'Enter' && active >= 0 && shown[active]) {
                event.preventDefault()
                choose(shown[active])
                return
            }
            if (event.key === 'Escape') {
                event.stopPropagation()
                setOpen(false)
                return
            }
        }
        if (event.key === 'Enter' || event.key === ',' || event.key === ';' || event.key === ' ') {
            if (query.trim() && commitTyped()) {
                event.preventDefault()
                return
            }
            if (event.key === 'Enter' && !query.trim()) {
                event.preventDefault()
                onSubmit()
            }
            return
        }
        if (event.key === 'Backspace' && !query && picked.length > 0) {
            onUnpick(picked[picked.length - 1].email)
        }
    }

    return (
        <div className="relative min-w-0 flex-1">
            <div
                className="flex min-h-[38px] flex-wrap items-center gap-1.5 rounded-md border border-line bg-surface px-2 py-1 focus-within:outline-2 focus-within:outline-offset-[-1px] focus-within:outline-accent"
                onClick={() => inputRef?.current?.focus()}
            >
                {picked.map((user) => (
                    <span
                        key={user.email}
                        className="inline-flex h-[26px] max-w-full items-center gap-1.5 rounded-full bg-accent-soft py-0 pl-[3px] pr-1 text-[13px] text-ink"
                    >
                        <Avatar label={user.name ?? user.email} tone="ink" size={20} />
                        <span className="truncate">{user.name ?? user.email}</span>
                        <button
                            type="button"
                            onClick={(event) => {
                                event.stopPropagation()
                                onUnpick(user.email)
                            }}
                            aria-label={`Remove ${user.name ?? user.email}`}
                            className="inline-flex h-[18px] w-[18px] items-center justify-center rounded-full text-ink-muted hover:text-ink"
                        >
                            <Icon name="x" />
                        </button>
                    </span>
                ))}
                <input
                    ref={inputRef}
                    type="text"
                    value={query}
                    disabled={disabled}
                    onChange={(e) => onQueryChange(e.target.value)}
                    onKeyDown={onKeyDown}
                    onBlur={() => {
                        setTimeout(() => setOpen(false), 120)
                        commitTyped(false)
                    }}
                    onFocus={() => shown.length > 0 && setOpen(true)}
                    placeholder={
                        picked.length > 0
                            ? 'Add more people…'
                            : api
                              ? 'Add people by name or email…'
                              : 'Add people by email…'
                    }
                    aria-label="Add people"
                    role={api ? 'combobox' : undefined}
                    aria-autocomplete={api ? 'list' : undefined}
                    aria-expanded={api ? open : undefined}
                    aria-controls={api ? listId : undefined}
                    aria-activedescendant={open && active >= 0 ? `${listId}-${active}` : undefined}
                    autoComplete="off"
                    className="min-w-[8rem] flex-1 border-0 bg-transparent py-1 text-sm text-ink outline-none placeholder:text-ink-faint"
                />
            </div>
            {refused && (
                <p role="alert" className="mt-1 text-xs text-alert">
                    Only addresses at {recipientDomains.join(' or ')} can be added.
                </p>
            )}
            {api && open && shown.length > 0 && (
                <ul
                    id={listId}
                    role="listbox"
                    aria-label="Suggested people"
                    className="absolute left-0 right-0 z-10 mt-1 max-h-64 overflow-auto rounded-md border border-line bg-paper py-1 shadow-lg"
                >
                    {shown.map((user, index) => {
                        const pickable = selectable(user)
                        return (
                            <li
                                key={user.email}
                                id={`${listId}-${index}`}
                                role="option"
                                aria-selected={index === active}
                                aria-disabled={!pickable || undefined}
                                onMouseDown={(e) => {
                                    e.preventDefault() // keep the input's focus; blur would close the list first
                                    choose(user)
                                }}
                                onMouseEnter={() => setActive(index)}
                                className={`flex items-center gap-2.5 px-3 py-1.5 text-sm ${
                                    !pickable
                                        ? 'cursor-default text-ink-faint'
                                        : index === active
                                          ? 'cursor-pointer bg-accent-soft text-ink'
                                          : 'cursor-pointer text-ink'
                                }`}
                            >
                                <Avatar label={user.name ?? user.email} size={28} />
                                <span className="flex min-w-0 flex-1 flex-col">
                                    <span className="truncate">{user.name ?? user.email}</span>
                                    {user.name && <span className="truncate text-xs text-ink-muted">{user.email}</span>}
                                </span>
                                {!pickable && <span className="shrink-0 text-xs text-ink-muted">Has access</span>}
                            </li>
                        )
                    })}
                </ul>
            )}
        </div>
    )
}
