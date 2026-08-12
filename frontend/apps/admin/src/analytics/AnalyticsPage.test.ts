import { cleanup, render, screen } from '@testing-library/react'
import { createElement } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { AnalyticsPage } from './AnalyticsPage'
import { mountAnalytics } from './dashboard'

vi.mock('./dashboard', () => ({ mountAnalytics: vi.fn(() => vi.fn()) }))

afterEach(() => {
    cleanup()
    vi.clearAllMocks()
})

describe('AnalyticsPage accessibility', () => {
    it('names the controls and exposes asynchronous status updates', () => {
        render(createElement(AnalyticsPage))

        expect(screen.getByRole('toolbar', { name: 'Analytics controls' })).toBeInTheDocument()
        expect(screen.getByRole('status')).toHaveAttribute('aria-live', 'polite')
        expect(screen.getByRole('status')).toHaveAttribute('aria-atomic', 'true')
        expect(screen.getByRole('region', { name: 'Analytics panels' })).toHaveAttribute('tabindex', '0')
    })

    it('releases the dashboard resources when navigation unmounts the page', () => {
        const teardown = vi.fn()
        vi.mocked(mountAnalytics).mockReturnValueOnce(teardown)
        const view = render(createElement(AnalyticsPage))

        expect(mountAnalytics).toHaveBeenCalledOnce()
        view.unmount()
        expect(teardown).toHaveBeenCalledOnce()
    })
})
