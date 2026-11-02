/**
 * ShareModal — the owner's "Share this conversation" panel (ADR 0017): invite a
 * collaborator by email, mint a copyable org link, and manage who currently has access. Each share
 * carries a permission the owner picks: view only, or view and reply.
 *
 * Two ways to share, and neither hands the owner anything to relay. Inviting an email grants a known
 * same-tenant user immediately; if that address has no account yet the share simply waits for their
 * first sign-in, and they find it in the app. The org link is a standing door for everyone in the
 * organization — the link *is* the grant, so revoking it withdraws access from everyone at once.
 *
 * Overlay scoping and focus handling match the shell surfaces (`extension/surfaces.tsx`): an embedded
 * widget must never throw a modal over its host's page, and a keyboard user must not be able to tab out behind the backdrop.
 */
import { useCallback, useEffect, useId, useRef, useState } from 'react'
import {
    HistoryApiError,
    type ConversationShares,
    type HistoryClient,
    type SharePermission,
} from '@ragbits/agui'
import { Icon, useLeaving, type ConversationTitleRenderer } from '@ragbits/agui-react'

const FOCUSABLE =
    'button:not(:disabled), [href], input, select, textarea, [tabindex]:not([tabindex="-1"])'

/**
 * The shareable URL for a token: the **current page** plus `?share=`.
 *
 * Deliberately the current page in both variants, because that is where the recipient should land.
 * For the full app that page *is* the widget, which picks `?share=` up itself on load. For an
 * embedded widget the current page is the *host's*, so the link opens the host app — the only place
 * the widget exists — and the host owns the last hop: it reads its own `?share=` param and mounts
 * the widget with `shareToken` (see `ChatWidgetProps.shareToken`, and `apps/embed-demo` for working
 * wiring). The widget never reads the host's query string itself.
 */
function shareUrl(token: string): string {
    return `${window.location.origin}${window.location.pathname}?share=${encodeURIComponent(token)}`
}

// Mirrors the server's liberal sanity check (`serve/shares.py` `_EMAIL_RE`): a local part, an `@`,
// and a dotted domain, no whitespace. Just enough to catch a typo before the round-trip — the server
// re-validates and owns the real rule.
const EMAIL_RE = /^[^@\s]+@[^@\s]+\.[^@\s]+$/

/** The two permissions, as the picker labels them. Phrased as what the recipient can do, not as a
 *  role name — "can reply" is checkable against the UI they'll get, "editor" is not. */
const PERMISSION_LABELS: Record<SharePermission, string> = {
    read: 'Can view',
    write: 'Can reply',
}

/** The shared select used for every permission choice — the new invite, the link, and each existing
 *  grantee — so the vocabulary is identical wherever a permission is set. */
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

export function ShareModal({
    client,
    conversationId,
    conversationTitle,
    onClose,
    orgLinks = true,
    allowReplyGrants = false,
    Title,
}: {
    client: HistoryClient
    conversationId: string
    conversationTitle: string | null
    onClose: () => void
    orgLinks?: boolean
    /** Offer "Can reply" (`features.shares.allow_reply_grants`); off, every share is view-only. */
    allowReplyGrants?: boolean
    /** How the conversation title reads (`AguiRenderers.conversationTitle`). */
    Title?: ConversationTitleRenderer
}) {
    const [state, setState] = useState<ConversationShares | null>(null)
    const [email, setEmail] = useState('')
    // The permission the next invite will carry. Separate from the link's, which lives on the link
    // row itself — inviting one person read-only must not silently re-permission the org link.
    const [invitePermission, setInvitePermission] = useState<SharePermission>('read')
    // What a *new* org link will be minted at. Once a link exists its own stored permission takes
    // over, so this only steers creation.
    const [linkPermission, setLinkPermission] = useState<SharePermission>('read')
    const [busy, setBusy] = useState(false)
    const [error, setError] = useState<string | null>(null)
    const [notice, setNotice] = useState<string | null>(null)
    const [copied, setCopied] = useState<string | null>(null)

    const dialogRef = useRef<HTMLDivElement>(null)
    const emailRef = useRef<HTMLInputElement>(null)
    // The "Copied" pill's reset timer — held so it can be cleared on unmount (no setState after).
    const copyTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
    const titleId = useId()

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

    // The opener is read while rendering, before the email field takes focus; focus goes back to it
    // the moment the dialog closes, not when its exit ends.
    const [opener] = useState(() => document.activeElement as HTMLElement | null)
    const leaving = useLeaving()
    useEffect(() => {
        emailRef.current?.focus()
    }, [])
    useEffect(() => {
        if (leaving) return
        return () => opener?.focus?.()
    }, [opener, leaving])

    // Esc closes; Tab cycles inside the dialog instead of escaping to the page behind it.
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
            const focusable = Array.from(
                dialogRef.current.querySelectorAll<HTMLElement>(FOCUSABLE)
            )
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

    // Clear a pending "Copied" reset if the modal unmounts first, so no setState lands after teardown.
    useEffect(() => () => {
        if (copyTimer.current) clearTimeout(copyTimer.current)
    }, [])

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
            // Nothing is emailed either way, so say which of the two happened: an immediate grant is
            // visible in the list below, whereas a pending one shows up nowhere the recipient can see
            // until they first sign in — and an owner who isn't told that will assume it failed.
            if (result.status !== 'pending') {
                setNotice(`${address} now has access.`)
            } else if (result.outsideOrg) {
                // Parked, but it will only ever resolve if that address is really part of this
                // Workspace. Saying so beats an invite that sits at "waiting" forever.
                setNotice(
                    `Invited ${address}, but it’s outside your organization — they’ll only get access if ` +
                        `that address signs in here.`
                )
            } else {
                setNotice(
                    `${address} hasn’t signed in yet — they’ll see this conversation the first time they do.`
                )
            }
            setEmail('')
            await refresh()
        } catch (err: unknown) {
            // The server's reason (e.g. "belongs to another organization") is the useful message.
            setError(
                err instanceof HistoryApiError
                    ? err.message
                    : "Couldn't share with that address. Try again in a moment."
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
            // A new link is minted at whatever the selector shows, so sharing for collaboration is
            // one click rather than create-as-read-then-change — which would leave the link live at
            // the wrong permission in between.
            const token =
                link?.token ??
                (await client.createShareLink(conversationId, linkPermission)).token
            await copy(shareUrl(token), 'org-link')
            await refresh()
        } catch (err: unknown) {
            setError(err instanceof Error ? err.message : String(err))
        } finally {
            setBusy(false)
        }
    }

    // Re-permissioning keeps the same token on purpose (the server updates in place), so a URL
    // already pasted somewhere keeps working rather than silently dying.
    const applyLinkPermission = async (permission: SharePermission) => {
        try {
            await client.createShareLink(conversationId, permission)
            await refresh()
        } catch (err: unknown) {
            setError(err instanceof Error ? err.message : String(err))
        }
    }

    const revokeLink = async () => {
        if (!link) return
        try {
            await client.revokeShareLink(conversationId, link.token)
            await refresh()
        } catch (err: unknown) {
            setError(err instanceof Error ? err.message : String(err))
        }
    }

    const setGrantPermission = async (granteeUserId: string, permission: SharePermission) => {
        try {
            await client.setSharePermission(conversationId, granteeUserId, permission)
            await refresh()
        } catch (err: unknown) {
            setError(err instanceof Error ? err.message : String(err))
        }
    }

    const revokeGrant = async (granteeUserId: string) => {
        try {
            await client.revokeShare(conversationId, granteeUserId)
            await refresh()
        } catch (err: unknown) {
            setError(err instanceof Error ? err.message : String(err))
        }
    }

    const cancelPending = async (address: string) => {
        try {
            await client.cancelPendingShare(conversationId, address)
            await refresh()
        } catch (err: unknown) {
            setError(err instanceof Error ? err.message : String(err))
        }
    }

    const displayName = conversationTitle || conversationId

    return (
        <div
            className="agui-scrim absolute inset-0 z-20 flex items-center justify-center bg-ink/30 p-4"
            onClick={(event) => {
                if (event.target === event.currentTarget) onClose()
            }}
        >
            <div
                ref={dialogRef}
                role="dialog"
                aria-modal="true"
                aria-labelledby={titleId}
                className="agui-pop w-full max-w-lg rounded-lg border border-line bg-paper p-5 shadow-lg"
            >
                <div className="flex items-start justify-between gap-3">
                    <h2 id={titleId} className="min-w-0 truncate text-sm font-semibold">
                        Share “{conversationTitle && Title ? <Title title={conversationTitle} /> : displayName}”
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

                {/* Invite by email */}
                <div className="mt-4 flex gap-2">
                    <input
                        ref={emailRef}
                        type="email"
                        value={email}
                        onChange={(e) => setEmail(e.target.value)}
                        onKeyDown={(e) => {
                            if (e.key === 'Enter') void invite()
                        }}
                        placeholder="Invite by email…"
                        aria-label="Invite by email"
                        className="min-w-0 flex-1 rounded-md border border-line bg-surface px-3 py-2 text-sm text-ink placeholder:text-ink-faint focus-visible:outline-2 focus-visible:outline-offset-[-1px] focus-visible:outline-accent"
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

                {/* The org link */}
                {orgLinks && (
                    <div className="mt-4 flex items-center justify-between gap-2">
                        <span className="text-xs font-medium text-ink-muted">
                            Anyone in your organization with the link
                        </span>
                        <div className="flex gap-2">
                            <PermissionSelect
                                value={link ? link.permission : linkPermission}
                                onChange={(next) =>
                                    link ? void applyLinkPermission(next) : setLinkPermission(next)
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
                                {copied === 'org-link'
                                    ? 'Copied'
                                    : link
                                      ? 'Copy link'
                                      : 'Create link'}
                            </button>
                            {link && (
                                <button
                                    type="button"
                                    onClick={() => void revokeLink()}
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

                {/* The live link's URL, always visible — clipboard writes fail in non-HTTPS
                    contexts, and a link the user can only ever copy blind is a dead end there. */}
                {orgLinks && link && (
                    <input
                        readOnly
                        value={shareUrl(link.token)}
                        aria-label="Shareable link"
                        onFocus={(e) => e.currentTarget.select()}
                        className="mt-2 w-full rounded border border-line bg-surface px-2 py-1 text-xs text-ink-muted"
                    />
                )}

                {/* Current access */}
                {state && (state.shares.length > 0 || state.pending.length > 0) && (
                    <ul className="mt-4 flex flex-col gap-1.5 border-t border-line pt-3">
                        {state.shares.map((s) => {
                            const who = s.name || s.email || s.granteeUserId
                            return (
                                <li
                                    key={s.granteeUserId}
                                    className="flex items-center justify-between gap-2 text-sm"
                                >
                                    <span className="min-w-0 truncate text-ink">
                                        {who}
                                        {s.email && s.name && (
                                            <span className="text-ink-faint"> · {s.email}</span>
                                        )}
                                    </span>
                                    <span className="flex shrink-0 items-center gap-1">
                                        <PermissionSelect
                                            value={s.permission}
                                            onChange={(next) =>
                                                void setGrantPermission(s.granteeUserId, next)
                                            }
                                            label={`Permission for ${who}`}
                                            allowReplyGrants={allowReplyGrants}
                                        />
                                        <button
                                            type="button"
                                            onClick={() => void revokeGrant(s.granteeUserId)}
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
                            <li
                                key={p.email}
                                className="flex items-center justify-between gap-2 text-sm"
                            >
                                <span className="min-w-0 truncate text-ink-muted">
                                    {p.email}{' '}
                                    <span className="text-ink-faint">
                                        · {PERMISSION_LABELS[p.permission].toLowerCase()}, waiting
                                        for first sign-in
                                    </span>
                                </span>
                                <button
                                    type="button"
                                    onClick={() => void cancelPending(p.email)}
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
        </div>
    )
}
