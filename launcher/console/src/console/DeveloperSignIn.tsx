/**
 * The developer sign-in page (ADR 0167). Offered only when the launcher declares a
 * `kind = "developer"` provider, which it refuses to do off loopback.
 *
 * Two ways in: a remembered developer user, one click, or a new one described by the form —
 * address, name, groups, roles, scopes and free-form attributes. Either way the launcher runs the
 * application's login hook exactly as after a Google sign-in, and answers where to go next.
 */
import { type FormEvent, useCallback, useEffect, useState } from 'react'
import { SIGNIN_REFUSALS } from '../users/usersState'
import {
    type DeveloperListing,
    type DeveloperRecord,
    attributesOf,
    mergeList,
    splitList,
    summary,
} from './developerSignIn'

const EMPTY: DeveloperListing = { users: [], scopes: [], roles: [] }

function toggle(set: Set<string>, value: string): Set<string> {
    const next = new Set(set)
    if (next.has(value)) next.delete(value)
    else next.add(value)
    return next
}

export function DeveloperSignIn({ application, returnTo, onBack }: { application: boolean; returnTo?: string | null; onBack: () => void }) {
    const [listing, setListing] = useState<DeveloperListing>(EMPTY)
    const [failure, setFailure] = useState('')
    const [busy, setBusy] = useState(false)
    const [email, setEmail] = useState('')
    const [fullName, setFullName] = useState('')
    const [groups, setGroups] = useState('')
    const [pickedRoles, setPickedRoles] = useState<Set<string>>(new Set())
    const [extraRoles, setExtraRoles] = useState('')
    const [pickedScopes, setPickedScopes] = useState<Set<string>>(new Set())
    const [extraScopes, setExtraScopes] = useState('')
    const [attributes, setAttributes] = useState<Array<[string, string]>>([])

    const load = useCallback(async () => {
        try {
            const response = await fetch('/api/auth/developer/users')
            if (response.ok) setListing({ ...EMPTY, ...((await response.json()) as DeveloperListing) })
        } catch {
            setFailure('The launcher did not answer.')
        }
    }, [])
    useEffect(() => { load() }, [load])

    const signIn = async (record: DeveloperRecord) => {
        setBusy(true); setFailure('')
        try {
            const response = await fetch('/api/auth/developer/sign-in', {
                method: 'POST',
                headers: { 'content-type': 'application/json' },
                // `return_to` only for an application sign-in; the launcher vets it again.
                body: JSON.stringify({ ...record, application, ...(application && returnTo ? { return_to: returnTo } : {}) }),
            })
            const body = (await response.json().catch(() => ({}))) as { redirect?: string; signin?: string; detail?: string }
            if (!response.ok || !body.redirect) {
                setFailure(body.detail ?? (body.signin ? SIGNIN_REFUSALS[body.signin] : undefined) ?? 'That sign-in did not complete.')
                return
            }
            location.assign(body.redirect)
        } catch {
            setFailure('The launcher did not answer.')
        } finally {
            setBusy(false)
        }
    }

    const forget = async (record: DeveloperRecord) => {
        await fetch(`/api/auth/developer/users?email=${encodeURIComponent(record.email)}`, { method: 'DELETE' })
        load()
    }

    /** Load a remembered user into the form, to sign in as a variation of them. */
    const edit = (record: DeveloperRecord) => {
        const catalogRoles = new Set(listing.roles)
        const catalogScopes = new Set(listing.scopes.map((scope) => scope.id))
        setEmail(record.email)
        setFullName(record.full_name)
        setGroups(record.groups.join(', '))
        setPickedRoles(new Set(record.roles.filter((role) => catalogRoles.has(role))))
        setExtraRoles(record.roles.filter((role) => !catalogRoles.has(role)).join(', '))
        setPickedScopes(new Set(record.scopes.filter((scope) => catalogScopes.has(scope))))
        setExtraScopes(record.scopes.filter((scope) => !catalogScopes.has(scope)).join(', '))
        setAttributes(Object.entries(record.attributes))
    }

    const submit = (event: FormEvent) => {
        event.preventDefault()
        signIn({
            email,
            full_name: fullName,
            groups: splitList(groups),
            roles: mergeList(pickedRoles, extraRoles),
            scopes: mergeList(pickedScopes, extraScopes),
            attributes: attributesOf(attributes),
        })
    }

    return (
        <div className="gate">
            <form className="gatePanel developerPanel" onSubmit={submit}>
                <div className="gateBrand">
                    <span className="gateMark" aria-hidden="true">R</span>
                    <p className="eyebrow">Developer sign-in</p>
                </div>
                <h1>Sign in as anyone</h1>
                <p className="gateNote">Local development only: this launcher is served on loopback, and whoever you describe here is who the application sees.</p>
                {failure && <p className="gateError" role="alert">{failure}</p>}
                {listing.users.length > 0 && (
                    <ul className="developerUsers" aria-label="Remembered developer users">
                        {listing.users.map((user) => (
                            <li key={user.email}>
                                <button type="button" className="btn developerUser" disabled={busy} onClick={() => signIn(user)}>
                                    <b>{user.full_name || user.email}</b>
                                    <small>{user.full_name ? `${user.email} · ` : ''}{summary(user)}</small>
                                </button>
                                <button type="button" className="btn quiet" disabled={busy} onClick={() => edit(user)} aria-label={`Edit ${user.email}`}>Edit</button>
                                <button type="button" className="btn quiet" disabled={busy} onClick={() => forget(user)} aria-label={`Forget ${user.email}`}>Forget</button>
                            </li>
                        ))}
                    </ul>
                )}
                {listing.users.length > 0 && <p className="gateOr"><span>or describe someone</span></p>}
                <label><span>Email</span>
                    <input required autoFocus type="email" value={email} onChange={(e) => setEmail(e.target.value)} placeholder="ada@example.com" />
                </label>
                <label><span>Full name</span>
                    <input value={fullName} onChange={(e) => setFullName(e.target.value)} placeholder="Ada Lovelace" />
                </label>
                <label><span>Groups</span>
                    <input value={groups} onChange={(e) => setGroups(e.target.value)} placeholder="comma-separated" />
                </label>
                <fieldset className="developerPick">
                    <legend>Roles</legend>
                    {listing.roles.map((role) => (
                        <label key={role} className="checkRow">
                            <input type="checkbox" checked={pickedRoles.has(role)} onChange={() => setPickedRoles(toggle(pickedRoles, role))} />
                            {role}
                        </label>
                    ))}
                    <input aria-label="Other roles" value={extraRoles} onChange={(e) => setExtraRoles(e.target.value)} placeholder={listing.roles.length ? 'other roles, comma-separated' : 'comma-separated'} />
                </fieldset>
                <fieldset className="developerPick">
                    <legend>Scopes</legend>
                    {listing.scopes.map((scope) => (
                        <label key={scope.id} className="checkRow" title={scope.description}>
                            <input type="checkbox" checked={pickedScopes.has(scope.id)} onChange={() => setPickedScopes(toggle(pickedScopes, scope.id))} />
                            {scope.id}
                        </label>
                    ))}
                    <input aria-label="Other scopes" value={extraScopes} onChange={(e) => setExtraScopes(e.target.value)} placeholder={listing.scopes.length ? 'other scopes, comma-separated' : 'comma-separated'} />
                </fieldset>
                <fieldset className="developerPick">
                    <legend>Attributes</legend>
                    {attributes.map(([key, value], index) => (
                        <div key={index} className="developerAttribute">
                            <input aria-label="Attribute name" value={key} placeholder="name" onChange={(e) => setAttributes(attributes.map((row, at) => (at === index ? [e.target.value, row[1]] : row)))} />
                            <input aria-label="Attribute value" value={value} placeholder="value" onChange={(e) => setAttributes(attributes.map((row, at) => (at === index ? [row[0], e.target.value] : row)))} />
                            <button type="button" className="btn quiet" aria-label="Remove attribute" onClick={() => setAttributes(attributes.filter((_, at) => at !== index))}>×</button>
                        </div>
                    ))}
                    <button type="button" className="btn quiet" onClick={() => setAttributes([...attributes, ['', '']])}>Add attribute</button>
                </fieldset>
                <button className="btn primary gatePrimary" disabled={busy || !email}>{busy ? 'Please wait…' : 'Sign in'}</button>
                <button type="button" className="btn quiet gateQuiet" onClick={onBack}>Other ways to sign in</button>
            </form>
        </div>
    )
}
