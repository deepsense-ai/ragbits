import { Fragment, useCallback, useEffect, useId, useRef, useState } from 'react'
import { signOut } from '@ragbits/agui'
import { returnToFor } from '../returnTo'

type Status =
    | 'checking'
    | 'signed-out'
    | 'must-change-password'
    | 'signed-in'
    | 'deactivated'

interface AuthorizeResponse {
    authorize_url: string
}

interface CheckResult {
    status: Status
    userId?: string
    username?: string
    definitive: boolean
}

interface UserResponse {
    user_id?: string
    username?: string
    must_change_password?: boolean
}

/** The legacy shape: `/api/config`'s `authentication.auth_types`, which names *flows* rather than
 *  providers. Still read as a fallback — see {@link providersFrom}. */
const OAUTH2 = 'oauth2'
const PASSWORD = 'password'

/** One provider as the gate renders it, mirroring `authentication.providers`. */
interface Provider {
    name: string
    displayName: string
    kind: 'redirect' | 'credentials'
}

/**
 * What to render, from whichever shape the server speaks.
 *
 * `authentication.providers` is the real answer and names each provider, so two redirect providers
 * become two buttons. A server that predates it reports only `auth_types`, which names flows — at
 * most one redirect flow, and `'oauth2'` could only ever have meant Google there, so that is what
 * it becomes. Reconstructing the old shape here rather than branching at each render site keeps the
 * screen below written against one thing.
 */
function providersFrom(
    authProviders: Provider[] | undefined,
    authTypes: string[]
): Provider[] {
    if (authProviders?.length) return authProviders
    return [
        ...(authTypes.includes(OAUTH2)
            ? [
                  {
                      name: 'google',
                      displayName: 'Google',
                      kind: 'redirect' as const,
                  },
              ]
            : []),
        ...(authTypes.includes(PASSWORD)
            ? [
                  {
                      name: PASSWORD,
                      displayName: 'Email address and password',
                      kind: 'credentials' as const,
                  },
              ]
            : []),
    ]
}

/** Shown for every failed sign-in, whatever the server said. The backend already answers a wrong
 *  password and an unknown username identically on purpose (it would otherwise be an oracle for
 *  which local accounts exist); echoing its `detail` verbatim would be the place that gave that
 *  back, and it is also where a raw 500 body would end up on screen. */
const SIGN_IN_FAILED = 'That username and password did not match.'
const UNAVAILABLE = 'Sign-in is unavailable right now — please try again shortly.'

/** The login named a provider this server will not verify a password with: unknown to it (404), or
 *  served but by a redirect flow, or one of several with no name to choose between (400). None of
 *  those are about the credentials that were typed, and none of them get better by trying again —
 *  it is this client that is wrong, usually a bundle cached from before the server's providers
 *  changed. So it says neither "wrong password" (false, and an invitation to retype a correct one
 *  forever) nor "try again shortly" (also false — the server is up and answering correctly). */
const MISCONFIGURED =
    'Could not determine the sign-in method — contact your administrator.'

/** How often a signed-in browser re-asks whether it is still admitted. An operator's
 *  deactivation is not worth a page reload to notice, and it costs one indexed point read on
 *  the server — but it is also not urgent enough to poll tightly. Focus and tab visibility
 *  trigger the same check, which is what covers the realistic case: the deactivation happens
 *  while this tab sits in the background. */
const RECHECK_INTERVAL_MS = 60_000

const FIELD_CLASS =
    'w-full rounded-md border border-line bg-surface px-3 py-2 text-sm text-ink placeholder:text-ink-faint focus-visible:outline-2 focus-visible:outline-offset-[-1px] focus-visible:outline-accent'

/**
 * Gates the full-variant chat behind whichever sign-in the server offers.
 *
 * On mount, checks `GET /api/auth/user` (with `credentials: 'include'`, so the session cookie — if
 * any — is sent). `200` renders `children` (the actual chat); anything else (typically `401`)
 * renders a sign-in screen instead, built from `authTypes`: a "Sign in with Google" button that
 * asks the backend for a real authorize URL (passing this page's own URL as `return_to`, so the
 * OAuth2 callback sends the browser back here rather than stranding it on the bare API — see
 * `rb2.config.validate_return_to`), a local username/password form, or both.
 *
 * A `200` that reports `must_change_password` is **not** signed in as far as this gate is
 * concerned. It means an administrator provisioned the account with a password they chose and know
 * so the account is not really the holder's until they replace it — the change
 * form is shown in place of the app, not alongside it. The server does not enforce this beyond
 * reporting it; this is the enforcement, which is why it gates rather than nags.
 *
 * Only used for the full/standalone variant with no `token` prop — the embedded-widget case
 * authenticates via that token instead and is never gated here.
 */
export function SignInGate({
    apiUrl,
    authTypes,
    authProviders,
    children,
    onSessionChange,
    onIdentity,
    onUsername,
}: {
    apiUrl: string
    /** Defaults to the Google flow: a server that reports sign-in is on but names no types is one
     *  that predates `auth_types`, and Google was the only thing it could have meant. */
    authTypes?: string[]
    /** `/api/config`'s `authentication.providers`. Takes precedence over `authTypes` when the
     *  server sends it; empty or absent falls back to `authTypes`. */
    authProviders?: Provider[]
    children: React.ReactNode
    /** Clear host-owned private state before admitting another cookie session. */
    onSessionChange?: () => void
    /** Who is admitted, after every verified answer: their user id, or null when nobody is (signed
     *  out, deactivated, a password to change, or a server that names no user). Called after
     *  `onSessionChange`, never on a network failure. */
    onIdentity?: (userId: string | null) => void
    /** Who to name in the account row: the signed-in username, or null. Same timing as `onIdentity`. */
    onUsername?: (username: string | null) => void
}) {
    const [status, setStatus] = useState<Status>('checking')
    const [sessionKey, setSessionKey] = useState(0)
    const previous = useRef<{ initialized: boolean; active: boolean; userId?: string }>({ initialized: false, active: false })
    const latestSessionChange = useRef(onSessionChange)
    latestSessionChange.current = onSessionChange
    const latestIdentity = useRef(onIdentity)
    latestIdentity.current = onIdentity
    const latestUsername = useRef(onUsername)
    latestUsername.current = onUsername
    const mounted = useRef(true)
    useEffect(() => {
        mounted.current = true
        return () => { mounted.current = false }
    }, [])
    const applyCheck = useCallback((result: CheckResult) => {
        if (!mounted.current) return
        const active = result.status === 'signed-in'
        if (previous.current.initialized && (active !== previous.current.active || (active && result.userId !== previous.current.userId))) {
            latestSessionChange.current?.()
            setSessionKey(key => key + 1)
        }
        previous.current = { initialized: true, active, userId: result.userId }
        if (result.definitive) {
            latestIdentity.current?.(active ? result.userId ?? null : null)
            latestUsername.current?.(active ? result.username ?? null : null)
        }
        setStatus(result.status)
    }, [])

    const check = useCallback(async (): Promise<CheckResult> => {
        try {
            const res = await fetch(`${apiUrl}/api/auth/user`, {
                credentials: 'include',
            })
            // 403 is the server saying the credential is fine and the *person* is not — an
            // operator switched the account off (`ragbits_auth.identity`). Sending them to the
            // sign-in screen would be a lie: signing in again lands straight back here.
            if (res.status === 403) return { status: 'deactivated', definitive: true }
            if (!res.ok) return { status: 'signed-out', definitive: res.status === 401 }
            const user = (await res.json()) as UserResponse
            return {
                status: user.must_change_password === true ? 'must-change-password' : 'signed-in',
                userId: typeof user.user_id === 'string' ? user.user_id : undefined,
                username: typeof user.username === 'string' ? user.username : undefined,
                definitive: true,
            }
        } catch {
            return { status: 'signed-out', definitive: false }
        }
    }, [apiUrl])

    useEffect(() => {
        let cancelled = false
        void check().then((next) => {
            if (!cancelled) applyCheck(next)
        })
        return () => {
            cancelled = true
        }
    }, [check, applyCheck])

    // A deactivation lands mid-session, not at a sign-in: the browser is already inside the app
    // when the operator flips the switch. Ask again when the tab comes back to the foreground —
    // the common shape, since the change is made in another window — and on a slow interval for a
    // tab nobody leaves.
    //
    // Only verified responses revoke/change an admitted session; network failures keep it intact.
    useEffect(() => {
        if (status !== 'signed-in') return
        let cancelled = false
        let pending = false
        const revalidate = () => {
            if (pending || document.visibilityState === 'hidden') return
            pending = true
            void check().then((next) => {
                if (!cancelled && next.definitive) applyCheck(next)
            }).finally(() => { pending = false })
        }
        const timer = setInterval(revalidate, RECHECK_INTERVAL_MS)
        window.addEventListener('focus', revalidate)
        document.addEventListener('visibilitychange', revalidate)
        return () => {
            cancelled = true
            clearInterval(timer)
            window.removeEventListener('focus', revalidate)
            document.removeEventListener('visibilitychange', revalidate)
        }
    }, [status, check, applyCheck])

    if (status === 'checking') {
        return (
            <div className="flex h-full flex-1 items-center justify-center">
                <span
                    aria-hidden
                    className="size-2 animate-pulse rounded-full bg-ink-faint"
                />
            </div>
        )
    }

    if (status === 'must-change-password') {
        return (
            <ChangePassword
                apiUrl={apiUrl}
                onChanged={() => void check().then(applyCheck)}
            />
        )
    }

    if (status === 'signed-out') {
        return (
            <SignedOut
                apiUrl={apiUrl}
                providers={providersFrom(authProviders, authTypes ?? [OAUTH2])}
                onSignedIn={() => void check().then(applyCheck)}
                onDeactivated={() => applyCheck({ status: 'deactivated', definitive: true })}
            />
        )
    }

    if (status === 'deactivated') {
        return <Deactivated apiUrl={apiUrl} onSignedOut={() => void check().then(applyCheck)} />
    }

    return <Fragment key={sessionKey}>{children}</Fragment>
}

/**
 * The dialog an account switched off runs into — at sign-in, or mid-session on the next re-check.
 *
 * Deliberately not dismissable: no close button, no Escape, no click-through on the backdrop. There
 * is nothing behind it this person may still do, and a modal they can wave away would suggest
 * otherwise. The one action is signing out, which returns them to the sign-in screen — and to the
 * issuer's own sign-out first, when it keeps a session of its own ({@link signOut}).
 *
 * It says who to ask rather than why. The reason an operator had is theirs to give: the project's
 * record holds no note this screen could read, and inventing one here — "for inactivity", "by an
 * administrator" — would be a guess shown to the one person it matters to.
 */
function Deactivated({
    apiUrl,
    onSignedOut,
}: {
    apiUrl: string
    onSignedOut: () => void
}) {
    const titleId = useId()
    const buttonRef = useRef<HTMLButtonElement>(null)
    const [busy, setBusy] = useState(false)

    // The dialog is the whole surface and this button is its only control: focusing it announces
    // the dialog to a screen reader and leaves Tab nowhere else to go, so no focus trap is needed.
    useEffect(() => {
        buttonRef.current?.focus()
    }, [])

    const leave = async () => {
        if (busy) return
        setBusy(true)
        try {
            const signOutUrl = await signOut(apiUrl)
            if (signOutUrl) {
                // A navigation, not a fetch: ending the session at the issuer means the browser
                // presenting its cookie there (ADR 0051).
                window.location.assign(signOutUrl)
                return
            }
            onSignedOut()
        } finally {
            setBusy(false)
        }
    }

    return (
        <div className="agui-scrim absolute inset-0 z-30 flex items-center justify-center bg-ink/40 p-4">
            <div
                role="alertdialog"
                aria-modal="true"
                aria-labelledby={titleId}
                className="agui-pop w-full max-w-sm rounded-lg border border-line bg-paper p-6 text-center shadow-lg"
            >
                <h2
                    id={titleId}
                    className="font-serif text-lg font-semibold text-ink"
                >
                    Your account has been deactivated
                </h2>
                <p className="mt-3 text-sm text-ink-muted">
                    You no longer have access to this workspace. Contact the IT
                    team to receive the reason.
                </p>
                <button
                    ref={buttonRef}
                    type="button"
                    onClick={() => void leave()}
                    disabled={busy}
                    className="agui-button mt-5 w-full"
                    data-variant="solid"
                >
                    {busy ? 'Signing out…' : 'Back to sign in'}
                </button>
            </div>
        </div>
    )
}

/** The sign-in screen. A component of its own so it can hold form and error state (hooks can't
 *  live in the conditional branches above). */
function SignedOut({
    apiUrl,
    providers,
    onSignedIn,
    onDeactivated,
}: {
    apiUrl: string
    providers: Provider[]
    onSignedIn: () => void
    /** A login refused because the account is switched off — the gate answers that with the
     *  dialog, not with a line of red text under the form. */
    onDeactivated: () => void
}) {
    const [error, setError] = useState<string | null>(null)
    const credentialsProviders = providers.filter(
        (p) => p.kind === 'credentials'
    )
    const offersPassword = credentialsProviders.length > 0
    const redirectProviders = providers.filter((p) => p.kind === 'redirect')

    const signInWith = async (name: string) => {
        setError(null)
        try {
            const returnTo = encodeURIComponent(returnToFor(apiUrl))
            const res = await fetch(
                `${apiUrl}/api/auth/authorize/${encodeURIComponent(name)}?return_to=${returnTo}`,
                { credentials: 'include' }
            )
            if (!res.ok) {
                // e.g. a 503 while auth is (re)configured — the button must not just do nothing.
                setError(UNAVAILABLE)
                return
            }
            const { authorize_url } = (await res.json()) as AuthorizeResponse
            window.location.href = authorize_url
        } catch {
            setError(UNAVAILABLE)
        }
    }

    return (
        <div className="flex h-full flex-1 flex-col items-center justify-center gap-4 px-6 text-center">
            <h1 className="max-w-sm font-serif text-[22px] leading-snug font-semibold text-balance">
                Sign in to start chatting
            </h1>
            <p className="max-w-sm text-sm text-ink-muted">
                Your conversations are tied to your account.
            </p>

            {offersPassword && (
                <PasswordForm
                    apiUrl={apiUrl}
                    providers={credentialsProviders}
                    onSignedIn={onSignedIn}
                    onDeactivated={onDeactivated}
                    onError={setError}
                />
            )}

            {offersPassword && redirectProviders.length > 0 && (
                <div className="flex w-full max-w-xs items-center gap-3">
                    <span className="h-px flex-1 bg-line" />
                    <span className="text-xs text-ink-faint">or</span>
                    <span className="h-px flex-1 bg-line" />
                </div>
            )}

            {redirectProviders.map((provider) => (
                <button
                    key={provider.name}
                    type="button"
                    onClick={() => void signInWith(provider.name)}
                    className="agui-button"
                    data-variant={offersPassword ? 'bordered' : 'solid'}
                >
                    Sign in with {provider.displayName}
                </button>
            ))}

            {error && (
                <p role="alert" className="max-w-sm text-sm text-alert">
                    {error}
                </p>
            )}
        </div>
    )
}

/** The username/password half of the sign-in screen.
 *
 *  It posts the provider's `name`, never leaving the server to infer which directory holds the
 *  secret. The server resolves an omitted name only while exactly one credentials provider is
 *  registered, so sending it is what keeps this form working the day a project serves two — and it
 *  is also what stops the same order-dependence the server fix removed from reappearing here, as
 *  "whatever `providers` listed first" (retired record 0053; current contract: ADR 0195).
 *
 *  The picker below is rendered off `providers.length`, deliberately, rather than off a flag: the
 *  gate already reads `authentication.providers`, so the condition cannot drift from what the
 *  server advertises. */
function PasswordForm({
    apiUrl,
    providers,
    onSignedIn,
    onDeactivated,
    onError,
}: {
    apiUrl: string
    /** Every `credentials` provider this server offers, in the order it offers them. Never empty —
     *  the caller renders this form only when there is one. */
    providers: Provider[]
    onSignedIn: () => void
    onDeactivated: () => void
    onError: (message: string | null) => void
}) {
    const [username, setUsername] = useState('')
    const [password, setPassword] = useState('')
    // The first offered provider is the default, and this state is what a submit reads — so a
    // failed login re-renders without silently reverting the user's choice to it.
    const [provider, setProvider] = useState(providers[0].name)
    const [busy, setBusy] = useState(false)

    const submit = async (event: React.FormEvent) => {
        event.preventDefault()
        if (busy) return
        setBusy(true)
        onError(null)
        try {
            const res = await fetch(`${apiUrl}/api/auth/login`, {
                method: 'POST',
                credentials: 'include',
                headers: { 'content-type': 'application/json' },
                // The launcher reads subject. Standalone application providers read username.
                body: JSON.stringify({ subject: username, username, password, provider }),
            })
            if (res.ok) {
                // Re-read `/api/auth/user` rather than trusting this response: it is the same
                // question the gate asks on mount, and it is what decides whether a forced
                // password change stands between this user and the app.
                setPassword('')
                onSignedIn()
                return
            }
            // 403 is the right password for an account an operator switched off — the one
            // refusal that is not about this attempt at all, so it gets the dialog rather than a
            // line under the form the user would reasonably try to correct.
            if (res.status === 403) {
                onDeactivated()
                return
            }
            // 429 is the one remaining refusal worth spelling out — "wrong password" is actively
            // misleading when the window is spent, and the user's only useful action is to wait.
            // 400/404 are the provider this request named being unusable (retired record 0053; current contract: ADR 0195), which is this
            // client's fault rather than the typist's — see MISCONFIGURED.
            onError(
                res.status === 429
                    ? 'Too many attempts — please wait a few minutes and try again.'
                    : res.status === 400 || res.status === 404
                      ? MISCONFIGURED
                      : res.status >= 500 || res.status === 503
                        ? UNAVAILABLE
                        : SIGN_IN_FAILED
            )
        } catch {
            onError(UNAVAILABLE)
        } finally {
            setBusy(false)
        }
    }

    return (
        <form
            onSubmit={(event) => void submit(event)}
            className="flex w-full max-w-xs flex-col gap-2 text-left"
        >
            {providers.length > 1 && (
                <select
                    name="provider"
                    aria-label="Sign in with"
                    value={provider}
                    onChange={(event) => setProvider(event.target.value)}
                    className={FIELD_CLASS}
                >
                    {providers.map((option) => (
                        <option key={option.name} value={option.name}>
                            {option.displayName}
                        </option>
                    ))}
                </select>
            )}
            <input
                type="text"
                name="username"
                value={username}
                onChange={(event) => setUsername(event.target.value)}
                placeholder="Username"
                aria-label="Username"
                autoComplete="username"
                autoCapitalize="none"
                autoCorrect="off"
                spellCheck={false}
                required
                className={FIELD_CLASS}
            />
            <input
                type="password"
                name="password"
                value={password}
                onChange={(event) => setPassword(event.target.value)}
                placeholder="Password"
                aria-label="Password"
                autoComplete="current-password"
                required
                className={FIELD_CLASS}
            />
            <button
                type="submit"
                disabled={busy}
                className="agui-button"
                data-variant="solid"
            >
                {busy ? 'Signing in…' : 'Sign in'}
            </button>
        </form>
    )
}

/** Shown instead of the app for a local account whose password an administrator chose. */
function ChangePassword({
    apiUrl,
    onChanged,
}: {
    apiUrl: string
    onChanged: () => void
}) {
    const [current, setCurrent] = useState('')
    const [next, setNext] = useState('')
    const [confirm, setConfirm] = useState('')
    const [error, setError] = useState<string | null>(null)
    const [busy, setBusy] = useState(false)

    const submit = async (event: React.FormEvent) => {
        event.preventDefault()
        if (busy) return
        // Checked here as well as on the server because only the browser has both values — the
        // confirmation field is never sent, so a typo would otherwise become the new password.
        if (next !== confirm) {
            setError('The new passwords do not match.')
            return
        }
        setBusy(true)
        setError(null)
        try {
            const res = await fetch(`${apiUrl}/api/auth/password`, {
                method: 'POST',
                credentials: 'include',
                headers: { 'content-type': 'application/json' },
                body: JSON.stringify({
                    current_password: current,
                    new_password: next,
                }),
            })
            if (res.ok) {
                onChanged()
                return
            }
            if (res.status === 401) {
                setError('Your current password is incorrect.')
            } else if (res.status === 422) {
                // The server owns the length floor, so it says what it is rather than this file
                // keeping a second copy that can drift from `credentials.MIN_PASSWORD_LENGTH`.
                const body = (await res.json().catch(() => null)) as {
                    detail?: unknown
                } | null
                setError(
                    typeof body?.detail === 'string'
                        ? body.detail
                        : 'That password was rejected.'
                )
            } else {
                setError(UNAVAILABLE)
            }
        } catch {
            setError(UNAVAILABLE)
        } finally {
            setBusy(false)
        }
    }

    return (
        <div className="flex h-full flex-1 flex-col items-center justify-center gap-4 px-6 text-center">
            <h1 className="max-w-sm font-serif text-[22px] leading-snug font-semibold text-balance">
                Choose your own password
            </h1>
            <p className="max-w-sm text-sm text-ink-muted">
                Your account was set up with a password an administrator chose.
                Replace it before you continue.
            </p>
            <form
                onSubmit={(event) => void submit(event)}
                className="flex w-full max-w-xs flex-col gap-2 text-left"
            >
                <input
                    type="password"
                    value={current}
                    onChange={(event) => setCurrent(event.target.value)}
                    placeholder="Current password"
                    aria-label="Current password"
                    autoComplete="current-password"
                    required
                    className={FIELD_CLASS}
                />
                <input
                    type="password"
                    value={next}
                    onChange={(event) => setNext(event.target.value)}
                    placeholder="New password"
                    aria-label="New password"
                    autoComplete="new-password"
                    required
                    className={FIELD_CLASS}
                />
                <input
                    type="password"
                    value={confirm}
                    onChange={(event) => setConfirm(event.target.value)}
                    placeholder="Confirm new password"
                    aria-label="Confirm new password"
                    autoComplete="new-password"
                    required
                    className={FIELD_CLASS}
                />
                <button
                    type="submit"
                    disabled={busy}
                    className="agui-button"
                    data-variant="solid"
                >
                    {busy ? 'Saving…' : 'Set password'}
                </button>
            </form>
            {error && (
                <p role="alert" className="max-w-sm text-sm text-alert">
                    {error}
                </p>
            )}
        </div>
    )
}
