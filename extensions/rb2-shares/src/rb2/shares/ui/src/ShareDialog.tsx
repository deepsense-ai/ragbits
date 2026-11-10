/**
 * ShareDialog — the owner's "Share conversation" panel, shipped by the extension that owns the
 * share routes: add people (with the server's suggestions when it has an address book), choose
 * whether they are told and with what note, see everyone who has access — the owner first — and
 * take access away again, with an undo. Each share carries the permission the owner picks, where
 * the application allows more than view only.
 *
 * Nothing is handed to the owner to relay. An invite grants a known same-tenant user at once; an
 * address with no account waits for its first verified sign-in and finds the share in the app. The
 * org link, where the application allows it, is a standing door for the whole organization — the
 * link *is* the grant, so revoking it withdraws everyone's access at once. "Copy link" is the
 * conversation's own address: it opens only for people who already have access.
 *
 * Overlay and focus handling follow the extension modals' rule: an embedded widget must never
 * throw a modal over its host's page, and a keyboard user must not tab out behind the backdrop.
 */
import { useCallback, useEffect, useId, useMemo, useRef, useState, type ReactNode } from 'react'
import { HistoryApiError, type ConversationShares, type HistoryClient, type SharePermission } from '@ragbits/agui'
import { Icon, useLeaving } from '@ragbits/agui-react'
import type { ShareApiConfig, SuggestedUser } from './api'
import { Avatar, relativeDay } from './people'
import { domainAllowed, EMAIL_RE, RecipientPicker } from './RecipientPicker'

const FOCUSABLE = 'button:not(:disabled), [href], input, select, textarea, [tabindex]:not([tabindex="-1"])'

/** The shareable URL for a token: the current page plus `?share=` — where the recipient should land
 *  in both variants (the full app picks it up itself; an embedding host routes its own `?share=`). */
export function shareUrl(token: string): string {
    return `${window.location.origin}${window.location.pathname}?share=${encodeURIComponent(token)}`
}

const PERMISSION_LABELS: Record<SharePermission, string> = { read: 'View only', write: 'Can reply' }

const NOTE_MAX = 500

function PermissionSelect({
    value,
    onChange,
    label,
    disabled,
    allowReplyGrants,
}: {
    value: SharePermission
    onChange: (next: SharePermission) => void
    label: string
    disabled?: boolean
    allowReplyGrants: boolean
}) {
    // The server caps every recipient at view-only, so there is no choice to make.
    if (!allowReplyGrants) {
        return <span className="shrink-0 text-[13px] text-ink-muted">{PERMISSION_LABELS.read}</span>
    }
    return (
        <select
            value={value}
            aria-label={label}
            disabled={disabled}
            onChange={(e) => onChange(e.target.value as SharePermission)}
            className="shrink-0 rounded-md border border-line bg-surface px-2 py-1.5 text-xs text-ink-muted hover:border-ink-faint hover:text-ink disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
        >
            <option value="read">{PERMISSION_LABELS.read}</option>
            <option value="write">{PERMISSION_LABELS.write}</option>
        </select>
    )
}

/** A row's ⋯ menu with its one action — kept behind a menu so a stray click on the row cannot
 *  take someone's access away. */
function RowMenu({ label, action, onAction }: { label: string; action: string; onAction: () => void }) {
    const [open, setOpen] = useState(false)
    const ref = useRef<HTMLDivElement>(null)
    useEffect(() => {
        if (!open) return
        const onDown = (event: MouseEvent) => {
            if (!ref.current?.contains(event.target as Node)) setOpen(false)
        }
        document.addEventListener('mousedown', onDown)
        return () => document.removeEventListener('mousedown', onDown)
    }, [open])
    return (
        <div ref={ref} className="relative shrink-0">
            <button
                type="button"
                aria-label={label}
                aria-haspopup="menu"
                aria-expanded={open}
                onClick={() => setOpen((o) => !o)}
                className="agui-button"
                data-variant="light"
                data-size="sm"
                data-icon-only
            >
                <Icon name="more" />
            </button>
            {open && (
                <div
                    role="menu"
                    className="absolute right-0 top-full z-10 mt-1 min-w-[10rem] rounded-md border border-line bg-paper py-1 shadow-lg"
                    onKeyDown={(event) => {
                        if (event.key === 'Escape') {
                            event.stopPropagation()
                            setOpen(false)
                        }
                    }}
                >
                    <button
                        type="button"
                        role="menuitem"
                        autoFocus
                        onClick={() => {
                            setOpen(false)
                            onAction()
                        }}
                        className="block w-full px-3 py-1.5 text-left text-sm text-alert hover:bg-alert-soft"
                    >
                        {action}
                    </button>
                </div>
            )}
        </div>
    )
}

function PersonRow({
    avatar,
    name,
    detail,
    children,
}: {
    avatar: ReactNode
    name: ReactNode
    detail?: ReactNode
    children?: ReactNode
}) {
    return (
        <li className="flex items-center gap-2.5 py-1.5">
            {avatar}
            <span className="flex min-w-0 flex-1 flex-col">
                <span className="truncate text-sm text-ink">{name}</span>
                {detail && <span className="truncate text-xs text-ink-muted">{detail}</span>}
            </span>
            {children}
        </li>
    )
}

/** How long a removal waits for Undo before it is carried out. */
const UNDO_MS = 6000

/** A removal held for Undo: its row is hidden at once, and the revoke runs only when the wait ends
 *  or the dialog closes — so Undo leaves the grant exactly as it was (badge, dates, permission). */
interface PendingRemoval {
    kind: 'grant' | 'pending'
    /** The grantee's user id, or the invited address. */
    key: string
    label: string
    commit: () => Promise<unknown>
}

export interface ShareDialogProps {
    client: HistoryClient
    conversationId: string
    /** The conversation's name for the heading; the id stands in while it has none. */
    conversationTitle: ReactNode | null
    onClose: () => void
    /** Offer the organization-wide link (`features.shares.org_links`). */
    orgLinks?: boolean
    /** Where suggestions come from; `null` (no suggester on the server) makes the field address-only. */
    suggestApi?: ShareApiConfig | null
    /** Offer "Can reply" (`features.shares.allow_reply_grants`); off, every share is view-only. */
    allowReplyGrants?: boolean
    /** The application tells recipients (`features.shares.notifies`): offer to skip it and a note. */
    notifies?: boolean
    /** The application's line on what a recipient sees (`features.shares.recipient_note`). */
    recipientNote?: string | null
    /** The domains a recipient must be at (`features.shares.recipient_domains`); `null` allows any. */
    recipientDomains?: readonly string[] | null
    /** The conversation's own address, for "Copy link"; `null` hides it. */
    conversationHref?: string | null
    /** After any change to who has access — the host refreshes what shows the reach. */
    onChanged?: () => void
}

/** The dialog's body — for a host with its own shell (a drawer). `ShareDialog` is this in the
 *  extension's own overlay, with a footer. */
export function ShareForm({
    client,
    conversationId,
    orgLinks = true,
    suggestApi = null,
    allowReplyGrants = false,
    notifies = false,
    recipientNote = null,
    recipientDomains = null,
    onChanged,
}: Omit<ShareDialogProps, 'conversationTitle' | 'onClose' | 'conversationHref'>) {
    const [state, setState] = useState<ConversationShares | null>(null)
    const [picked, setPicked] = useState<SuggestedUser[]>([])
    const [query, setQuery] = useState('')
    const [invitePermission, setInvitePermission] = useState<SharePermission>('read')
    const [linkPermission, setLinkPermission] = useState<SharePermission>('read')
    const [notify, setNotify] = useState(true)
    const [note, setNote] = useState('')
    const [busy, setBusy] = useState(false)
    const [error, setError] = useState<string | null>(null)
    const [notice, setNotice] = useState<string | null>(null)
    const [removal, setRemoval] = useState<PendingRemoval | null>(null)
    const removalRef = useRef<PendingRemoval | null>(null)
    const onChangedRef = useRef(onChanged)
    onChangedRef.current = onChanged
    const [copied, setCopied] = useState(false)
    const inputRef = useRef<HTMLInputElement>(null)
    const copyTimer = useRef<ReturnType<typeof setTimeout> | null>(null)

    const link = state?.link ?? null
    const typed = query.trim()
    const haveAccess = useMemo(
        () =>
            new Set(
                [
                    state?.owner?.email,
                    ...(state?.shares ?? []).map((s) => s.email),
                    ...(state?.pending ?? []).map((p) => p.email),
                ]
                    .filter((email): email is string => !!email)
                    .map((email) => email.toLowerCase())
            ),
        [state]
    )
    // Who Share invites: the chips and a typed address at an allowed domain, once each, never someone
    // who has access.
    const recipients = useMemo(() => {
        const typedOk = EMAIL_RE.test(typed) && domainAllowed(typed, recipientDomains)
        const all = typedOk ? [...picked, { email: typed, name: null, userId: null }] : picked
        const seen = new Set<string>(haveAccess)
        return all.filter((user) => {
            const key = user.email.toLowerCase()
            if (seen.has(key)) return false
            seen.add(key)
            return true
        })
    }, [picked, typed, haveAccess, recipientDomains])

    const refresh = useCallback(async () => {
        try {
            setState(await client.listShares(conversationId))
            setError(null)
        } catch (err: unknown) {
            setError(err instanceof Error ? err.message : String(err))
        }
    }, [client, conversationId])

    useEffect(() => {
        void refresh()
    }, [refresh])

    useEffect(() => {
        inputRef.current?.focus()
    }, [])

    useEffect(
        () => () => {
            if (copyTimer.current) clearTimeout(copyTimer.current)
            // Closing the dialog carries out a removal still waiting for Undo.
            const held = removalRef.current
            removalRef.current = null
            if (held) void Promise.resolve().then(held.commit).then(() => onChangedRef.current?.(), () => {})
        },
        []
    )

    const changed = async () => {
        await refresh()
        onChanged?.()
    }

    const share = async () => {
        if (busy || recipients.length === 0) return
        setBusy(true)
        setError(null)
        setNotice(null)
        const done: string[] = []
        const waiting: string[] = []
        const outside: string[] = []
        const failed: string[] = []
        const failedEmails = new Set<string>()
        for (const user of recipients) {
            const label = user.name ?? user.email
            try {
                const result = await client.invite(conversationId, user.email, invitePermission, {
                    notify: notifies ? notify : undefined,
                    note: notifies && notify ? note.trim() || undefined : undefined,
                })
                if (result.status !== 'pending') done.push(label)
                else if (result.outsideOrg) outside.push(label)
                else waiting.push(label)
            } catch (err: unknown) {
                failed.push(err instanceof HistoryApiError ? `${label}: ${err.message}` : label)
                failedEmails.add(user.email.toLowerCase())
            }
        }
        const lines: string[] = []
        if (done.length) lines.push(`Shared with ${listOf(done)}.`)
        if (waiting.length) lines.push(`${listOf(waiting)} will get access on first sign-in.`)
        if (outside.length)
            lines.push(`${listOf(outside)} looks outside your organization — access only if that address signs in here.`)
        setNotice(lines.join(' ') || null)
        // Who failed stays picked, to retry or remove; everyone else is now in the list below.
        setPicked(recipients.filter((user) => failedEmails.has(user.email.toLowerCase())))
        setQuery('')
        setNote('')
        setBusy(false)
        await changed()
        // After the refresh, which clears the error on a good reload — a failure must stay in view.
        if (failed.length) setError(`Couldn’t share with ${failed.join('; ')}.`)
    }

    const run = async (action: () => Promise<unknown>) => {
        try {
            await action()
            await changed()
        } catch (err: unknown) {
            setError(err instanceof Error ? err.message : String(err))
        }
    }

    const commitRemoval = useCallback(() => {
        const held = removalRef.current
        removalRef.current = null
        setRemoval(null)
        if (held) void run(held.commit)
        // `run` reads only stable values and state setters.
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [])

    useEffect(() => {
        if (!removal) return
        const timer = setTimeout(commitRemoval, UNDO_MS)
        return () => clearTimeout(timer)
    }, [removal, commitRemoval])

    const remove = (next: PendingRemoval) => {
        commitRemoval() // one at a time: a second removal carries out the first
        removalRef.current = next
        setRemoval(next)
        setNotice(null)
    }

    const undo = () => {
        removalRef.current = null
        setRemoval(null)
    }

    const createOrCopyLink = async () => {
        if (busy) return
        setBusy(true)
        setError(null)
        try {
            const token = link?.token ?? (await client.createShareLink(conversationId, linkPermission)).token
            await navigator.clipboard.writeText(shareUrl(token))
            setCopied(true)
            if (copyTimer.current) clearTimeout(copyTimer.current)
            copyTimer.current = setTimeout(() => setCopied(false), 1500)
            await changed()
        } catch (err: unknown) {
            setError(err instanceof Error ? err.message : String(err))
        } finally {
            setBusy(false)
        }
    }

    const owner = state?.owner ?? null

    return (
        <div className="agui-share-form flex flex-col gap-4">
            <div className="flex flex-col gap-2.5">
                <div className="flex items-start gap-2">
                    <RecipientPicker
                        picked={picked}
                        onPick={(user) => setPicked((current) => [...current, user])}
                        onUnpick={(email) => setPicked((current) => current.filter((user) => user.email !== email))}
                        query={query}
                        onQueryChange={setQuery}
                        onSubmit={() => void share()}
                        api={suggestApi}
                        haveAccess={haveAccess}
                        recipientDomains={recipientDomains}
                        disabled={busy}
                        inputRef={inputRef}
                    />
                    {allowReplyGrants && (
                        <PermissionSelect
                            value={invitePermission}
                            onChange={setInvitePermission}
                            label="Permission for the people you add"
                            disabled={busy}
                            allowReplyGrants
                        />
                    )}
                    <button
                        type="button"
                        onClick={() => void share()}
                        disabled={recipients.length === 0 || busy}
                        className="agui-button h-[38px]"
                        data-variant="solid"
                    >
                        Share
                    </button>
                </div>

                {notifies && (
                    <div className="flex flex-col gap-2 rounded-md border border-line px-3 py-2.5">
                        <label className="flex items-center gap-2 text-[13px] text-ink">
                            <input
                                type="checkbox"
                                checked={notify}
                                onChange={(e) => setNotify(e.target.checked)}
                                className="h-4 w-4 accent-[var(--agui-accent)]"
                            />
                            Send them a message with the link
                        </label>
                        {notify && (
                            <input
                                type="text"
                                value={note}
                                maxLength={NOTE_MAX}
                                onChange={(e) => setNote(e.target.value)}
                                placeholder="Add a note (optional)"
                                aria-label="Note for the message"
                                className="h-8 rounded-md border border-line bg-surface-sunken px-2.5 text-[13px] text-ink placeholder:text-ink-faint focus-visible:outline-2 focus-visible:outline-offset-[-1px] focus-visible:outline-accent"
                            />
                        )}
                    </div>
                )}

                {notice && (
                    <p role="status" className="text-xs text-ink-muted">
                        {notice}
                    </p>
                )}
                {removal && (
                    <p role="status" className="flex items-center gap-2 text-xs text-ink-muted">
                        {removal.kind === 'grant' ? 'Removed' : 'Cancelled the invite for'} {removal.label}.
                        <button type="button" onClick={undo} className="font-medium text-accent hover:underline">
                            Undo
                        </button>
                    </p>
                )}
            </div>

            {orgLinks && (
                <div className="flex flex-col gap-2">
                    <div className="flex items-center justify-between gap-2">
                        <span className="text-xs font-medium text-ink-muted">Anyone in your organization with the link</span>
                        <div className="flex gap-2">
                            <PermissionSelect
                                value={link ? link.permission : linkPermission}
                                onChange={(next) =>
                                    link ? void run(() => client.createShareLink(conversationId, next)) : setLinkPermission(next)
                                }
                                label="Permission for the link"
                                disabled={busy}
                                allowReplyGrants={allowReplyGrants}
                            />
                            <button
                                type="button"
                                onClick={() => void createOrCopyLink()}
                                disabled={busy}
                                className="agui-button"
                                data-variant="bordered"
                                data-size="sm"
                            >
                                {copied ? 'Copied' : link ? 'Copy link' : 'Create link'}
                            </button>
                            {link && (
                                <button
                                    type="button"
                                    onClick={() => void run(() => client.revokeShareLink(conversationId, link.token))}
                                    aria-label="Revoke the shareable link"
                                    className="agui-button"
                                    data-variant="bordered"
                                    data-size="sm"
                                    data-tone="danger"
                                >
                                    Revoke link
                                </button>
                            )}
                        </div>
                    </div>
                    {link && (
                        <input
                            readOnly
                            value={shareUrl(link.token)}
                            aria-label="Shareable link"
                            onFocus={(e) => e.currentTarget.select()}
                            className="w-full rounded border border-line bg-surface px-2 py-1 text-xs text-ink-muted"
                        />
                    )}
                </div>
            )}

            {state && (
                <div className="flex flex-col gap-1">
                    <span className="agui-eyebrow">People with access</span>
                    <ul className="flex flex-col">
                        {owner && (
                            <PersonRow
                                avatar={<Avatar label={owner.name ?? owner.email ?? '?'} tone="ink" />}
                                name={
                                    <>
                                        {owner.name ?? owner.email ?? 'You'} <span className="text-ink-muted">(you)</span>
                                    </>
                                }
                                detail={owner.name ? owner.email : null}
                            >
                                <span className="shrink-0 pr-9 text-[13px] text-ink-muted">Owner</span>
                            </PersonRow>
                        )}
                        {state.shares.filter((s) => removal?.key !== s.granteeUserId).map((s) => {
                            const who = s.name || s.email || s.granteeUserId
                            const opened = s.openedAt ? `opened ${relativeDay(s.openedAt)}` : 'not opened yet'
                            return (
                                <PersonRow
                                    key={s.granteeUserId}
                                    avatar={<Avatar label={who} />}
                                    name={who}
                                    detail={[s.name ? s.email : null, opened].filter(Boolean).join(' · ')}
                                >
                                    <PermissionSelect
                                        value={s.permission}
                                        onChange={(next) =>
                                            void run(() => client.setSharePermission(conversationId, s.granteeUserId, next))
                                        }
                                        label={`Permission for ${who}`}
                                        allowReplyGrants={allowReplyGrants}
                                    />
                                    <RowMenu
                                        label={`Options for ${who}`}
                                        action="Remove access"
                                        onAction={() =>
                                            remove({
                                                kind: 'grant',
                                                key: s.granteeUserId,
                                                label: who,
                                                commit: () => client.revokeShare(conversationId, s.granteeUserId),
                                            })
                                        }
                                    />
                                </PersonRow>
                            )
                        })}
                        {state.pending.filter((p) => removal?.key !== p.email).map((p) => (
                            <PersonRow
                                key={p.email}
                                avatar={<Avatar label={p.email} tone="dashed" />}
                                name={p.email}
                                detail="Invited · gets access on first sign-in"
                            >
                                <PermissionSelect
                                    value={p.permission}
                                    onChange={(next) =>
                                        void run(() => client.invite(conversationId, p.email, next, { notify: false }))
                                    }
                                    label={`Permission for ${p.email}`}
                                    allowReplyGrants={allowReplyGrants}
                                />
                                <RowMenu
                                    label={`Options for ${p.email}`}
                                    action="Cancel invite"
                                    onAction={() =>
                                        remove({
                                            kind: 'pending',
                                            key: p.email,
                                            label: p.email,
                                            commit: () => client.cancelPendingShare(conversationId, p.email),
                                        })
                                    }
                                />
                            </PersonRow>
                        ))}
                    </ul>
                </div>
            )}

            {recipientNote && (
                <p className="flex gap-2.5 rounded-md bg-surface-sunken px-3 py-2.5 text-[13px] leading-snug text-ink-muted">
                    <span className="mt-0.5 shrink-0">
                        <Icon name="info" />
                    </span>
                    <span>{recipientNote}</span>
                </p>
            )}

            {error && (
                <p role="alert" className="text-xs text-alert">
                    {error}
                </p>
            )}
        </div>
    )
}

/** "Anna", "Anna and Piotr", "Anna, Piotr and 2 others". */
function listOf(names: string[]): string {
    if (names.length <= 2) return names.join(' and ')
    return `${names.slice(0, 2).join(', ')} and ${names.length - 2} other${names.length === 3 ? '' : 's'}`
}

export function ShareDialog(props: ShareDialogProps) {
    const { onClose, conversationTitle, conversationHref } = props
    const dialogRef = useRef<HTMLDivElement>(null)
    const titleId = useId()
    const [copied, setCopied] = useState(false)
    const [copyFailed, setCopyFailed] = useState(false)

    // Focus goes back to the opener the moment the dialog closes, not when its exit ends.
    const [opener] = useState(() => document.activeElement as HTMLElement | null)
    const leaving = useLeaving()
    useEffect(() => {
        if (leaving) return
        return () => opener?.focus?.()
    }, [opener, leaving])

    useEffect(() => {
        // A dialog playing its exit is closed: its keys go to whatever is beneath it.
        if (leaving) return
        const onKeyDown = (event: KeyboardEvent) => {
            if (event.key === 'Escape') {
                event.stopPropagation()
                onClose()
                return
            }
            if (event.key !== 'Tab' || !dialogRef.current) return
            const focusable = Array.from(dialogRef.current.querySelectorAll<HTMLElement>(FOCUSABLE))
            if (focusable.length === 0) return
            const first = focusable[0]
            const last = focusable[focusable.length - 1]
            if (event.shiftKey && document.activeElement === first) {
                event.preventDefault()
                last.focus()
            } else if (!event.shiftKey && document.activeElement === last) {
                event.preventDefault()
                first.focus()
            }
        }
        document.addEventListener('keydown', onKeyDown, true)
        return () => document.removeEventListener('keydown', onKeyDown, true)
    }, [onClose, leaving])

    useEffect(() => {
        if (!copied) return
        const timer = setTimeout(() => setCopied(false), 1500)
        return () => clearTimeout(timer)
    }, [copied])

    const copyLink = async () => {
        if (!conversationHref) return
        try {
            await navigator.clipboard.writeText(conversationHref)
            setCopied(true)
            setCopyFailed(false)
        } catch {
            setCopyFailed(true)
        }
    }

    return (
        <div
            // Anchored near the top rather than centred: the dialog grows and shrinks as people are
            // added and removed, and a centred one would jump under the pointer each time.
            className="agui-scrim absolute inset-0 z-20 flex items-start justify-center overflow-y-auto bg-ink/30 p-4 sm:pt-[12vh]"
            onClick={(event) => {
                if (event.target === event.currentTarget) onClose()
            }}
        >
            <div
                ref={dialogRef}
                role="dialog"
                aria-modal="true"
                aria-labelledby={titleId}
                className="agui-pop w-full max-w-[560px] rounded-lg border border-line bg-paper shadow-lg"
            >
                <div className="flex items-start gap-3 px-5 pt-5">
                    <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                        <h2 id={titleId} className="m-0 text-[15px] font-semibold">
                            Share conversation
                        </h2>
                        <span className="truncate text-[13px] text-ink-muted">
                            {conversationTitle ?? 'New conversation'}
                        </span>
                    </div>
                    <button
                        type="button"
                        onClick={onClose}
                        aria-label="Close"
                        className="agui-button"
                        data-variant="light"
                        data-size="sm"
                        data-icon-only
                    >
                        <Icon name="x" />
                    </button>
                </div>
                <div className="px-5 pt-4">
                    <ShareForm {...props} />
                </div>
                <div className="mt-4 flex items-center gap-3 border-t border-line px-5 py-4">
                    {conversationHref && (
                        <>
                            <button
                                type="button"
                                onClick={() => void copyLink()}
                                className="agui-button"
                                data-variant="bordered"
                                data-size="sm"
                            >
                                <Icon name="link" />
                                {copied ? 'Copied' : 'Copy link'}
                            </button>
                            <span className="min-w-0 flex-1 text-xs text-ink-muted">
                                {copyFailed ? conversationHref : 'Opens only for people with access.'}
                            </span>
                        </>
                    )}
                    <button
                        type="button"
                        onClick={onClose}
                        className="agui-button ml-auto"
                        data-variant="bordered"
                        data-size="sm"
                    >
                        Done
                    </button>
                </div>
            </div>
        </div>
    )
}
