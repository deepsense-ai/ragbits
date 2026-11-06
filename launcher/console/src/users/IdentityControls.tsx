import { useCallback, useEffect, useState, type FormEvent } from 'react'

type Identity = { provider: string; subject: string }
type Grant = { provider: string; address: string; expires_at: string }
type Listing = { identities: Identity[]; link_grants?: Grant[] }

async function request<T>(url: string, init?: RequestInit): Promise<T> {
    const response = await fetch(url, { ...init, headers: { 'content-type': 'application/json' } })
    if (!response.ok) throw new Error((await response.text()) || `Request failed (${response.status})`)
    return response.status === 204 ? undefined as T : response.json() as Promise<T>
}

/** Operators choose an exact subject, or a short-lived grant for a future verified sign-in. */
export function IdentityControls({ url, mayEdit, project = false }: { url: string; mayEdit: boolean; project?: boolean }) {
    const [data, setData] = useState<Listing | null>(null)
    const [error, setError] = useState('')
    const [busy, setBusy] = useState(false)
    const [provider, setProvider] = useState('')
    const [subject, setSubject] = useState('')
    const [address, setAddress] = useState('')
    const [hours, setHours] = useState(24)
    const [remove, setRemove] = useState<Identity | null>(null)
    const load = useCallback(async () => setData(await request<Listing>(url)), [url])
    useEffect(() => { setData(null); setError(''); void load().catch(e => setError(String(e))) }, [load])
    async function write(action: string, body: object) {
        setBusy(true); setError('')
        try {
            await request(project ? `${url}/${action}` : url, {
                method: !project && action === 'unlink' ? 'DELETE' : 'POST', body: JSON.stringify(body),
            })
            setRemove(null)
            await load()
        } catch (e) { setError(String(e)) } finally { setBusy(false) }
    }
    const submit = (event: FormEvent) => { event.preventDefault(); void write('link', { provider, subject }) }
    return <section aria-label={project ? 'Project sign-in identities' : 'Console sign-in identities'}>
        <p className="accessDetailLegend">{project ? 'PROJECT SIGN-IN IDENTITIES' : 'CONSOLE SIGN-IN IDENTITIES'}</p>
        {error && <p role="alert">{error}</p>}
        {data && <ul>{data.identities.map(identity => <li key={`${identity.provider}:${identity.subject}`}>
            <span>{identity.provider}: {identity.subject}</span>{mayEdit && <button disabled={busy} onClick={() => setRemove(identity)}>Unlink {identity.provider}</button>}
        </li>)}</ul>}
        {remove && <div role="group" aria-label="Confirm unlink">
            <p>Remove {remove.provider}: {remove.subject}? {project ? 'Sessions opened by this identity will end.' : 'All launcher sessions for this account will end.'}</p>
            <button disabled={busy} onClick={() => void write('unlink', remove)}>Confirm unlink</button>
            <button disabled={busy} onClick={() => setRemove(null)}>Cancel</button>
        </div>}
        {data && mayEdit && <form className="accessCreate" onSubmit={submit}>
            <label>Provider<input required value={provider} maxLength={64} onChange={e => setProvider(e.target.value)} /></label>
            <label>Subject<input required value={subject} maxLength={512} onChange={e => setSubject(e.target.value)} /></label>
            <button disabled={busy}>Link identity</button>
        </form>}
        {project && data && mayEdit && <form className="accessCreate" onSubmit={e => { e.preventDefault(); void write('grant', { provider, address, expires_in_hours: hours }) }}>
            <p>Allow one verified sign-in through the selected provider to join this account.</p>
            <label>Verified address<input type="email" required value={address} onChange={e => setAddress(e.target.value)} /></label>
            <label>Expires in hours<input type="number" min={1} max={720} required value={hours} onChange={e => setHours(Number(e.target.value))} /></label>
            <button disabled={busy || !provider}>Grant one-time link</button>
        </form>}
        {data?.link_grants?.map(grant => <p key={`${grant.provider}:${grant.address}`}>
            {grant.provider}: {grant.address} · expires {new Date(grant.expires_at).toLocaleString()}
            {mayEdit && <button disabled={busy} onClick={() => void write('withdraw', { provider: grant.provider, address: grant.address })}>Withdraw grant</button>}
        </p>)}
    </section>
}

/** A role-less user can reach this page: it asks only about their authenticated browser session. */
export function SignInsPage() {
    const [data, setData] = useState<(Listing & { providers: { name: string; display_name: string }[] }) | null>(null)
    const [error, setError] = useState('')
    const [busy, setBusy] = useState(false)
    useEffect(() => { void request<NonNullable<typeof data>>('/api/auth/identities').then(setData).catch(e => setError(String(e))) }, [])
    async function link(provider: string) {
        setBusy(true); setError('')
        try {
            const result = await request<{ authorize_url: string }>(`/api/auth/link/${encodeURIComponent(provider)}`, { method: 'POST' })
            window.location.assign(result.authorize_url)
        } catch (e) { setError(String(e)); setBusy(false) }
    }
    const outcome = new URLSearchParams(location.search).get('link')
    return <main className="gate"><section className="gatePanel">
        <h1>Your sign-in methods</h1>
        <p className="gateNote">Link another provider to sign in to this account with it. You will verify that identity before it is added.</p>
        {outcome === 'linked' && <p role="status">Sign-in method linked.</p>}
        {outcome === 'partial' && <p className="gateError" role="alert">The project linked your sign-in method, but the console link could not finish. Retry to finish linking, or ask an administrator to review both sets of identities.</p>}
        {outcome === 'refused' && <p className="gateError" role="alert">The account could not be linked. Sign in again and retry, or ask an administrator. An identity belonging to another account cannot be moved.</p>}
        {error && <p className="gateError" role="alert">{error}</p>}
        <ul>{data?.identities.map(identity => <li key={`${identity.provider}:${identity.subject}`}>{data.providers.find(provider => provider.name === identity.provider)?.display_name ?? identity.provider}</li>)}</ul>
        {data?.providers.map(provider => <button className="btn primary gatePrimary" key={provider.name} disabled={busy} onClick={() => void link(provider.name)}>Link {provider.display_name}</button>)}
        {data?.providers.length === 0 && <p>No additional sign-in providers are configured.</p>}
        <a className="btn" href="/">Back to chat</a>
    </section></main>
}
