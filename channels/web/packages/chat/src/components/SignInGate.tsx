import { useCallback, useEffect, useState } from 'react'

type Status = 'checking' | 'signed-out' | 'must-change-password' | 'signed-in'

interface AuthorizeResponse {
    authorize_url: string
}

interface UserResponse {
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
                      displayName: 'Username and password',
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
}: {
    apiUrl: string
    /** Defaults to the Google flow: a server that reports sign-in is on but names no types is one
     *  that predates `auth_types`, and Google was the only thing it could have meant. */
    authTypes?: string[]
    /** `/api/config`'s `authentication.providers`. Takes precedence over `authTypes` when the
     *  server sends it; empty or absent falls back to `authTypes`. */
    authProviders?: Provider[]
    children: React.ReactNode
}) {
    const [status, setStatus] = useState<Status>('checking')

    const check = useCallback(async (): Promise<Status> => {
        try {
            const res = await fetch(`${apiUrl}/api/auth/user`, {
                credentials: 'include',
            })
            if (!res.ok) return 'signed-out'
            const user = (await res.json()) as UserResponse
            return user.must_change_password === true
                ? 'must-change-password'
                : 'signed-in'
        } catch {
            return 'signed-out'
        }
    }, [apiUrl])

    useEffect(() => {
        let cancelled = false
        void check().then((next) => {
            if (!cancelled) setStatus(next)
        })
        return () => {
            cancelled = true
        }
    }, [check])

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
                onChanged={() => void check().then(setStatus)}
            />
        )
    }

    if (status === 'signed-out') {
        return (
            <SignedOut
                apiUrl={apiUrl}
                providers={providersFrom(authProviders, authTypes ?? [OAUTH2])}
                onSignedIn={() => void check().then(setStatus)}
            />
        )
    }

    return <>{children}</>
}

/** The sign-in screen. A component of its own so it can hold form and error state (hooks can't
 *  live in the conditional branches above). */
function SignedOut({
    apiUrl,
    providers,
    onSignedIn,
}: {
    apiUrl: string
    providers: Provider[]
    onSignedIn: () => void
}) {
    const [error, setError] = useState<string | null>(null)
    const offersPassword = providers.some((p) => p.kind === 'credentials')
    const redirectProviders = providers.filter((p) => p.kind === 'redirect')

    const signInWith = async (name: string) => {
        setError(null)
        try {
            const returnTo = encodeURIComponent(window.location.href)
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
                    onSignedIn={onSignedIn}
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

function PasswordForm({
    apiUrl,
    onSignedIn,
    onError,
}: {
    apiUrl: string
    onSignedIn: () => void
    onError: (message: string | null) => void
}) {
    const [username, setUsername] = useState('')
    const [password, setPassword] = useState('')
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
                body: JSON.stringify({ username, password }),
            })
            if (res.ok) {
                // Re-read `/api/auth/user` rather than trusting this response: it is the same
                // question the gate asks on mount, and it is what decides whether a forced
                // password change stands between this user and the app.
                setPassword('')
                onSignedIn()
                return
            }
            // 429 is the one refusal worth spelling out — "wrong password" is actively misleading
            // when the window is spent, and the user's only useful action is to wait.
            onError(
                res.status === 429
                    ? 'Too many attempts — please wait a few minutes and try again.'
                    : res.status === 403
                      ? 'This account has been disabled. Contact an administrator.'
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
