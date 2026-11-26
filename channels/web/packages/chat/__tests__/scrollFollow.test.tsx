import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { ChatWidget } from '../src/ChatWidget'

afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
})

const json = (body: unknown, status = 200) =>
    new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

it('notices the reader scrolling up once the sign-in gate lets them in', async () => {
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
        if (url.endsWith('/api/config')) return json({ authentication: { enabled: true, providers: [{ name: 'google', display_name: 'Google', kind: 'redirect' }] } })
        if (url.includes('/api/auth/user')) return json({ user_id: 'u1', email: 'a@b.c' })
        if (url.includes('/api/conversations')) return json([])
        return json({})
    }))
    const { container } = render(<ChatWidget url="/agui" />)
    await screen.findByLabelText('Message the agent')
    const scroller = container.querySelector('main')!.parentElement as HTMLDivElement
    Object.defineProperty(scroller, 'scrollHeight', { configurable: true, value: 2000 })
    Object.defineProperty(scroller, 'clientHeight', { configurable: true, value: 500 })
    scroller.scrollTop = 0
    fireEvent.scroll(scroller)
    expect(await screen.findByRole('button', { name: /scroll to bottom/i })).toBeInTheDocument()
})
