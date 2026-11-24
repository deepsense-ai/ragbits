import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { Permissions } from '../permissions'
import { READINESS_FIXTURE } from './fixtures'
import { DrillContext, FeatureNotice, InsightsSetup, InsightsTabs, PageStatus } from './InsightsBar'
import { insightsNav, insightsStatus, type DescribeAnswers, type InsightsContext } from './status'

afterEach(cleanup)

const grants = (...ids: string[]): Permissions => ({ allow: ids.map((permission) => ({ permission })), deny: [] })
const ALL = new Set(['analytics', 'evaluations', 'annotations', 'feedback', 'simulations'])
const ok = (body: unknown) => ({ status: 200, body })
const ANSWERS: DescribeAnswers = {
    analytics: ok({ insights: READINESS_FIXTURE.modules.analytics }),
    evaluations: ok({ insights: READINESS_FIXTURE.modules.evaluations }),
    annotations: ok({ insights: READINESS_FIXTURE.modules.annotations }),
    simulations: 'failed',
    feedback: ok({ metrics: { enabled: 0 } }),
}
const setup = (held: Permissions) => {
    const ctx: InsightsContext = { enabled: ALL, held }
    const navigate = vi.fn((event?: { preventDefault(): void }) => event?.preventDefault())
    const drill = vi.fn((_href: string, event: { preventDefault(): void }) => event.preventDefault())
    const statuses = insightsStatus(ctx, ANSWERS)
    return { ctx, statuses, navigate, drill }
}

describe('the overview setup status', () => {
    it('gives every feature a labelled card: state, words, and the way to fix it', () => {
        const { statuses, navigate, drill } = setup(grants('admin:*'))
        render(<InsightsSetup statuses={statuses} pending={new Set()} onRefresh={() => {}} onNavigate={navigate} onDrill={drill} />)
        // Something needs attention, so it opens by itself.
        expect(screen.getByText('Insights setup').closest('details')).toHaveAttribute('open')
        const evaluations = screen.getByRole('article', { name: 'Evaluations' })
        expect(within(evaluations).getByText('Needs setup')).toBeInTheDocument()
        expect(within(evaluations).getByText('2 metrics available, no evaluation saved')).toBeInTheDocument()
        expect(within(evaluations).getByText('1 of 2 checks pass')).toBeInTheDocument()
        fireEvent.click(within(evaluations).getByRole('link', { name: 'Create an evaluation' }))
        expect(navigate).toHaveBeenCalledWith(expect.anything(), 'evaluations')
        expect(within(screen.getByRole('article', { name: 'Simulations' })).getByText('Unavailable')).toBeInTheDocument()
        expect(within(screen.getByRole('article', { name: 'Experiments' })).getByText('Not enabled')).toBeInTheDocument()
        const feedback = screen.getByRole('article', { name: 'Feedback' })
        expect(within(feedback).getByText('Message thumbs on; conversation stars off')).toBeInTheDocument()
        fireEvent.click(within(screen.getByRole('article', { name: 'Evaluations' })).getByRole('link', { name: 'Errored checks' }))
        expect(drill).toHaveBeenCalledWith('/admin/analytics?dataset=evaluations.scores&filter=%5B%22status%22%2C%22eq%22%2C%22error%22%5D', expect.anything())
    })

    it('an analytics-only operator sees what exists, but no page, action or module detail', () => {
        const { statuses, navigate, drill } = setup(grants('admin:analytics:read'))
        render(<InsightsSetup statuses={statuses} pending={new Set()} onRefresh={() => {}} onNavigate={navigate} onDrill={drill} />)
        const evaluations = screen.getByRole('article', { name: 'Evaluations' })
        expect(within(evaluations).getByText('No access')).toBeInTheDocument()
        expect(within(evaluations).queryByRole('link', { name: 'Evaluations' })).toBeNull()
        expect(within(evaluations).queryByRole('link', { name: 'Create an evaluation' })).toBeNull()
        expect(within(evaluations).queryByText('2 metrics available, no evaluation saved')).toBeNull()
        expect(within(evaluations).getByText(/admin:evaluations:read/)).toBeInTheDocument()
        expect(screen.getByRole('link', { name: 'Analytics' })).toHaveAttribute('href', '/admin/analytics')
    })

    it('says it is checking while the describe answers are out, and refreshes on request', () => {
        const { statuses, navigate, drill } = setup(grants('admin:*'))
        const refresh = vi.fn()
        const { rerender } = render(<InsightsSetup statuses={statuses} pending={new Set(['evaluations'])} onRefresh={refresh} onNavigate={navigate} onDrill={drill} />)
        expect(within(screen.getByRole('article', { name: 'Evaluations' })).getByText('Checking…')).toBeInTheDocument()
        expect(screen.getByRole('button', { name: 'Refresh status' })).toBeDisabled()
        rerender(<InsightsSetup statuses={statuses} pending={new Set()} onRefresh={refresh} onNavigate={navigate} onDrill={drill} />)
        fireEvent.click(screen.getByRole('button', { name: 'Refresh status' }))
        expect(refresh).toHaveBeenCalled()
    })
})

describe('the Insights tabs', () => {
    it('mark the current page and say each state in words', () => {
        const { ctx, statuses, navigate } = setup(grants('admin:*'))
        render(<InsightsTabs items={insightsNav(ctx)} statuses={statuses} current="evaluations" onNavigate={navigate} />)
        const nav = screen.getByRole('navigation', { name: 'Insights pages' })
        const current = within(nav).getByRole('link', { name: /Evaluations/ })
        expect(current).toHaveAttribute('aria-current', 'page')
        expect(current).toHaveTextContent('Needs setup')
        expect(within(nav).getByRole('link', { name: /Feedback/ })).toHaveAttribute('href', '/admin/reports')
        fireEvent.click(within(nav).getByRole('link', { name: /Simulations/ }))
        expect(navigate).toHaveBeenCalledWith(expect.anything(), 'simulations')
    })

    it('are not drawn for a single page', () => {
        const { ctx, statuses, navigate } = setup(grants('admin:analytics:read'))
        const { container } = render(<InsightsTabs items={insightsNav(ctx)} statuses={statuses} current="analytics" onNavigate={navigate} />)
        expect(container).toBeEmptyDOMElement()
    })
})

describe('a module page', () => {
    it('shows its own status, next action and signals', () => {
        const { statuses, navigate, drill } = setup(grants('admin:*'))
        render(<PageStatus status={statuses.find((s) => s.feature.id === 'annotations')!} pending={false} onNavigate={navigate} onDrill={drill} />)
        const region = screen.getByRole('region', { name: 'Annotation dimensions status' })
        expect(within(region).getByText('No data yet')).toBeInTheDocument()
        expect(within(region).getByRole('link', { name: 'Preview a dimension' })).toHaveAttribute('href', '/admin/annotations')
        expect(within(region).getByRole('link', { name: 'Labels carried now' })).toBeInTheDocument()
    })

    it('out of reach is a notice naming the permission, not the page', () => {
        const { statuses } = setup(grants('admin:analytics:read'))
        render(<FeatureNotice status={statuses.find((s) => s.feature.id === 'simulations')!} />)
        expect(screen.getByRole('status')).toHaveTextContent('No access to Simulations')
        expect(screen.getByRole('status')).toHaveTextContent('admin:simulations:read')
    })
})

describe('a drill-in', () => {
    it('names its dataset and filters, and leads to the page that owns the signal', () => {
        const { statuses, navigate } = setup(grants('admin:*'))
        render(<DrillContext link={{ dataset: 'feedback.conversation_ratings', filters: [['rating', 'lt', 3]] }} statuses={statuses} onNavigate={navigate} />)
        const region = screen.getByRole('region', { name: 'Analytics drill-in' })
        expect(region).toHaveTextContent('feedback.conversation_ratings')
        expect(region).toHaveTextContent('rating < 3')
        expect(within(region).getByRole('link', { name: 'Open Feedback' })).toHaveAttribute('href', '/admin/reports')
    })

    it('offers no page link to an operator who cannot open it', () => {
        const { statuses, navigate } = setup(grants('admin:analytics:read'))
        render(<DrillContext link={{ dataset: 'simulations.runs', filters: [] }} statuses={statuses} onNavigate={navigate} />)
        expect(screen.queryByRole('link')).toBeNull()
    })
})
