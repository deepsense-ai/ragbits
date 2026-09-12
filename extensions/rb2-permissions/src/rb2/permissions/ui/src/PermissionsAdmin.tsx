/**
 * PermissionsAdmin — the administration panel: the scope catalog, the role-to-scope mappings and
 * the per-user grants and denies, one tab each, over the `/api/permissions` routes.
 *
 * The panel owns wiring and state only. What a scope *means* is the application's; what the rule
 * is (roles ∪ grants − denies, within the catalog; a deny wins) is the server's, and the panel
 * repeats it in one line rather than re-deriving anything. Every write re-reads the list it
 * changed, so what is shown is what applies.
 */
import { type FormEvent, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type { PermissionsClient, RoleMapping, Scope, UserAssignment } from './client'

type Tab = 'scopes' | 'roles' | 'users'

const TABS: { id: Tab; label: string }[] = [
    { id: 'scopes', label: 'Scopes' },
    { id: 'roles', label: 'Roles' },
    { id: 'users', label: 'Users' },
]

const FOCUSABLE =
    'button:not(:disabled), [href], input, select, textarea, [tabindex]:not([tabindex="-1"])'

const INPUT = 'w-full rounded-md border border-line bg-surface px-2 py-1 text-sm'
const BUTTON =
    'rounded-md border border-line bg-surface px-2.5 py-1 text-sm hover:border-accent hover:text-accent disabled:opacity-50'
const PRIMARY = 'rounded-md bg-accent px-3 py-1 text-sm text-white hover:opacity-90 disabled:opacity-50'

function reason(cause: unknown, fallback: string): string {
    return cause instanceof Error && cause.message ? cause.message : fallback
}

/** A checkbox per catalog scope — the one control every mapping and assignment edits with. */
export function ScopePicker({
    label,
    catalog,
    selected,
    disabled = [],
    onChange,
}: {
    label: string
    catalog: Scope[]
    selected: string[]
    /** Scopes that may not be picked here (already in the other list of an assignment). */
    disabled?: string[]
    onChange: (next: string[]) => void
}) {
    const chosen = new Set(selected)
    return (
        <fieldset className="space-y-1">
            <legend className="text-xs font-medium uppercase tracking-wide text-ink-muted">{label}</legend>
            {catalog.length === 0 && <p className="text-xs text-ink-muted">No scopes in the catalog.</p>}
            {catalog.map((scope) => (
                <label key={scope.id} className="flex items-start gap-2 text-sm">
                    <input
                        type="checkbox"
                        className="mt-0.5 size-4 accent-accent"
                        checked={chosen.has(scope.id)}
                        disabled={disabled.includes(scope.id)}
                        onChange={(event) =>
                            onChange(
                                event.target.checked
                                    ? [...selected, scope.id]
                                    : selected.filter((id) => id !== scope.id)
                            )
                        }
                    />
                    <span className="min-w-0">
                        <code className="font-mono text-[12px]">{scope.id}</code>
                        {scope.description && (
                            <span className="block text-xs text-ink-muted">{scope.description}</span>
                        )}
                    </span>
                </label>
            ))}
        </fieldset>
    )
}

export function ScopesTab({ client, catalog, onChanged }: { client: PermissionsClient; catalog: Scope[]; onChanged: () => Promise<void> }) {
    const [id, setId] = useState('')
    const [description, setDescription] = useState('')
    const [busy, setBusy] = useState(false)
    const [error, setError] = useState<string | null>(null)

    const add = async (event: FormEvent) => {
        event.preventDefault()
        if (busy || !id.trim()) return
        setBusy(true)
        setError(null)
        try {
            await client.addScope(id.trim(), description.trim())
            setId('')
            setDescription('')
            await onChanged()
        } catch (cause) {
            setError(reason(cause, "Couldn't add that scope."))
        } finally {
            setBusy(false)
        }
    }

    const remove = async (scopeId: string) => {
        if (busy) return
        setBusy(true)
        setError(null)
        try {
            await client.removeScope(scopeId)
            await onChanged()
        } catch (cause) {
            setError(reason(cause, "Couldn't remove that scope."))
        } finally {
            setBusy(false)
        }
    }

    return (
        <div className="space-y-4">
            <ul className="divide-y divide-line rounded-md border border-line">
                {catalog.map((scope) => (
                    <li key={scope.id} className="flex items-start gap-3 px-3 py-2 text-sm">
                        <div className="min-w-0 flex-1">
                            <code className="font-mono text-[12px]">{scope.id}</code>
                            {scope.description && (
                                <p className="text-xs text-ink-muted">{scope.description}</p>
                            )}
                        </div>
                        {scope.declared ? (
                            <span className="text-xs text-ink-muted" title="Declared by the application's code">
                                declared
                            </span>
                        ) : (
                            <button
                                type="button"
                                className={BUTTON}
                                disabled={busy}
                                aria-label={`Remove scope ${scope.id}`}
                                onClick={() => void remove(scope.id)}
                            >
                                Remove
                            </button>
                        )}
                    </li>
                ))}
            </ul>
            <form onSubmit={(event) => void add(event)} className="space-y-2" aria-label="Add a scope">
                <div className="grid gap-2 sm:grid-cols-2">
                    <label className="space-y-1 text-sm">
                        <span className="font-medium">Scope id</span>
                        <input
                            className={INPUT}
                            value={id}
                            onChange={(event) => setId(event.target.value)}
                            placeholder="reports:read"
                        />
                    </label>
                    <label className="space-y-1 text-sm">
                        <span className="font-medium">Description</span>
                        <input
                            className={INPUT}
                            value={description}
                            onChange={(event) => setDescription(event.target.value)}
                        />
                    </label>
                </div>
                <p className="text-xs text-ink-muted">
                    Lower-case, qualified with <code>:</code> or <code>.</code> — a scope declared by the
                    application cannot be removed here; a custom one can, and removing it clears it from
                    every role and user.
                </p>
                {error && (
                    <p role="alert" className="text-sm text-red-600">
                        {error}
                    </p>
                )}
                <button type="submit" className={PRIMARY} disabled={busy || !id.trim()}>
                    Add scope
                </button>
            </form>
        </div>
    )
}

export function RolesTab({ client, catalog }: { client: PermissionsClient; catalog: Scope[] }) {
    const [mappings, setMappings] = useState<RoleMapping[]>([])
    const [knownRoles, setKnownRoles] = useState<string[]>([])
    const [role, setRole] = useState('')
    const [scopes, setScopes] = useState<string[]>([])
    const [busy, setBusy] = useState(false)
    const [error, setError] = useState<string | null>(null)

    const reload = useCallback(async () => {
        const payload = await client.listRoles()
        setMappings(payload.roles)
        setKnownRoles(payload.known_roles)
    }, [client])

    useEffect(() => {
        reload().catch((cause) => setError(reason(cause, "Couldn't load the role mappings.")))
    }, [reload])

    const edit = (mapping: RoleMapping) => {
        setRole(mapping.role)
        setScopes(mapping.scopes)
        setError(null)
    }

    const run = async (work: () => Promise<void>, fallback: string) => {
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
        void run(async () => {
            await client.setRole(name, scopes)
        }, "Couldn't save that mapping.")
    }

    return (
        <div className="space-y-4">
            <ul className="divide-y divide-line rounded-md border border-line">
                {mappings.map((mapping) => (
                    <li key={mapping.role} className="flex items-start gap-3 px-3 py-2 text-sm">
                        <div className="min-w-0 flex-1">
                            <span className="font-medium">{mapping.role}</span>
                            <span className="ml-2 text-xs text-ink-muted">
                                {mapping.stored ? 'stored' : mapping.declared ? 'default' : ''}
                            </span>
                            <p className="font-mono text-[12px] text-ink-muted">
                                {mapping.scopes.length ? mapping.scopes.join(', ') : '(no scopes)'}
                            </p>
                        </div>
                        <button type="button" className={BUTTON} disabled={busy} onClick={() => edit(mapping)}>
                            Edit
                        </button>
                        {mapping.stored && (
                            <button
                                type="button"
                                className={BUTTON}
                                disabled={busy}
                                aria-label={`Reset role ${mapping.role}`}
                                title={mapping.declared ? 'Back to the declared default' : 'Remove this mapping'}
                                onClick={() => void run(() => client.clearRole(mapping.role), "Couldn't reset that role.")}
                            >
                                Reset
                            </button>
                        )}
                    </li>
                ))}
            </ul>
            <form onSubmit={save} className="space-y-3" aria-label="Map a role">
                <label className="space-y-1 text-sm">
                    <span className="font-medium">Role</span>
                    <input
                        className={INPUT}
                        list="ragbits-permissions-roles"
                        value={role}
                        onChange={(event) => setRole(event.target.value)}
                        placeholder="manager"
                    />
                    <datalist id="ragbits-permissions-roles">
                        {knownRoles.map((name) => (
                            <option key={name} value={name} />
                        ))}
                    </datalist>
                </label>
                <ScopePicker label="Scopes this role confers" catalog={catalog} selected={scopes} onChange={setScopes} />
                {error && (
                    <p role="alert" className="text-sm text-red-600">
                        {error}
                    </p>
                )}
                <button type="submit" className={PRIMARY} disabled={busy || !role.trim()}>
                    Save mapping
                </button>
            </form>
        </div>
    )
}

export function UsersTab({ client, catalog }: { client: PermissionsClient; catalog: Scope[] }) {
    const [assignments, setAssignments] = useState<UserAssignment[]>([])
    const [userId, setUserId] = useState('')
    const [grants, setGrants] = useState<string[]>([])
    const [denies, setDenies] = useState<string[]>([])
    const [busy, setBusy] = useState(false)
    const [error, setError] = useState<string | null>(null)

    const reload = useCallback(async () => setAssignments(await client.listUsers()), [client])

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
            edit(await client.getUser(id))
        } catch (cause) {
            setError(reason(cause, "Couldn't read that user's assignment."))
        }
    }

    const save = async (event: FormEvent) => {
        event.preventDefault()
        const id = userId.trim()
        if (!id || busy) return
        setBusy(true)
        setError(null)
        try {
            await client.setUser(id, grants, denies)
            await reload()
        } catch (cause) {
            setError(reason(cause, "Couldn't save that assignment."))
        } finally {
            setBusy(false)
        }
    }

    return (
        <div className="space-y-4">
            <ul className="divide-y divide-line rounded-md border border-line">
                {assignments.length === 0 && (
                    <li className="px-3 py-2 text-xs text-ink-muted">No direct assignments yet.</li>
                )}
                {assignments.map((assignment) => (
                    <li key={assignment.user_id} className="flex items-start gap-3 px-3 py-2 text-sm">
                        <div className="min-w-0 flex-1">
                            <span className="font-mono text-[12px]">{assignment.user_id}</span>
                            <p className="text-xs text-ink-muted">
                                {assignment.grants.length > 0 && <>grants {assignment.grants.join(', ')}</>}
                                {assignment.grants.length > 0 && assignment.denies.length > 0 && ' · '}
                                {assignment.denies.length > 0 && <>denies {assignment.denies.join(', ')}</>}
                            </p>
                        </div>
                        <button type="button" className={BUTTON} disabled={busy} onClick={() => edit(assignment)}>
                            Edit
                        </button>
                    </li>
                ))}
            </ul>
            <form onSubmit={(event) => void save(event)} className="space-y-3" aria-label="Assign scopes to a user">
                <label className="space-y-1 text-sm">
                    <span className="font-medium">User id</span>
                    <div className="flex gap-2">
                        <input
                            className={INPUT}
                            value={userId}
                            onChange={(event) => setUserId(event.target.value)}
                        />
                        <button type="button" className={BUTTON} disabled={busy || !userId.trim()} onClick={() => void lookup()}>
                            Load
                        </button>
                    </div>
                </label>
                <div className="grid gap-4 sm:grid-cols-2">
                    <ScopePicker label="Grant" catalog={catalog} selected={grants} disabled={denies} onChange={setGrants} />
                    <ScopePicker label="Deny" catalog={catalog} selected={denies} disabled={grants} onChange={setDenies} />
                </div>
                <p className="text-xs text-ink-muted">
                    A user holds what their roles confer plus their grants, minus their denies. A deny
                    wins. Clearing both lists removes the assignment.
                </p>
                {error && (
                    <p role="alert" className="text-sm text-red-600">
                        {error}
                    </p>
                )}
                <button type="submit" className={PRIMARY} disabled={busy || !userId.trim()}>
                    Save assignment
                </button>
            </form>
        </div>
    )
}

/** The panel alone — tabs over the three editors — for a host that supplies its own shell. */
export function PermissionsPanel({ client }: { client: PermissionsClient }) {
    const [tab, setTab] = useState<Tab>('scopes')
    const [catalog, setCatalog] = useState<Scope[]>([])
    const [error, setError] = useState<string | null>(null)

    const reloadCatalog = useCallback(async () => {
        setCatalog(await client.listScopes())
    }, [client])

    useEffect(() => {
        reloadCatalog().catch((cause) => setError(reason(cause, "Couldn't load the scope catalog.")))
    }, [reloadCatalog])

    const body = useMemo(() => {
        switch (tab) {
            case 'scopes':
                return <ScopesTab client={client} catalog={catalog} onChanged={reloadCatalog} />
            case 'roles':
                return <RolesTab client={client} catalog={catalog} />
            case 'users':
                return <UsersTab client={client} catalog={catalog} />
        }
    }, [tab, client, catalog, reloadCatalog])

    return (
        <div className="agui-permissions-panel space-y-4">
            <div role="tablist" aria-label="Permissions" className="flex gap-1 border-b border-line">
                {TABS.map((entry) => (
                    <button
                        key={entry.id}
                        type="button"
                        role="tab"
                        aria-selected={tab === entry.id}
                        className={
                            'px-3 py-1.5 text-sm ' +
                            (tab === entry.id
                                ? 'border-b-2 border-accent font-medium text-accent'
                                : 'text-ink-muted hover:text-ink')
                        }
                        onClick={() => setTab(entry.id)}
                    >
                        {entry.label}
                    </button>
                ))}
            </div>
            {error && (
                <p role="alert" className="text-sm text-red-600">
                    {error}
                </p>
            )}
            <div role="tabpanel">{body}</div>
        </div>
    )
}

/**
 * The panel inside the extension's own overlay. Focus is trapped while open and returned to
 * whatever opened it on close — the same discipline as the settings dialog.
 */
export function PermissionsAdmin({ client, onClose }: { client: PermissionsClient; onClose: () => void }) {
    const dialog = useRef<HTMLDivElement>(null)

    useEffect(() => {
        const opener = document.activeElement as HTMLElement | null
        const root = dialog.current
        root?.querySelector<HTMLElement>(FOCUSABLE)?.focus()
        const onKey = (event: KeyboardEvent) => {
            if (event.key === 'Escape') {
                event.preventDefault()
                onClose()
                return
            }
            if (event.key !== 'Tab' || !root) return
            const focusable = Array.from(root.querySelectorAll<HTMLElement>(FOCUSABLE))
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
        document.addEventListener('keydown', onKey)
        return () => {
            document.removeEventListener('keydown', onKey)
            opener?.focus()
        }
    }, [onClose])

    return (
        <div
            className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-4"
            onClick={onClose}
        >
            <div
                ref={dialog}
                role="dialog"
                aria-modal="true"
                aria-label="Permissions"
                className="max-h-full w-full max-w-2xl overflow-auto rounded-lg border border-line bg-paper p-5 text-ink shadow-xl"
                onClick={(event) => event.stopPropagation()}
            >
                <div className="mb-4 flex items-center justify-between">
                    <h2 className="text-base font-semibold">Permissions</h2>
                    <button type="button" className={BUTTON} onClick={onClose} aria-label="Close">
                        Close
                    </button>
                </div>
                <PermissionsPanel client={client} />
            </div>
        </div>
    )
}
