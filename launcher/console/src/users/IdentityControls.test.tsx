import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { IdentityControls, SignInsPage } from './IdentityControls'

afterEach(() => { cleanup(); vi.unstubAllGlobals(); window.history.replaceState({}, '', '/') })

it('confirms revocation and sends the exact selected identity', async () => {
    const identities = [{ provider: 'google', subject: 'original' }, { provider: 'entra', subject: 'second' }]
    const fetcher = vi.fn(async (_url: string, init?: RequestInit) => init?.method === 'DELETE'
        ? new Response(null, { status: 204 }) : Response.json({ identities }))
    vi.stubGlobal('fetch', fetcher)
    render(<IdentityControls url="/api/users/ada/identities" mayEdit />)
    fireEvent.click(await screen.findByRole('button', { name: 'Unlink entra' }))
    expect(fetcher.mock.calls.filter(([, init]) => init?.method === 'DELETE')).toHaveLength(0)
    fireEvent.click(screen.getByRole('button', { name: 'Confirm unlink' }))
    await waitFor(() => expect(fetcher).toHaveBeenCalledWith('/api/users/ada/identities', expect.objectContaining({ method: 'DELETE', body: JSON.stringify(identities[1]) })))
})

it('keeps read-only identities free of mutation controls', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ identities: [{ provider: 'google', subject: 'original' }] })))
    render(<IdentityControls url="/api/users/ada/identities" mayEdit={false} />)
    await screen.findByText('google: original')
    expect(screen.queryByRole('button')).toBeNull()
})

it('shows a refused self-service link without changing the signed-in account', async () => {
    const fetcher = vi.fn(async (_url: string, init?: RequestInit) => init?.method === 'POST'
        ? new Response('Sign in again', { status: 401 })
        : Response.json({ identities: [], providers: [{ name: 'entra', display_name: 'Microsoft' }] }))
    vi.stubGlobal('fetch', fetcher)
    render(<SignInsPage />)
    fireEvent.click(await screen.findByRole('button', { name: 'Link Microsoft' }))
    await screen.findByRole('alert')
    expect(fetcher).toHaveBeenCalledWith('/api/auth/link/entra', expect.objectContaining({ method: 'POST' }))
    expect(screen.getByRole('button', { name: 'Link Microsoft' })).toBeEnabled()
})
