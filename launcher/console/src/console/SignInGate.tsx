/**
 * The console's sign-in gate (proposed ADR 0067). Everything renders behind it:
 *
 * - a session cookie → straight through (held at the change-password screen while the launcher
 *   says `must_change_password` — a 200 that reports it is not signed in as far as this gate is
 *   concerned, the same stance the project SPA takes);
 * - an authenticating edge that already vouched for this browser → straight through with no form,
 *   because there is nothing left to ask the person for;
 * - otherwise the sign-in screen: a button per redirect provider the launcher runs (Cognito,
 *   Google, a corporate issuer) and a subject/password form, each rendered off what
 *   `/api/session` says is on offer rather than off a flag.
 *
 * Opened with `?return_to=<relative path>` — the link an application's own page (an MCP client's
 * authorization, say) gives a person who is not signed in — every way in is an application sign-in
 * that finishes at that path: a redirect provider carries it through the launcher
 * (`/api/auth/login/{name}?application=true&return_to=`), the developer sign-in hands it to its
 * POST, and the password form navigates there itself once its session stuck.
 *
 * A connection is never a credential (ADR 0067): being on the launcher's own host earns no free
 * pass here, which is the whole point — before it, opening the console from the host let anyone
 * straight in.
 */
import { type FormEvent, type ReactNode, useCallback, useEffect, useState } from 'react'
import { type SessionInfo, MIN_PASSWORD_LENGTH, SIGNIN_REFUSALS } from '../users/usersState'
import { DeveloperSignIn } from './DeveloperSignIn'
import { developerMode, returnToFrom } from './developerSignIn'

type GateState =
    | { kind: 'loading' }
    | { kind: 'in'; session: SessionInfo | null }
    | { kind: 'change'; session: SessionInfo }
    | { kind: 'login'; session: SessionInfo; error?: string }
    | { kind: 'locked'; session: SessionInfo }
    /** The launcher answered 503 or nothing at all — a different fact from "no accounts exist",
     *  and one a Retry button fixes more often than a browser restart. */
    | { kind: 'unreachable' }

async function readSession(): Promise<SessionInfo | 'unreachable'> {
    try {
        const response = await fetch('/api/session')
        if (!response.ok) return 'unreachable'
        return (await response.json()) as SessionInfo
    } catch {
        return 'unreachable'
    }
}

/** Whether the launcher admits this browser without a console session — bootstrap or edge. */
async function admittedWithoutSession(): Promise<boolean> {
    try {
        return (await fetch('/api/me')).ok
    } catch {
        return false
    }
}

/** ragbits's pixel rabbit — the pets extension's sitting frame, the figure ragbits desktop shows —
 *  one path per colour of its 14×18 grid. */
const RABBIT: ReadonlyArray<readonly [string, string]> = [
    ['#17171e', 'M3 0h2v1h-2zM9 0h2v1h-2zM2 1h1v1h-1zM5 1h1v1h-1zM8 1h1v1h-1zM11 1h1v1h-1zM2 2h1v1h-1zM5 2h1v1h-1zM8 2h1v1h-1zM11 2h1v1h-1zM2 3h1v1h-1zM5 3h1v1h-1zM8 3h1v1h-1zM11 3h1v1h-1zM2 4h1v1h-1zM5 4h1v1h-1zM8 4h1v1h-1zM11 4h1v1h-1zM2 5h1v1h-1zM5 5h1v1h-1zM8 5h1v1h-1zM11 5h1v1h-1zM3 6h1v1h-1zM6 6h2v1h-2zM10 6h1v1h-1zM2 7h1v1h-1zM11 7h1v1h-1zM1 8h1v1h-1zM12 8h1v1h-1zM1 9h1v1h-1zM4 9h1v1h-1zM9 9h1v1h-1zM12 9h1v1h-1zM1 10h1v1h-1zM12 10h1v1h-1zM2 11h1v1h-1zM11 11h1v1h-1zM2 12h1v1h-1zM11 12h1v1h-1zM1 13h1v1h-1zM12 13h1v1h-1zM0 14h1v1h-1zM13 14h1v1h-1zM0 15h1v1h-1zM13 15h1v1h-1zM1 16h1v1h-1zM3 16h2v1h-2zM10 16h2v1h-2zM13 16h1v1h-1zM2 17h2v1h-2zM5 17h5v1h-5zM11 17h2v1h-2z'],
    ['#f7f4ff', 'M3 1h1v1h-1zM9 1h1v1h-1zM3 2h1v1h-1zM9 2h1v1h-1zM3 3h1v1h-1zM9 3h1v1h-1zM3 4h1v1h-1zM9 4h1v1h-1zM3 5h2v1h-2zM9 5h2v1h-2zM4 6h2v1h-2zM8 6h2v1h-2zM3 7h8v1h-8zM2 8h10v1h-10zM2 9h2v1h-2zM5 9h4v1h-4zM10 9h2v1h-2zM2 10h4v1h-4zM8 10h4v1h-4zM3 11h8v1h-8zM3 12h8v1h-8zM2 13h10v1h-10zM1 14h2v1h-2zM4 14h6v1h-6zM11 14h2v1h-2zM1 15h12v1h-12zM2 16h1v1h-1zM5 16h5v1h-5zM12 16h1v1h-1z'],
    ['#1b54ff', 'M4 1h1v1h-1zM10 1h1v1h-1zM4 2h1v1h-1zM10 2h1v1h-1zM4 3h1v1h-1zM10 3h1v1h-1zM4 4h1v1h-1zM10 4h1v1h-1zM6 10h2v1h-2z'],
    ['#ddd5f8', 'M3 14h1v1h-1zM10 14h1v1h-1z'],
]

/** The gate's identity line: the console's mark beside its name. The mark is decorative — the
 *  eyebrow already says whose console this is — so it is hidden from assistive tech. */
function GateBrand() {
    return (
        <div className="gateBrand">
            <span className="gateMark" aria-hidden="true">
                <svg viewBox="0 0 14 18" shapeRendering="crispEdges">
                    {RABBIT.map(([fill, d]) => <path key={fill} fill={fill} d={d} />)}
                </svg>
            </span>
            <p className="eyebrow">Ragbits console</p>
        </div>
    )
}

export function SignInGate({ children }: { children: (session: SessionInfo | null, signOut: (() => void) | null, recheck: () => void) => ReactNode }) {
    const [state, setState] = useState<GateState>({ kind: 'loading' })
    // Read once: where an application sign-in begun from an application's page finishes.
    const [returnTo] = useState(() => returnToFrom(location.search))
    // Only a sign-in completed on this page goes on to `returnTo` by itself. A browser that arrived
    // already signed in is offered the way back instead — were the application to disagree that it is
    // signed in, an automatic hop would bounce between the two pages forever.
    const [signedInHere, setSignedInHere] = useState(false)
    const check = useCallback(async () => {
        const session = await readSession()
        // 503 / network is its own screen: telling everyone "no accounts exist" because one
        // request dropped left the gate stuck with no way to retry.
        if (session === 'unreachable') {
            setState({ kind: 'unreachable' })
            return
        }
        if (session.authenticated) {
            setState(session.must_change_password ? { kind: 'change', session } : { kind: 'in', session })
            return
        }
        if (await admittedWithoutSession()) {
            // An edge-authenticated operator: no console session, but the session description —
            // provider list included — is still theirs to use (the create form needs it).
            setState({ kind: 'in', session })
            return
        }
        const offersSomething = session.setup || session.password_login || (session.providers ?? []).length > 0
        setState(offersSomething ? { kind: 'login', session } : { kind: 'locked', session })
    }, [])
    useEffect(() => { check() }, [check])
    const signedIn = useCallback(() => {
        setSignedInHere(true)
        check()
    }, [check])
    const goingBack = returnTo !== null && state.kind === 'in' && state.session?.authenticated === true && signedInHere
    useEffect(() => {
        if (goingBack && returnTo) location.replace(returnTo)
    }, [goingBack, returnTo])
    const signOut = useCallback(async () => {
        try { await fetch('/api/logout', { method: 'POST' }) } catch { /* the cookie is cleared server-side; a network failure leaves us signed in and the gate will say so */ }
        check()
    }, [check])

    if (state.kind === 'loading') return null
    if (state.kind === 'unreachable')
        return (
            <div className="gate">
                <section className="gatePanel">
                    <GateBrand />
                    <h1>The launcher is not answering</h1>
                    <p className="gateNote">The console could not read the sign-in state — the launcher may be starting, restarting, or unreachable from here.</p>
                    <button className="btn primary gatePrimary" onClick={check}>Retry</button>
                </section>
            </div>
        )
    // `state.session` either way — the branch this once had chose between two identical values.
    // Only the sign-out callback is conditional, and for a real reason: an edge-authenticated
    // caller holds no console session, so there is nothing here that signing out could end.
    if (goingBack) return null
    if (state.kind === 'in' && returnTo && state.session?.authenticated)
        return (
            <div className="gate">
                <section className="gatePanel">
                    <GateBrand />
                    <h1>You are signed in</h1>
                    <p className="gateNote">You are already signed in as <b>{state.session.subject}</b>.</p>
                    <a className="btn primary gatePrimary" href={returnTo}>Continue</a>
                </section>
            </div>
        )
    if (state.kind === 'in')
        return <>{children(state.session, state.session?.authenticated ? signOut : null, check)}</>
    if (state.kind === 'change') return <ChangePasswordForm subject={state.session.subject ?? ''} onDone={signedIn} onSignOut={signOut} />
    if (state.kind === 'login') return <SignIn session={state.session} error={state.error} returnTo={returnTo} onSignedIn={signedIn} />
    return (
        <div className="gate">
            <section className="gatePanel">
                <GateBrand />
                <h1>No way in from here</h1>
                <p className="gateNote">
                    {state.session.edge_configured
                        ? 'This launcher expects its authenticating edge to sign you in, and no identity arrived with your request.'
                        : 'Open the setup link printed when the application starts to create its owner account.'}
                </p>
            </section>
        </div>
    )
}

function SignIn({ session, error, returnTo, onSignedIn }: { session: SessionInfo; error?: string; returnTo: string | null; onSignedIn: () => void }) {
    const [subject, setSubject] = useState('')
    const [password, setPassword] = useState('')
    const [failure, setFailure] = useState(error ?? '')
    const [busy, setBusy] = useState(false)
    const submit = async (event: FormEvent) => {
        event.preventDefault()
        setBusy(true); setFailure('')
        try {
            const response = await fetch(session.setup ? '/api/setup' : '/api/login', {
                method: 'POST',
                headers: { 'content-type': 'application/json' },
                body: JSON.stringify({ subject, password }),
            })
            if (!response.ok) {
                // Setup refuses for reasons sign-in never has — a short password, a link that
                // expired — and the launcher says which. Calling them all "wrong password" left a
                // new owner retrying a form that could never succeed.
                const said = session.setup && response.status !== 429 && response.status !== 503
                    ? (await response.text()).trim() : ''
                setFailure(
                    said ? said
                    : response.status === 429 ? 'Too many failed sign-ins — wait a few minutes.'
                    : response.status === 403 ? 'This account is refused — disabled, revoked, or the request looked cross-site.'
                    : response.status === 503 ? 'The launcher could not read its accounts — try again shortly.'
                    : 'Wrong subject or password.')
                return
            }
            // A 200 whose cookie the browser drops (a Secure cookie over plain http through a
            // port-forward is the classic) used to loop silently: the form re-rendered, cleared,
            // and nothing ever happened. Verify the session actually stuck and say so if not.
            const after = await readSession()
            if (after === 'unreachable' || !after.authenticated) {
                setFailure('Signed in, but the session cookie did not stick — open the console at the launcher’s public_url (a Secure cookie never survives plain http).')
                return
            }
            onSignedIn()
        } catch {
            setFailure('The launcher did not answer.')
        } finally {
            setBusy(false)
        }
    }
    const tooShort = session.setup === true && password.length > 0 && password.length < MIN_PASSWORD_LENGTH
    const providers = session.providers ?? []
    // A redirect sign-in that bounced lands back here with a reason. Read once and cleared from
    // the URL, so a reload does not re-accuse someone who has since signed in.
    const [bounced, setBounced] = useState(() => new URLSearchParams(location.search).get('signin') ?? '')
    useEffect(() => {
        if (!bounced) return
        const url = new URL(location.href)
        url.searchParams.delete('signin')
        history.replaceState(null, '', url.pathname + url.search)
    }, [bounced])
    const refusal = bounced ? (SIGNIN_REFUSALS[bounced] ?? 'That sign-in did not complete.') : ''
    // The developer sign-in (ADR 0167): opened by its button, or by the launcher redirecting here
    // with `?developer=` from the application's own sign-in screen.
    const [developer, setDeveloper] = useState(() => developerMode(location.search))
    useEffect(() => {
        if (!developer) return
        const url = new URL(location.href)
        url.searchParams.delete('developer')
        history.replaceState(null, '', url.pathname + url.search)
    }, [developer])
    if (developer && providers.some((provider) => provider.kind === 'developer'))
        return <DeveloperSignIn application={developer === 'application'} returnTo={returnTo} onBack={() => setDeveloper(null)} />
    // With a `return_to`, a redirect sign-in is the application's and finishes there.
    const loginHref = (name: string) =>
        `/api/auth/login/${encodeURIComponent(name)}${returnTo ? `?application=true&return_to=${encodeURIComponent(returnTo)}` : ''}`
    return (
        <div className="gate">
            <form className="gatePanel" onSubmit={submit}>
                <GateBrand />
                <h1>{session.setup ? 'Create your owner account' : 'Sign in'}</h1>
                {session.setup && <p className="gateNote">Connect your account to become the application owner.</p>}
                {refusal && <p className="gateError" role="alert">{refusal}</p>}
                {providers.length > 0 && <div className="gateProviders">
                    {providers.map((provider) => provider.kind === 'developer' ? (
                        <button key={provider.name} type="button" className="btn gateProvider" onClick={() => { setBounced(''); setDeveloper(returnTo ? 'application' : 'console') }}>
                            Continue with {provider.display_name}
                        </button>
                    ) : provider.configured ? (
                        // A plain navigation, not fetch: the launcher answers with a 302 to the
                        // issuer and the browser has to follow it.
                        <a key={provider.name} className="btn gateProvider" href={loginHref(provider.name)} onClick={() => setBounced('')}>
                            Continue with {provider.display_name}
                        </a>
                    ) : (
                        // Declared in config.toml but unfinished. Shown, not hidden: an operator
                        // who wrote it there should see why it does nothing.
                        <span key={provider.name} className="btn gateProvider disabled" title={`This launcher's config.toml declares ${provider.name} but sets no ${provider.missing}.`} aria-disabled="true">
                            {provider.display_name} — needs {provider.missing}
                        </span>
                    ))}
                </div>}
                {providers.length > 0 && (session.password_login || session.setup) && <p className="gateOr"><span>or</span></p>}
                {!(session.password_login || session.setup) ? null : <>
                <label><span>Email</span>
                    <input autoFocus autoComplete="username" value={subject} onChange={(e) => setSubject(e.target.value)} placeholder="you@company.com" />
                </label>
                <label><span>Password</span>
                    <input type="password" autoComplete={session.setup ? 'new-password' : 'current-password'} value={password} onChange={(e) => setPassword(e.target.value)} aria-invalid={tooShort} />
                    {tooShort && <em className="gateError">At least {MIN_PASSWORD_LENGTH} characters.</em>}
                </label>
                {failure && <p className="gateError" role="alert">{failure}</p>}
                <button className="btn primary gatePrimary" disabled={busy || !subject || !password || tooShort}>{busy ? 'Please wait…' : session.setup ? 'Create owner account' : 'Sign in'}</button>
                </>}
            </form>
        </div>
    )
}

/** The forced first change: the launcher answers 409 everywhere else until this succeeds. */
function ChangePasswordForm({ subject, onDone, onSignOut }: { subject: string; onDone: () => void; onSignOut: () => void }) {
    const [current, setCurrent] = useState('')
    const [next, setNext] = useState('')
    const [confirm, setConfirm] = useState('')
    const [failure, setFailure] = useState('')
    /** The 205 arm: the password changed, but the launcher could not mint the replacement session. */
    const [changedSignedOut, setChangedSignedOut] = useState(false)
    const [busy, setBusy] = useState(false)
    const mismatch = confirm.length > 0 && next !== confirm
    const tooShort = next.length > 0 && next.length < MIN_PASSWORD_LENGTH
    const submit = async (event: FormEvent) => {
        event.preventDefault()
        setBusy(true); setFailure('')
        try {
            const response = await fetch('/api/password', {
                method: 'POST',
                headers: { 'content-type': 'application/json' },
                body: JSON.stringify({ current_password: current, new_password: next }),
            })
            if (!response.ok) {
                setFailure(response.status === 403 ? 'The current password is wrong.' : (await response.text()).trim() || `${response.status}`)
                return
            }
            // 205 is a success the gate must not treat as one. The launcher changed the password
            // and then failed to mint the replacement session, so re-reading `/session` here would
            // find none and drop the operator at the sign-in form with no account of what became
            // of the password they just set — which is the confusion the launcher wrote this status
            // to prevent. Say it, and let them sign in with the new secret.
            if (response.status === 205) {
                setChangedSignedOut(true)
                return
            }
            onDone()
        } catch {
            setFailure('The launcher did not answer.')
        } finally {
            setBusy(false)
        }
    }
    if (changedSignedOut)
        return (
            <div className="gate">
                <section className="gatePanel">
                    <GateBrand />
                    <h1>Password changed — sign in again</h1>
                    <p className="gateNote">The new password for <b>{subject}</b> is saved. The launcher could not carry your session across the change, so sign in with it now.</p>
                    <button className="btn primary gatePrimary" onClick={onDone}>Go to sign-in</button>
                </section>
            </div>
        )
    return (
        <div className="gate">
            <form className="gatePanel" onSubmit={submit}>
                <GateBrand />
                <h1>Choose your password</h1>
                <p className="gateNote">The password for <b>{subject}</b> was set for you. Pick your own before anything else — the launcher holds every other door shut until you do.</p>
                <label><span>Current password</span>
                    <input type="password" autoFocus autoComplete="current-password" value={current} onChange={(e) => setCurrent(e.target.value)} />
                </label>
                <label><span>New password</span>
                    <input type="password" autoComplete="new-password" value={next} onChange={(e) => setNext(e.target.value)} aria-invalid={tooShort} />
                    {tooShort && <em className="gateError">At least {MIN_PASSWORD_LENGTH} characters.</em>}
                </label>
                <label><span>Repeat it</span>
                    <input type="password" autoComplete="new-password" value={confirm} onChange={(e) => setConfirm(e.target.value)} aria-invalid={mismatch} />
                    {mismatch && <em className="gateError">The two do not match.</em>}
                </label>
                {failure && <p className="gateError" role="alert">{failure}</p>}
                <button className="btn primary gatePrimary" disabled={busy || !current || !next || next !== confirm || tooShort}>{busy ? 'Saving…' : 'Set password'}</button>
                <button type="button" className="btn quiet gateQuiet" onClick={onSignOut}>Sign out</button>
            </form>
        </div>
    )
}
