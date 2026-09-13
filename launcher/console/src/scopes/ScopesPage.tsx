/**
 * One project's scopes and permissions: the catalog its application declared, what each project
 * role confers, and which users hold a scope directly (ADR 0107).
 *
 * Moved here from the chat widget's header (the `permissions` plugin's panel). The page owns
 * wiring and state only. What a scope *means* is the application's; what the rule is (roles ∪
 * grants − denies, within the catalog; a deny wins) is the project's, and the page repeats it in
 * one line rather than re-deriving anything. Every write re-reads the list it changed, so what is
 * shown is what applies.
 *
 * The catalog is read-only: a scope is declared in the application's main file, and a console
 * that could add one would be telling operators about a permission no route checks. Reading needs
 * the launcher's `project_scopes.read` for this project; editing a mapping or an assignment needs
 * `project_scopes.manage`. Everything goes through the launcher's signed relay — the project's
 * `/api/permissions` is never called from here.
 */
import { type FormEvent, useCallback, useEffect, useMemo, useState } from 'react'

import { PROJECT_SCOPES_MANAGE, allows, type Permissions } from '../permissions'
import {
    type RoleMapping,
    type RolesListing,
    type Scope,
    type TenantsPayload,
    type UserAssignment,
    assignmentError,
    describeAssignment,
    mappingSource,
    permissionsUrl,
    relayReason,
    resetTitle,
    toggleScope,
} from './scopesState'

async function send<T>(url: string, init?: RequestInit): Promise<T> {
    const response = await fetch(url, { headers: { 'content-type': 'application/json' }, ...init })
    const text = await response.text()
    if (!response.ok) {
        let detail = text.trim()
        try { detail = (JSON.parse(text) as { detail?: string }).detail ?? detail } catch { /* plain-text refusal */ }
        throw new Error(relayReason(response.status, detail))
    }
    return (text ? JSON.parse(text) : undefined) as T
}

const reason = (cause: unknown, fallback: string) =>
    cause instanceof Error && cause.message ? cause.message : fallback

/** A checkbox per catalog scope — the one control every mapping and assignment edits with. */
export function ScopePicker({ label, catalog, selected, disabled = [], readOnly = false, onChange }: {
    label: string
    catalog: Scope[]
    selected: string[]
    /** Scopes that may not be picked here (already in the other list of an assignment). */
    disabled?: string[]
    readOnly?: boolean
    onChange: (next: string[]) => void
}) {
    const chosen = new Set(selected)
    return (
        <fieldset className="permGroup scopePicker">
            <legend>{label}<span>{chosen.size ? `${chosen.size} of ${catalog.length}` : 'none'}</span></legend>
            {catalog.length === 0 && <p className="scopeEmpty">No scopes in the catalog.</p>}
            {catalog.map((scope) => (
                <div className={`permRow${chosen.has(scope.id) ? ' isOn' : ''}`} key={scope.id}>
                    <label className="checkRow">
                        <input
                            type="checkbox"
                            checked={chosen.has(scope.id)}
                            disabled={readOnly || disabled.includes(scope.id)}
                            onChange={(event) => onChange(toggleScope(selected, scope.id, event.target.checked))}
                        />
                        <b><code>{scope.id}</code></b>
                        <small>{scope.description || '—'}</small>
                    </label>
                </div>
            ))}
        </fieldset>
    )
}

/** The catalog, read-only. */
function Catalog({ catalog }: { catalog: Scope[] }) {
    return (
        <section className="panel">
            <div className="panelHead"><div>
                <h2>Scope catalog</h2>
                <p>What this project&apos;s routes and tools gate on. Declared in the application&apos;s code — change it there, and redeploy.</p>
            </div></div>
            {catalog.length === 0
                ? <div className="empty">No scopes are declared.</div>
                : <ul className="scopeList" aria-label="Scope catalog">
                    {catalog.map((scope) => (
                        <li className="scopeRow" key={scope.id}>
                            <div>
                                <code>{scope.id}</code>
                                {scope.description && <p>{scope.description}</p>}
                            </div>
                            <span className="accessState" title={scope.declared ? "Declared by the application's code" : 'Added by an administrator'}>
                                {scope.declared ? 'declared' : 'custom'}
                            </span>
                        </li>
                    ))}
                </ul>}
        </section>
    )
}

/** Every mapping in force, and the form that replaces one. */
function RoleMappings({ project, tenant, catalog, mayEdit }: {
    project: string
    tenant: string | undefined
    catalog: Scope[]
    mayEdit: boolean
}) {
    const [listing, setListing] = useState<RolesListing | null>(null)
    const [role, setRole] = useState('')
    const [scopes, setScopes] = useState<string[]>([])
    const [busy, setBusy] = useState(false)
    const [error, setError] = useState<string | null>(null)

    const reload = useCallback(async () => {
        setListing(await send<RolesListing>(permissionsUrl(project, 'roles', { tenant })))
    }, [project, tenant])

    useEffect(() => {
        reload().catch((cause) => setError(reason(cause, "Couldn't load the role mappings.")))
    }, [reload])

    const edit = (mapping: RoleMapping) => {
        setRole(mapping.role)
        setScopes(mapping.scopes)
        setError(null)
    }

    const run = async (work: () => Promise<unknown>, fallback: string) => {
        if (busy) return
        setBusy(true)
        setError(null)
        try {
            await work()
            await reload()
        } catch (cause) {
            setError(reason(cause, fallback))
        } finally {
            setBusy(false)
        }
    }

    const save = (event: FormEvent) => {
        event.preventDefault()
        const name = role.trim()
        if (!name) return
        void run(
            () => send(permissionsUrl(project, 'roles', { tenant }), { method: 'PUT', body: JSON.stringify({ role: name, scopes }) }),
            "Couldn't save that mapping.",
        )
    }

    return (
        <section className="panel">
            <div className="panelHead"><div>
                <h2>Role mappings</h2>
                <p>What each project role confers. A mapping saved here replaces the declared default for that role; resetting it brings the default back.</p>
            </div></div>
            {error && <p className="error" role="alert">{error}</p>}
            {!listing ? <div className="empty">Loading…</div>
                : listing.roles.length === 0 ? <div className="empty">No role maps to anything yet.</div>
                    : <ul className="scopeList" aria-label="Role mappings">
                        {listing.roles.map((mapping) => (
                            <li className="scopeRow" key={mapping.role}>
                                <div>
                                    <b>{mapping.role}</b>
                                    {mappingSource(mapping) && <span className={`accessState${mapping.stored ? ' active' : ''}`}>{mappingSource(mapping)}</span>}
                                    <p className="mono">{mapping.scopes.length ? mapping.scopes.join(', ') : '(no scopes)'}</p>
                                </div>
                                {mayEdit && <span className="scopeRowActions">
                                    <button type="button" disabled={busy} onClick={() => edit(mapping)}>Edit</button>
                                    {mapping.stored && (
                                        <button
                                            type="button"
                                            disabled={busy}
                                            aria-label={`Reset role ${mapping.role}`}
                                            title={resetTitle(mapping)}
                                            onClick={() => void run(
                                                () => send(permissionsUrl(project, 'roles', { tenant, role: mapping.role }), { method: 'DELETE' }),
                                                "Couldn't reset that role.",
                                            )}
                                        >Reset</button>
                                    )}
                                </span>}
                            </li>
                        ))}
                    </ul>}
            {mayEdit && listing && (
                <form onSubmit={save} className="accessCreate scopeForm" aria-label="Map a role">
                    <div className="accessField">
                        <label><span>ROLE</span>
                            <input
                                type="text"
                                list="project-scope-roles"
                                value={role}
                                placeholder="manager"
                                onChange={(event) => setRole(event.target.value)}
                            />
                        </label>
                        <datalist id="project-scope-roles">
                            {listing.known_roles.map((name) => <option key={name} value={name} />)}
                        </datalist>
                        <em className="accessFieldHint">a role the project assigns to its users — pick a known one, or type a new name</em>
                    </div>
                    <ScopePicker label="Scopes this role confers" catalog={catalog} selected={scopes} onChange={setScopes} />
                    <div className="accessCreateActions">
                        <button type="submit" className="is-primary" disabled={busy || !role.trim()}>{busy ? 'Saving…' : 'Save mapping'}</button>
                    </div>
                </form>
            )}
        </section>
    )
}

/** Every direct assignment, and the form that replaces one. */
function UserAssignments({ project, tenant, catalog, mayEdit }: {
    project: string
    tenant: string | undefined
    catalog: Scope[]
    mayEdit: boolean
}) {
    const [assignments, setAssignments] = useState<UserAssignment[] | null>(null)
    const [userId, setUserId] = useState('')
    const [grants, setGrants] = useState<string[]>([])
    const [denies, setDenies] = useState<string[]>([])
    const [busy, setBusy] = useState(false)
    const [error, setError] = useState<string | null>(null)

    const reload = useCallback(async () => {
        const payload = await send<{ users: UserAssignment[] }>(permissionsUrl(project, 'users', { tenant }))
        setAssignments(payload.users)
    }, [project, tenant])

    useEffect(() => {
        reload().catch((cause) => setError(reason(cause, "Couldn't load the user assignments.")))
    }, [reload])

    const edit = (assignment: UserAssignment) => {
        setUserId(assignment.user_id)
        setGrants(assignment.grants)
        setDenies(assignment.denies)
        setError(null)
    }

    const lookup = async () => {
        const id = userId.trim()
        if (!id || busy) return
        try {
            const payload = await send<{ users: UserAssignment[] }>(permissionsUrl(project, 'users', { tenant, user_id: id }))
            edit(payload.users[0] ?? { user_id: id, grants: [], denies: [] })
        } catch (cause) {
            setError(reason(cause, "Couldn't read that user's assignment."))
        }
    }

    const invalid = assignmentError(grants, denies)

    const save = async (event: FormEvent) => {
        event.preventDefault()
        const id = userId.trim()
        if (!id || busy || invalid) return
        setBusy(true)
        setError(null)
        try {
            await send(permissionsUrl(project, 'users', { tenant }), {
                method: 'PUT',
                body: JSON.stringify({ user_id: id, grants, denies }),
            })
            await reload()
        } catch (cause) {
            setError(reason(cause, "Couldn't save that assignment."))
        } finally {
            setBusy(false)
        }
    }

    return (
        <section className="panel">
            <div className="panelHead"><div>
                <h2>User assignments</h2>
                <p>A user holds what their roles confer plus their grants, minus their denies. A deny wins. Clearing both lists removes the assignment.</p>
            </div></div>
            {error && <p className="error" role="alert">{error}</p>}
            {!assignments ? <div className="empty">Loading…</div>
                : assignments.length === 0 ? <div className="empty">No direct assignments yet.</div>
                    : <ul className="scopeList" aria-label="User assignments">
                        {assignments.map((assignment) => (
                            <li className="scopeRow" key={assignment.user_id}>
                                <div>
                                    <code>{assignment.user_id}</code>
                                    <p>{describeAssignment(assignment)}</p>
                                </div>
                                {mayEdit && <span className="scopeRowActions">
                                    <button type="button" disabled={busy} onClick={() => edit(assignment)}>Edit</button>
                                </span>}
                            </li>
                        ))}
                    </ul>}
            {mayEdit && assignments && (
                <form onSubmit={(event) => void save(event)} className="accessCreate scopeForm" aria-label="Assign scopes to a user">
                    <div className="accessField">
                        <label><span>USER ID</span>
                            <span className="scopeLookup">
                                <input type="text" value={userId} onChange={(event) => setUserId(event.target.value)} />
                                <button type="button" disabled={busy || !userId.trim()} onClick={() => void lookup()}>Load</button>
                            </span>
                        </label>
                        <em className="accessFieldHint">the id the project&apos;s identity provider minted — as the Users page shows it</em>
                    </div>
                    <div className="scopePickers">
                        <ScopePicker label="Grant" catalog={catalog} selected={grants} disabled={denies} onChange={setGrants} />
                        <ScopePicker label="Deny" catalog={catalog} selected={denies} disabled={grants} onChange={setDenies} />
                    </div>
                    {invalid && <em className="accessFieldError">{invalid}</em>}
                    <div className="accessCreateActions">
                        <button type="submit" className="is-primary" disabled={busy || !userId.trim() || !!invalid}>{busy ? 'Saving…' : 'Save assignment'}</button>
                    </div>
                </form>
            )}
        </section>
    )
}

export function ScopesPage({ project, held, onBack }: {
    project: string
    held: Permissions | undefined
    onBack: () => void
}) {
    const mayEdit = allows(held, PROJECT_SCOPES_MANAGE, project)
    const [tenants, setTenants] = useState<TenantsPayload | null>(null)
    const [tenant, setTenant] = useState<string | undefined>(undefined)
    const [catalog, setCatalog] = useState<Scope[] | null>(null)
    const [error, setError] = useState('')

    // The tenant first: which one the catalog, the mappings and the assignments are read for. A
    // project that declares one tenant never shows the picker; the answer is used silently.
    useEffect(() => {
        let cancelled = false
        send<TenantsPayload>(permissionsUrl(project, 'tenants'))
            .then((payload) => {
                if (cancelled) return
                setTenants(payload)
                setTenant(payload.default)
                setError('')
            })
            .catch((cause) => { if (!cancelled) setError(reason(cause, "Couldn't reach the project's permissions.")) })
        return () => { cancelled = true }
    }, [project])

    useEffect(() => {
        if (!tenant) return
        let cancelled = false
        send<{ scopes: Scope[] }>(permissionsUrl(project, 'scopes', { tenant }))
            .then((payload) => { if (!cancelled) setCatalog(payload.scopes) })
            .catch((cause) => { if (!cancelled) setError(reason(cause, "Couldn't load the scope catalog.")) })
        return () => { cancelled = true }
    }, [project, tenant])

    const several = useMemo(() => (tenants?.tenants.length ?? 0) > 1, [tenants])

    return (
        <main className="accessScreen scopeScreen">
            <button className="back" onClick={onBack}>← {project}</button>
            <header><div>
                <p className="eyebrow">PROJECT / {project.toUpperCase()}</p>
                <h1>Scopes &amp; permissions</h1>
                <p>What this project&apos;s users may reach: the scopes its application declares, what each of its roles confers, and the exceptions made for one person. {mayEdit ? '' : 'You can read these, not change them.'}</p>
            </div>{several && tenant && (
                <label className="scopeTenant"><span>TENANT</span>
                    <select aria-label="Tenant" value={tenant} onChange={(event) => { setCatalog(null); setTenant(event.target.value) }}>
                        {tenants!.tenants.map((name) => <option key={name} value={name}>{name}</option>)}
                    </select>
                </label>
            )}</header>
            {error && <div className="error accessNotice" role="alert">{error}</div>}
            {!error && !catalog && <div className="empty">Loading…</div>}
            {catalog && tenant && <>
                <Catalog catalog={catalog} />
                <RoleMappings key={`roles-${tenant}`} project={project} tenant={tenant} catalog={catalog} mayEdit={mayEdit} />
                <UserAssignments key={`users-${tenant}`} project={project} tenant={tenant} catalog={catalog} mayEdit={mayEdit} />
            </>}
        </main>
    )
}
