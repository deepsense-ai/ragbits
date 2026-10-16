/**
 * The prototype controls (ADR 0142's three homes, drawn before their features exist): each is a
 * real-looking control that keeps its own UI state and says "coming soon" through the widget's
 * toast instead of doing nothing.
 */
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { Composer } from '../src/components/Composer'
import { HeaderPlaceholders, PREVIEW_SCOPE, WorkspacePlaceholders } from '../src/components/Placeholders'
import { ToastProvider } from '../src/components/Toast'
import { ScopesProvider } from '../src/scopes'

afterEach(cleanup)
beforeEach(() => vi.useFakeTimers({ shouldAdvanceTime: true }))
afterEach(() => vi.useRealTimers())

describe('coming-soon controls', () => {
    it('exist only for a caller holding the preview scope', () => {
        const { rerender } = render(
            <ScopesProvider value={null}>
                <ToastProvider>
                    <HeaderPlaceholders />
                    <WorkspacePlaceholders />
                    <Composer sendBlocked={false} onSend={() => {}} onStop={() => {}} />
                </ToastProvider>
            </ScopesProvider>
        )
        expect(screen.queryByTestId('placeholder-usage')).toBeNull()
        expect(screen.queryByTestId('placeholder-scheduled-tasks')).toBeNull()
        expect(screen.queryByTestId('composer-model')).toBeNull()
        rerender(
            <ScopesProvider value={['reports:read']}>
                <ToastProvider>
                    <HeaderPlaceholders />
                </ToastProvider>
            </ScopesProvider>
        )
        expect(screen.queryByTestId('placeholder-usage')).toBeNull()
    })

    it('a header placeholder raises a toast that clears on its own', () => {
        render(
            <ScopesProvider value={[PREVIEW_SCOPE]}>
                <ToastProvider>
                    <HeaderPlaceholders />
                </ToastProvider>
            </ScopesProvider>
        )
        expect(screen.queryByRole('status')).toBeNull()
        fireEvent.click(screen.getByRole('button', { name: /usage/i }))
        expect(screen.getByRole('status')).toHaveTextContent('Usage — coming soon')
        act(() => vi.advanceTimersByTime(2500))
        expect(screen.queryByRole('status')).toBeNull()
    })

    it('the composer pickers keep their choice and say the choice goes nowhere yet', async () => {
        render(
            <ScopesProvider value={[PREVIEW_SCOPE]}>
                <ToastProvider>
                    <Composer sendBlocked={false} onSend={() => {}} onStop={() => {}} />
                </ToastProvider>
            </ScopesProvider>
        )
        const model = screen.getByTestId('composer-model')
        expect(model).toHaveAccessibleName('Model: Claude Opus 5')
        // Options exist only while the picker is open (the toggle event lands a tick later).
        expect(screen.queryByRole('option')).toBeNull()
        fireEvent.click(model)
        fireEvent.click(await screen.findByRole('option', { name: /GPT-5/ }))
        expect(model).toHaveAccessibleName('Model: GPT-5')
        expect(model).toHaveFocus()
        expect(screen.getByRole('status')).toHaveTextContent(/coming soon/)

        const deep = screen.getByTestId('composer-deep-thinking')
        expect(deep).toHaveAttribute('aria-pressed', 'false')
        fireEvent.click(deep)
        expect(deep).toHaveAttribute('aria-pressed', 'true')
    })
})
