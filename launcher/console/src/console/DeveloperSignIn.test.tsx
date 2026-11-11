import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { DeveloperSignIn } from './DeveloperSignIn'

const ADA = {
    email: 'ada@example.com',
    full_name: 'Ada Lovelace',
    groups: ['eng'],
    roles: ['admin'],
    scopes: ['reports:read'],
    attributes: { team: 'core' },
}

type Call = { url: string; init?: RequestInit }

describe('DeveloperSignIn', () => {
    let calls: Call[]
    let assign: ReturnType<typeof vi.fn>

    beforeEach(() => {
        calls = []
        assign = vi.fn()
        vi.stubGlobal('location', { ...window.location, assign })
        vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
            calls.push({ url, init })
            if (url === '/api/auth/developer/users' && !init?.method)
                return new Response(JSON.stringify({ users: [ADA], scopes: [{ id: 'reports:read' }, { id: 'tools:core' }], roles: ['admin', 'viewer'] }))
            if (url === '/api/auth/developer/sign-in') return new Response(JSON.stringify({ redirect: '/' }))
            return new Response(null, { status: 204 })
        }))
    })
    afterEach(() => {
        cleanup()
        vi.unstubAllGlobals()
    })

    const posted = () => JSON.parse(String(calls.find((call) => call.url === '/api/auth/developer/sign-in')?.init?.body))

    it('signs in as a remembered user with one click', async () => {
        render(<DeveloperSignIn application onBack={() => {}} />)
        fireEvent.click(await screen.findByRole('button', { name: /Ada Lovelace/ }))
        await waitFor(() => expect(assign).toHaveBeenCalledWith('/'))
        expect(posted()).toEqual({ ...ADA, application: true })
    })

    it('hands an application sign-in its return_to', async () => {
        render(<DeveloperSignIn application returnTo="/oauth/authorize?request=abc" onBack={() => {}} />)
        fireEvent.click(await screen.findByRole('button', { name: /Ada Lovelace/ }))
        await waitFor(() => expect(assign).toHaveBeenCalled())
        expect(posted()).toEqual({ ...ADA, application: true, return_to: '/oauth/authorize?request=abc' })
    })

    it('signs in as a described user with picked and typed roles, scopes and attributes', async () => {
        render(<DeveloperSignIn application={false} onBack={() => {}} />)
        await screen.findByRole('button', { name: /Ada Lovelace/ })
        fireEvent.change(screen.getByPlaceholderText('ada@example.com'), { target: { value: 'grace@example.com' } })
        fireEvent.click(screen.getByRole('checkbox', { name: 'viewer' }))
        fireEvent.change(screen.getByLabelText('Other scopes'), { target: { value: 'custom:thing' } })
        fireEvent.click(screen.getByRole('checkbox', { name: 'tools:core' }))
        fireEvent.click(screen.getByRole('button', { name: 'Add attribute' }))
        fireEvent.change(screen.getByLabelText('Attribute name'), { target: { value: 'level' } })
        fireEvent.change(screen.getByLabelText('Attribute value'), { target: { value: '3' } })
        fireEvent.click(screen.getByRole('button', { name: 'Sign in' }))
        await waitFor(() => expect(assign).toHaveBeenCalled())
        expect(posted()).toMatchObject({
            email: 'grace@example.com',
            roles: ['viewer'],
            scopes: ['tools:core', 'custom:thing'],
            attributes: { level: '3' },
            application: false,
        })
    })

    it('forgets a remembered user', async () => {
        render(<DeveloperSignIn application={false} onBack={() => {}} />)
        fireEvent.click(await screen.findByRole('button', { name: 'Forget ada@example.com' }))
        await waitFor(() => expect(calls.some((call) => call.init?.method === 'DELETE')).toBe(true))
        expect(calls.find((call) => call.init?.method === 'DELETE')?.url).toBe('/api/auth/developer/users?email=ada%40example.com')
    })
})
