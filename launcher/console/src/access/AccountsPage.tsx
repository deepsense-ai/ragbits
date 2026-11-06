import { IdentityControls } from '../users/IdentityControls'
/**
 * Access: one row per account, across the console and the project (ADR 0222, ADR 0223).
 *
 * Users and Service accounts are one list under two filters, because they are one question. A person
 * is one row whether a sign-in linked their planes or one verified address did, and their console role,
 * exceptions, project roles, expiry and direct scopes are edited on that row. Kind and origin come from
 * the project's records and are never read off a name.
 *
 * Every write re-reads the list, so what is shown is what applies. A write reaches both planes and the
 * launcher reports each, so a half-applied change says which half. A filter only narrows the list: it
 * never reaches the launcher, and a bulk action names the accounts visible and ticked.
 */
import { Fragment, useCallback, useEffect, useMemo, useState } from 'react'
import { compactNumber, formatCost, timeAgo } from '../console/format'
import { SearchPicker } from '../console/SearchPicker'
import { Sparkline } from '../console/Sparkline'
import {
    CONSOLE_USERS_MANAGE,
    PROJECT_SCOPES_MANAGE,
    PROJECT_SCOPES_READ,
    PROJECT_USERS_MANAGE,
    allows,
    fromLocalInput,
    toLocalInput,
    type Catalogue,
    type Override,
    type Permissions,
    type RolesListing,
} from '../permissions'
import { AccountScopes } from '../scopes/ScopesPanel'
import { CreateUser, NO_CONSOLE_ROLE, OverridesEditor, ResetPassword, roleOptions } from '../users/ConsoleAccess'
import {
    type ConsoleAccount,
    type GrantOutcome,
    type SignInProvider,
    grantSucceeded,
    isLastGoverningUser,
} from '../users/usersState'
import { rolesOrDefault } from './accessState'
import {
    type Account,
    type AccountsListing,
    type EditOutcome,
    type KindFilter,
    type SortDirection,
    type SortKey,
    accountState,
    accountTarget,
    automaticCount,
    bulkSelection,
    filterAccounts,
    isManageable,
    isService,
    kindCounts,
    listingNotes,
    originBadge,
    outcomeProblems,
    roleSourceNote,
    sortAccounts,
} from './accountsState'

async function send<T>(url: string, init?: RequestInit): Promise<T> {
    const response = await fetch(url, { headers: { 'content-type': 'application/json' }, ...init })
    const text = await response.text()
    // 207 is a partial write, and its body says which half: the caller reads it, it is not a refusal.
    if (!response.ok) {
        let detail = text.trim()
        try {
            const body = JSON.parse(text) as { detail?: string } & Partial<EditOutcome>
            detail = body.detail ?? (body.console || body.project ? outcomeProblems(body as EditOutcome).join(' ') : detail)
        } catch { /* plain-text refusal */ }
        throw new Error(detail || `${response.status}`)
    }
    return (text ? JSON.parse(text) : undefined) as T
}

const accessUrl = (project: string, tail: string, tenant?: string | null) =>
    `/api/agents/${encodeURIComponent(project)}/access/${tail}${tenant ? `${tail.includes('?') ? '&' : '?'}tenant=${encodeURIComponent(tenant)}` : ''}`

const KIND_TABS: { id: KindFilter; label: string }[] = [
    { id: 'all', label: 'All' },
    { id: 'people', label: 'Users' },
    { id: 'service', label: 'Service accounts' },
]

const COLUMNS: { key: SortKey; label: string; numeric?: boolean }[] = [
    { key: 'user', label: 'Account' },
    { key: 'turns', label: 'Turns', numeric: true },
    { key: 'spend', label: 'Spend', numeric: true },
    { key: 'last', label: 'Last active' },
]

const HEADINGS: Record<KindFilter, { title: string; lead: string }> = {
    all: { title: 'Access', lead: 'Everyone and everything this deployment knows, and what each may do.' },
    people: { title: 'Users', lead: 'One account per person, for the console and the application alike.' },
    service: {
        title: 'Service accounts',
        lead: 'Accounts that are nobody’s sign-in. Locations in a channel run as them. Assign one to a location under Channels.',
    },
}

type Listings = { accounts: AccountsListing; roles: RolesListing | null; catalogue: Catalogue | null }

export function AccountsPage({ project, kind: initialKind, projects, self, providers, held }: {
    project: string
    kind: KindFilter
    projects: string[]
    self: string | undefined
    providers: SignInProvider[]
    held: Permissions | undefined
}) {
    const [data, setData] = useState<Listings | null>(null)
    const [loading, setLoading] = useState(true)
    const [error, setError] = useState('')
    const [notice, setNotice] = useState('')
    const [kind, setKind] = useState<KindFilter>(initialKind)
    const [showAutomatic, setShowAutomatic] = useState(true)
    const [query, setQuery] = useState('')
    const [sort, setSort] = useState<{ key: SortKey; direction: SortDirection }>({ key: 'user', direction: 'asc' })
    const [expanded, setExpanded] = useState('')
    const [selected, setSelected] = useState<ReadonlySet<string>>(new Set())
    const [busy, setBusy] = useState(false)
    const [adding, setAdding] = useState(false)
    const [tenants, setTenants] = useState<string[]>([])
    const [tenant, setTenant] = useState<string | null>(null)

    useEffect(() => setKind(initialKind), [initialKind])

    // A write re-reads with `keepError`: a refusal it just reported must outlive the re-read.
    const load = useCallback(async (keepError = false) => {
        setLoading(true)
        try {
            const accounts = await send<AccountsListing>(accessUrl(project, 'accounts', tenant))
            const [roles, catalogue] = await Promise.all([
                send<RolesListing>('/api/roles').catch(() => null),
                send<Catalogue>('/api/permissions').catch(() => null),
            ])
            setData({ accounts, roles, catalogue })
            if (!keepError) setError('')
        } catch (cause) {
            setError(String(cause instanceof Error ? cause.message : cause))
        } finally {
            setLoading(false)
        }
    }, [project, tenant])
    useEffect(() => { void load() }, [load])

    // A project with several tenants keeps a record per tenant, so the page says which it shows.
    useEffect(() => {
        let cancelled = false
        send<{ tenants: string[] }>(`/api/agents/${encodeURIComponent(project)}/permissions/tenants`)
            .then((payload) => { if (!cancelled) setTenants(payload.tenants) })
            .catch(() => { if (!cancelled) setTenants([]) })
        return () => { cancelled = true }
    }, [project])

    const listing = data?.accounts ?? null
    const all = useMemo(() => listing?.accounts ?? [], [listing])
    const visible = useMemo(
        () => sortAccounts(filterAccounts(all, { kind, showAutomatic, query }), sort.key, sort.direction),
        [all, kind, showAutomatic, query, sort],
    )
    const counts = useMemo(() => kindCounts(all, showAutomatic), [all, showAutomatic])
    const automatic = useMemo(() => automaticCount(all), [all])
    const { targets, hidden } = useMemo(() => bulkSelection(visible, all, selected), [visible, all, selected])

    const roleList = data?.roles?.roles ?? []
    const governing = data?.catalogue?.governing ?? []
    const consoleAccounts = useMemo(
        () => all.flatMap((account) => (account.console ? [account.console] : [])),
        [all],
    )
    const mayManageConsole = allows(held, CONSOLE_USERS_MANAGE)
    const mayManageProject = allows(held, PROJECT_USERS_MANAGE, project)
    const mayReadScopes = allows(held, PROJECT_SCOPES_READ, project)
    const mayManageScopes = allows(held, PROJECT_SCOPES_MANAGE, project)
    const heading = HEADINGS[kind]

    /** One account's change. Every outcome is re-read from the launcher afterwards, a refusal included. */
    const edit = useCallback(async (account: Account, change: Record<string, unknown>) => {
        setBusy(true)
        try {
            const outcome = await send<EditOutcome>(accessUrl(project, 'accounts'), {
                method: 'PATCH',
                body: JSON.stringify({ ...accountTarget(account), ...change, tenant: tenant ?? undefined }),
            })
            setError(outcomeProblems(outcome).join(' '))
        } catch (cause) {
            setError(String(cause instanceof Error ? cause.message : cause))
        } finally {
            setBusy(false)
        }
        await load(true)
    }, [load, project, tenant])

    const saveOverrides = async (subject: string, overrides: Override[]) => {
        try {
            await send('/api/users/overrides', { method: 'PUT', body: JSON.stringify({ subject, overrides }) })
            setNotice(`Saved the exceptions for ${subject}.`)
            await load()
        } catch (cause) { setError(String(cause instanceof Error ? cause.message : cause)) }
    }

    const remove = async (account: Account) => {
        if (!window.confirm(`Delete ${account.display_name}?\n\nTheir sign-in, roles and exceptions go, and every session ends. Conversations and spend stay in the record.`)) return
        setBusy(true)
        try {
            const outcome = await send<EditOutcome>(accessUrl(project, 'accounts'), {
                method: 'DELETE',
                body: JSON.stringify({ ...accountTarget(account), tenant: tenant ?? undefined }),
            })
            setError(outcomeProblems(outcome).join(' '))
            setExpanded('')
        } catch (cause) {
            setError(String(cause instanceof Error ? cause.message : cause))
        } finally {
            setBusy(false)
        }
        await load(true)
    }

    const bulk = async (disabled: boolean) => {
        if (busy || !targets.length) return
        setBusy(true)
        try {
            const answer = await send<{ failed: number; results: { account: { subject?: string; user_id?: string }; status: number; outcome: EditOutcome & { detail?: string } }[] }>(
                accessUrl(project, 'bulk'),
                { method: 'POST', body: JSON.stringify({ accounts: targets.map(accountTarget), disabled, tenant: tenant ?? undefined }) },
            )
            setError(answer.results
                .filter((row) => row.status !== 200)
                .map((row) => `${row.account.subject ?? row.account.user_id}: ${row.outcome.detail ?? outcomeProblems(row.outcome).join(' ')}`)
                .join(' '))
            setSelected(new Set())
        } catch (cause) {
            setError(String(cause instanceof Error ? cause.message : cause))
        } finally {
            setBusy(false)
        }
        await load(true)
    }

    const toggleSelected = (id: string) => setSelected((old) => {
        const next = new Set(old)
        if (!next.delete(id)) next.add(id)
        return next
    })
    const selectable = visible.filter(isManageable)
    const allTicked = selectable.length > 0 && selectable.every((account) => selected.has(account.id))
    const sortBy = (key: SortKey) => setSort((old) => old.key === key
        ? { key, direction: old.direction === 'asc' ? 'desc' : 'asc' }
        : { key, direction: key === 'user' ? 'asc' : 'desc' })

    return (
        <main className="accessScreen">
            <header><div>
                <p className="eyebrow">Access · {project}</p>
                <h1>{heading.title}</h1>
                <p>{heading.lead}</p>
            </div></header>
            {error && <div className="error accessNotice" role="alert">{error}</div>}
            {notice && <div className="panel accessNotice" role="status">{notice}</div>}
            {listing?.default_password_stands && (
                <div className="error accessNotice">An account still carries the seeded <code>admin</code> / <code>admin</code> password. Change it — until it is gone this launcher refuses to bind anywhere but loopback.</div>
            )}
            {listing && listingNotes(listing).map((note) => <p className="accessNotice" role="status" key={note}>{note}</p>)}
            <section className="panel">
                <div className="panelHead">
                    <div className="accountFilters">
                        <div className="accessSegment" role="group" aria-label="Show accounts of kind">
                            {KIND_TABS.map((tab) => (
                                <button key={tab.id} aria-pressed={kind === tab.id} onClick={() => setKind(tab.id)}>
                                    {tab.label} <small>{counts[tab.id]}</small>
                                </button>
                            ))}
                        </div>
                        {kind !== 'people' && (
                            <label className="accountToggle">
                                <input type="checkbox" checked={showAutomatic} onChange={(event) => setShowAutomatic(event.target.checked)} />
                                Show automatic accounts ({automatic})
                            </label>
                        )}
                    </div>
                    <div className="accessTools">
                        {tenants.length > 1 && (
                            <select aria-label="Tenant" value={tenant ?? listing?.tenant ?? ''} onChange={(event) => setTenant(event.target.value)}>
                                {tenants.map((name) => <option key={name} value={name}>{name}</option>)}
                            </select>
                        )}
                        <input className="accessSearch" type="search" placeholder="Search…" aria-label="Search accounts" value={query} onChange={(event) => setQuery(event.target.value)} />
                        {mayManageConsole && kind !== 'service' && (
                            <button aria-expanded={adding} onClick={() => setAdding(!adding)}>{adding ? 'Cancel' : 'Add user'}</button>
                        )}
                        <button disabled={loading} onClick={() => void load()}>{loading ? 'Loading…' : 'Refresh'}</button>
                    </div>
                </div>

                {adding && data?.catalogue && (
                    <CreateUser
                        projects={projects}
                        roles={roleList}
                        catalogue={data.catalogue}
                        signInProviders={providers}
                        onCancel={() => setAdding(false)}
                        onError={setError}
                        onCreated={(outcomes: GrantOutcome[], subject: string) => {
                            const failed = outcomes.filter((outcome) => !grantSucceeded(outcome))
                            setNotice(failed.length
                                ? `${subject} created. Project access failed for: ${failed.map((o) => `${o.project} (${o.detail ?? o.status})`).join(', ')}.`
                                : `${subject} created.`)
                            setAdding(false)
                            void load()
                        }}
                    />
                )}

                {(targets.length > 0 || hidden > 0) && (
                    <div className="accessBulk" role="group" aria-label="Bulk access actions">
                        <b>{targets.length} selected{hidden > 0 ? ` · ${hidden} hidden by the filter and left alone` : ''}</b>
                        <button disabled={busy || !targets.length} onClick={() => void bulk(true)}>Disable selected</button>
                        <button disabled={busy || !targets.length} onClick={() => void bulk(false)}>Enable selected</button>
                        <button disabled={busy} onClick={() => setSelected(new Set())}>Clear</button>
                    </div>
                )}

                {!listing ? <div className="empty">{loading ? 'Loading…' : <b>Access is unavailable</b>}</div>
                    : !visible.length ? <div className="empty"><b>{query ? `No account matches “${query}”` : 'No accounts here'}</b></div>
                    : (
                        <table className="accessTable accountsTable">
                            <thead><tr>
                                <th className="accessPick">
                                    <input type="checkbox" aria-label="Select every account shown" checked={allTicked} disabled={!selectable.length} onChange={() => setSelected((old) => {
                                        const next = new Set(old)
                                        for (const account of selectable) {
                                            if (allTicked) next.delete(account.id)
                                            else next.add(account.id)
                                        }
                                        return next
                                    })} />
                                </th>
                                {COLUMNS.slice(0, 1).map((column) => <SortHeader key={column.key} column={column} sort={sort} onSort={sortBy} />)}
                                <th>Status</th>
                                <th>Console role</th>
                                <th>Project roles</th>
                                {COLUMNS.slice(1).map((column) => <SortHeader key={column.key} column={column} sort={sort} onSort={sortBy} />)}
                                <th className="numeric">30 days</th>
                            </tr></thead>
                            <tbody>
                                {visible.map((account) => {
                                    const open = expanded === account.id
                                    const state = accountState(account)
                                    const origin = originBadge(account)
                                    const usage = account.project?.usage ?? null
                                    const last = account.subject ? isLastGoverningUser(consoleAccounts, account.subject, roleList, governing) : false
                                    const isSelf = account.subject !== null && account.subject === self
                                    return <Fragment key={account.id}>
                                        <tr className={state === 'disabled' ? 'isDisabled' : ''}>
                                            <td className="accessPick">
                                                <input type="checkbox" aria-label={`Select ${account.display_name}`} disabled={!isManageable(account)} checked={selected.has(account.id)} onChange={() => toggleSelected(account.id)} />
                                            </td>
                                            <td>
                                                <button className="accessName" aria-expanded={open} onClick={() => setExpanded(open ? '' : account.id)}>
                                                    <b>{account.display_name}{isSelf && ' (you)'}</b>
                                                    <small>{account.email ?? account.user_id ?? account.subject}</small>
                                                </button>
                                                <div className="chips accountBadges">
                                                    {isService(account) && <span className="accessState">service account</span>}
                                                    {origin && <span className={`accessState ${origin.tone}`} title={origin.title}>{origin.label}</span>}
                                                </div>
                                            </td>
                                            <td>
                                                <span className={`accessState ${state === 'expired' ? 'disabled' : state}`}>{state}</span>
                                                <button
                                                    className="accessSwitch"
                                                    role="switch"
                                                    aria-checked={!account.disabled}
                                                    aria-label={`Allow access for ${account.display_name}`}
                                                    title={isSelf ? 'You cannot disable your own account' : last ? 'The last account that can manage the console' : account.disabled ? 'Enable' : 'Disable — refused on their very next request'}
                                                    disabled={busy || isSelf || last || !isManageable(account)}
                                                    onClick={() => void edit(account, { disabled: !account.disabled })}
                                                ><i /></button>
                                            </td>
                                            <td>{isService(account) ? <span className="accessUnknown">not applicable</span>
                                                : account.console?.role ? <span className="roleChip">{account.console.role}</span>
                                                : listing.sections.console ? <span className="roleNone">no console access</span>
                                                : <span className="accessUnknown">not shown</span>}</td>
                                            <td>{account.project?.roles.length
                                                ? account.project.roles.map((role) => <span key={role} className="roleChip">{role}</span>)
                                                : <span className="roleNone">no roles</span>}</td>
                                            <td className="numeric">{usage ? compactNumber(usage.turns) : '—'}</td>
                                            <td className="numeric">{usage ? formatCost(usage.cost_usd) : '—'}</td>
                                            <td>{usage?.last_activity_at ? timeAgo(usage.last_activity_at, new Date()) : '—'}</td>
                                            <td className="numeric">{usage
                                                ? <Sparkline values={usage.buckets.map((bucket) => bucket.turns)} width={96} height={26} label={`${usage.window_turns} turns in the last 30 days`} />
                                                : <span className="accessUnknown">unknown</span>}</td>
                                        </tr>
                                        {open && <tr className="accessDetail"><td colSpan={9}>
                                            <AccountDetail
                                                account={account}
                                                project={project}
                                                tenant={tenant ?? listing.tenant}
                                                listing={listing}
                                                roles={data?.roles ?? null}
                                                catalogue={data?.catalogue ?? null}
                                                projects={projects}
                                                last={last}
                                                isSelf={isSelf}
                                                busy={busy}
                                                mayManageConsole={mayManageConsole}
                                                mayManageProject={mayManageProject}
                                                mayReadScopes={mayReadScopes}
                                                mayManageScopes={mayManageScopes}
                                                onEdit={edit}
                                                onOverrides={saveOverrides}
                                                onRemove={remove}
                                                onNotice={setNotice}
                                                onError={setError}
                                                onSaved={() => void load(true)}
                                            />
                                        </td></tr>}
                                    </Fragment>
                                })}
                            </tbody>
                        </table>
                    )}
            </section>
        </main>
    )
}

function SortHeader({ column, sort, onSort }: {
    column: { key: SortKey; label: string; numeric?: boolean }
    sort: { key: SortKey; direction: SortDirection }
    onSort: (key: SortKey) => void
}) {
    const on = sort.key === column.key
    return (
        <th className={column.numeric ? 'numeric' : undefined} aria-sort={on ? (sort.direction === 'asc' ? 'ascending' : 'descending') : 'none'}>
            <button onClick={() => onSort(column.key)}>{column.label}{on && (sort.direction === 'asc' ? ' ↑' : ' ↓')}</button>
        </th>
    )
}

type Effective = {
    console: Permissions | null
    project: { scopes: string[]; explained: { scope: string; sources: string[]; denied: boolean }[] } | null
}

/** What this account holds in the project, as the evaluator answers: never rebuilt here. */
function EffectiveScopes({ project, account, tenant, version }: { project: string; account: Account; tenant: string | null; version: number }) {
    const [effective, setEffective] = useState<Effective | null>(null)
    useEffect(() => {
        let cancelled = false
        const query = new URLSearchParams(accountTarget(account))
        send<Effective>(accessUrl(project, `effective?${query}`, tenant))
            .then((payload) => { if (!cancelled) setEffective(payload) })
            .catch(() => { if (!cancelled) setEffective(null) })
        return () => { cancelled = true }
    }, [project, account, tenant, version])
    const explained = effective?.project?.explained
    if (!explained) return null
    return (
        <div aria-label={`Effective scopes for ${account.display_name}`}>
            <p className="accessDetailLegend">HOLDS IN THIS PROJECT</p>
            {explained.length === 0 ? <p className="accessDetailNote">Nothing.</p> : (
                <ul className="chips effectiveScopes">
                    {explained.map((entry) => (
                        <li key={entry.scope} className={`accessState ${entry.denied ? 'disabled' : 'active'}`} title={entry.denied ? 'Denied directly' : entry.sources.join(', ')}>
                            {entry.denied ? `${entry.scope} (denied)` : entry.scope}
                        </li>
                    ))}
                </ul>
            )}
        </div>
    )
}

/** The expanded row: each plane's controls, offered only to someone who may use them. */
function AccountDetail({ account, project, tenant, listing, roles, catalogue, projects, last, isSelf, busy, mayManageConsole, mayManageProject, mayReadScopes, mayManageScopes, onEdit, onOverrides, onRemove, onNotice, onError, onSaved }: {
    account: Account
    project: string
    tenant: string | null
    listing: AccountsListing
    roles: RolesListing | null
    catalogue: Catalogue | null
    projects: string[]
    last: boolean
    isSelf: boolean
    busy: boolean
    mayManageConsole: boolean
    mayManageProject: boolean
    mayReadScopes: boolean
    mayManageScopes: boolean
    onEdit: (account: Account, change: Record<string, unknown>) => Promise<void>
    onOverrides: (subject: string, overrides: Override[]) => Promise<void>
    onRemove: (account: Account) => Promise<void>
    onNotice: (notice: string) => void
    onError: (error: string) => void
    onSaved: () => void
}) {
    const [version, setVersion] = useState(0)
    const consoleRow: ConsoleAccount | null = account.console
    const projectRow = account.project
    const roleList = roles?.roles ?? []
    const roleChoices = useMemo(() => {
        const offered = rolesOrDefault(listing.directory.roles)
        return [...new Set([...offered, ...(projectRow?.roles ?? [])])]
    }, [listing, projectRow])
    const usage = projectRow?.usage ?? null
    const saved = () => { setVersion((value) => value + 1); onSaved() }
    const expires = projectRow?.expires_at ?? null
    return (
        <div className="accessDetailPanes accountDetail">
            {isService(account) && (
                <section aria-label="Provenance">
                    <p className="accessDetailLegend">PROVENANCE</p>
                    <p className="accessDetailNote">
                        {originBadge(account)?.title}{' '}
                        {projectRow?.created_at ? `Created ${new Date(projectRow.created_at).toLocaleString()}.` : ''}
                    </p>
                </section>
            )}

            {listing.sections.project && account.user_id && (
                <section className="accessDetailRoles" aria-label={`Project access for ${account.display_name}`}>
                    <p className="accessDetailLegend">ROLES IN {project.toUpperCase()}</p>
                    <div className="roleGrid">
                        {roleChoices.map((role) => {
                            const has = projectRow?.roles.includes(role) ?? false
                            return <button
                                key={role}
                                className="rolePill"
                                role="switch"
                                aria-checked={has}
                                aria-label={`${role} role for ${account.display_name}`}
                                disabled={busy || !mayManageProject || !isManageable(account)}
                                onClick={() => void onEdit(account, {
                                    project_roles: has
                                        ? (projectRow?.roles ?? []).filter((held) => held !== role)
                                        : [...(projectRow?.roles ?? []), role],
                                })}
                            >{role}</button>
                        })}
                    </div>
                    {!isService(account) && (
                        <label className="accountExpiry">
                            <span className="fieldCap">Access ends</span>
                            <input
                                type="datetime-local"
                                aria-label={`Access ends for ${account.display_name}`}
                                disabled={busy || !mayManageProject}
                                value={toLocalInput(expires)}
                                onChange={(event) => void onEdit(account, { expires_at: fromLocalInput(event.target.value) ?? null })}
                            />
                            <em className="accessFieldHint">{expires ? 'refused from this moment, on every path' : 'never — stands until changed'}</em>
                        </label>
                    )}
                    {mayReadScopes && <EffectiveScopes project={project} account={account} tenant={tenant} version={version} />}
                    {mayReadScopes && (
                        <AccountScopes project={project} tenant={tenant ?? undefined} userId={account.user_id} mayEdit={mayManageScopes} onSaved={saved} />
                    )}
                </section>
            )}

            {listing.sections.console && consoleRow && (
                <section aria-label={`Console access for ${account.display_name}`}>
                    <p className="accessDetailLegend">CONSOLE</p>
                    <SearchPicker
                        options={[NO_CONSOLE_ROLE, ...roleOptions(roleList)]}
                        value={consoleRow.role}
                        label={`Console role for ${account.display_name}`}
                        placeholder={consoleRow.role || NO_CONSOLE_ROLE.label}
                        empty="no role matches"
                        disabled={last || busy || !mayManageConsole}
                        onPick={(role) => { if (role !== consoleRow.role) void onEdit(account, { console_role: role }) }}
                    />
                    <em className="accessFieldHint">
                        {last ? 'the last account that can manage the console — cannot be moved, disabled or deleted' : roleSourceNote(consoleRow.role_source)}
                    </em>
                    <div className="chips accountBadges">
                        {(consoleRow.identities ?? []).map((name) => <span key={name} className="accessState">{name}</span>)}
                        {consoleRow.has_password && <span className="accessState">password</span>}
                    </div>
                    {catalogue && consoleRow.role && mayManageConsole && (
                        <OverridesEditor
                            subject={consoleRow.subject}
                            role={roleList.find((role) => role.id === consoleRow.role)}
                            overrides={consoleRow.overrides ?? []}
                            catalogue={catalogue}
                            projects={projects}
                            onSave={(next) => void onOverrides(consoleRow.subject, next)}
                        />
                    )}
                    {mayManageConsole && (
                        <ResetPassword
                            subject={consoleRow.subject}
                            onError={onError}
                            onDone={() => onNotice(`Password reset for ${consoleRow.subject} — they must change it at next sign-in.`)}
                        />
                    )}
                </section>
            )}

            {consoleRow && <IdentityControls key={`console:${consoleRow.subject}`} url={`/api/users/${encodeURIComponent(consoleRow.subject)}/identities`} mayEdit={mayManageConsole} />}
            {account.user_id && !isService(account) && <IdentityControls key={`project:${account.user_id}`} url={`/api/agents/${encodeURIComponent(project)}/users/${encodeURIComponent(account.user_id)}/identity-links`} mayEdit={mayManageProject} project />}

            {usage && <section aria-label="Usage">
                <p className="accessDetailLegend">USAGE</p>
                <div className="detailRows">
                    <div><small>CONVERSATIONS</small><b>{compactNumber(usage.conversations_written)}</b></div>
                    <div><small>MESSAGES</small><b>{compactNumber(usage.messages)}</b></div>
                    <div><small>TOOL CALLS</small><b>{compactNumber(usage.tool_calls)}</b></div>
                    <div><small>FAILED TURNS</small><b>{compactNumber(usage.failed_turns)}</b></div>
                    <div><small>TOKENS</small><b>{compactNumber(usage.total_tokens)}</b></div>
                    <div><small>AGENTS</small><b>{usage.agents.length ? usage.agents.join(', ') : '—'}</b></div>
                </div>
            </section>}

            {!isService(account) && isManageable(account) && (mayManageConsole || mayManageProject) && (
                <div className="accessDetailRemove">
                    <button className="is-danger" disabled={busy || last || isSelf} onClick={() => void onRemove(account)}>Delete account</button>
                    <span>Deletes their sign-in, roles and exceptions and ends every session. What they did stays in the record. Disabling is the reversible alternative.</span>
                </div>
            )}
        </div>
    )
}
