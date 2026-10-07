/**
 * ShareDialog — the owner's "Share this conversation" panel, shipped by the extension that owns
 * the share routes: invite a person (with the server's suggestions when it has an address book),
 * mint the organization link, and manage who currently has access. Each share carries the
 * permission the owner picks — view only, or view and reply.
 *
 * Nothing is handed to the owner to relay. An invite grants a known same-tenant user at once; an
 * address with no account waits for its first verified sign-in and finds the share in the app. The
 * org link is a standing door for the whole organization — the link *is* the grant, so revoking it
 * withdraws everyone's access at once.
 *
 * Overlay and focus handling follow the extension modals' rule: an embedded widget must never
 * throw a modal over its host's page, and a keyboard user must not tab out behind the backdrop.
 */
import { useCallback, useEffect, useId, useRef, useState } from 'react'
import { HistoryApiError, type ConversationShares, type HistoryClient, type SharePermission } from '@ragbits/agui'
import { Icon } from '@ragbits/agui-react'
import type { ShareApiConfig } from './api'
import { RecipientPicker } from './RecipientPicker'

const FOCUSABLE = 'button:not(:disabled), [href], input, select, textarea, [tabindex]:not([tabindex="-1"])'

/** The shareable URL for a token: the current page plus `?share=` — where the recipient should land
 *  in both variants (the full app picks it up itself; an embedding host routes its own `?share=`). */
export function shareUrl(token: string): string {
    return `${window.location.origin}${window.location.pathname}?share=${encodeURIComponent(token)}`
}

// Mirrors the server's liberal check: a local part, an `@`, a dotted domain, no whitespace.
const EMAIL_RE = /^[^@\s]+@[^@\s]+\.[^@\s]+$/

const PERMISSION_LABELS: Record<SharePermission, string> = { read: 'Can view', write: 'Can reply' }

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
        return <span className="shrink-0 px-2 py-1.5 text-xs text-ink-muted">{PERMISSION_LABELS.read}</span>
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

export interface ShareDialogProps {
    client: HistoryClient
    conversationId: string
    conversationTitle: string | null
    onClose: () => void
    /** Offer the organization-wide link (`features.shares.org_links`). */
    orgLinks?: boolean
    /** Where suggestions come from; `null` (no suggester on the server) makes the field a plain email input. */
    suggestApi?: ShareApiConfig | null
    /** Offer "Can reply" (`features.shares.allow_reply_grants`); off, every share is view-only. */
    allowReplyGrants?: boolean
}

/** The dialog's body — for a host with its own shell (a drawer). `ShareDialog` is this in the
 *  extension's own overlay. */
export function ShareForm({
    client,
    conversationId,
    orgLinks = true,
    suggestApi = null,
    allowReplyGrants = false,
}: Omit<ShareDialogProps, 'conversationTitle' | 'onClose'>) {
    const [state, setState] = useState<ConversationShares | null>(null)
    const [email, setEmail] = useState('')
    const [invitePermission, setInvitePermission] = useState<SharePermission>('read')
    const [linkPermission, setLinkPermission] = useState<SharePermission>('read')
    const [busy, setBusy] = useState(false)
    const [error, setError] = useState<string | null>(null)
    const [notice, setNotice] = useState<string | null>(null)
    const [copied, setCopied] = useState<string | null>(null)
    const emailRef = useRef<HTMLInputElement>(null)
    const copyTimer = useRef<ReturnType<typeof setTimeout> | null>(null)

    const emailValid = EMAIL_RE.test(email.trim())
    const link = state?.link ?? null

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
        emailRef.current?.focus()
    }, [])

    useEffect(
        () => () => {
            if (copyTimer.current) clearTimeout(copyTimer.current)
        },
        []
    )

    const copy = async (text: string, key: string) => {
        try {
            await navigator.clipboard.writeText(text)
            setCopied(key)
            if (copyTimer.current) clearTimeout(copyTimer.current)
            copyTimer.current = setTimeout(() => setCopied((c) => (c === key ? null : c)), 1500)
        } catch {
            setError('Could not copy to the clipboard — copy the link manually.')
        }
    }

    const invite = async () => {
        const address = email.trim()
        if (!address || busy) return
        if (!EMAIL_RE.test(address)) {
            setError('That doesn’t look like an email address.')
            return
        }
        setBusy(true)
        setError(null)
        setNotice(null)
        try {
            const result = await client.invite(conversationId, address, invitePermission)
            if (result.status !== 'pending') {
                setNotice(`${address} now has access.`)
            } else if (result.outsideOrg) {
                setNotice(
                    `Invited ${address}, but it’s outside your organization — they’ll only get access if that address signs in here.`
                )
            } else {
                setNotice(`${address} hasn’t signed in yet — they’ll see this conversation the first time they do.`)
            }
            setEmail('')
            await refresh()
        } catch (err: unknown) {
            setError(
                err instanceof HistoryApiError ? err.message : "Couldn't share with that address. Try again in a moment."
            )
        } finally {
            setBusy(false)
        }
    }

    const createOrCopyLink = async () => {
        if (busy) return
        setBusy(true)
        setError(null)
        try {
            const token = link?.token ?? (await client.createShareLink(conversationId, linkPermission)).token
            await copy(shareUrl(token), 'org-link')
            await refresh()
        } catch (err: unknown) {
            setError(err instanceof Error ? err.message : String(err))
        } finally {
            setBusy(false)
        }
    }

    const run = (action: () => Promise<unknown>) => async () => {
        try {
            await action()
            await refresh()
        } catch (err: unknown) {
            setError(err instanceof Error ? err.message : String(err))
        }
    }

    return (
        <div className="agui-share-form">
            <div className="flex gap-2">
                <RecipientPicker
                    value={email}
                    onChange={setEmail}
                    onSubmit={() => void invite()}
                    api={suggestApi}
                    disabled={busy}
                    inputRef={emailRef}
                />
                <PermissionSelect
                    value={invitePermission}
                    onChange={setInvitePermission}
                    label="Permission for the invite"
                    disabled={busy}
                    allowReplyGrants={allowReplyGrants}
                />
                <button
                    type="button"
                    onClick={() => void invite()}
                    disabled={!emailValid || busy}
                    className="agui-button"
                    data-variant="solid"
                    data-size="sm"
                >
                    Invite
                </button>
            </div>

            {notice && (
                <p role="status" className="mt-2 text-xs text-ink-muted">
                    {notice}
                </p>
            )}

            {orgLinks && (
                <div className="mt-4 flex items-center justify-between gap-2">
                    <span className="text-xs font-medium text-ink-muted">Anyone in your organization with the link</span>
                    <div className="flex gap-2">
                        <PermissionSelect
                            value={link ? link.permission : linkPermission}
                            onChange={(next) =>
                                link ? void run(() => client.createShareLink(conversationId, next))() : setLinkPermission(next)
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
                            {copied === 'org-link' ? 'Copied' : link ? 'Copy link' : 'Create link'}
                        </button>
                        {link && (
                            <button
                                type="button"
                                onClick={() => void run(() => client.revokeShareLink(conversationId, link.token))()}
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
            )}

            {orgLinks && link && (
                <input
                    readOnly
                    value={shareUrl(link.token)}
                    aria-label="Shareable link"
                    onFocus={(e) => e.currentTarget.select()}
                    className="mt-2 w-full rounded border border-line bg-surface px-2 py-1 text-xs text-ink-muted"
                />
            )}

            {state && (state.shares.length > 0 || state.pending.length > 0) && (
                <ul className="mt-4 flex flex-col gap-1.5 border-t border-line pt-3">
                    {state.shares.map((s) => {
                        const who = s.name || s.email || s.granteeUserId
                        return (
                            <li key={s.granteeUserId} className="flex items-center justify-between gap-2 text-sm">
                                <span className="min-w-0 truncate text-ink">
                                    {who}
                                    {s.email && s.name && <span className="text-ink-faint"> · {s.email}</span>}
                                </span>
                                <span className="flex shrink-0 items-center gap-1">
                                    <PermissionSelect
                                        value={s.permission}
                                        onChange={(next) =>
                                            void run(() => client.setSharePermission(conversationId, s.granteeUserId, next))()
                                        }
                                        label={`Permission for ${who}`}
                                        allowReplyGrants={allowReplyGrants}
                                    />
                                    <button
                                        type="button"
                                        onClick={() => void run(() => client.revokeShare(conversationId, s.granteeUserId))()}
                                        aria-label={`Revoke access for ${who}`}
                                        className="agui-button"
                                        data-variant="light"
                                        data-size="sm"
                                        data-tone="danger"
                                    >
                                        Remove
                                    </button>
                                </span>
                            </li>
                        )
                    })}
                    {state.pending.map((p) => (
                        <li key={p.email} className="flex items-center justify-between gap-2 text-sm">
                            <span className="min-w-0 truncate text-ink-muted">
                                {p.email}{' '}
                                <span className="text-ink-faint">
                                    · {PERMISSION_LABELS[p.permission].toLowerCase()}, waiting for first sign-in
                                </span>
                            </span>
                            <button
                                type="button"
                                onClick={() => void run(() => client.cancelPendingShare(conversationId, p.email))()}
                                aria-label={`Cancel the invite for ${p.email}`}
                                className="agui-button shrink-0"
                                data-variant="light"
                                data-size="sm"
                                data-tone="danger"
                            >
                                Cancel
                            </button>
                        </li>
                    ))}
                </ul>
            )}

            {error && (
                <p role="alert" className="mt-3 text-xs text-alert">
                    {error}
                </p>
            )}
        </div>
    )
}

export function ShareDialog(props: ShareDialogProps) {
    const { onClose, conversationTitle, conversationId } = props
    const dialogRef = useRef<HTMLDivElement>(null)
    const titleId = useId()

    useEffect(() => {
        const opener = document.activeElement as HTMLElement | null
        return () => opener?.focus?.()
    }, [])

    useEffect(() => {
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
    }, [onClose])

    const displayName = conversationTitle || conversationId
    return (
        <div
            className="absolute inset-0 z-20 flex items-center justify-center bg-ink/30 p-4"
            onClick={(event) => {
                if (event.target === event.currentTarget) onClose()
            }}
        >
            <div
                ref={dialogRef}
                role="dialog"
                aria-modal="true"
                aria-labelledby={titleId}
                className="w-full max-w-lg rounded-lg border border-line bg-paper p-5 shadow-lg"
            >
                <div className="mb-4 flex items-start justify-between gap-3">
                    <h2 id={titleId} className="min-w-0 truncate text-sm font-semibold">
                        Share “{displayName}”
                    </h2>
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
                <ShareForm {...props} />
            </div>
        </div>
    )
}
