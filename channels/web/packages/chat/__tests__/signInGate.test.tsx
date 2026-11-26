import {
    cleanup,
    fireEvent,
    render,
    screen,
    waitFor,
} from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { SignInGate } from '../src/components/SignInGate'

/**
 * Focus the window until `assertion` holds. The gate attaches its focus listener in an effect that
 * can run after the children are on screen, so a single focus right after they appear can be missed.
 */
async function refocusUntil(assertion: () => void) {
    await waitFor(() => {
        fireEvent.focus(window)
        assertion()
    })
}

afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
})

const json = (body: unknown, status = 200) =>
    ({
        ok: status >= 200 && status < 300,
        status,
        json: async () => body,
    }) as Response

/** Two credentials providers, as a server that serves both describes them. */
const TWO_CREDENTIALS = [
    {
        name: 'password',
        displayName: 'Email address and password',
        kind: 'credentials' as const,
    },
    {
        name: 'staff',
        displayName: 'Staff directory',
        kind: 'credentials' as const,
    },
]

/** Every login request body this mock was sent, parsed — the assertion these tests are really
 *  about is which provider each one named. */
const loginBodies = (mock: { mock: { calls: unknown[][] } }) =>
    mock.mock.calls
        .filter(([url]) => String(url).includes('/api/auth/login'))
        .map(([, init]) =>
            JSON.parse(String((init as RequestInit).body))
        ) as Record<string, unknown>[]

const loginBody = (mock: { mock: { calls: unknown[][] } }) =>
    loginBodies(mock).at(-1) ?? null

describe('SignInGate', () => {
    it('shows an inline error when the authorize request fails, instead of doing nothing', async () => {
        vi.stubGlobal(
            'fetch',
            vi.fn(async (url: string) => {
                // Not signed in -> render the sign-in screen.
                if (url.includes('/api/auth/user')) {
                    return { ok: false, status: 401 } as Response
                }
                // Auth unavailable (e.g. 503 mid-deploy) -> the click must surface an error.
                return { ok: false, status: 503 } as unknown as Response
            })
        )

        render(
            <SignInGate apiUrl="http://x">
                <div>the chat</div>
            </SignInGate>
        )

        const button = await screen.findByRole('button', {
            name: /sign in with google/i,
        })
        fireEvent.click(button)

        await waitFor(() =>
            expect(screen.getByRole('alert')).toHaveTextContent(/unavailable/i)
        )
    })

    it('offers only Google when the server names no auth types', async () => {
        // A server that predates `auth_types` but reports sign-in on: Google is the only thing it
        // could have meant, so the gate must not render an empty screen.
        vi.stubGlobal(
            'fetch',
            vi.fn(async () => ({ ok: false, status: 401 }) as Response)
        )

        render(
            <SignInGate apiUrl="http://x">
                <div>the chat</div>
            </SignInGate>
        )

        expect(
            await screen.findByRole('button', { name: /sign in with google/i })
        ).toBeInTheDocument()
        expect(screen.queryByLabelText(/username/i)).not.toBeInTheDocument()
    })

    it('offers only the password form on a server with no Google client', async () => {
        vi.stubGlobal(
            'fetch',
            vi.fn(async () => ({ ok: false, status: 401 }) as Response)
        )

        render(
            <SignInGate apiUrl="http://x" authTypes={['password']}>
                <div>the chat</div>
            </SignInGate>
        )

        expect(await screen.findByLabelText(/username/i)).toBeInTheDocument()
        expect(
            screen.queryByRole('button', { name: /sign in with google/i })
        ).not.toBeInTheDocument()
    })

    it('offers both when the server advertises both', async () => {
        vi.stubGlobal(
            'fetch',
            vi.fn(async () => ({ ok: false, status: 401 }) as Response)
        )

        render(
            <SignInGate apiUrl="http://x" authTypes={['oauth2', 'password']}>
                <div>the chat</div>
            </SignInGate>
        )

        expect(await screen.findByLabelText(/username/i)).toBeInTheDocument()
        expect(
            screen.getByRole('button', { name: /sign in with google/i })
        ).toBeInTheDocument()
    })

    it('renders one button per redirect provider the server names', async () => {
        vi.stubGlobal(
            'fetch',
            vi.fn(async () => ({ ok: false, status: 401 }) as Response)
        )

        render(
            <SignInGate
                apiUrl="http://x"
                authProviders={[
                    { name: 'google', displayName: 'Google', kind: 'redirect' },
                    { name: 'entra', displayName: 'Microsoft', kind: 'redirect' },
                    {
                        name: 'password',
                        displayName: 'Email address and password',
                        kind: 'credentials',
                    },
                ]}
            >
                <div>the chat</div>
            </SignInGate>
        )

        expect(
            await screen.findByRole('button', { name: /sign in with google/i })
        ).toBeInTheDocument()
        expect(
            screen.getByRole('button', { name: /sign in with microsoft/i })
        ).toBeInTheDocument()
        expect(screen.getByLabelText(/username/i)).toBeInTheDocument()
    })

    it('asks the named provider for its authorize URL, not a hardcoded one', async () => {
        const fetched: string[] = []
        vi.stubGlobal(
            'fetch',
            vi.fn(async (url: string) => {
                fetched.push(url)
                if (url.includes('/api/auth/user'))
                    return { ok: false, status: 401 } as Response
                return json({ authorize_url: 'http://idp/go' })
            })
        )
        // jsdom refuses a real navigation; the assertion is on the URL that was asked for.
        vi.stubGlobal('location', { href: 'http://x/chat' })

        render(
            <SignInGate
                apiUrl="http://x"
                authProviders={[
                    { name: 'entra', displayName: 'Microsoft', kind: 'redirect' },
                ]}
            >
                <div>the chat</div>
            </SignInGate>
        )

        fireEvent.click(
            await screen.findByRole('button', { name: /sign in with microsoft/i })
        )

        await waitFor(() =>
            expect(
                fetched.some((url) =>
                    url.startsWith('http://x/api/auth/authorize/entra?return_to=')
                )
            ).toBe(true)
        )
    })

    it('prefers the provider list over the legacy auth types', async () => {
        // A server sending both must not render the Google button `auth_types` implies alongside
        // the providers it actually named.
        vi.stubGlobal(
            'fetch',
            vi.fn(async () => ({ ok: false, status: 401 }) as Response)
        )

        render(
            <SignInGate
                apiUrl="http://x"
                authTypes={['oauth2']}
                authProviders={[
                    { name: 'entra', displayName: 'Microsoft', kind: 'redirect' },
                ]}
            >
                <div>the chat</div>
            </SignInGate>
        )

        expect(
            await screen.findByRole('button', { name: /sign in with microsoft/i })
        ).toBeInTheDocument()
        expect(
            screen.queryByRole('button', { name: /sign in with google/i })
        ).not.toBeInTheDocument()
    })

    it('signs in with a local password and re-checks the user rather than trusting the login body', async () => {
        let signedIn = false
        const fetchMock = vi.fn(async (url: string) => {
            if (url.includes('/api/auth/user')) {
                return signedIn
                    ? json({ user_id: 'ada', must_change_password: false })
                    : ({ ok: false, status: 401 } as Response)
            }
            if (url.includes('/api/auth/login')) {
                signedIn = true
                return json({ user_id: 'ada', must_change_password: false })
            }
            throw new Error(`unexpected ${url}`)
        })
        vi.stubGlobal('fetch', fetchMock)

        render(
            <SignInGate apiUrl="http://x" authTypes={['password']}>
                <div>the chat</div>
            </SignInGate>
        )

        fireEvent.change(await screen.findByLabelText(/username/i), {
            target: { value: 'ada' },
        })
        fireEvent.change(screen.getByLabelText(/password/i), {
            target: { value: 'correct-horse-battery-staple' },
        })
        fireEvent.click(screen.getByRole('button', { name: /^sign in$/i }))

        expect(await screen.findByText('the chat')).toBeInTheDocument()
        expect(loginBody(fetchMock)).toMatchObject({ subject: 'ada', username: 'ada' })
        // The gate asked `/api/auth/user` again after the login rather than believing the login
        // response — that second read is what a forced password change rides on.
        expect(
            fetchMock.mock.calls.filter(([url]) =>
                String(url).includes('/api/auth/user')
            )
        ).toHaveLength(2)
    })

    it('says to wait when the login is throttled, rather than blaming the password', async () => {
        vi.stubGlobal(
            'fetch',
            vi.fn(async (url: string) =>
                url.includes('/api/auth/login')
                    ? ({ ok: false, status: 429 } as Response)
                    : ({ ok: false, status: 401 } as Response)
            )
        )

        render(
            <SignInGate apiUrl="http://x" authTypes={['password']}>
                <div>the chat</div>
            </SignInGate>
        )

        fireEvent.change(await screen.findByLabelText(/username/i), {
            target: { value: 'ada' },
        })
        fireEvent.change(screen.getByLabelText(/password/i), {
            target: { value: 'whatever-it-is' },
        })
        fireEvent.click(screen.getByRole('button', { name: /^sign in$/i }))

        await waitFor(() =>
            expect(screen.getByRole('alert')).toHaveTextContent(
                /too many attempts/i
            )
        )
    })

    it('blocks the app behind the change form when the account must change its password', async () => {
        let mustChange = true
        const fetchMock = vi.fn(async (url: string) => {
            if (url.includes('/api/auth/user')) {
                return json({ user_id: 'ada', must_change_password: mustChange })
            }
            if (url.includes('/api/auth/password')) {
                mustChange = false
                return { ok: true, status: 204 } as Response
            }
            throw new Error(`unexpected ${url}`)
        })
        vi.stubGlobal('fetch', fetchMock)

        render(
            <SignInGate apiUrl="http://x" authTypes={['password']}>
                <div>the chat</div>
            </SignInGate>
        )

        // Authenticated (200), but the app is still not reachable.
        expect(
            await screen.findByLabelText(/current password/i)
        ).toBeInTheDocument()
        expect(screen.queryByText('the chat')).not.toBeInTheDocument()

        fireEvent.change(screen.getByLabelText(/current password/i), {
            target: { value: 'admin-chose-this' },
        })
        fireEvent.change(screen.getByLabelText(/^new password$/i), {
            target: { value: 'a-brand-new-password' },
        })
        fireEvent.change(screen.getByLabelText(/confirm new password/i), {
            target: { value: 'a-brand-new-password' },
        })
        fireEvent.click(screen.getByRole('button', { name: /set password/i }))

        expect(await screen.findByText('the chat')).toBeInTheDocument()
    })

    it('catches a mistyped confirmation before it becomes the new password', async () => {
        const fetchMock = vi.fn(async (url: string) => {
            if (url.includes('/api/auth/user')) {
                return json({ user_id: 'ada', must_change_password: true })
            }
            throw new Error(`unexpected ${url}`)
        })
        vi.stubGlobal('fetch', fetchMock)

        render(
            <SignInGate apiUrl="http://x" authTypes={['password']}>
                <div>the chat</div>
            </SignInGate>
        )

        fireEvent.change(await screen.findByLabelText(/current password/i), {
            target: { value: 'admin-chose-this' },
        })
        fireEvent.change(screen.getByLabelText(/^new password$/i), {
            target: { value: 'a-brand-new-password' },
        })
        fireEvent.change(screen.getByLabelText(/confirm new password/i), {
            target: { value: 'a-brand-new-passwrod' },
        })
        fireEvent.click(screen.getByRole('button', { name: /set password/i }))

        await waitFor(() =>
            expect(screen.getByRole('alert')).toHaveTextContent(/do not match/i)
        )
        // Never sent: the confirmation field only exists in the browser.
        expect(
            fetchMock.mock.calls.some(([url]) =>
                String(url).includes('/api/auth/password')
            )
        ).toBe(false)
    })
    it('shows the deactivation dialog, not the sign-in screen, when the server refuses the person', async () => {
        // 403 from `/api/auth/user`: the session is valid and the account is switched off. Offering
        // a sign-in form here would send the user round a loop that ends back on this screen.
        vi.stubGlobal(
            'fetch',
            vi.fn(async () => ({ ok: false, status: 403 }) as Response)
        )

        render(
            <SignInGate apiUrl="http://x" authTypes={['password']}>
                <div>the chat</div>
            </SignInGate>
        )

        const dialog = await screen.findByRole('alertdialog')
        expect(dialog).toHaveTextContent(/deactivated/i)
        expect(dialog).toHaveTextContent(/contact the it team/i)
        expect(screen.queryByLabelText(/username/i)).not.toBeInTheDocument()
    })

    it('answers a login refused for a disabled account with the dialog, not a line under the form', async () => {
        vi.stubGlobal(
            'fetch',
            vi.fn(async (url: string) =>
                url.includes('/api/auth/login')
                    ? ({ ok: false, status: 403 } as Response)
                    : ({ ok: false, status: 401 } as Response)
            )
        )

        render(
            <SignInGate apiUrl="http://x" authTypes={['password']}>
                <div>the chat</div>
            </SignInGate>
        )

        fireEvent.change(await screen.findByLabelText(/username/i), {
            target: { value: 'ada' },
        })
        fireEvent.change(screen.getByLabelText(/password/i), {
            target: { value: 'the-right-password' },
        })
        fireEvent.click(screen.getByRole('button', { name: /^sign in$/i }))

        expect(await screen.findByRole('alertdialog')).toHaveTextContent(
            /contact the it team/i
        )
    })

    it('names the provider it is signing in with, even when there is only one', async () => {
        // The server resolves an omitted name only while exactly one credentials provider is
        // registered. Sending it is what keeps this form working the day there are two — and what
        // stops the client picking one by list position.
        const fetchMock = vi.fn(async (url: string) => {
            if (url.includes('/api/auth/user'))
                return { ok: false, status: 401 } as Response
            return json({ user_id: 'ada', must_change_password: false })
        })
        vi.stubGlobal('fetch', fetchMock)

        render(
            <SignInGate
                apiUrl="http://x"
                authProviders={[
                    {
                        name: 'password',
                        displayName: 'Email address and password',
                        kind: 'credentials',
                    },
                ]}
            >
                <div>the chat</div>
            </SignInGate>
        )

        fireEvent.change(await screen.findByLabelText(/username/i), {
            target: { value: 'ada' },
        })
        fireEvent.change(screen.getByLabelText(/password/i), {
            target: { value: 'correct-horse-battery-staple' },
        })
        fireEvent.click(screen.getByRole('button', { name: /^sign in$/i }))

        await waitFor(() => expect(loginBody(fetchMock)).not.toBeNull())
        expect(loginBody(fetchMock)).toMatchObject({ provider: 'password' })
        // One provider is one form: a picker here would be a control with a single option.
        expect(screen.queryByLabelText(/sign in with/i)).not.toBeInTheDocument()
    })

    it('sends the chosen provider when the server offers two password flows', async () => {
        const fetchMock = vi.fn(async (url: string) => {
            if (url.includes('/api/auth/user'))
                return { ok: false, status: 401 } as Response
            return json({ user_id: 'ada', must_change_password: false })
        })
        vi.stubGlobal('fetch', fetchMock)

        render(
            <SignInGate apiUrl="http://x" authProviders={TWO_CREDENTIALS}>
                <div>the chat</div>
            </SignInGate>
        )

        fireEvent.change(await screen.findByLabelText(/sign in with/i), {
            target: { value: 'staff' },
        })
        fireEvent.change(screen.getByLabelText(/username/i), {
            target: { value: 'ada' },
        })
        fireEvent.change(screen.getByLabelText(/^password$/i), {
            target: { value: 'correct-horse-battery-staple' },
        })
        fireEvent.click(screen.getByRole('button', { name: /^sign in$/i }))

        await waitFor(() => expect(loginBody(fetchMock)).not.toBeNull())
        expect(loginBody(fetchMock)).toMatchObject({ provider: 'staff' })
    })

    it('keeps the chosen provider across a failed login', async () => {
        // A wrong password re-renders the form. Reverting the picker to the first entry would send
        // the retry — the same credentials — to a different directory.
        const fetchMock = vi.fn(
            async () => ({ ok: false, status: 401 }) as Response
        )
        vi.stubGlobal('fetch', fetchMock)

        render(
            <SignInGate apiUrl="http://x" authProviders={TWO_CREDENTIALS}>
                <div>the chat</div>
            </SignInGate>
        )

        fireEvent.change(await screen.findByLabelText(/sign in with/i), {
            target: { value: 'staff' },
        })
        fireEvent.change(screen.getByLabelText(/username/i), {
            target: { value: 'ada' },
        })
        fireEvent.change(screen.getByLabelText(/^password$/i), {
            target: { value: 'wrong' },
        })
        fireEvent.click(screen.getByRole('button', { name: /^sign in$/i }))

        expect(await screen.findByRole('alert')).toBeInTheDocument()
        expect(screen.getByLabelText(/sign in with/i)).toHaveValue('staff')

        fireEvent.change(screen.getByLabelText(/^password$/i), {
            target: { value: 'correct-horse-battery-staple' },
        })
        fireEvent.click(screen.getByRole('button', { name: /^sign in$/i }))

        await waitFor(() => expect(loginBodies(fetchMock)).toHaveLength(2))
        expect(loginBodies(fetchMock).at(-1)).toMatchObject({
            provider: 'staff',
        })
    })

    it('still names a provider on the legacy auth_types path', async () => {
        // `auth_types` names flows, not providers, so it is the one path that could keep posting a
        // nameless login — the surviving order-dependent shape if it went untested.
        const fetchMock = vi.fn(async (url: string) => {
            if (url.includes('/api/auth/user'))
                return { ok: false, status: 401 } as Response
            return json({ user_id: 'ada', must_change_password: false })
        })
        vi.stubGlobal('fetch', fetchMock)

        render(
            <SignInGate apiUrl="http://x" authTypes={['password']}>
                <div>the chat</div>
            </SignInGate>
        )

        fireEvent.change(await screen.findByLabelText(/username/i), {
            target: { value: 'ada' },
        })
        fireEvent.change(screen.getByLabelText(/password/i), {
            target: { value: 'correct-horse-battery-staple' },
        })
        fireEvent.click(screen.getByRole('button', { name: /^sign in$/i }))

        await waitFor(() => expect(loginBody(fetchMock)).not.toBeNull())
        expect(loginBody(fetchMock)).toMatchObject({ provider: 'password' })
    })

    it.each([400, 404])(
        'calls a %d a misconfiguration rather than a wrong password',
        async (status) => {
            // Both mean the provider this login named cannot verify a password here. The typist may
            // have entered perfectly good credentials, and no amount of retyping changes the answer.
            const fetchMock = vi.fn(async (url: string) => {
                if (url.includes('/api/auth/user'))
                    return { ok: false, status: 401 } as Response
                return { ok: false, status } as Response
            })
            vi.stubGlobal('fetch', fetchMock)

            render(
                <SignInGate apiUrl="http://x" authProviders={TWO_CREDENTIALS}>
                    <div>the chat</div>
                </SignInGate>
            )

            fireEvent.change(await screen.findByLabelText(/username/i), {
                target: { value: 'ada' },
            })
            fireEvent.change(screen.getByLabelText(/^password$/i), {
                target: { value: 'correct-horse-battery-staple' },
            })
            fireEvent.click(screen.getByRole('button', { name: /^sign in$/i }))

            const alert = await screen.findByRole('alert')
            expect(alert).toHaveTextContent(/contact your administrator/i)
            // Not the credentials error, and not "try again shortly" — the server is up and its
            // answer is correct; retrying is the one thing that cannot help.
            expect(alert).not.toHaveTextContent(/did not match/i)
            expect(alert).not.toHaveTextContent(/try again shortly/i)
        }
    )

    it('raises the dialog over a session deactivated while it is open', async () => {
        // The realistic shape: the operator flips the switch in another window, and this tab finds
        // out when it comes back to the foreground.
        let disabled = false
        vi.stubGlobal(
            'fetch',
            vi.fn(async (url: string) => {
                if (url.includes('/api/auth/user')) {
                    return disabled
                        ? ({ ok: false, status: 403 } as Response)
                        : json({ user_id: 'ada', must_change_password: false })
                }
                throw new Error(`unexpected ${url}`)
            })
        )

        render(
            <SignInGate apiUrl="http://x" authTypes={['password']}>
                <div>the chat</div>
            </SignInGate>
        )

        expect(await screen.findByText('the chat')).toBeInTheDocument()

        disabled = true

        await refocusUntil(() => expect(screen.getByRole('alertdialog')).toBeInTheDocument())
    })

    it('keeps a signed-in session when the re-check cannot reach the server', async () => {
        // A dropped connection reads the same as "not signed in" to `check()`. Acting on that
        // would throw a working session out of the app every time the wifi blinks.
        let offline = false
        vi.stubGlobal(
            'fetch',
            vi.fn(async (url: string) => {
                if (offline) throw new TypeError('Failed to fetch')
                if (url.includes('/api/auth/user')) {
                    return json({ user_id: 'ada', must_change_password: false })
                }
                throw new Error(`unexpected ${url}`)
            })
        )

        render(
            <SignInGate apiUrl="http://x" authTypes={['password']}>
                <div>the chat</div>
            </SignInGate>
        )

        expect(await screen.findByText('the chat')).toBeInTheDocument()

        offline = true
        fireEvent.focus(window)

        await waitFor(() =>
            expect(screen.getByText('the chat')).toBeInTheDocument()
        )
        expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()
    })
})

it.each([401, 403])('unmounts private children and clears host state after definitive %s', async (status) => {
    let admitted = true
    const changed = vi.fn()
    const fetcher = vi.fn(async () => admitted ? json({ user_id: 'alice' }) : json({}, status))
    vi.stubGlobal('fetch', fetcher)
    render(<SignInGate apiUrl="http://x" onSessionChange={changed}><div>Private content</div></SignInGate>)
    await screen.findByText('Private content')
    expect(changed).not.toHaveBeenCalled()
    admitted = false
    await refocusUntil(() => expect(screen.queryByText('Private content')).not.toBeInTheDocument())
    expect(changed).toHaveBeenCalledOnce()
})
