import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { SignInGate } from '../src/components/SignInGate'

afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
})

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
})
