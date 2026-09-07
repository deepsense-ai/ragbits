/**
 * Administrators: the launcher's own console accounts (proposed ADR 0067).
 *
 * One page, admin-role only (the sidebar hides it for others; the launcher enforces regardless).
 * The create form is the "one address, both places" seam: it writes the console account and, for
 * each ticked project, relays a pending grant (ADR 0048) carrying the same address — two
 * identities, two credentials, one form. Grant outcomes are reported per project, because the
 * fan-out is a multi-write with no transaction across it and pretending otherwise would lie.
 */
import { Fragment, useCallback, useEffect, useState } from 'react'
import {
    type AdminsListing,
    hasProviderlessGrant,
    type SignInProvider,
    type ConsoleAccount,
    type ConsoleRole,
    type GrantDraft,
    type GrantOutcome,
    type NewAdminDraft,
    CONSOLE_ROLES,
    MIN_PASSWORD_LENGTH,
    ROLE_HELP,
    createAdminBody,
    emptyAdminDraft,
    grantSucceeded,
    isLastEnabledAdmin,
    validateNewAdmin,
    withAccount,
} from './adminsState'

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

/** The per-project sign-in providers a grant could name, read off the project's own directory. */
async function grantProviders(project: string): Promise<string[]> {
    try {
        const listing = await send<{ directory?: { providers?: string[] } }>(
            `/ragbits/api/agents/${encodeURIComponent(project)}/users`, { method: 'GET' })
        // A grant is claimed by a verified sign-in against an address, so the local `password`
        // provider — whose identity is a username the project mints — has no place here.
        return (listing.directory?.providers ?? []).filter((provider) => provider !== 'password')
    } catch {
        return []
    }
}

export function AdminsPage({ projects, self, providers }: { projects: string[]; self: string | undefined; providers: SignInProvider[] }) {
    const [listing, setListing] = useState<AdminsListing | null>(null)
    const [error, setError] = useState('')
    const [notice, setNotice] = useState('')
    const load = useCallback(async () => {
        try { setListing(await send<AdminsListing>('/ragbits/api/admins', { method: 'GET' })); setError('') }
        catch (e) { setError(String(e)) }
    }, [])
    useEffect(() => { load() }, [load])

    // Functional updaters throughout: `patch`/`remove` used to close over the listing from click
    // time and write it back after the await, so two quick deletes resurrected the first row.
    const patch = async (subject: string, change: Partial<Pick<ConsoleAccount, 'role' | 'disabled'>>) => {
        try {
            const updated = await send<ConsoleAccount>('/ragbits/api/admins', { method: 'PATCH', body: JSON.stringify({ subject, ...change }) })
            setListing((current) => current && { ...current, admins: withAccount(current.admins, updated) })
        } catch (e) { setError(String(e)) }
    }
    const remove = async (subject: string) => {
        if (!window.confirm(`Delete the console account ${subject}? Its live sessions end with it.`)) return
        try {
            await send('/ragbits/api/admins', { method: 'DELETE', body: JSON.stringify({ subject }) })
            setListing((current) => current && { ...current, admins: current.admins.filter((a) => a.subject !== subject) })
        } catch (e) { setError(String(e)) }
    }

    return (
        <main>
            <header><div>
                <p className="eyebrow">AGENT CONSOLE / ADMINISTRATORS</p>
                <h1>Administrators</h1>
                <p>Who can open this console, and what their role lets them touch. Project access is separate — an address here can also be granted into projects below, but the two are never one account.</p>
            </div></header>
            {error && <div className="error accessNotice" role="alert">{error}</div>}
            {notice && <div className="panel accessNotice">{notice}</div>}
            {listing?.default_password_stands && (
                <div className="error accessNotice">An account still carries the seeded <code>admin</code> / <code>admin</code> password. Change it — until it is gone this launcher refuses to bind anywhere but loopback.</div>
            )}
            <section className="panel">
                <div className="panelHead"><div><h2>Console accounts</h2><p>Role and access changes land on the person&apos;s next request, not at their session&apos;s expiry.</p></div><button onClick={load}>Refresh</button></div>
                {!listing ? <div className="empty">Loading…</div> : !listing.admins.length ? <div className="empty"><b>No console accounts</b>Create the first one below.</div> : (
                    <table className="accessTable"><thead><tr><th>Account</th><th>Linked sign-ins</th><th>Role</th><th>Enabled</th><th /></tr></thead><tbody>
                        {listing.admins.map((account) => {
                            const last = isLastEnabledAdmin(listing.admins, account.subject)
                            return <tr key={account.subject} className={account.disabled ? 'isDisabled' : ''}>
                                <td><div className="accessName"><b>{account.display_name}{account.subject === self && ' (you)'}</b><small>{account.subject}</small></div></td>
                                <td className="accessRoles">{(account.identities ?? []).map((name) => <span key={name} className="accessState">{name}</span>)}{account.has_password && <span className="accessState">password</span>}{!account.has_password && !(account.identities?.length) && <span className="accessUnknown">none yet</span>}</td>
                                {/* `group` and `aria-pressed`, not `radiogroup`/`radio`: a radiogroup promises one tab stop
                                    and arrow-key movement between the options, and these are three individually
                                    tabbable buttons that each apply immediately. Claiming the stronger role told
                                    a screen-reader user to press keys that do nothing. */}
                                <td className="accessRoles"><span role="group" aria-label={`Console role for ${account.subject}`}>{CONSOLE_ROLES.map((role) => (
                                    <button key={role} className="rolePill" aria-pressed={account.role === role} title={ROLE_HELP[role]} disabled={last && role !== 'admin'} onClick={() => account.role !== role && patch(account.subject, { role })}>{role}</button>
                                ))}</span>{last && <em className="accessFieldHint">last enabled admin — cannot be demoted, disabled or deleted</em>}</td>
                                <td><button className="accessSwitch" role="switch" aria-checked={!account.disabled} title={account.disabled ? 'Enable this account' : 'Disable this account — refused on their very next request'} disabled={last} onClick={() => patch(account.subject, { disabled: !account.disabled })}><i /></button></td>
                                <td><ResetPassword subject={account.subject} onError={setError} onDone={() => setNotice(`Password reset for ${account.subject} — they must change it at next sign-in.`)} /> <button disabled={last} onClick={() => remove(account.subject)}>Delete</button></td>
                            </tr>
                        })}
                    </tbody></table>
                )}
            </section>
            <CreateAdmin projects={projects} signInProviders={providers} onCreated={(outcomes, subject) => {
                const failed = outcomes.filter((o) => !grantSucceeded(o))
                setNotice(failed.length
                    ? `${subject} created. Project grants failed for: ${failed.map((o) => `${o.project} (${o.detail ?? o.status})`).join(', ')}.`
                    : outcomes.length ? `${subject} created, with grants in ${outcomes.map((o) => o.project).join(', ')}.` : `${subject} created.`)
                load()
            }} onError={setError} />
        </main>
    )
}

function ResetPassword({ subject, onDone, onError }: { subject: string; onDone: () => void; onError: (e: string) => void }) {
    const [open, setOpen] = useState(false)
    const [password, setPassword] = useState('')
    const [busy, setBusy] = useState(false)
    if (!open) return <button onClick={() => setOpen(true)}>Reset password</button>
    const apply = async () => {
        setBusy(true)
        try {
            await send('/ragbits/api/admins/password', { method: 'PUT', body: JSON.stringify({ subject, password, must_change_password: true }) })
            setOpen(false); setPassword(''); onDone()
        } catch (e) { onError(String(e)) } finally { setBusy(false) }
    }
    return <span className="resetInline">
        <input type="password" autoFocus placeholder={`min ${MIN_PASSWORD_LENGTH} chars`} value={password} onChange={(e) => setPassword(e.target.value)} aria-label={`New password for ${subject}`} />
        <button disabled={busy || password.length < MIN_PASSWORD_LENGTH} onClick={apply}>{busy ? 'Setting…' : 'Set'}</button>
        <button disabled={busy} onClick={() => { setOpen(false); setPassword('') }}>Cancel</button>
    </span>
}

function CreateAdmin({ projects, signInProviders, onCreated, onError }: { projects: string[]; signInProviders: SignInProvider[]; onCreated: (outcomes: GrantOutcome[], subject: string) => void; onError: (e: string) => void }) {
    const [draft, setDraft] = useState<NewAdminDraft>(emptyAdminDraft)
    const [providers, setProviders] = useState<Record<string, string[] | 'loading'>>({})
    const [busy, setBusy] = useState(false)
    const errors = validateNewAdmin(draft)
    const set = (change: Partial<NewAdminDraft>) => setDraft((d) => ({ ...d, ...change }))
    const setGrant = (project: string, change: Partial<GrantDraft>) => setDraft((d) => {
        const current: GrantDraft = d.grants[project] ?? { enabled: false, provider: '', rolesText: '' }
        return { ...d, grants: { ...d.grants, [project]: { ...current, ...change } } }
    })
    const toggleProject = async (project: string, enabled: boolean) => {
        setGrant(project, { enabled })
        if (enabled && providers[project] === undefined) {
            setProviders((p) => ({ ...p, [project]: 'loading' }))
            const available = await grantProviders(project)
            setProviders((p) => ({ ...p, [project]: available }))
            if (available.length === 1) setGrant(project, { provider: available[0] })
        }
    }
    const submit = async () => {
        setBusy(true)
        try {
            const created = await send<{ account: ConsoleAccount; projects: GrantOutcome[] }>(
                '/ragbits/api/admins', { method: 'POST', body: JSON.stringify(createAdminBody(draft)) })
            onCreated(created.projects ?? [], created.account.subject)
            setDraft(emptyAdminDraft())
        } catch (e) { onError(String(e)) } finally { setBusy(false) }
    }
    return (
        <section className="panel">
            <div className="panelHead"><div><h2>New administrator</h2><p>One form, two identities: the console account here, and — optionally — a project grant under the same address, claimed when that person first signs in to the project.</p></div></div>
            <div className="accessCreate">
                <div className="accessCreateFields">
                    <label><span>SUBJECT (EMAIL)</span>
                        <input type="text" value={draft.subject} onChange={(e) => set({ subject: e.target.value })} aria-invalid={!!draft.subject && !!errors.subject} placeholder="test@gmail.com" />
                        {draft.subject && errors.subject && <em className="accessFieldError">{errors.subject}</em>}
                    </label>
                    <label><span>DISPLAY NAME</span>
                        <input type="text" value={draft.displayName} onChange={(e) => set({ displayName: e.target.value })} placeholder="defaults to the subject" />
                    </label>
                    <label><span>CONSOLE PASSWORD</span>
                        <input type="password" value={draft.password} onChange={(e) => set({ password: e.target.value })} aria-invalid={!!errors.password} placeholder="optional — they can sign in through a provider instead" />
                        {errors.password && <em className="accessFieldError">{errors.password}</em>}
                        {draft.password && !errors.password && <em className="accessFieldHint">They will be asked to change it at first sign-in.</em>}
                    </label>
                </div>
                {signInProviders.length > 0 && (
                    <p className="accessCreateNote">One account, every sign-in method (ADR 0069): this person can use the password below <b>or</b> any of {signInProviders.map((p) => p.display_name).join(', ')} — whichever verifies their address links to this same account.</p>
                )}
                <fieldset className="accessCreateRoles"><legend>CONSOLE ROLE</legend>
                    {CONSOLE_ROLES.map((role) => (
                        <label key={role} title={ROLE_HELP[role]}><input type="radio" name="consoleRole" checked={draft.role === role} onChange={() => set({ role: role as ConsoleRole })} />{role}</label>
                    ))}
                </fieldset>
                <fieldset className="accessCreateRoles"><legend>ALSO GRANT INTO PROJECTS</legend>
                    {!projects.length && <em className="accessFieldHint">No projects are registered.</em>}
                    {projects.map((project) => {
                        const grant = draft.grants[project]
                        const available = providers[project]
                        return <Fragment key={project}>
                            <label><input type="checkbox" checked={!!grant?.enabled} onChange={(e) => toggleProject(project, e.target.checked)} />{project}</label>
                            {grant?.enabled && (
                                available === 'loading' ? <em className="accessFieldHint">reading providers…</em>
                                : !available?.length ? <em className="accessFieldHint">no sign-in provider can claim a grant here — add this person from the project&apos;s Access tab instead</em>
                                : <span className="grantDetail">
                                    <select value={grant.provider} aria-label={`Sign-in provider for ${project}`} onChange={(e) => setGrant(project, { provider: e.target.value })}>
                                        <option value="">provider…</option>
                                        {available.map((p) => <option key={p} value={p}>{p}</option>)}
                                    </select>
                                    <input type="text" placeholder="roles, comma-separated" aria-label={`Roles in ${project}`} value={grant.rolesText} onChange={(e) => setGrant(project, { rolesText: e.target.value })} />
                                    {!grant.provider && <em className="accessFieldError">pick a provider, or untick</em>}
                                </span>
                            )}
                        </Fragment>
                    })}
                </fieldset>
                <div className="accessCreateActions">
                    <button disabled={busy || !draft.subject || Object.keys(errors).length > 0 || hasProviderlessGrant(draft)} onClick={submit}>{busy ? 'Creating…' : 'Create administrator'}</button>
                </div>
            </div>
        </section>
    )
}
