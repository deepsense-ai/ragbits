/**
 * The console half of one person: their exceptions, a password reset, and the form that adds someone
 * (ADR 0067, ADR 0222). `../access/AccountsPage` is the page these sit on.
 *
 * Exceptions are what make "just for this week" a thing the launcher enforces rather than a thing
 * somebody has to remember to undo: permissions granted to or taken from one person on top of their
 * role, each optionally narrowed to projects and optionally expiring.
 *
 * The create form writes the account and, for each ticked project, relays a pending grant (ADR 0048)
 * under the same address. Grant outcomes are reported per project, because the fan-out is a
 * multi-write with no transaction across it and pretending otherwise would lie.
 */
import { useEffect, useState } from 'react'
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
    toLocalInput,
} from '../permissions'
import {
    type ConsoleAccount,
    type GrantDraft,
    type GrantOutcome,
    type NewUserDraft,
    MIN_PASSWORD_LENGTH,
    type SignInProvider,
    createUserBody,
    emptyUserDraft,
    needsProjectPassword,
    PASSWORD_PROVIDER,
    type ProjectDirectory,
    shapeOf,
    hasProviderlessGrant,
    validateNewUser,
} from './usersState'

/** Roles as the picker takes them — the id is the dim second line, so two roles named alike are
 *  still tellable apart. */
/** The picker's way of saying a person holds no console role: an empty role id. */
export const NO_CONSOLE_ROLE = { id: '', label: 'No console access', hint: 'application only' }

export const roleOptions = (roles: Role[]) =>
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
            `/api/agents/${encodeURIComponent(project)}/users`, { method: 'GET' })
        return {
            providers: listing.directory?.providers ?? [],
            roles: rolesOrDefault(listing.directory?.roles),
        }
    } catch {
        return { providers: [], roles: rolesOrDefault(undefined) }
    }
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
export function OverridesEditor({ subject, role, overrides, catalogue, projects, onSave }: {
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

export function ResetPassword({ subject, onDone, onError }: { subject: string; onDone: () => void; onError: (e: string) => void }) {
    const [open, setOpen] = useState(false)
    const [password, setPassword] = useState('')
    const [busy, setBusy] = useState(false)
    if (!open) return <button onClick={() => setOpen(true)}>Reset password</button>
    const apply = async () => {
        setBusy(true)
        try {
            await send('/api/users/password', { method: 'PUT', body: JSON.stringify({ subject, password, must_change_password: true }) })
            setOpen(false); setPassword(''); onDone()
        } catch (e) { onError(String(e)) } finally { setBusy(false) }
    }
    return <span className="resetInline">
        <input type="password" autoFocus placeholder={`min ${MIN_PASSWORD_LENGTH} chars`} value={password} onChange={(e) => setPassword(e.target.value)} aria-label={`New password for ${subject}`} />
        <button className="is-primary" disabled={busy || password.length < MIN_PASSWORD_LENGTH} onClick={apply}>{busy ? 'Setting…' : 'Set'}</button>
        <button disabled={busy} onClick={() => { setOpen(false); setPassword('') }}>Cancel</button>
    </span>
}

export function CreateUser({ projects, roles, catalogue, signInProviders, onCreated, onCancel, onError }: { projects: string[]; roles: Role[]; catalogue: Catalogue; signInProviders: SignInProvider[]; onCreated: (outcomes: GrantOutcome[], subject: string) => void; onCancel: () => void; onError: (e: string) => void }) {
    // No console role by default: signing in is not holding anything, and a console role is a
    // decision the operator makes rather than one this form makes for them.
    const fallback = ''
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
                '/api/users', { method: 'POST', body: JSON.stringify(createUserBody(draft)) })
            onCreated(created.projects ?? [], created.account.subject)
            setDraft(emptyUserDraft(fallback))
        } catch (e) { onError(String(e)) } finally { setBusy(false) }
    }
    return (
        <section className="panel">
            <div className="panelHead">
                <div><h2>New user</h2><p>One person, one account: their console role here and their access inside projects, under one address. It is claimed the first time they sign in.</p></div>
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
                            : <em className="accessFieldHint">Their login, and how Ragbits names them everywhere.</em>}
                    </div>
                    <div className="accessField">
                        <label><span>DISPLAY NAME</span>
                            <input type="text" value={draft.displayName} onChange={(e) => set({ displayName: e.target.value })} placeholder="Ada Lovelace" />
                        </label>
                        <em className="accessFieldHint">Shown in place of the subject. Defaults to the subject.</em>
                    </div>
                    <div className="accessField">
                        <label><span>PASSWORD</span>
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
                    <p>A role is a set of permissions, built under Roles &amp; permissions. Leave it at no console access for someone who only uses the application. Exceptions for one person are added afterwards, from their row.</p>
                </div></div>
                {/* A picker, not a radio per role: there is no bound on how many an operator
                    builds, and a column of thirty radio buttons is not a choice anybody can make. */}
                <fieldset className="accessCreateRoles"><legend>ROLE</legend>
                    {<div className="roleChoice">
                            <SearchPicker
                                options={[NO_CONSOLE_ROLE, ...roleOptions(roles)]}
                                value={draft.role}
                                label="Console role for the new user"
                                placeholder="No console access"
                                empty="no role matches"
                                onPick={(role) => set({ role })}
                            />
                            {chosenRole && <RoleSummary role={chosenRole} catalogue={catalogue} />}
                        </div>}
                </fieldset>

                <div className="formStep"><span className="formStepNo">3</span><div>
                    <h4>Access inside projects <small className="accessUnknown">optional</small></h4>
                    <p>Tick a project to give them roles in it ahead of their first sign-in. Without this they hold nothing there until someone grants it.</p>
                </div></div>
                <label className="accessCreateToggle">
                    <input
                        type="checkbox"
                        checked={draft.intoProjects}
                        onChange={(e) => set({ intoProjects: e.target.checked })}
                    />
                    Also give them access inside projects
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
                    <button disabled={busy || !draft.subject || Object.keys(errors).length > 0 || hasProviderlessGrant(draft)} className="is-primary" onClick={submit}>{busy ? 'Creating…' : 'Create user'}</button>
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
