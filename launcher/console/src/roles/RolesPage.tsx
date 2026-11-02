/**
 * Roles: the console's role configurator (ADR 0067).
 *
 * An operator names a role and ticks the permissions it grants, narrowing any scopable one to
 * chosen projects. The tick-boxes are rendered from `GET /api/permissions` — the launcher's
 * own catalogue — rather than from a list kept here, so the form can never offer a permission no
 * route checks, and a permission added in Rust appears without a second edit in TypeScript.
 *
 * One warning is worth the space it takes: a role edit that would leave nobody able to manage the
 * console's users and roles is refused by the launcher with a 409. The form says so before the
 * save, because "refused" arriving after a click on a form you have been filling in for a minute
 * is a bad way to learn a rule.
 */
import { type ReactNode, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { SearchPicker } from '../console/SearchPicker'
import {
    byGroup,
    canGovern,
    type Catalogue,
    type PermissionInfo,
    type Role,
    type RolesListing,
} from '../permissions'
import {
    describeGrant,
    draftFromRole,
    draftGrants,
    emptyRoleDraft,
    roleBody,
    type RoleDraft,
    setPermission,
    setReach,
    toggleProject,
    validateRoleDraft,
    withRole,
} from './rolesState'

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

export function RolesPage({ projects, mayEdit, children }: { projects: string[]; mayEdit: boolean; children?: ReactNode }) {
    const [listing, setListing] = useState<RolesListing | null>(null)
    const [catalogue, setCatalogue] = useState<Catalogue | null>(null)
    const [error, setError] = useState('')
    const [notice, setNotice] = useState('')
    /** The role being edited, or '' for none, or the sentinel for the create form. */
    const [editing, setEditing] = useState<string>('')
    /** The role whose delete is being confirmed, or '' for none. */
    const [deleting, setDeleting] = useState<string>('')
    const [query, setQuery] = useState('')
    /** The form's own node, so opening it can bring it into view — it lives below the table, and
     *  on a launcher with a few roles that is below the fold, which made Edit look like it did
     *  nothing at all. */
    const form = useRef<HTMLElement>(null)
    useEffect(() => {
        // Optional-called: jsdom has no `scrollIntoView`, and bringing the form into view is a
        // courtesy — a environment without it should render the page, not throw on open.
        if (editing) form.current?.scrollIntoView?.({ behavior: 'smooth', block: 'start' })
    }, [editing])

    const load = useCallback(async () => {
        try {
            const [roles, permissions] = await Promise.all([
                send<RolesListing>('/api/roles', { method: 'GET' }),
                send<Catalogue>('/api/permissions', { method: 'GET' }),
            ])
            setListing(roles)
            setCatalogue(permissions)
            setError('')
        } catch (e) { setError(String(e)) }
    }, [])
    useEffect(() => { load() }, [load])

    /**
     * Delete a role, first moving anyone who holds it onto `moveTo`.
     *
     * The launcher refuses to delete a role somebody holds, and rightly — deleting it out from
     * under them strips access from people the operator was not thinking about. But refusing and
     * stopping there left the console with no way to remove a role at all once it had been
     * assigned once, which is most of them. Moving the holders is the way through, and it is the
     * console's job to offer it rather than the operator's to do by hand, one user at a time, on
     * another page.
     *
     * The moves are sequential and each is a write of its own: a failure part-way leaves the
     * people already moved moved, and says so, rather than pretending the group was atomic.
     */
    const remove = async (role: Role, moveTo: string) => {
        const holders = listing?.in_use[role.id] ?? 0
        try {
            if (holders > 0) {
                const users = await send<{ admins: { subject: string; role: string }[] }>(
                    '/api/users', { method: 'GET' })
                const moving = users.admins.filter((account) => account.role === role.id)
                for (const account of moving) {
                    await send('/api/users', {
                        method: 'PATCH',
                        body: JSON.stringify({ subject: account.subject, role: moveTo }),
                    })
                }
                setNotice(`Moved ${moving.length} user${moving.length === 1 ? '' : 's'} to ${moveTo}.`)
            }
            await send(`/api/roles/${encodeURIComponent(role.id)}`, { method: 'DELETE' })
            setListing((current) => current && {
                ...current,
                roles: current.roles.filter((candidate) => candidate.id !== role.id),
            })
            setDeleting('')
            setNotice(`Deleted the role ${role.id}.`)
            load()
        } catch (e) { setError(String(e)) }
    }

    const needle = query.trim().toLowerCase()
    const shown = (listing?.roles ?? []).filter((role) =>
        !needle ||
        role.id.includes(needle) ||
        role.display_name.toLowerCase().includes(needle) ||
        role.description.toLowerCase().includes(needle) ||
        role.grants.some((grant) => grant.permission.includes(needle)))

    const saved = (role: Role, verb: string) => {
        setListing((current) => current && { ...current, roles: withRole(current.roles, role) })
        setEditing('')
        setNotice(`${verb} the role ${role.id}.`)
        // The in-use counts come from the accounts, which a role write does not touch — but a
        // create adds a row nobody holds yet, and the map has no key for it.
        load()
    }

    return (
        <main className="accessScreen">
            <header><div>
                <p className="eyebrow">Access · Roles &amp; permissions</p>
                <h1>Roles &amp; permissions</h1>
                <p>What a role lets its holders touch. Console roles gate this console, and project roles gate what the application lets its accounts reach. They are separate lists: neither confers the other.</p>
            </div></header>
            {error && <div className="error accessNotice" role="alert">{error}</div>}
            {notice && <div className="panel accessNotice" role="status">{notice}</div>}
            <section className="panel">
                <div className="panelHead">
                    <div><h2>Console roles</h2><p>Changes land on each holder&apos;s next request, not at their session&apos;s expiry.</p></div>
                    <div className="accessTools">
                        <input
                            className="accessSearch"
                            type="search"
                            placeholder="Search roles…"
                            aria-label="Search roles"
                            value={query}
                            onChange={(event) => setQuery(event.target.value)}
                        />
                        {mayEdit && <button aria-expanded={editing === NEW} onClick={() => setEditing(editing === NEW ? '' : NEW)}>{editing === NEW ? 'Cancel' : 'Build a role'}</button>}
                        <button onClick={load}>Refresh</button>
                    </div>
                </div>
                {/* Cards, not a table. A role's permissions are an unbounded list of chips, and in
                    a row they forced `.accessTable`'s horizontal scroll until the actions column
                    sat off the right edge — the buttons were there the whole time, just scrolled
                    out of reach. A card wraps instead of widening. */}
                {!listing || !catalogue ? <div className="empty">Loading…</div>
                    : !shown.length ? <div className="empty"><b>{query ? 'No role matches' : 'No roles yet'}</b>{query ? 'Try a different search.' : 'Build the first one above.'}</div>
                    : <div className="roleCards">
                        {shown.map((role) => {
                            const holders = listing.in_use[role.id] ?? 0
                            const governs = canGovern(role.grants, catalogue.governing)
                            return <article className={`roleCard${editing === role.id ? ' isOpen' : ''}`} key={role.id}>
                                <div className="roleCardTop">
                                    <div className="avatar">{(role.display_name || role.id).slice(0, 2).toUpperCase()}</div>
                                    <div>
                                        <h3>{role.display_name}</h3>
                                        <p>{role.id}</p>
                                    </div>
                                    <div className="roleCardTags">
                                        {role.built_in && <span className="accessState">built in</span>}
                                        {governs && <span className="accessState active" title="Holders of this role can manage console users and roles">governs</span>}
                                    </div>
                                </div>
                                {role.description && <p className="roleCardWhy">{role.description}</p>}
                                {/* Capped, with the rest a click away: the `admin` role carries
                                    thirteen grants, and an uncapped chip wall made every card in
                                    its row as tall as the tallest one. */}
                                <RoleGrants role={role} catalogue={catalogue} />
                                <div className="roleCardFoot">
                                    <span className="roleCardHolders">
                                        <b>{holders}</b> {holders === 1 ? 'user holds it' : 'users hold it'}
                                    </span>
                                    <span className="roleCardActions">
                                        <button disabled={!mayEdit} aria-expanded={editing === role.id} onClick={() => setEditing(editing === role.id ? '' : role.id)}>Edit</button>
                                        <button disabled={!mayEdit} aria-expanded={deleting === role.id} className="is-danger" onClick={() => setDeleting(deleting === role.id ? '' : role.id)}>Delete</button>
                                    </span>
                                </div>
                                {deleting === role.id && <ConfirmDelete
                                    role={role}
                                    holders={holders}
                                    others={listing.roles.filter((candidate) => candidate.id !== role.id)}
                                    onCancel={() => setDeleting('')}
                                    onConfirm={(moveTo) => remove(role, moveTo)}
                                />}
                            </article>
                        })}
                    </div>}
            </section>

            {listing && catalogue && mayEdit && (
                editing && editing !== NEW
                    ? <RoleForm
                        key={editing}
                        heading={`Edit ${editing}`}
                        panel={form}
                        draft={draftFromRole(listing.roles.find((role) => role.id === editing)!)}
                        lockId
                        catalogue={catalogue}
                        projects={projects}
                        taken={listing.roles.map((role) => role.id).filter((id) => id !== editing)}
                        onCancel={() => setEditing('')}
                        onError={setError}
                        submit={(body) => send<Role>(`/api/roles/${encodeURIComponent(editing)}`, { method: 'PATCH', body: JSON.stringify(body) })}
                        onSaved={(role) => saved(role, 'Saved')}
                    />
                    : editing === NEW
                        ? <RoleForm
                            key="new"
                            heading="New role"
                            panel={form}
                            draft={emptyRoleDraft()}
                            catalogue={catalogue}
                            projects={projects}
                            taken={listing.roles.map((role) => role.id)}
                            onCancel={() => setEditing('')}
                            onError={setError}
                            submit={(body) => send<Role>('/api/roles', { method: 'POST', body: JSON.stringify(body) })}
                            onSaved={(role) => saved(role, 'Created')}
                        />
                        : null
            )}
            {children}
        </main>
    )
}

/** How many of a role's grants a card shows before it offers the rest. */
const GRANTS_SHOWN = 6

function RoleGrants({ role, catalogue }: { role: Role; catalogue: Catalogue }) {
    const [all, setAll] = useState(false)
    if (!role.grants.length) {
        return <div className="roleCardGrants"><span className="accessUnknown">grants nothing</span></div>
    }
    const hidden = role.grants.length - GRANTS_SHOWN
    const shown = all ? role.grants : role.grants.slice(0, GRANTS_SHOWN)
    return <div className="roleCardGrants">
        {shown.map((grant) => {
            const info = catalogue.permissions.find((entry) => entry.id === grant.permission)
            return <span key={grant.permission} className="accessState" title={info?.help}>
                {describeGrant(grant, info)}
            </span>
        })}
        {hidden > 0 && (
            <button className="roleCardMore" aria-expanded={all} onClick={() => setAll(!all)}>
                {all ? 'show fewer' : `+${hidden} more`}
            </button>
        )}
    </div>
}

/**
 * Confirm a role delete, and — when somebody holds it — move them somewhere first.
 *
 * `window.confirm` was fine when deleting could only ever mean deleting. It cannot ask the one
 * question this needs to ask, which is *where do these people go*, so the confirmation is a row of
 * its own under the role it is about.
 */
function ConfirmDelete({ role, holders, others, onConfirm, onCancel }: {
    role: Role
    holders: number
    others: Role[]
    onConfirm: (moveTo: string) => void
    onCancel: () => void
}) {
    const [moveTo, setMoveTo] = useState('')
    const [busy, setBusy] = useState(false)
    const blocked = holders > 0 && !moveTo
    const stranded = holders > 0 && others.length === 0
    return <div className="confirmDelete">
        <b>Delete {role.display_name}?</b>
        {holders === 0
            ? <span>Nobody holds it.</span>
            : stranded
                ? <em className="accessFieldError">{holders} user{holders === 1 ? '' : 's'} hold this and it is the only role there is — build another one first.</em>
                : <>
                    <span>{holders} user{holders === 1 ? '' : 's'} hold it. Move {holders === 1 ? 'them' : 'them all'} to:</span>
                    <SearchPicker
                        options={others.map((candidate) => ({ id: candidate.id, label: candidate.display_name, hint: candidate.id, title: candidate.description }))}
                        value={moveTo}
                        label={`Move holders of ${role.id} to`}
                        placeholder="choose a role…"
                        empty="no role matches"
                        onPick={setMoveTo}
                    />
                </>}
        <button
            disabled={busy || blocked || stranded}
            className="is-danger"
            onClick={async () => { setBusy(true); try { await onConfirm(moveTo) } finally { setBusy(false) } }}
        >{busy ? 'Working…' : holders === 0 ? 'Delete' : 'Move and delete'}</button>
        <button disabled={busy} onClick={onCancel}>Cancel</button>
    </div>
}

/** The sentinel `editing` holds while the create form is open — never a legal role id, which must
 *  start with a lower-case letter. */
const NEW = '+'

function RoleForm({
    heading, draft: initial, lockId, catalogue, projects, taken, submit, onSaved, onCancel, onError, panel,
}: {
    heading: string
    draft: RoleDraft
    lockId?: boolean
    /** Held by the page, which scrolls this into view when it opens. */
    panel?: React.Ref<HTMLElement>
    catalogue: Catalogue
    projects: string[]
    taken: string[]
    submit: (body: Record<string, unknown>) => Promise<Role>
    onSaved: (role: Role) => void
    onCancel: () => void
    onError: (message: string) => void
}) {
    const [draft, setDraft] = useState<RoleDraft>(initial)
    const [busy, setBusy] = useState(false)
    const errors = validateRoleDraft(draft, catalogue.permissions, taken)
    const groups = useMemo(() => byGroup(catalogue.permissions), [catalogue.permissions])
    // The launcher refuses a save that would leave nobody able to govern; it cannot be predicted
    // from this form alone (it depends on every other user and role), so the form warns rather than
    // blocks, and the refusal remains the launcher's to make.
    const governs = canGovern(draftGrants(draft), catalogue.governing)

    const apply = async () => {
        setBusy(true)
        try { onSaved(await submit(roleBody(draft))) }
        catch (e) { onError(String(e)) }
        finally { setBusy(false) }
    }
    const ticked = catalogue.permissions.filter((entry) => draft.reach[entry.id]).length

    return (
        <section className="panel" ref={panel}>
            <div className="panelHead"><div><h2>{heading}</h2><p>A role grants what you tick and nothing else. Changes reach every holder on their next request.</p></div><button onClick={onCancel}>Close</button></div>
            <div className="accessCreate">
                <div className="formStep"><span className="formStepNo">1</span><div>
                    <h4>Name it</h4>
                    <p>The id is what the launcher stores and what a user&apos;s row shows; it cannot change later. The name and description are for the people picking it.</p>
                </div></div>
                {/* Hints and errors sit OUTSIDE each <label>: nested, they become part of the
                    field's accessible name, so a field would stop being addressable by its own
                    label the moment it went invalid. */}
                <div className="accessCreateFields roleFields">
                    <div className="accessField">
                        <label><span>ID</span>
                            <input
                                type="text"
                                value={draft.id}
                                disabled={lockId}
                                aria-invalid={!!draft.id && !!errors.id}
                                placeholder="log-reader"
                                onChange={(e) => setDraft((d) => ({ ...d, id: e.target.value }))}
                            />
                        </label>
                        {draft.id && errors.id
                            ? <em className="accessFieldError">{errors.id}</em>
                            : <em className="accessFieldHint">lower-case letters, digits and dashes; it cannot change later</em>}
                    </div>
                    <div className="accessField">
                        <label><span>NAME</span>
                            <input
                                type="text"
                                value={draft.displayName}
                                placeholder="Log reader"
                                onChange={(e) => setDraft((d) => ({ ...d, displayName: e.target.value }))}
                            />
                        </label>
                        {errors.displayName
                            ? <em className="accessFieldError">{errors.displayName}</em>
                            : <em className="accessFieldHint">defaults to the id</em>}
                    </div>
                    <div className="accessField">
                        <label><span>DESCRIPTION</span>
                            <input
                                type="text"
                                value={draft.description}
                                placeholder="Support engineers who read logs and analytics for the projects they own"
                                onChange={(e) => setDraft((d) => ({ ...d, description: e.target.value }))}
                            />
                        </label>
                        <em className="accessFieldHint">who this role is for — shown wherever the role is offered</em>
                    </div>
                </div>

                <div className="formStep"><span className="formStepNo">2</span><div>
                    <h4>Tick what it grants</h4>
                    <p>Anything left unticked is refused. A permission marked <b>per project</b> can be narrowed to chosen projects; the rest apply console-wide.</p>
                </div></div>
                <div className="permHead">
                    {errors.grants
                        ? <em className="accessFieldError">{errors.grants}</em>
                        : !governs
                            ? <p className="accessCreateNote">This role cannot manage console users or roles. That is fine for most roles — but the launcher refuses any save that would leave <b>nobody</b> holding both.</p>
                            : <p className="accessCreateNote">This role <b>governs</b>: its holders can manage console users and roles.</p>}
                    <span className="permCount">{ticked} of {catalogue.permissions.length} ticked</span>
                </div>
                {/* One row per permission, not a wrapping flex of labels: a ticked scopable one
                    grows a reach control underneath it, and in a wrap the control landed beside
                    whichever label happened to follow. */}
                <div className="permGroups">
                    {groups.map(([group, entries]) => {
                        const on = entries.filter((entry) => draft.reach[entry.id]).length
                        return <fieldset className="permGroup" key={group}>
                            <legend>{group}<span>{on ? `${on} of ${entries.length}` : 'none'}</span></legend>
                            {entries.map((entry) => (
                                <PermissionRow
                                    key={entry.id}
                                    entry={entry}
                                    draft={draft}
                                    projects={projects}
                                    setDraft={setDraft}
                                />
                            ))}
                        </fieldset>
                    })}
                </div>

                <div className="accessCreateActions">
                    <button disabled={busy} onClick={onCancel}>Cancel</button>
                    <button className="is-primary" disabled={busy || Object.keys(errors).length > 0} onClick={apply}>{busy ? 'Saving…' : 'Save role'}</button>
                </div>
            </div>
        </section>
    )
}

function PermissionRow({
    entry, draft, projects, setDraft,
}: {
    entry: PermissionInfo
    draft: RoleDraft
    projects: string[]
    setDraft: (update: (draft: RoleDraft) => RoleDraft) => void
}) {
    const reach = draft.reach[entry.id]
    return (
        <div className={`permRow${reach ? ' isOn' : ''}`}>
            <label className="checkRow">
                <input
                    type="checkbox"
                    checked={!!reach}
                    onChange={(e) => setDraft((d) => setPermission(d, entry.id, e.target.checked))}
                />
                <b>{entry.label}{entry.scopable && <span className="tag">per project</span>}</b>
                <small>{entry.help}</small>
            </label>
            {reach && entry.scopable && (
                <div className="permReach">
                    <span>Reach</span>
                    <select
                        value={reach.all ? 'all' : 'some'}
                        aria-label={`Reach of ${entry.label}`}
                        onChange={(e) => setDraft((d) => setReach(d, entry.id, { all: e.target.value === 'all' }))}
                    >
                        <option value="all">all projects</option>
                        <option value="some">chosen projects…</option>
                    </select>
                    {!reach.all && (
                        projects.length === 0
                            ? <em className="accessFieldHint">no projects are registered</em>
                            : projects.map((project) => (
                                <button
                                    key={project}
                                    type="button"
                                    className="rolePill"
                                    aria-pressed={reach.projects.includes(project)}
                                    onClick={() => setDraft((d) => toggleProject(d, entry.id, project))}
                                >{project}</button>
                            ))
                    )}
                    {!reach.all && reach.projects.length === 0 && projects.length > 0 && (
                        <em className="accessFieldError">pick at least one project, or choose all</em>
                    )}
                </div>
            )}
        </div>
    )
}
