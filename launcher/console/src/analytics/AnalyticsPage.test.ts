import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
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

    it('names the icon-only reload button, which has no text to read', () => {
        render(createElement(AnalyticsPage))

        expect(screen.getByRole('button', { name: 'Reload data' })).toBeInTheDocument()
    })

    it('offers every analytics table, including tool and model calls', () => {
        render(createElement(AnalyticsPage))
        expect(screen.getByRole('button', { name: 'Conversation turns' })).toHaveAttribute('data-panel-table', 'turns')
        expect(screen.getByRole('button', { name: 'Historical and channel tool calls' })).toHaveAttribute('data-panel-table', 'business_tools')
        expect(screen.getByRole('button', { name: 'Historical and channel model calls' })).toHaveAttribute('data-panel-table', 'business_llm_calls')
        expect(screen.getByRole('textbox', { name: 'Ask analytics' })).toBeRequired()
    })

    it('keeps layout actions in their own disclosure', () => {
        render(createElement(AnalyticsPage))

        const disclosure = screen.getAllByRole('group')[1]
        const actions = within(disclosure).getAllByRole('button', { name: /^(save|reset)/ })
        expect(actions.map((action) => action.textContent)).toEqual([
            'save as mine',
            'save for the project',
            'reset mine',
            "reset the project's",
        ])
    })

    it('announces the layout actions as a disclosure, not a menu it cannot drive', () => {
        render(createElement(AnalyticsPage))

        // `role="menu"` promises arrow-key navigation between items; this is a `<details>` whose
        // items are reached with Tab, so claiming the role would describe a contract that is not
        // there. `aria-expanded` is what the disclosure does owe, and `dashboard.ts` maintains it.
        expect(screen.queryAllByRole('menu')).toHaveLength(0)
        expect(screen.queryAllByRole('menuitem')).toHaveLength(0)
        expect(screen.getAllByRole('group')[1].querySelector('summary')).toHaveAttribute('aria-expanded', 'false')
    })

    it('keeps the import action product-neutral and in the layout disclosure', () => {
        render(createElement(AnalyticsPage))

        const disclosure = screen.getAllByRole('group')[1]
        expect(within(disclosure).getByRole('button', { name: 'import saved business panels' })).toHaveAttribute('id', 'import-business')
    })

    it('unfolds the history browser from the query card and keeps it mounted while folded', () => {
        render(createElement(AnalyticsPage))

        const toggle = screen.getByRole('button', { name: 'Browse history records' })
        expect(toggle).toHaveAttribute('aria-expanded', 'false')
        expect(screen.queryByRole('region', { name: 'History table browser' })).not.toBeInTheDocument()
        fireEvent.click(toggle)
        expect(toggle).toHaveAttribute('aria-expanded', 'true')
        expect(screen.getByRole('region', { name: 'History table browser' })).toBeVisible()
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
