import {
    cleanup,
    fireEvent,
    render,
    screen,
    waitFor,
} from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { SignInGate } from '../src/components/SignInGate'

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
                        displayName: 'Username and password',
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
        fireEvent.focus(window)

        expect(await screen.findByRole('alertdialog')).toBeInTheDocument()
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
