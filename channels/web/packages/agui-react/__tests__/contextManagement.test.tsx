/**
 * The chat's side of context management (ADR 0157): the gauge, the compaction status that becomes
 * a divider in place, and the error a conversation past its limit ends with.
 */
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { CompactionItem, ContextUsage, CustomEvent, ErrorItem } from '@ragbits/agui'
import { CustomEventBody } from '../src/components/events/customCards'
import {
    CompactionBlock,
    ContextGauge,
    ErrorBlock,
    formatTokens,
} from '../src/components/timeline/blocks'

afterEach(cleanup)

const usage = (usedTokens: number, resolved = true): ContextUsage => ({
    usedTokens,
    budgetTokens: 180_000,
    windowTokens: 200_000,
    resolved,
})

function compaction(overrides: Partial<CompactionItem> = {}): CompactionItem {
    return {
        kind: 'compaction',
        key: 'compaction:1',
        phase: 'done',
        reason: 'auto',
        beforeTokens: 182_000,
        afterTokens: 41_000,
        summary: '**Goal:** the Q4 numbers.',
        prepared: false,
        ...overrides,
    }
}

describe('formatTokens', () => {
    it.each([
        [950, '950'],
        [41_000, '41k'],
        [1_250, '1.3k'],
        [182_400, '182k'],
        [1_200_000, '1.2M'],
    ])('formats %d as %s', (tokens, shown) => {
        expect(formatTokens(tokens)).toBe(shown)
    })
})

describe('ContextGauge', () => {
    it('renders nothing before the first reading', () => {
        const { container } = render(<ContextGauge usage={null} />)
        expect(container.firstChild).toBeNull()
    })

    it('shows the share of the budget used, with the token counts in its tooltip', () => {
        const { container } = render(<ContextGauge usage={usage(90_000)} />)
        expect(screen.getByText('50% context used')).toBeInTheDocument()
        expect(screen.getByRole('meter')).toHaveAttribute('aria-valuenow', '50')
        expect(container.firstElementChild).toHaveAttribute('data-level', 'ok')
        expect(container.firstElementChild!.getAttribute('title')).toContain('90k of 180k tokens')
    })

    it.each([
        [144_000, 'warn'],
        [190_000, 'full'],
    ])('draws %d used tokens at the %s level', (used, level) => {
        const { container } = render(<ContextGauge usage={usage(used)} />)
        expect(container.firstElementChild).toHaveAttribute('data-level', level)
    })

    it('marks the percentage approximate when the window is a guess', () => {
        const { container } = render(<ContextGauge usage={usage(90_000, false)} />)
        expect(screen.getByText('~50% context used')).toBeInTheDocument()
        expect(container.firstElementChild!.getAttribute('title')).toContain('window is estimated')
    })

    it('offers Compact only when asked to, and calls back on a click', () => {
        const { rerender } = render(<ContextGauge usage={usage(90_000)} />)
        expect(screen.queryByRole('button', { name: 'Compact' })).toBeNull()
        const onCompact = vi.fn()
        rerender(<ContextGauge usage={usage(90_000)} onCompact={onCompact} />)
        fireEvent.click(screen.getByRole('button', { name: 'Compact' }))
        expect(onCompact).toHaveBeenCalledOnce()
        rerender(<ContextGauge usage={usage(90_000)} onCompact={onCompact} compactDisabled />)
        expect(screen.getByRole('button', { name: 'Compact' })).toBeDisabled()
    })
})

describe('CompactionBlock', () => {
    it('is a live status while the compaction runs', () => {
        render(<CompactionBlock item={compaction({ phase: 'running', summary: null })} />)
        expect(screen.getByRole('status')).toHaveTextContent('Compacting conversation…')
    })

    it('turns into the divider on the same element when done', () => {
        const { container, rerender } = render(
            <CompactionBlock item={compaction({ phase: 'running', summary: null })} />
        )
        const root = container.firstElementChild
        rerender(<CompactionBlock item={compaction()} />)
        expect(container.firstElementChild).toBe(root)
        expect(root).toHaveAttribute('data-phase', 'done')
        expect(screen.queryByRole('status')).toBeNull()
        expect(screen.getByText(/182k → 41k tokens/)).toBeInTheDocument()
    })

    it.each([
        ['auto', 'Conversation compacted'],
        ['manual', 'Compacted on request'],
    ] as const)('labels a %s compaction', (reason, label) => {
        render(<CompactionBlock item={compaction({ reason })} />)
        expect(screen.getByText(label)).toBeInTheDocument()
    })

    it('expands the summary as markdown on request', () => {
        const { container } = render(<CompactionBlock item={compaction()} />)
        const toggle = screen.getByRole('button', { name: 'Show summary' })
        expect(toggle).toHaveAttribute('aria-expanded', 'false')
        fireEvent.click(toggle)
        expect(screen.getByRole('button', { name: 'Hide summary' })).toHaveAttribute(
            'aria-expanded',
            'true'
        )
        expect(container.querySelector('.agui-compaction-summary strong')).toHaveTextContent('Goal:')
    })

    it('offers no summary when a cheaper tier was enough', () => {
        render(<CompactionBlock item={compaction({ summary: null })} />)
        expect(screen.queryByRole('button', { name: /summary/ })).toBeNull()
    })
})

describe('CompactionBlock, hidden parts', () => {
    it('keeps a collapsed summary out of the tab order', () => {
        const { container } = render(<CompactionBlock item={compaction()} />)
        const summary = container.querySelector('.agui-compaction-summary')!
        expect(summary).toHaveAttribute('inert')
        fireEvent.click(screen.getByRole('button', { name: 'Show summary' }))
        expect(summary).not.toHaveAttribute('inert')
    })

    it('keeps the details of a running compaction inert', () => {
        const { container } = render(<CompactionBlock item={compaction({ phase: 'running' })} />)
        expect(container.querySelector('.agui-compaction-more')).toHaveAttribute('inert')
    })

    it('says when the prepared summary was swapped in', () => {
        render(<CompactionBlock item={compaction({ prepared: true })} />)
        expect(screen.getByText(/summary prepared in advance/)).toBeInTheDocument()
    })

    it('settles an interrupted compaction', () => {
        render(<CompactionBlock item={compaction({ phase: 'interrupted', summary: null })} />)
        expect(screen.getByText('Compaction did not finish')).toBeInTheDocument()
    })
})

describe('ContextGauge past the budget', () => {
    it('reports the real share to assistive technology too', () => {
        render(<ContextGauge usage={usage(202_000)} />)
        expect(screen.getByText('112% context used')).toBeInTheDocument()
        expect(screen.getByRole('meter')).toHaveAttribute('aria-valuenow', '112')
        expect(screen.getByRole('meter')).toHaveAttribute('aria-valuemax', '112')
    })
})

describe('the event catalog cards', () => {
    const custom = (name: string, value: unknown): CustomEvent =>
        ({ type: 'CUSTOM', name, value }) as CustomEvent

    it('shows a malformed gauge reading as text, not NaN', () => {
        render(<CustomEventBody event={custom('ragbits.context_usage', { used_tokens: 'lots' })} />)
        expect(screen.queryByText(/NaN/)).toBeNull()
        expect(screen.getByText(/Not a gauge reading/)).toBeInTheDocument()
    })

    it('renders a compaction with bad counts and summary without throwing', () => {
        render(
            <CustomEventBody
                event={custom('ragbits.compaction', {
                    phase: 'done',
                    before_tokens: 'many',
                    summary: { not: 'text' },
                })}
            />
        )
        expect(screen.getByText('Conversation compacted')).toBeInTheDocument()
        expect(screen.queryByText(/NaN/)).toBeNull()
    })

    it('shows an unknown compaction phase as text', () => {
        render(<CustomEventBody event={custom('ragbits.compaction', { phase: 'later' })} />)
        expect(screen.getByText(/Not a compaction phase/)).toBeInTheDocument()
    })
})

describe('ErrorBlock for a conversation past its context limit', () => {
    const error = (code: string): ErrorItem => ({
        kind: 'error',
        key: 'error:1',
        message: 'This conversation is too long. Send your message again.',
        code,
    })

    it('shows the message without the machine code', () => {
        render(<ErrorBlock item={error('context_limit')} />)
        expect(screen.getByText(/conversation is too long/)).toBeInTheDocument()
        expect(screen.queryByText('context_limit')).toBeNull()
    })

    it('keeps the code under any other error', () => {
        render(<ErrorBlock item={error('rate_limited')} />)
        expect(screen.getByText('rate_limited')).toBeInTheDocument()
    })
})
