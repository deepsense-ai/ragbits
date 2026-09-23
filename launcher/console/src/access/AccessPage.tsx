/**
 * Project user access: who can use this project, what they have used, and the controls that change it.
 *
 * One panel, two shells. `AccessPanel` owns the data and every control; `AccessPage` wraps it as a
 * linkable page at `/admin/projects/{name}/access`, and the console's card menu renders the
 * same panel in a right-hand drawer (`compact`), which is the common case: an operator adjusting one
 * user should not lose the project list's scroll position and search to a navigation.
 *
 * One request feeds everything, including the expanded per-user panel, so opening a row costs
 * nothing. Every write reaches ONE instance — the one that answered the listing — because a
 * revisioned project keeps a separate user directory per instance (ADR 0025); the panel names
 * that instance rather than implying a project-wide change. Edits are applied optimistically and
 * rolled back on failure rather than left showing a state the project never reached; creating a
 * user is not, because the row's id is the project's to mint.
 */
import { Fragment, useCallback, useEffect, useMemo, useState } from 'react'
import { compactNumber, formatCost, formatSpend, timeAgo } from '../console/format'
import { Sparkline } from '../console/Sparkline'
import {
    type AccessListing,
    type AccessUser,
    type AccessWrite,
    DEFAULT_DIRECTION,
    type DraftErrors,
    type NewUserDraft,
    type SortDirection,
    type SortKey,
    type UsageAvailability,
    type UserUsage,
    assignableRoles,
    bulkTargets,
    MIN_PASSWORD_LENGTH,
    canCreateUsers,
    confirmedAccess,
    displayName,
    emptyDraft,
    isEditable,
    isLocalProvider,
    listingNotice,
    totals,
    usageAvailability,
    userState,
    validateNewUser,
    visibleUsers,
    withNewUser,
    withUser,
} from './accessState'

const COLUMNS: { key: SortKey; label: string; numeric?: boolean }[] = [
    { key: 'user', label: 'User' },
    { key: 'state', label: 'Status' },
    { key: 'conversations', label: 'Conversations', numeric: true },
    { key: 'turns', label: 'Turns', numeric: true },
    { key: 'spend', label: 'Spend', numeric: true },
    { key: 'last', label: 'Last active' },
]

async function readJson<T>(url: string, init?: RequestInit): Promise<T> {
    const response = await fetch(url, init)
    if (!response.ok) throw new Error((await response.text()).trim() || `${response.status}`)
    return response.json() as Promise<T>
}

/**
 * Send an access change and return the project's updated record of the user.
 *
 * The launcher relays the PATCH to the instance owning the directory and hands back its answer, so a
 * non-2xx is the project's own refusal and its body is the useful part — surfacing the bare status
 * would hide "unknown user" or "invalid roles" behind a number.
 */
async function sendWrite(url: string, patch: { roles: string[]; disabled: boolean }): Promise<AccessWrite> {
    const response = await fetch(url, {
        method: 'PATCH',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify(patch),
    })
    const text = await response.text()
    if (!response.ok) {
        let detail = text.trim()
        try {
            detail = (JSON.parse(text) as { detail?: string }).detail ?? detail
        } catch {
            // A plain-text refusal from the launcher rather than the project's JSON — use it as-is.
        }
        throw new Error(detail || `${response.status}`)
    }
    return JSON.parse(text) as AccessWrite
}

/**
 * Pre-provision a user and return the row the project actually wrote.
 *
 * Shares the refusal handling with {@link sendWrite} for the same reason: the launcher relays the
 * project's own answer, and "that address is already in the directory" is the useful part of a 409.
 */
async function sendCreate(url: string, draft: NewUserDraft): Promise<AccessWrite> {
    // Only the chosen provider's half is sent. The project ignores the rest, but a password typed
    // into a form that was then switched to Google has no business crossing the wire at all.
    const body = isLocalProvider(draft.provider)
        ? {
              provider: draft.provider,
              roles: draft.roles,
              username: draft.username.trim().toLowerCase(),
              password: draft.password,
              must_change_password: draft.mustChangePassword,
          }
        : {
              provider: draft.provider,
              roles: draft.roles,
              email: draft.email.trim(),
              name: draft.name.trim(),
          }
    const response = await fetch(url, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify(body),
    })
    const text = await response.text()
    if (!response.ok) {
        let detail = text.trim()
        try {
            detail = (JSON.parse(text) as { detail?: string }).detail ?? detail
        } catch {
            // A plain-text refusal from the launcher rather than the project's JSON — use it as-is.
        }
        throw new Error(detail || `${response.status}`)
    }
    return JSON.parse(text) as AccessWrite
}

const usersUrl = (project: string) => `/api/agents/${encodeURIComponent(project)}/users`

/** A measure that is unknown rather than zero prints as a dash — the rule the payload encodes. */
const measure = (usage: UserUsage | null | undefined, read: (usage: UserUsage) => number): string =>
    usage ? compactNumber(read(usage)) : '—'

export function AccessPanel({ project, compact = false }: { project: string; compact?: boolean }) {
    const [listing, setListing] = useState<AccessListing | null>(null)
    // Two channels, not one. `notice` is what this listing does not cover (an instance that never
    // answered, a project with no directory) and survives until the next load; `error` is what a
    // write did. Sharing one slot meant a successful save silently cleared a standing "one instance
    // did not answer" warning, which is exactly when an operator most needs to still see it.
    const [notice, setNotice] = useState('')
    const [error, setError] = useState('')
    const [loading, setLoading] = useState(true)
    const [query, setQuery] = useState('')
    const [sort, setSort] = useState<{ key: SortKey; direction: SortDirection }>({ key: 'turns', direction: 'desc' })
    const [expanded, setExpanded] = useState<string | null>(null)
    const [selected, setSelected] = useState<ReadonlySet<string>>(new Set())
    const [busy, setBusy] = useState<ReadonlySet<string>>(new Set())
    const [draft, setDraft] = useState<NewUserDraft | null>(null)
    const [draftErrors, setDraftErrors] = useState<DraftErrors>({})
    const [creating, setCreating] = useState(false)
    /** A bulk pass is running. Its writes are sequential, so a second click would interleave two
     *  loops over the same selection — the same row written twice, and the second pass reading a
     *  `targets` list the first one is still changing. */
    const [bulkBusy, setBulkBusy] = useState(false)

    const load = useCallback(async () => {
        setLoading(true)
        try {
            const next = await readJson<AccessListing>(usersUrl(project))
            setListing(next)
            setNotice(listingNotice(next))
            setError('')
        } catch (cause) {
            setListing(null)
            setNotice('')
            setError(String(cause))
        } finally {
            setLoading(false)
        }
    }, [project])
    useEffect(() => {
        void load()
    }, [load])
    // A half-typed draft belongs to the project it was opened against; carrying it to another one
    // would offer roles and a provider that project may not have.
    useEffect(() => {
        setDraft(null)
        setDraftErrors({})
    }, [project])

    /**
     * Apply, then confirm. The row shows the intended state immediately and is put back exactly as
     * it was if the project refused — leaving the optimistic value on screen would show access the
     * project never granted.
     *
     * Returns the failure reason rather than displaying it, so a bulk run can report every failure
     * instead of each iteration overwriting the last one's message.
     */
    const applyWrite = useCallback(
        async (user: AccessUser, patch: { roles: string[]; disabled: boolean }): Promise<string | null> => {
            const before = { roles: user.roles, disabled: user.disabled }
            setBusy((old) => new Set(old).add(user.user_id))
            setListing((old) => (old ? { ...old, users: withUser(old.users, user.user_id, patch) } : old))
            try {
                const confirmed = await sendWrite(`${usersUrl(project)}/${encodeURIComponent(user.user_id)}`, patch)
                setListing((old) =>
                    old
                        ? {
                              ...old,
                              users: withUser(old.users, user.user_id, {
                                  ...confirmedAccess(confirmed, patch),
                                  divergent: false,
                              }),
                          }
                        : old
                )
                return null
            } catch (cause) {
                setListing((old) => (old ? { ...old, users: withUser(old.users, user.user_id, before) } : old))
                return String(cause instanceof Error ? cause.message : cause)
            } finally {
                setBusy((old) => {
                    const next = new Set(old)
                    next.delete(user.user_id)
                    return next
                })
            }
        },
        [project]
    )

    /**
     * Remove a user from the project's directory.
     *
     * Not optimistic and behind a confirmation, unlike the toggles: this is the one write here that
     * cannot be undone by clicking the same control again. What it removes is the *account* — their
     * sign-in, the addresses that named it, the roles an operator granted; their conversations and
     * spend stay in the record under an id that outlives the account (ADR 0147).
     */
    const remove = useCallback(
        async (user: AccessUser) => {
            const who = displayName(user)
            if (
                !window.confirm(
                    `Remove ${who} from ${project}?\n\nTheir sign-in, addresses and roles here are deleted and every session ends. Conversations and spend stay in the record. Signing in again opens a new account.`
                )
            )
                return
            setBusy((old) => new Set(old).add(user.user_id))
            try {
                await readJson(`${usersUrl(project)}/${encodeURIComponent(user.user_id)}`, { method: 'DELETE' })
                setListing((old) => (old ? { ...old, users: old.users.filter((row) => row.user_id !== user.user_id) } : old))
                setError('')
            } catch (cause) {
                setError(String(cause instanceof Error ? cause.message : cause))
            } finally {
                setBusy((old) => {
                    const next = new Set(old)
                    next.delete(user.user_id)
                    return next
                })
            }
        },
        [project]
    )

    const write = useCallback(
        async (user: AccessUser, patch: { roles: string[]; disabled: boolean }) => {
            setError((await applyWrite(user, patch)) ?? '')
        },
        [applyWrite]
    )

    /**
     * Create the drafted user.
     *
     * Not optimistic, unlike {@link applyWrite}. A toggle has a known outcome to show immediately,
     * but a create's row is *minted by the project* — its `user_id` above all — so there is nothing
     * truthful to render until it answers. Inserting a guess would put a row on screen that no
     * PATCH could address if the create then failed.
     */
    const create = useCallback(async () => {
        if (!listing || !draft) return
        const problems = validateNewUser(draft, listing)
        setDraftErrors(problems)
        if (Object.keys(problems).length) return
        setCreating(true)
        try {
            const created = await sendCreate(usersUrl(project), draft)
            setListing((old) => (old ? { ...old, users: withNewUser(old.users, created) } : old))
            setDraft(null)
            setDraftErrors({})
            setError('')
        } catch (cause) {
            setError(String(cause instanceof Error ? cause.message : cause))
        } finally {
            setCreating(false)
        }
    }, [draft, listing, project])

    const rows = useMemo(
        () => (listing ? visibleUsers(listing.users, query, sort.key, sort.direction) : []),
        [listing, query, sort]
    )
    const summary = useMemo(() => (listing ? totals(listing) : null), [listing])
    const roleChoices = useMemo(() => (listing ? assignableRoles(listing) : ['admin']), [listing])
    const canCreate = listing ? canCreateUsers(listing) : false
    const targets = useMemo(() => (listing ? bulkTargets(listing.users, selected) : []), [listing, selected])

    const sortBy = (key: SortKey) =>
        setSort((old) =>
            old.key === key
                ? { key, direction: old.direction === 'asc' ? 'desc' : 'asc' }
                : { key, direction: DEFAULT_DIRECTION[key] }
        )
    const toggleSelected = (userId: string) =>
        setSelected((old) => {
            const next = new Set(old)
            if (!next.delete(userId)) next.add(userId)
            return next
        })
    const bulk = async (disabled: boolean) => {
        // Sequential on purpose: firing a burst of writes at one project would have the operator's
        // bulk action compete with itself for that instance's write transaction.
        //
        // Failures are collected and reported once at the end. Reporting per iteration meant a later
        // success cleared an earlier failure's message, so a bulk disable that half-worked finished
        // looking clean.
        if (bulkBusy) return
        setBulkBusy(true)
        const failures: string[] = []
        try {
            for (const user of targets) {
                const failure = await applyWrite(user, { roles: user.roles, disabled })
                if (failure) failures.push(`${displayName(user)}: ${failure}`)
            }
        } finally {
            setBulkBusy(false)
        }
        setError(failures.join(' '))
        setSelected(new Set())
    }

    const usage = listing?.usage
    const availability: UsageAvailability = listing ? usageAvailability(listing) : 'none'
    // Every provider bar the local one — the issuers a person could arrive through instead.
    const otherProviders = (listing?.directory.providers ?? []).filter((name) => !isLocalProvider(name))
    // `accessScreen` on the panel itself, not on the page shell: this panel is rendered in two
    // places — the linkable page and the project list's drawer — and the one control scale has to
    // reach both. Hanging it off the page would leave every control in the drawer off-scale.
    return (
        <div className={compact ? 'accessScreen accessPanel compact' : 'accessScreen accessPanel'}>
            {error && (
                <p className="error accessNotice" role="alert">
                    {error}
                </p>
            )}
            {notice && (
                <p className="accessNotice" role="status">
                    {notice}
                </p>
            )}

            {summary && (
                <section className="metrics accessMetrics">
                    <article>
                        <small>USERS</small>
                        <b>{summary.users}</b>
                        <span>
                            {summary.disabled} disabled
                            {summary.pending ? ` · ${summary.pending} invited` : ''}
                            {summary.unmanaged ? ` · ${summary.unmanaged} without a sign-in record` : ''}
                        </span>
                    </article>
                    <article>
                        <small>TURNS</small>
                        <b>{compactNumber(summary.turns)}</b>
                        <span>
                            {availability === 'ok' ? 'across every user' : 'no usage data available'}
                        </span>
                    </article>
                    <article>
                        <small>SPEND</small>
                        <b>{formatSpend(summary.spend, summary.turns)}</b>
                        <span>{usage?.exact === false ? 'approximate — a scan was truncated' : 'priced calls only'}</span>
                    </article>
                </section>
            )}

            <section className="panel">
                <div className="panelHead">
                    <div>
                        <h2>Users</h2>
                        <p>
                            {availability === 'ok'
                                ? `Usage covers the last ${usage?.window?.days ?? 30} days for the series; totals are lifetime.`
                                : 'No per-user usage for this project — its host could not answer, so usage is unknown rather than zero.'}
                        </p>
                    </div>
                    <div className="accessTools">
                        <input
                            className="accessSearch"
                            type="search"
                            placeholder="Search users…"
                            aria-label="Search users"
                            value={query}
                            onChange={(event) => setQuery(event.target.value)}
                        />
                        {canCreate && (
                            <button
                                onClick={() => {
                                    setDraftErrors({})
                                    setDraft((old) => (old ? null : listing ? emptyDraft(listing) : null))
                                }}
                                aria-expanded={draft !== null}
                            >
                                {draft ? 'Cancel' : 'Add user'}
                            </button>
                        )}
                        <button onClick={() => void load()} disabled={loading}>
                            {loading ? 'Loading…' : 'Refresh'}
                        </button>
                    </div>
                </div>

                {draft && listing && (
                    <form
                        className="accessCreate"
                        aria-label="Add a user"
                        onSubmit={(event) => {
                            event.preventDefault()
                            void create()
                        }}
                    >
                        <div className="formStep"><span className="formStepNo">1</span><div>
                            <h4>Who they are</h4>
                            {/* No provider question. One address is one account whichever way its
                                owner arrives (ADR 0069), so asking would offer a choice that
                                changes nothing — see `providerFor`. */}
                            <p>
                                The address is the account.{' '}
                                {isLocalProvider(draft.provider)
                                    ? `You set a starting password here, so they can sign in straight away${
                                          otherProviders.length
                                              ? ` — and if they later sign in with ${otherProviders.join(' or ')} at this same address, it resolves to this same account.`
                                              : '.'
                                      }`
                                    : `Access is held against this address and claimed the first time they sign in — through ${
                                          otherProviders.length > 1
                                              ? `any of ${otherProviders.join(', ')}`
                                              : otherProviders[0] ?? 'the project’s provider'
                                      }, whichever they use.`}{' '}
                                It is written to <b>{listing.directory.instance ?? 'the instance that answered'}</b>{' '}
                                only — a project running several instances keeps a separate directory per instance.
                            </p>
                        </div></div>
                        {draftErrors.provider && <em className="accessFieldError">{draftErrors.provider}</em>}
                        {/* The hint and the error sit OUTSIDE the <label>, deliberately: nested
                            they become part of the field's accessible name, so a field would
                            stop being addressable by its own label the moment it went invalid —
                            for a screen reader and for a test alike. */}
                        <div className="accessCreateFields">
                            {isLocalProvider(draft.provider) ? (
                                <>
                                    <div className="accessField">
                                        <label>
                                            <span>Email address</span>
                                            <input
                                                type="text"
                                                value={draft.username}
                                                autoFocus
                                                autoComplete="off"
                                                placeholder="ada@example.com"
                                                aria-invalid={Boolean(draftErrors.username)}
                                                onChange={(event) =>
                                                    setDraft({ ...draft, username: event.target.value })
                                                }
                                            />
                                        </label>
                                        {draftErrors.username ? (
                                            <em className="accessFieldError">{draftErrors.username}</em>
                                        ) : (
                                            <em className="accessFieldHint">Their login, and the name shown on every row.</em>
                                        )}
                                    </div>
                                    <div className="accessField">
                                        <label>
                                            <span>Password</span>
                                            <input
                                                type="password"
                                                value={draft.password}
                                                // Never offered to the browser's password manager: this
                                                // is a secret the operator is setting *for someone else*,
                                                // and saving it would attach another person's credential
                                                // to this login.
                                                autoComplete="new-password"
                                                placeholder={`min ${MIN_PASSWORD_LENGTH} characters`}
                                                aria-invalid={Boolean(draftErrors.password)}
                                                onChange={(event) =>
                                                    setDraft({ ...draft, password: event.target.value })
                                                }
                                            />
                                        </label>
                                        {draftErrors.password ? (
                                            <em className="accessFieldError">{draftErrors.password}</em>
                                        ) : (
                                            // Not the length — the placeholder and the refusal both
                                            // say that already. What the field cannot show is that
                                            // this is a secret the operator has to hand over.
                                            <em className="accessFieldHint">
                                                You choose it, so you will have to tell them what it is.
                                            </em>
                                        )}
                                    </div>
                                </>
                            ) : (
                                <>
                                    <div className="accessField">
                                        <label>
                                            <span>Email</span>
                                            <input
                                                type="email"
                                                value={draft.email}
                                                autoFocus
                                                placeholder="ada@example.com"
                                                aria-invalid={Boolean(draftErrors.email)}
                                                onChange={(event) => setDraft({ ...draft, email: event.target.value })}
                                            />
                                        </label>
                                        {draftErrors.email ? (
                                            <em className="accessFieldError">{draftErrors.email}</em>
                                        ) : (
                                            <em className="accessFieldHint">
                                                The address {draft.provider} will assert for them.
                                            </em>
                                        )}
                                    </div>
                                    <div className="accessField">
                                        <label>
                                            <span>Name</span>
                                            <input
                                                type="text"
                                                value={draft.name}
                                                placeholder="Ada Lovelace"
                                                aria-invalid={Boolean(draftErrors.name)}
                                                onChange={(event) => setDraft({ ...draft, name: event.target.value })}
                                            />
                                        </label>
                                        {draftErrors.name ? (
                                            <em className="accessFieldError">{draftErrors.name}</em>
                                        ) : (
                                            <em className="accessFieldHint">Shown until the provider sends their own.</em>
                                        )}
                                    </div>
                                </>
                            )}
                        </div>
                        {isLocalProvider(draft.provider) && (
                            <label className="accessCreateToggle">
                                <input
                                    type="checkbox"
                                    checked={draft.mustChangePassword}
                                    onChange={() =>
                                        setDraft({ ...draft, mustChangePassword: !draft.mustChangePassword })
                                    }
                                />
                                Make them choose a new password at first sign-in
                            </label>
                        )}

                        <div className="formStep"><span className="formStepNo">2</span><div>
                            <h4>What they may do in {project}</h4>
                            <p>
                                Roles as this project declares them. They govern this project only — a role here is
                                nothing to do with the console roles that decide who may open this page.
                            </p>
                        </div></div>
                        {/* The legend is the group's accessible name and stays exactly "Roles";
                            anything else to say goes beside the fieldset, not inside its legend. */}
                        <fieldset className="accessCreateRoles">
                            <legend>Roles</legend>
                            <div className="chips">
                                {roleChoices.map((role) => (
                                    <label key={role} className="checkChip">
                                        <input
                                            type="checkbox"
                                            checked={draft.roles.includes(role)}
                                            onChange={() =>
                                                setDraft({
                                                    ...draft,
                                                    roles: draft.roles.includes(role)
                                                        ? draft.roles.filter((held) => held !== role)
                                                        : [...draft.roles, role],
                                                })
                                            }
                                        />
                                        {role}
                                    </label>
                                ))}
                            </div>
                        </fieldset>
                        {draftErrors.roles ? (
                            <em className="accessFieldError">{draftErrors.roles}</em>
                        ) : (
                            <em className="accessFieldHint">
                                {draft.roles.length === 0
                                    ? 'None ticked — they will be known to the project with no role yet.'
                                    : `Ticked: ${draft.roles.join(', ')}.`}
                            </em>
                        )}

                        <div className="accessCreateActions">
                            <button type="submit" className="is-primary" disabled={creating}>
                                {creating ? 'Adding…' : 'Add user'}
                            </button>
                        </div>
                    </form>
                )}

                {targets.length > 0 && (
                    <div className="accessBulk" role="group" aria-label="Bulk access actions">
                        <b>{targets.length} selected</b>
                        <button disabled={bulkBusy} onClick={() => void bulk(true)}>
                            {bulkBusy ? 'Working…' : 'Disable selected'}
                        </button>
                        <button disabled={bulkBusy} onClick={() => void bulk(false)}>
                            {bulkBusy ? 'Working…' : 'Enable selected'}
                        </button>
                        <button disabled={bulkBusy} onClick={() => setSelected(new Set())}>Clear</button>
                    </div>
                )}

                {!listing && !loading ? (
                    <div className="empty">
                        <b>Access is unavailable</b>
                        <span>The project must be running for its user directory to answer.</span>
                    </div>
                ) : !rows.length ? (
                    <div className="empty">
                        {loading ? (
                            'Loading…'
                        ) : query ? (
                            <b>No user matches “{query}”</b>
                        ) : (
                            <>
                                <b>No users yet</b>
                                <span>
                                    Nobody has signed in to this project or driven a turn in it.
                                    {canCreate ? ' Add one to grant access ahead of their first sign-in.' : ''}
                                </span>
                            </>
                        )}
                    </div>
                ) : (
                    <table className="accessTable">
                        <thead>
                            <tr>
                                <th className="accessPick">
                                    <span className="visuallyHidden">Select</span>
                                </th>
                                {COLUMNS.map((column) => (
                                    <th
                                        key={column.key}
                                        className={column.numeric ? 'numeric' : undefined}
                                        aria-sort={
                                            sort.key === column.key
                                                ? sort.direction === 'asc'
                                                    ? 'ascending'
                                                    : 'descending'
                                                : 'none'
                                        }
                                    >
                                        <button onClick={() => sortBy(column.key)}>
                                            {column.label}
                                            {sort.key === column.key && (sort.direction === 'asc' ? ' ↑' : ' ↓')}
                                        </button>
                                    </th>
                                ))}
                                <th>Access</th>
                                <th className="numeric">30 days</th>
                            </tr>
                        </thead>
                        <tbody>
                            {rows.map((user) => {
                                const state = userState(user)
                                const editable = isEditable(user)
                                const working = busy.has(user.user_id)
                                const open = expanded === user.user_id
                                return (
                                    <Fragment key={user.user_id}>
                                        <tr className={state === 'disabled' ? 'isDisabled' : ''}>
                                            <td className="accessPick">
                                                <input
                                                    type="checkbox"
                                                    aria-label={`Select ${displayName(user)}`}
                                                    disabled={!editable}
                                                    checked={selected.has(user.user_id)}
                                                    onChange={() => toggleSelected(user.user_id)}
                                                />
                                            </td>
                                            <td>
                                                <button
                                                    className="accessName"
                                                    aria-expanded={open}
                                                    onClick={() => setExpanded(open ? null : user.user_id)}
                                                >
                                                    <b>{displayName(user)}</b>
                                                    <small>
                                                        {user.email || user.user_id}
                                                        {user.provider ? ` · signed in with ${user.provider}` : ''}
                                                    </small>
                                                </button>
                                            </td>
                                            <td>
                                                <span className={`accessState ${state}`}>{state}</span>
                                                {user.divergent && (
                                                    <em
                                                        className="accessWarn"
                                                        title="This project's instances disagree about this user; saving settles them."
                                                    >
                                                        instances disagree
                                                    </em>
                                                )}
                                            </td>
                                            <td className="numeric">
                                                {measure(user.usage, (usage) => usage.conversations_written)}
                                            </td>
                                            <td className="numeric">{measure(user.usage, (usage) => usage.turns)}</td>
                                            <td className="numeric">
                                                {user.usage ? formatCost(user.usage.cost_usd) : '—'}
                                            </td>
                                            <td>
                                                {user.usage?.last_activity_at
                                                    ? timeAgo(user.usage.last_activity_at, new Date())
                                                    : '—'}
                                            </td>
                                            <td className="accessRoles">
                                                {/* A summary, not the control. Assigning happens in
                                                    the expanded panel: with a role per connection a
                                                    project can easily declare five, and five pills
                                                    per row crowded the name out of its own column.
                                                    Clicking it opens that panel, so the thing you
                                                    are looking at is the thing you click. */}
                                                <button
                                                    className="projectRoleSummary"
                                                    aria-expanded={open}
                                                    aria-label={`Roles for ${displayName(user)}`}
                                                    onClick={() => setExpanded(open ? null : user.user_id)}
                                                >
                                                    {user.roles.length ? (
                                                        user.roles.map((role) => (
                                                            <span key={role} className="roleChip">
                                                                {role}
                                                            </span>
                                                        ))
                                                    ) : (
                                                        <span className="roleNone">no roles</span>
                                                    )}
                                                </button>
                                                <button
                                                    className="accessSwitch"
                                                    role="switch"
                                                    aria-checked={!user.disabled}
                                                    aria-label={`allow access for ${displayName(user)}`}
                                                    disabled={!editable || working}
                                                    title={user.disabled ? 'Disabled \u2014 click to allow access' : 'Allowed \u2014 click to disable'}
                                                    onClick={() =>
                                                        void write(user, { roles: user.roles, disabled: !user.disabled })
                                                    }
                                                >
                                                    <i />
                                                </button>
                                            </td>
                                            <td className="numeric">
                                                {user.usage ? (
                                                    <Sparkline
                                                        values={user.usage.buckets.map((bucket) => bucket.turns)}
                                                        width={96}
                                                        height={26}
                                                        label={`${user.usage.window_turns} turns in the last 30 days`}
                                                    />
                                                ) : (
                                                    <span className="accessUnknown">unknown</span>
                                                )}
                                            </td>
                                        </tr>
                                        {open && (
                                            <tr className="accessDetail">
                                                <td colSpan={9}>
                                                    <UserDetail
                                                        user={user}
                                                        roleChoices={roleChoices}
                                                        editable={editable}
                                                        working={working}
                                                        onWrite={write}
                                                        onRemove={remove}
                                                    />
                                                </td>
                                            </tr>
                                        )}
                                    </Fragment>
                                )
                            })}
                        </tbody>
                    </table>
                )}
            </section>

            {usage?.unattributed && usage.unattributed.turns > 0 && (
                <section className="panel">
                    <div className="panelHead">
                        <div>
                            <h2>Unattributed usage</h2>
                            <p>
                                Turns no signed-in user drove — a runner, or history written before the writer was
                                recorded. Counted here so this page's totals match the project's, and kept out of the
                                table because there is no user to manage.
                            </p>
                        </div>
                    </div>
                    <div className="detailRows">
                        <div>
                            <small>TURNS</small>
                            <b>{compactNumber(usage.unattributed.turns)}</b>
                        </div>
                        <div>
                            <small>TOKENS</small>
                            <b>{compactNumber(usage.unattributed.total_tokens)}</b>
                        </div>
                        <div>
                            <small>SPEND</small>
                            <b>{formatCost(usage.unattributed.cost_usd)}</b>
                        </div>
                        <div>
                            <small>CONVERSATIONS</small>
                            <b>{compactNumber(usage.unattributed.conversations_written)}</b>
                        </div>
                    </div>
                </section>
            )}
        </div>
    )
}

/**
 * The linkable page shell. Deep links and the browser's back button work here; the drawer opened from
 * the project list is the quicker path, and both render the same panel.
 */
export function AccessPage({ project }: { project: string }) {
    return (
        <main>
            <header>
                <div>
                    <p className="eyebrow">Project · {project}</p>
                    <h1>User access</h1>
                    <p>Everyone this project knows, what they have used, and who may keep using it.</p>
                </div>
            </header>
            <AccessPanel project={project} />
        </main>
    )
}

/**
 * The expanded row. Every number here is already in the listing — opening a row makes no request.
 * It reports what the read model actually knows: the usage breakdown, which agents the user reached,
 * and their activity bounds. Deliberately not a conversation list: that is a different grain, and
 * this listing has no ids in it to build one from. Transcripts are readable elsewhere in the
 * console now (ADR 0062) — reached from the analytics rows and the reports tab, which do carry the
 * `(tenant, conversation)` an address needs.
 */
function UserDetail({
    user,
    roleChoices,
    editable,
    working,
    onWrite,
    onRemove,
}: {
    user: AccessUser
    roleChoices: string[]
    editable: boolean
    working: boolean
    onWrite: (user: AccessUser, patch: { roles: string[]; disabled: boolean }) => void
    onRemove: (user: AccessUser) => void
}) {
    const usage = user.usage
    return (
        <div className="accessDetailPanes">
            <RoleEditor
                user={user}
                roleChoices={roleChoices}
                editable={editable}
                working={working}
                onWrite={onWrite}
            />
            {usage ? (
                <UserUsage user={user} usage={usage} />
            ) : (
                <p className="accessUnknown">
                    {user.in_directory === false
                        ? 'Analytics saw this user but the project has no sign-in record for them.'
                        : 'No usage recorded for this user yet.'}
                </p>
            )}
            {/* Offered only where there is a directory row to remove, and named as what it is.
                Disabling is the reversible lever and stays the right answer for "stop this person
                for now"; this one cannot be undone, so the copy says so before the click. */}
            {editable && (
                <div className="accessDetailRemove">
                    <button className="is-danger" disabled={working} onClick={() => onRemove(user)}>
                        Remove from this project
                    </button>
                    <span>
                        Deletes their sign-in, addresses and roles here, and ends every session. What they did
                        stays in the record. Disabling is the reversible alternative.
                    </span>
                </div>
            )}
        </div>
    )
}

/** The roles an administrator may assign, as a labelled group of switches.
 *
 * Rendered whatever the usage panel below says, and that is the point of splitting them: a user with
 * no recorded usage is *precisely* the one being granted access for the first time, and the old
 * early-return on missing usage would have hidden the control from them.
 */
function RoleEditor({
    user,
    roleChoices,
    editable,
    working,
    onWrite,
}: {
    user: AccessUser
    roleChoices: string[]
    editable: boolean
    working: boolean
    onWrite: (user: AccessUser, patch: { roles: string[]; disabled: boolean }) => void
}) {
    return (
        <section className="accessDetailRoles" aria-label={`Roles for ${displayName(user)}`}>
            <p className="accessDetailLegend">ROLES</p>
            <div className="roleGrid">
                {roleChoices.map((role) => (
                    <button
                        key={role}
                        className="rolePill"
                        role="switch"
                        aria-checked={user.roles.includes(role)}
                        aria-label={`${role} role for ${displayName(user)}`}
                        disabled={!editable || working}
                        title={`The project-local role "${role}". Agents read it as UserContext.roles and a connection may require it; it confers no console privilege.`}
                        onClick={() =>
                            void onWrite(user, {
                                roles: user.roles.includes(role)
                                    ? user.roles.filter((held) => held !== role)
                                    : [...new Set([...user.roles, role])],
                                disabled: user.disabled,
                            })
                        }
                    >
                        {role}
                    </button>
                ))}
            </div>
            <p className="accessDetailNote">
                {editable
                    ? 'Assigned by this project, for this project. A role decides what an agent lets this person reach.'
                    : 'This project has no directory record for this user, so there is nothing to assign a role to yet.'}
            </p>
        </section>
    )
}

function UserUsage({ user, usage }: { user: AccessUser; usage: NonNullable<AccessUser['usage']> }) {
    return (
        <div className="accessDetailBody">
            <div className="detailRows">
                <div>
                    <small>CONVERSATIONS OWNED</small>
                    <b>{compactNumber(usage.conversations_owned)}</b>
                </div>
                <div>
                    <small>CONVERSATIONS WRITTEN IN</small>
                    <b>{compactNumber(usage.conversations_written)}</b>
                </div>
                <div>
                    <small>MESSAGES</small>
                    <b>{compactNumber(usage.messages)}</b>
                </div>
                <div>
                    <small>TOOL CALLS</small>
                    <b>{compactNumber(usage.tool_calls)}</b>
                </div>
                <div>
                    <small>INPUT TOKENS</small>
                    <b>{compactNumber(usage.input_tokens)}</b>
                </div>
                <div>
                    <small>OUTPUT TOKENS</small>
                    <b>{compactNumber(usage.output_tokens)}</b>
                </div>
                <div>
                    <small>CACHED TOKENS</small>
                    <b>{compactNumber(usage.cached_tokens)}</b>
                </div>
                <div>
                    <small>FAILED TURNS</small>
                    <b>{compactNumber(usage.failed_turns)}</b>
                </div>
                <div>
                    <small>AGENTS</small>
                    <b>{usage.agents.length ? usage.agents.join(', ') : '—'}</b>
                </div>
                <div>
                    <small>FIRST SEEN</small>
                    <b>{usage.first_activity_at ? new Date(usage.first_activity_at).toLocaleDateString() : '—'}</b>
                </div>
                <div>
                    <small>UNPRICED CALLS</small>
                    <b>
                        {compactNumber(usage.unpriced_calls)}
                        {usage.unpriced_calls > 0 && <em className="accessWarn"> spend is a floor</em>}
                    </b>
                </div>
                <div>
                    <small>LAST 30 DAYS</small>
                    <b>{compactNumber(usage.window_turns)} turns</b>
                </div>
            </div>
            <Sparkline
                values={usage.buckets.map((bucket) => bucket.turns)}
                width={420}
                height={54}
                label={`Daily turns over the last 30 days for ${displayName(user)}`}
            />
        </div>
    )
}
