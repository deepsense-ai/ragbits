import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { createElement } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { AnalyticsPage } from './AnalyticsPage'
import { mountAnalytics } from './dashboard'
import { NATIVE_TABLE_TITLES } from './nativeSource'

vi.mock('./dashboard', () => ({ mountAnalytics: vi.fn(() => vi.fn()) }))

afterEach(() => {
    cleanup()
    vi.clearAllMocks()
})

describe('AnalyticsPage composition', () => {
    it('mounts the one dashboard engine with the native and dataset sources', () => {
        render(createElement(AnalyticsPage))

        const options = vi.mocked(mountAnalytics).mock.calls[0][1]
        expect(options?.sources?.map((source) => source.id)).toEqual(['native', 'datasets'])
    })

    it('leaves "Add panel" for the dashboard to fill from what loaded, and hides the legacy import until a source offers one', () => {
        render(createElement(AnalyticsPage))

        expect(document.querySelector('#add-panel-menu')?.children).toHaveLength(0)
        expect(document.querySelector('#import-legacy')).toHaveAttribute('hidden')
    })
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

    it('offers the layout picker as a labelled select over the three stored scopes', () => {
        render(createElement(AnalyticsPage))

        const picker = screen.getByRole('combobox', { name: 'layout' })
        expect(within(picker).getAllByRole('option').map((option) => [option.getAttribute('value'), option.textContent])).toEqual([
            ['personal', 'mine'],
            ['main', 'project'],
            ['shipped', 'shipped'],
        ])
    })

    it('keeps discard changes in the toolbar and off until something is dirty', () => {
        render(createElement(AnalyticsPage))

        const discard = screen.getByRole('button', { name: 'discard changes' })
        expect(screen.getByRole('toolbar', { name: 'Analytics controls' })).toContainElement(discard)
        expect(discard).toBeDisabled()
    })

    it('mentions the keyboard shortcut on the personal save', () => {
        render(createElement(AnalyticsPage))

        expect(screen.getByRole('button', { name: 'save as mine' })).toHaveAttribute('title', expect.stringContaining('Ctrl/Cmd-S'))
    })

    it('opens the guide from a named button and closes it from its own close, Escape and the backdrop', () => {
        render(createElement(AnalyticsPage))

        // Closed, a `<dialog>` is out of the accessibility tree, so it is reached by element here
        // and by role only once open.
        const guide = document.querySelector<HTMLDialogElement>('dialog.analytics-guide')!
        expect(guide).not.toHaveAttribute('open')
        expect(screen.queryByRole('dialog', { name: 'About this data' })).not.toBeInTheDocument()
        const trigger = screen.getByRole('button', { name: 'About this data' })

        fireEvent.click(trigger)
        expect(screen.getByRole('dialog', { name: 'About this data' })).toBe(guide)
        expect(within(guide).getByRole('heading', { name: 'About this data' })).toBeInTheDocument()
        fireEvent.click(within(guide).getByRole('button', { name: 'Close' }))
        expect(guide).not.toHaveAttribute('open')

        fireEvent.click(trigger)
        expect(guide).toHaveAttribute('open')
        fireEvent.keyDown(guide, { key: 'Escape' })
        expect(guide).not.toHaveAttribute('open')

        fireEvent.click(trigger)
        expect(guide).toHaveAttribute('open')
        // The dialog element itself is the backdrop-sized target; its body is the card.
        fireEvent.click(guide)
        expect(guide).not.toHaveAttribute('open')
    })

    it('keeps the add-panel labels operators know for the native tables', () => {
        render(createElement(AnalyticsPage))
        // The buttons are built per load from these; the words on them stay what they were.
        expect(NATIVE_TABLE_TITLES).toEqual({
            conversations: 'Conversations',
            turns: 'Conversation turns',
            annotations: 'Annotations',
            subagents: 'Subagent activity',
            subagent_runs: 'Sub-agent runs',
            spend: 'Spend by purpose',
        })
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
        // Hidden until a loaded source can import, and a hidden control has no accessible name yet.
        expect(disclosure.querySelector('#import-legacy')).toHaveTextContent('import earlier saved panels')
    })

    it('offers no history browser without conversation access', () => {
        render(createElement(AnalyticsPage))

        expect(screen.queryByRole('button', { name: 'Browse history records' })).not.toBeInTheDocument()
        expect(screen.queryByRole('region', { name: 'History table browser' })).not.toBeInTheDocument()
    })

    it('unfolds the history browser from the query card and keeps it mounted while folded', () => {
        render(createElement(AnalyticsPage, { browseHistory: true }))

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
