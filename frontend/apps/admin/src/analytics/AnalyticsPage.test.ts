import { cleanup, render, screen, within } from '@testing-library/react'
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

    it('adds a panel in one click, with no grain to choose first', () => {
        render(createElement(AnalyticsPage))

        const add = screen.getByRole('button', { name: '+ add panel' })
        expect(add).toHaveAttribute('data-panel-table', 'conversations')
    })

    it('keeps only the layout actions behind a disclosure', () => {
        render(createElement(AnalyticsPage))

        // The `<details>` is the page's only `group`; its `<summary>` is the `layout` button, which
        // the name filter here leaves out.
        const disclosure = screen.getByRole('group')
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
        expect(screen.getByRole('group').querySelector('summary')).toHaveAttribute('aria-expanded', 'false')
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
