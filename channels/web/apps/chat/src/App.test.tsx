import { render } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import { ChatWidget } from '@ragbits/chat'

vi.mock('@ragbits/chat', () => ({ ChatWidget: vi.fn(() => null) }))

it('uses the launcher session even when an old invite link opens the standalone chat', async () => {
    history.replaceState(null, '', '/?invite=obsolete')
    try {
        const { App } = await import('./App')
        render(<App />)
        const props = vi.mocked(ChatWidget).mock.calls[0][0]
        expect(props.variant).toBe('full')
        expect(props.token).toBeUndefined()
    } finally {
        history.replaceState(null, '', '/')
    }
})
