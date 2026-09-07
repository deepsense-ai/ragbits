/**
 * Users: the people who can open this console (ADR 0067).
 *
 * One page. Each row carries the person's role — searchable, because roles are now built rather
 * than picked from three — and expands into their **overrides**: permissions granted to or taken
 * from them on top of that role, each optionally narrowed to projects and optionally expiring. The
 * expiry is what makes "just for this week" a thing the launcher enforces rather than a thing
 * somebody has to remember to undo.
 *
 * The create form is the "one address, both places" seam: it writes the console user and, for each
 * ticked project, relays a pending grant (ADR 0048) carrying the same address — two identities,
 * two credentials, one form. Grant outcomes are reported per project, because the fan-out is a
 * multi-write with no transaction across it and pretending otherwise would lie.
 */
import { Fragment, useCallback, useEffect, useState } from 'react'
import { SearchPicker } from '../console/SearchPicker'
import { rolesOrDefault } from '../access/accessState'
import {
    byGroup,
    type Catalogue,
    effectivePermissions,
    expiresIn,
    fromLocalInput,
    type Override,
    type PermissionInfo,
    type Role,
    type RolesListing,
    toLocalInput,
} from '../permissions'
import {
    type ConsoleAccount,
    type GrantDraft,
    type GrantOutcome,
    type NewUserDraft,
    MIN_PASSWORD_LENGTH,
    type SignInProvider,
    type UsersListing,
    createUserBody,
    emptyUserDraft,
    needsProjectPassword,
    PASSWORD_PROVIDER,
    type ProjectDirectory,
    shapeOf,
    grantSucceeded,
    hasProviderlessGrant,
    isLastGoverningUser,
    matchesUser,
    validateNewUser,
    withAccount,
} from './usersState'

/** Roles as the picker takes them — the id is the dim second line, so two roles named alike are
 *  still tellable apart. */
const roleOptions = (roles: Role[]) =>
    roles.map((role) => ({ id: role.id, label: role.display_name, hint: role.id, title: role.description }))

/** Permissions the same way, grouped-label first so a filter on "logs" or on "Console" both work. */
const permissionOptions = (catalogue: Catalogue) =>
    catalogue.permissions.map((entry) => ({
        id: entry.id,
        label: entry.label,
        hint: `${entry.group} · ${entry.id}`,
        title: entry.help,
    }))

async function send<T>(url: string, init: RequestInit): Promise<T> {
    const response = await fetch(url, { headers: { 'content-type': 'application/json' }, ...init })
    const text = await response.text()
    if (!response.ok) {
        let detail = text.trim()
        try { detail = (JSON.parse(text) as { detail?: string }).detail ?? detail } catch { /* plain-text refusal */ }
        throw new Error(detail || `${response.status}`)
    }
    return (text ? JSON.parse(text) : undefined) as T
}

/**
 * What a project can take: the sign-in providers it serves and the roles it declares, read off its
 * own directory.
 *
 * The providers arrive **unfiltered**. This used to drop the local `password` provider, on the
 * reasoning that a grant is claimed by a verified sign-in and a password account is a different
 * identity — but that left a password-only project impossible to provision from this screen at
 * all, which is most of them. It is not a different identity: the local login *is* the person's
 * email address (ADR 0069), so the account a password creates is the one a later issuer sign-in
 * resolves to.
 */
async function projectDirectory(project: string): Promise<ProjectDirectory> {
    try {
        const listing = await send<{ directory?: { providers?: string[]; roles?: string[] } }>(
            `/ragbits/api/agents/${encodeURIComponent(project)}/users`, { method: 'GET' })
        return {
            providers: listing.directory?.providers ?? [],
            roles: rolesOrDefault(listing.directory?.roles),
        }
    } catch {
        return { providers: [], roles: rolesOrDefault(undefined) }
    }
}

export function UsersPage({ projects, self, providers }: { projects: string[]; self: string | undefined; providers: SignInProvider[] }) {
    const [listing, setListing] = useState<UsersListing | null>(null)
    const [roles, setRoles] = useState<RolesListing | null>(null)
    const [catalogue, setCatalogue] = useState<Catalogue | null>(null)
    const [error, setError] = useState('')
    const [notice, setNotice] = useState('')
    const [expanded, setExpanded] = useState('')
    const [query, setQuery] = useState('')
    const [adding, setAdding] = useState(false)

    const load = useCallback(async () => {
        try {
            const [users, roleListing, permissions] = await Promise.all([
                send<UsersListing>('/ragbits/api/users', { method: 'GET' }),
                send<RolesListing>('/ragbits/api/roles', { method: 'GET' }),
                send<Catalogue>('/ragbits/api/permissions', { method: 'GET' }),
            ])
            setListing(users); setRoles(roleListing); setCatalogue(permissions); setError('')
        }
        catch (e) { setError(String(e)) }
    }, [])
    useEffect(() => { load() }, [load])

    // Functional updaters throughout: `patch`/`remove` used to close over the listing from click
    // time and write it back after the await, so two quick deletes resurrected the first row.
    const patch = async (subject: string, change: Partial<Pick<ConsoleAccount, 'role' | 'disabled'>>) => {
        try {
            const updated = await send<ConsoleAccount>('/ragbits/api/users', { method: 'PATCH', body: JSON.stringify({ subject, ...change }) })
            setListing((current) => current && { ...current, admins: withAccount(current.admins, updated) })
        } catch (e) { setError(String(e)) }
    }
    const saveOverrides = async (subject: string, overrides: Override[]) => {
        try {
            const updated = await send<ConsoleAccount>('/ragbits/api/users/overrides', { method: 'PUT', body: JSON.stringify({ subject, overrides }) })
            // The response omits an empty `overrides` (serde skips it), so the merge would keep the
            // stale list on the row that just had its last entry removed. Written explicitly.
            setListing((current) => current && {
                ...current,
                admins: withAccount(current.admins, { ...updated, overrides: updated.overrides ?? [] }),
            })
            setNotice(`Saved the exceptions for ${subject}.`)
        } catch (e) { setError(String(e)) }
    }
    const remove = async (subject: string) => {
        if (!window.confirm(`Delete the console user ${subject}? Their live sessions end with it.`)) return
        try {
            await send('/ragbits/api/users', { method: 'DELETE', body: JSON.stringify({ subject }) })
            setListing((current) => current && { ...current, admins: current.admins.filter((a) => a.subject !== subject) })
        } catch (e) { setError(String(e)) }
    }

    const roleList = roles?.roles ?? []
    const governing = catalogue?.governing ?? []
    const shown = (listing?.admins ?? []).filter((account) => matchesUser(account, query, roleList))
    return (
        <main className="accessScreen">
            <header><div>
                <p className="eyebrow">AGENT CONSOLE / USERS</p>
                <h1>Users</h1>
                <p>Who can open this console, and what their role lets them touch. Project access is separate — an address here can also be granted into projects below, but the two are never one account.</p>
            </div></header>
            {error && <div className="error accessNotice" role="alert">{error}</div>}
            {notice && <div className="panel accessNotice" role="status">{notice}</div>}
            {listing?.default_password_stands && (
                <div className="error accessNotice">A console user still carries the seeded <code>admin</code> / <code>admin</code> password. Change it — until it is gone this launcher refuses to bind anywhere but loopback.</div>
            )}
            <section className="panel">
                <div className="panelHead">
                    <div><h2>Console users</h2><p>Role and access changes land on the person&apos;s next request, not at their session&apos;s expiry.</p></div>
                    <div className="accessTools">
                        <input
                            className="accessSearch"
                            type="search"
                            placeholder="Search users…"
                            aria-label="Search users"
                            value={query}
                            onChange={(event) => setQuery(event.target.value)}
                        />
                        <button aria-expanded={adding} onClick={() => setAdding(!adding)}>{adding ? 'Cancel' : 'Add user'}</button>
                        <button onClick={load}>Refresh</button>
                    </div>
                </div>
                {!listing || !roles || !catalogue ? <div className="empty">Loading…</div>
                    : !listing.admins.length ? <div className="empty"><b>No console users</b>Add the first one above.</div>
                    : !shown.length ? <div className="empty"><b>No user matches</b>Try a different search.</div> : (
                    <table className="accessTable usersTable"><thead><tr><th>User</th><th>Signs in with</th><th>Role</th><th>Status</th><th /></tr></thead><tbody>
                        {shown.map((account) => {
                            const last = isLastGoverningUser(listing.admins, account.subject, roleList, governing)
                            // Your own row. Disabling or deleting it takes effect on your very next
                            // request, so it locks you out of the screen you would undo it from —
                            // the launcher refuses both (see `refuse_self_lockout`), and the
                            // controls say so rather than waiting to fail.
                            const isSelf = account.subject === self
                            const frozen = last || isSelf
                            const overrides = account.overrides ?? []
                            const open = expanded === account.subject
                            const missingRole = !roleList.some((role) => role.id === account.role)
                            const identities = account.identities ?? []
                            return <Fragment key={account.subject}>
                                <tr className={account.disabled ? 'isDisabled' : ''}>
                                    <td><div className="accessName"><b>{account.display_name}{account.subject === self && ' (you)'}</b><small>{account.subject}</small></div></td>
                                    {/* The chips live in a div of their own: a flex `<td>` leaves the
                                        table's row model, and the column drifted out of line with
                                        its neighbours. */}
                                    <td className="userSignins"><div className="chips">
                                        {identities.map((name) => <span key={name} className="accessState">{name}</span>)}
                                        {account.has_password && <span className="accessState">password</span>}
                                        {!account.has_password && !identities.length && <span className="accessUnknown">none yet</span>}
                                    </div></td>
                                    <td className="userRole">
                                        <SearchPicker
                                            options={roleOptions(roleList)}
                                            value={account.role}
                                            label={`Console role for ${account.subject}`}
                                            placeholder={account.role}
                                            empty="no role matches"
                                            disabled={last}
                                            onPick={(role) => role !== account.role && patch(account.subject, { role })}
                                        />
                                        {missingRole && <em className="accessFieldError">this role no longer exists — they can reach nothing until you pick one</em>}
                                        {last
                                            ? <em className="accessFieldHint">the last user who can manage console users and roles — cannot be moved, disabled or deleted</em>
                                            : isSelf && <em className="accessFieldHint">your own account — you can change your own role, but not disable or delete yourself</em>}
                                    </td>
                                    <td className="userStatus"><div>
                                        <button
                                            className="accessSwitch"
                                            role="switch"
                                            aria-checked={!account.disabled}
                                            title={isSelf ? 'You cannot disable your own account'
                                                : last ? 'The last user who can manage console users and roles'
                                                : account.disabled ? 'Enable this user'
                                                : 'Disable this user — refused on their very next request'}
                                            disabled={frozen}
                                            onClick={() => patch(account.subject, { disabled: !account.disabled })}
                                        ><i /></button>
                                        <small>{account.disabled ? 'disabled' : 'active'}</small>
                                    </div></td>
                                    <td className="userActions"><div>
                                        <button aria-expanded={open} onClick={() => setExpanded(open ? '' : account.subject)}>
                                            Exceptions{overrides.length ? ` (${overrides.length})` : ''}
                                        </button>
                                        <ResetPassword subject={account.subject} onError={setError} onDone={() => setNotice(`Password reset for ${account.subject} — they must change it at next sign-in.`)} />
                                        <button
                                            className="is-danger"
                                            title={isSelf ? 'You cannot delete your own account' : undefined}
                                            disabled={frozen}
                                            onClick={() => remove(account.subject)}
                                        >Delete</button>
                                    </div></td>
                                </tr>
                                {open && <tr className="accessDetail"><td colSpan={5}>
                                    <OverridesEditor
                                        subject={account.subject}
                                        role={roleList.find((role) => role.id === account.role)}
                                        overrides={overrides}
                                        catalogue={catalogue}
                                        projects={projects}
                                        onSave={(next) => saveOverrides(account.subject, next)}
                                    />
                                </td></tr>}
                            </Fragment>
                        })}
                    </tbody></table>
                )}
            </section>
            {roles && catalogue && adding && <CreateUser projects={projects} roles={roleList} catalogue={catalogue} signInProviders={providers} onCancel={() => setAdding(false)} onCreated={(outcomes, subject) => {
                const failed = outcomes.filter((o) => !grantSucceeded(o))
                setNotice(failed.length
                    ? `${subject} created. Project grants failed for: ${failed.map((o) => `${o.project} (${o.detail ?? o.status})`).join(', ')}.`
                    : outcomes.length ? `${subject} created, with grants in ${outcomes.map((o) => o.project).join(', ')}.` : `${subject} created.`)
                setAdding(false)
                load()
            }} onError={setError} />}
        </main>
    )
}
/**
 * One person's exceptions: what their role grants, each revocable, plus permissions added just for
 * them.
 *
 * Edited as a whole and saved in one `PUT`, matching the launcher's replace-wholesale write — two
 * operators patching one entry each cannot interleave into a set neither of them chose.
 *
 * Three blocks, each headed by a sentence on what it is for. "Revoke", "deny" and "expires" are
 * three different things that look alike to somebody who has not read ADR 0067, and a control
 * whose purpose has to be guessed is a control that gets used wrong.
 */
function OverridesEditor({ subject, role, overrides, catalogue, projects, onSave }: {
    subject: string
    role: Role | undefined
    overrides: Override[]
    catalogue: Catalogue
    projects: string[]
    onSave: (overrides: Override[]) => void
}) {
    const [draft, setDraft] = useState<Override[]>(overrides)
    const [adding, setAdding] = useState<Override | null>(null)
    // Re-seeded when the row's saved set changes, so a save elsewhere is not overwritten by a
    // stale draft this editor was still holding.
    useEffect(() => { setDraft(overrides) }, [overrides])

    const now = new Date()
    const info = (id: string): PermissionInfo | undefined => catalogue.permissions.find((entry) => entry.id === id)
    const resolved = effectivePermissions(role, draft, now)
    const dirty = JSON.stringify(draft) !== JSON.stringify(overrides)

    const deniedByDraft = (permission: string) => draft.some(
        (entry) => entry.effect === 'deny' && entry.permission === permission)

    return <div className="overrides">
        <section className="overridesBlock">
            <header>
                <h3>From the role {role ? <code>{role.id}</code> : <span className="accessUnknown">(missing)</span>}</h3>
                <p>What the role gives everyone who holds it. <b>Revoke</b> takes one away from this person only — the role itself, and everyone else holding it, are unchanged.</p>
            </header>
            {!role?.grants.length
                ? <em className="accessFieldHint">this role grants nothing</em>
                : <ul className="grantGrid">
                    {role.grants.map((grant) => {
                        const denied = deniedByDraft(grant.permission)
                        const entry = info(grant.permission)
                        return <li key={grant.permission} className={denied ? 'isRevoked' : ''}>
                            <div>
                                <b>{entry?.label ?? grant.permission}</b>
                                {entry?.help && <small>{entry.help}</small>}
                                {entry?.scopable && <small className="reach">{grant.projects ? `only in ${grant.projects.join(', ')}` : 'in every project'}</small>}
                            </div>
                            <button
                                title={denied ? 'Restore what the role grants' : 'Revoke this for this person only'}
                                onClick={() => setDraft((current) => denied
                                    ? current.filter((row) => !(row.effect === 'deny' && row.permission === grant.permission))
                                    : [...current, { effect: 'deny', permission: grant.permission, projects: null, expires_at: null }])}
                            >{denied ? 'restore' : 'revoke'}</button>
                        </li>
                    })}
                </ul>}
        </section>

        <section className="overridesBlock">
            <header>
                <h3>Just for {subject}</h3>
                <p>Permissions added on top of the role (<b>allow</b>) or taken away from it (<b>deny</b>). Each can be limited to chosen projects and given an expiry, after which the launcher stops applying it on its own.</p>
            </header>
            {draft.length === 0 && !adding && <p className="accessCreateNote">No exceptions — they hold exactly their role.</p>}
            {draft.length > 0 && <div className="overrideRows">
                {draft.map((entry, index) => {
                    const lapse = expiresIn(entry, now)
                    const about = info(entry.permission)
                    return <div className={`overrideRow${entry.effect === 'deny' ? ' isDeny' : ''}`} key={`${entry.effect}:${entry.permission}`}>
                        <span className={entry.effect === 'deny' ? 'accessState disabled' : 'accessState active'}>{entry.effect}</span>
                        <div className="overrideCell overrideWhat">
                            <b>{about?.label ?? entry.permission}</b>
                            {about?.help && <small>{about.help}</small>}
                        </div>
                        <div className="overrideCell">
                            <span className="fieldCap">Projects</span>
                            <span>{entry.projects ? entry.projects.join(', ') : 'all projects'}</span>
                        </div>
                        <label className="overrideCell overrideWhen">
                            <span className="fieldCap">Expires</span>
                            <input
                                type="datetime-local"
                                aria-label={`Expires — ${about?.label ?? entry.permission}`}
                                value={toLocalInput(entry.expires_at)}
                                onChange={(e) => setDraft((current) => current.map((row, i) =>
                                    i === index ? { ...row, expires_at: fromLocalInput(e.target.value) } : row))}
                            />
                            {lapse
                                ? <em className={lapse === 'expired' ? 'accessFieldError' : 'accessFieldHint'}>{lapse === 'expired' ? 'expired — grants nothing' : `until ${lapse}`}</em>
                                : <em className="accessFieldHint">never — stands until removed</em>}
                        </label>
                        <div className="overrideCell">
                            <span className="fieldCap">Note</span>
                            <span>{entry.note || '—'}</span>
                            {entry.granted_by && <small>by {entry.granted_by}</small>}
                        </div>
                        <button onClick={() => setDraft((current) => current.filter((_, i) => i !== index))}>Remove</button>
                    </div>
                })}
            </div>}

            {adding
                ? <AddOverride
                    catalogue={catalogue}
                    projects={projects}
                    entry={adding}
                    onChange={setAdding}
                    onCancel={() => setAdding(null)}
                    onAdd={() => {
                        setDraft((current) => [
                            ...current.filter((row) => !(row.effect === adding.effect && row.permission === adding.permission)),
                            adding,
                        ])
                        setAdding(null)
                    }}
                />
                : <button onClick={() => setAdding({ effect: 'allow', permission: catalogue.permissions[0]?.id ?? '', projects: null, expires_at: null })}>Add a permission</button>}
        </section>

        <section className="overridesBlock overridesEffect">
            <header>
                <h3>Which leaves them holding</h3>
                <p>Everything {subject} can do right now: the role, minus what was revoked, plus the exceptions still in force.</p>
            </header>
            <dl className="effectList">
                {byGroup(catalogue.permissions).map(([group, entries]) => {
                    const held = entries.filter((entry) =>
                        resolved.allow.some((grant) => grant.permission === entry.id) &&
                        !resolved.deny.some((grant) => grant.permission === entry.id && !grant.projects))
                    if (!held.length) return null
                    return <div key={group}>
                        <dt>{group}</dt>
                        <dd className="chips">{held.map((entry) => <span key={entry.id} className="accessState active" title={entry.help}>{entry.label}</span>)}</dd>
                    </div>
                })}
            </dl>
            {!resolved.allow.length && <em className="accessFieldHint">nothing — this person can open the console and see nothing in it</em>}
        </section>

        <div className="accessCreateActions">
            <button className="is-primary" disabled={!dirty} onClick={() => onSave(draft)}>Save exceptions</button>
            <button disabled={!dirty} onClick={() => setDraft(overrides)}>Discard</button>
        </div>
    </div>
}

/** The add form: one field per thing an exception says, each captioned. */
function AddOverride({ catalogue, projects, entry, onChange, onAdd, onCancel }: {
    catalogue: Catalogue
    projects: string[]
    entry: Override
    onChange: (entry: Override) => void
    onAdd: () => void
    onCancel: () => void
}) {
    const info = catalogue.permissions.find((candidate) => candidate.id === entry.permission)
    const scoped = entry.projects !== null && entry.projects !== undefined
    return <div className="overrideAdd">
        <div className="overrideAddFields">
            <label className="overrideEffect">
                <span className="fieldCap">Effect</span>
                <select value={entry.effect} aria-label="Allow or deny" onChange={(e) => onChange({ ...entry, effect: e.target.value as Override['effect'] })}>
                    <option value="allow">allow</option>
                    <option value="deny">deny</option>
                </select>
            </label>
            <div className="overrideWhat">
                <span className="fieldCap">Permission</span>
                {/* The one list here that grows with the launcher's routes, so it is searchable
                    for the same reason the role list is. */}
                <SearchPicker
                    options={permissionOptions(catalogue)}
                    value={entry.permission}
                    label="Permission"
                    placeholder="choose a permission…"
                    empty="no permission matches"
                    onPick={(permission) => onChange({ ...entry, permission, projects: null })}
                />
                {info?.help && <em className="accessFieldHint">{info.help}</em>}
            </div>
            <label>
                <span className="fieldCap">Reach</span>
                {info?.scopable
                    ? <select
                        value={scoped ? 'some' : 'all'}
                        aria-label="Reach"
                        onChange={(e) => onChange({ ...entry, projects: e.target.value === 'all' ? null : [] })}
                    >
                        <option value="all">all projects</option>
                        <option value="some">chosen projects…</option>
                    </select>
                    : <select value="all" aria-label="Reach" disabled><option value="all">console-wide</option></select>}
                {!info?.scopable && <em className="accessFieldHint">this permission names no project</em>}
            </label>
            <label className="overrideWhen">
                <span className="fieldCap">Expires</span>
                <input type="datetime-local" aria-label="Expires" value={toLocalInput(entry.expires_at)} onChange={(e) => onChange({ ...entry, expires_at: fromLocalInput(e.target.value) })} />
                <em className="accessFieldHint">leave empty to keep it until removed</em>
            </label>
            <label>
                <span className="fieldCap">Note</span>
                <input type="text" placeholder="why — a ticket, a reason" aria-label="Note" value={entry.note ?? ''} onChange={(e) => onChange({ ...entry, note: e.target.value })} />
            </label>
        </div>
        {info?.scopable && scoped && <div className="overrideAddScope">
            <span>Only in:</span>
            {projects.length === 0 && <em className="accessFieldHint">no projects are registered</em>}
            {projects.map((project) => (
                <button
                    key={project}
                    type="button"
                    className="rolePill"
                    aria-pressed={entry.projects?.includes(project)}
                    onClick={() => onChange({
                        ...entry,
                        projects: entry.projects?.includes(project)
                            ? entry.projects.filter((name) => name !== project)
                            : [...(entry.projects ?? []), project].sort(),
                    })}
                >{project}</button>
            ))}
            {!entry.projects?.length && projects.length > 0 && <em className="accessFieldError">pick at least one project, or choose all</em>}
        </div>}
        <div className="overrideAddActions">
            <button className="is-primary" disabled={!entry.permission || (scoped && !entry.projects?.length)} onClick={onAdd}>Add</button>
            <button onClick={onCancel}>Cancel</button>
        </div>
    </div>
}

function ResetPassword({ subject, onDone, onError }: { subject: string; onDone: () => void; onError: (e: string) => void }) {
    const [open, setOpen] = useState(false)
    const [password, setPassword] = useState('')
    const [busy, setBusy] = useState(false)
    if (!open) return <button onClick={() => setOpen(true)}>Reset password</button>
    const apply = async () => {
        setBusy(true)
        try {
            await send('/ragbits/api/users/password', { method: 'PUT', body: JSON.stringify({ subject, password, must_change_password: true }) })
            setOpen(false); setPassword(''); onDone()
        } catch (e) { onError(String(e)) } finally { setBusy(false) }
    }
    return <span className="resetInline">
        <input type="password" autoFocus placeholder={`min ${MIN_PASSWORD_LENGTH} chars`} value={password} onChange={(e) => setPassword(e.target.value)} aria-label={`New password for ${subject}`} />
        <button className="is-primary" disabled={busy || password.length < MIN_PASSWORD_LENGTH} onClick={apply}>{busy ? 'Setting…' : 'Set'}</button>
        <button disabled={busy} onClick={() => { setOpen(false); setPassword('') }}>Cancel</button>
    </span>
}

function CreateUser({ projects, roles, catalogue, signInProviders, onCreated, onCancel, onError }: { projects: string[]; roles: Role[]; catalogue: Catalogue; signInProviders: SignInProvider[]; onCreated: (outcomes: GrantOutcome[], subject: string) => void; onCancel: () => void; onError: (e: string) => void }) {
    // Defaulted to the least-privileged role that exists rather than a hard-coded `viewer`, which
    // an operator may have deleted.
    const fallback = roles.find((role) => role.id === 'viewer')?.id ?? roles[0]?.id ?? ''
    const [draft, setDraft] = useState<NewUserDraft>(() => emptyUserDraft(fallback))
    const [reading, setReading] = useState<Record<string, boolean>>({})
    const [busy, setBusy] = useState(false)
    const errors = validateNewUser(draft)
    const chosenRole = roles.find((role) => role.id === draft.role)
    const set = (change: Partial<NewUserDraft>) => setDraft((d) => ({ ...d, ...change }))
    const setGrant = (project: string, change: Partial<GrantDraft>) => setDraft((d) => {
        const current: GrantDraft = d.grants[project] ?? { enabled: false, provider: '', roles: [] }
        return { ...d, grants: { ...d.grants, [project]: { ...current, ...change } } }
    })
    const toggleProject = async (project: string, enabled: boolean) => {
        setGrant(project, { enabled })
        if (!enabled || draft.directories[project]) return
        setReading((r) => ({ ...r, [project]: true }))
        const directory = await projectDirectory(project)
        setReading((r) => ({ ...r, [project]: false }))
        setDraft((d) => {
            const redirects = directory.providers.filter((name) => name !== PASSWORD_PROVIDER)
            const current: GrantDraft = d.grants[project] ?? { enabled: true, provider: '', roles: [] }
            return {
                ...d,
                directories: { ...d.directories, [project]: directory },
                grants: {
                    ...d.grants,
                    // One redirect provider is not a choice, so it is not asked as one. Roles start
                    // empty: a role is access, and the console should not tick one for somebody.
                    [project]: { ...current, provider: redirects.length === 1 ? redirects[0] : current.provider },
                },
            }
        })
    }
    const submit = async () => {
        setBusy(true)
        try {
            const created = await send<{ account: ConsoleAccount; projects: GrantOutcome[] }>(
                '/ragbits/api/users', { method: 'POST', body: JSON.stringify(createUserBody(draft)) })
            onCreated(created.projects ?? [], created.account.subject)
            setDraft(emptyUserDraft(fallback))
        } catch (e) { onError(String(e)) } finally { setBusy(false) }
    }
    return (
        <section className="panel">
            <div className="panelHead">
                <div><h2>New console user</h2><p>One form, two identities: the console user here, and — optionally — a project grant under the same address, claimed when that person first signs in to the project.</p></div>
                <button onClick={onCancel}>Close</button>
            </div>
            <div className="accessCreate">
                <div className="formStep"><span className="formStepNo">1</span><div>
                    <h4>Who they are</h4>
                    <p>The subject is how they sign in and how the launcher names them everywhere. Use their email address if they will ever be given an account inside a project.</p>
                </div></div>
                {/* Hints and errors sit OUTSIDE each <label>: nested, they become part of the
                    field's accessible name, so a field would stop being addressable by its own
                    label the moment it went invalid. */}
                <div className="accessCreateFields">
                    <div className="accessField">
                        <label><span>SUBJECT (EMAIL)</span>
                            <input type="text" value={draft.subject} onChange={(e) => set({ subject: e.target.value })} aria-invalid={!!draft.subject && !!errors.subject} placeholder="ada@example.com" />
                        </label>
                        {draft.subject && errors.subject
                            ? <em className="accessFieldError">{errors.subject}</em>
                            : <em className="accessFieldHint">Their login, and how the launcher names them everywhere.</em>}
                    </div>
                    <div className="accessField">
                        <label><span>DISPLAY NAME</span>
                            <input type="text" value={draft.displayName} onChange={(e) => set({ displayName: e.target.value })} placeholder="Ada Lovelace" />
                        </label>
                        <em className="accessFieldHint">Shown in place of the subject. Defaults to the subject.</em>
                    </div>
                    <div className="accessField">
                        <label><span>CONSOLE PASSWORD</span>
                            <input type="password" autoComplete="new-password" value={draft.password} onChange={(e) => set({ password: e.target.value })} aria-invalid={!!errors.password} placeholder={`optional · min ${MIN_PASSWORD_LENGTH} characters`} />
                        </label>
                        {errors.password
                            ? <em className="accessFieldError">{errors.password}</em>
                            : <em className="accessFieldHint">{signInProviders.length
                                ? `Leave empty if they sign in through ${signInProviders.map((p) => p.display_name).join(' or ')}. They must change it at first sign-in.`
                                : 'They must change it at first sign-in.'}</em>}
                    </div>
                </div>
                {signInProviders.length > 0 && (
                    <p className="accessCreateNote">One account, every sign-in method (ADR 0069): the password above <b>or</b> any of {signInProviders.map((p) => p.display_name).join(', ')} — whichever verifies their address lands on this same account.</p>
                )}

                <div className="formStep"><span className="formStepNo">2</span><div>
                    <h4>What they may do in this console</h4>
                    <p>A role is a set of permissions, built on the Roles page. Exceptions for one person are added afterwards, from their row in the table.</p>
                </div></div>
                {/* A picker, not a radio per role: there is no bound on how many an operator
                    builds, and a column of thirty radio buttons is not a choice anybody can make. */}
                <fieldset className="accessCreateRoles"><legend>ROLE</legend>
                    {!roles.length
                        ? <em className="accessFieldError">no roles exist — build one on the Roles page first</em>
                        : <div className="roleChoice">
                            <SearchPicker
                                options={roleOptions(roles)}
                                value={draft.role}
                                label="Console role for the new user"
                                placeholder="choose a role…"
                                empty="no role matches"
                                onPick={(role) => set({ role })}
                            />
                            {chosenRole && <RoleSummary role={chosenRole} catalogue={catalogue} />}
                        </div>}
                </fieldset>

                <div className="formStep"><span className="formStepNo">3</span><div>
                    <h4>Accounts inside projects <small className="accessUnknown">optional</small></h4>
                    <p>Without this, the account opens this console and nothing else. With it, they also get an account <b>inside</b> each project you tick — which is where they go on to create that project&apos;s own users.</p>
                </div></div>
                {/* The marker. Off, this account is for this console alone; on, the same person
                    also gets an account inside each ticked project. Stated in full above, because
                    the two-plane model is the thing operators get wrong. */}
                <label className="accessCreateToggle">
                    <input
                        type="checkbox"
                        checked={draft.intoProjects}
                        onChange={(e) => set({ intoProjects: e.target.checked })}
                    />
                    Also give them an account inside projects
                </label>

                {draft.intoProjects && (!projects.length
                    ? <em className="accessFieldHint">No projects are registered.</em>
                    : <div className="grantList">
                        {needsProjectPassword(draft) && (
                            <div className="accessField grantPassword">
                                <label><span>INITIAL PROJECT PASSWORD</span>
                                    <input
                                        type="password"
                                        autoComplete="new-password"
                                        value={draft.projectPassword}
                                        aria-invalid={!!errors.projectPassword}
                                        placeholder={`min ${MIN_PASSWORD_LENGTH} characters`}
                                        onChange={(e) => set({ projectPassword: e.target.value })}
                                    />
                                </label>
                                {errors.projectPassword
                                    ? <em className="accessFieldError">{errors.projectPassword}</em>
                                    // Said on the form rather than only in a record: one opening
                                    // password across several projects is one leak reaching all
                                    // of them, and the forced change at each project's first
                                    // sign-in is what bounds it.
                                    : <em className="accessFieldHint">One opening password for every password project below. Each project stores its own copy and makes them replace it the first time they sign in there.</em>}
                            </div>
                        )}

                        {projects.map((project) => {
                            const grant = draft.grants[project]
                            const directory = draft.directories[project]
                            const shape = shapeOf(draft, project)
                            const redirects = (directory?.providers ?? []).filter((name) => name !== PASSWORD_PROVIDER)
                            return <div className={`grantRow${grant?.enabled ? ' isOn' : ''}`} key={project}>
                                <label className="grantPick">
                                    <input type="checkbox" checked={!!grant?.enabled} onChange={(e) => toggleProject(project, e.target.checked)} />
                                    <b>{project}</b>
                                    {grant?.enabled && (reading[project]
                                        ? <span className="accessState">reading…</span>
                                        : shape === 'password' ? <span className="accessState active">account · signs in with a password</span>
                                        : shape === 'redirect' ? <span className="accessState pending">invited · claimed at first sign-in</span>
                                        : <span className="accessState disabled">no sign-in provider</span>)}
                                </label>
                                {grant?.enabled && directory && !reading[project] && (
                                    shape === 'none'
                                        ? <div className="grantDetail"><em className="accessFieldError">This project serves no sign-in, so there is nothing an account here could be reached by. Untick it.</em></div>
                                        : <div className="grantDetail">
                                            {shape === 'redirect' && redirects.length > 1 && (
                                                <div>
                                                    <span className="fieldCap">Sign-in provider</span>
                                                    <SearchPicker
                                                        options={redirects.map((name) => ({ id: name, label: name }))}
                                                        value={grant.provider}
                                                        label={`Sign-in provider for ${project}`}
                                                        placeholder="provider…"
                                                        onPick={(provider) => setGrant(project, { provider })}
                                                    />
                                                    {!grant.provider && <em className="accessFieldError">pick a provider, or untick</em>}
                                                </div>
                                            )}
                                            {/* Ticked from what the project declares, not typed:
                                                a misspelled role was relayed and refused per
                                                project, after the create had already reported
                                                success. */}
                                            <fieldset className="grantRoles">
                                                <legend className="fieldCap">Roles in {project}</legend>
                                                <div className="chips">
                                                    {directory.roles.map((role) => (
                                                        <label key={role} className="checkChip">
                                                            <input
                                                                type="checkbox"
                                                                checked={grant.roles.includes(role)}
                                                                onChange={() => setGrant(project, {
                                                                    roles: grant.roles.includes(role)
                                                                        ? grant.roles.filter((held) => held !== role)
                                                                        : [...grant.roles, role].sort(),
                                                                })}
                                                            />{role}
                                                        </label>
                                                    ))}
                                                </div>
                                                <em className="accessFieldHint">What they may do inside {project}, as that project defines it. None ticked means an account with no role yet.</em>
                                            </fieldset>
                                        </div>
                                )}
                            </div>
                        })}
                    </div>)}

                <div className="accessCreateActions">
                    <button disabled={busy} onClick={onCancel}>Cancel</button>
                    <button disabled={busy || !draft.subject || !draft.role || Object.keys(errors).length > 0 || hasProviderlessGrant(draft)} className="is-primary" onClick={submit}>{busy ? 'Creating…' : 'Create user'}</button>
                </div>
            </div>
        </section>
    )
}

/** How many of a role's grants the summary names before it counts the rest. */
const SUMMARY_GRANTS = 5

/** What the chosen role means, beside the picker: its purpose and the first few things it grants. */
function RoleSummary({ role, catalogue }: { role: Role; catalogue: Catalogue }) {
    const rest = role.grants.length - SUMMARY_GRANTS
    const label = (id: string) => catalogue.permissions.find((entry) => entry.id === id)?.label ?? id
    return <div className="roleSummary">
        <b>{role.display_name}</b>
        {role.description || (role.grants.length ? null : 'This role grants nothing — they can open the console and see nothing in it.')}
        {role.grants.length > 0 && <div className="chips">
            {role.grants.slice(0, SUMMARY_GRANTS).map((grant) => <span key={grant.permission} className="accessState">{label(grant.permission)}</span>)}
            {rest > 0 && <span className="accessState more">+{rest} more</span>}
        </div>}
    </div>
}
