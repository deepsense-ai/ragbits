/**
 * One project's scopes and permissions: what each project role confers, on Roles & permissions, and
 * one account's direct grants and denies, on its row under Users (ADR 0107, ADR 0222).
 *
 * Moved here from the chat widget's header (the `permissions` plugin's panel). The page owns
 * wiring and state only. What a scope *means* is the application's; what the rule is (roles ∪
 * grants − denies, within the catalog; a deny wins) is the project's, and the page repeats it in
 * one line rather than re-deriving anything. Every write re-reads the list it changed, so what is
 * shown is what applies.
 *
 * The catalog has no panel: it is what the pickers offer, and it is read-only — a scope is declared
 * in the application's main file, and a console that could add one would be telling operators about
 * a permission no route checks. Reading needs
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
/**
 * One account's direct grants and denies, on its row in the Access list (ADR 0222). Keyed by the id
 * the account's principals carry, so what is edited here is what the evaluator reads.
 */
export function AccountScopes({ project, tenant, userId, mayEdit, onSaved }: {
    project: string
    tenant: string | undefined
    userId: string
    mayEdit: boolean
    onSaved: () => void
}) {
    const [catalog, setCatalog] = useState<Scope[] | null>(null)
    const [grants, setGrants] = useState<string[]>([])
    const [denies, setDenies] = useState<string[]>([])
    const [busy, setBusy] = useState(false)
    const [error, setError] = useState<string | null>(null)

    useEffect(() => {
        let cancelled = false
        Promise.all([
            send<{ scopes: Scope[] }>(permissionsUrl(project, 'scopes', { tenant })),
            send<{ users: UserAssignment[] }>(permissionsUrl(project, 'users', { tenant, user_id: userId })),
        ])
            .then(([scopes, assigned]) => {
                if (cancelled) return
                setCatalog(scopes.scopes)
                setGrants(assigned.users[0]?.grants ?? [])
                setDenies(assigned.users[0]?.denies ?? [])
            })
            .catch((cause) => { if (!cancelled) setError(reason(cause, "Couldn't read this account's scopes.")) })
        return () => { cancelled = true }
    }, [project, tenant, userId])

    const invalid = assignmentError(grants, denies)
    const save = async (event: FormEvent) => {
        event.preventDefault()
        if (busy || invalid) return
        setBusy(true)
        setError(null)
        try {
            await send(permissionsUrl(project, 'users', { tenant }), {
                method: 'PUT',
                body: JSON.stringify({ user_id: userId, grants, denies }),
            })
            onSaved()
        } catch (cause) {
            setError(reason(cause, "Couldn't save these scopes."))
        } finally {
            setBusy(false)
        }
    }
    if (error && !catalog) return <p className="error" role="alert">{error}</p>
    if (!catalog) return <p className="accessUnknown">Loading scopes…</p>
    return (
        <form onSubmit={(event) => void save(event)} className="scopeForm" aria-label={`Direct scopes for ${userId}`}>
            <p className="accessDetailNote">Held through roles, plus grants, minus denies. A deny wins over everything.</p>
            <div className="scopePickers">
                <ScopePicker label="Grant" catalog={catalog} selected={grants} disabled={denies} readOnly={!mayEdit} onChange={setGrants} />
                <ScopePicker label="Deny" catalog={catalog} selected={denies} disabled={grants} readOnly={!mayEdit} onChange={setDenies} />
            </div>
            {invalid && <em className="accessFieldError">{invalid}</em>}
            {error && <p className="error" role="alert">{error}</p>}
            {mayEdit && <div className="accessCreateActions">
                <button type="submit" className="is-primary" disabled={busy || !!invalid}>{busy ? 'Saving…' : 'Save scopes'}</button>
            </div>}
        </form>
    )
}

export function ScopesPanel({ project, held }: {
    project: string
    held: Permissions | undefined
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
        <section className="accessScreen scopeScreen" aria-label="Scopes and permissions">
            <div className="scopeHead"><div>
                <h2>Project roles</h2>
                <p>What each of this project&apos;s roles confers, from the scopes its application declares. Exceptions for one person are on their row under Users. {mayEdit ? '' : 'You can read these, not change them.'}</p>
            </div>{several && tenant && (
                <label className="scopeTenant"><span>TENANT</span>
                    <select aria-label="Tenant" value={tenant} onChange={(event) => { setCatalog(null); setTenant(event.target.value) }}>
                        {tenants!.tenants.map((name) => <option key={name} value={name}>{name}</option>)}
                    </select>
                </label>
            )}</div>
            {error && <div className="error accessNotice" role="alert">{error}</div>}
            {!error && !catalog && <div className="empty">Loading…</div>}
            {catalog && tenant && <>
                <RoleMappings key={`roles-${tenant}`} project={project} tenant={tenant} catalog={catalog} mayEdit={mayEdit} />
            </>}
        </section>
    )
}
