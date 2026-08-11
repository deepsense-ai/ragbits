import { useEffect, useState } from 'react'

type Status = 'checking' | 'signed-out' | 'signed-in'

interface AuthorizeResponse {
    authorize_url: string
}

/**
 * Gates the full-variant chat behind Google OAuth2 cookie-session login.
 *
 * On mount, checks `GET /api/auth/user` (with `credentials: 'include'`, so the session cookie —
 * if any — is sent). `200` renders `children` (the actual chat); anything else (typically `401`)
 * renders a "Sign in with Google" screen instead. Clicking it asks the backend for a real
 * authorize URL (passing this page's own URL as `return_to`, so the OAuth2 callback sends the
 * browser back here rather than stranding it on the bare API — see
 * `rb2.auth.config.validate_return_to`) and does a full-page redirect to Google.
 *
 * Only used for the full/standalone variant with no `token` prop — the embedded-widget case
 * authenticates via that token instead and is never gated here.
 */
export function SignInGate({
    apiUrl,
    children,
}: {
    apiUrl: string
    children: React.ReactNode
}) {
    const [status, setStatus] = useState<Status>('checking')

    useEffect(() => {
        let cancelled = false
        fetch(`${apiUrl}/api/auth/user`, { credentials: 'include' })
            .then((res) => {
                if (!cancelled) setStatus(res.ok ? 'signed-in' : 'signed-out')
            })
            .catch(() => {
                if (!cancelled) setStatus('signed-out')
            })
        return () => {
            cancelled = true
        }
    }, [apiUrl])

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

    if (status === 'signed-out') {
        return <SignedOut apiUrl={apiUrl} />
    }

    return <>{children}</>
}

/** The "Sign in with Google" screen. A component of its own so it can hold an error state (a hook
 *  can't live in the conditional branch above). */
function SignedOut({ apiUrl }: { apiUrl: string }) {
    const [error, setError] = useState<string | null>(null)

    const signIn = async () => {
        setError(null)
        try {
            const returnTo = encodeURIComponent(window.location.href)
            const res = await fetch(
                `${apiUrl}/api/auth/authorize/google?return_to=${returnTo}`,
                { credentials: 'include' }
            )
            if (!res.ok) {
                // e.g. a 503 while auth is (re)configured — the button must not just do nothing.
                setError('Sign-in is unavailable right now — please try again shortly.')
                return
            }
            const { authorize_url } = (await res.json()) as AuthorizeResponse
            window.location.href = authorize_url
        } catch {
            setError('Sign-in is unavailable right now — please try again shortly.')
        }
    }

    return (
        <div className="flex h-full flex-1 flex-col items-center justify-center gap-4 px-6 text-center">
            <h1 className="max-w-sm font-serif text-[22px] leading-snug font-semibold text-balance">
                Sign in to start chatting
            </h1>
            <p className="max-w-sm text-sm text-ink-muted">
                This app authenticates over Google — your conversations are tied to your account.
            </p>
            <button
                type="button"
                onClick={() => void signIn()}
                className="rounded-full border border-line bg-surface px-4 py-2 text-sm font-medium text-ink hover:border-accent hover:text-accent focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
            >
                Sign in with Google
            </button>
            {error && (
                <p role="alert" className="max-w-sm text-sm text-alert">
                    {error}
                </p>
            )}
        </div>
    )
}
