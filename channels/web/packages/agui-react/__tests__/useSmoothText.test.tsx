import { act, cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { useSmoothText } from '../src/useSmoothText'

function Probe({ text, streaming }: { text: string; streaming: boolean }) {
    return <span data-testid="out">{useSmoothText(text, streaming)}</span>
}
const out = () => screen.getByTestId('out').textContent

afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
})

describe('useSmoothText', () => {
    it('shows a finished (non-streaming) message in full immediately — history/replay never animates', () => {
        render(<Probe text="hello world" streaming={false} />)
        expect(out()).toBe('hello world')
    })

    it('shows the full text immediately under prefers-reduced-motion', () => {
        vi.stubGlobal(
            'matchMedia',
            vi.fn(() => ({ matches: true }))
        )
        render(<Probe text="reduced motion text" streaming />)
        expect(out()).toBe('reduced motion text')
    })

    it('reveals a streaming message as a growing prefix that reaches the full text', () => {
        const frames: FrameRequestCallback[] = []
        let now = 0
        vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => frames.push(cb))
        vi.stubGlobal('cancelAnimationFrame', () => {})
        vi.spyOn(performance, 'now').mockImplementation(() => now)
        const flush = (dtMs: number) => {
            now += dtMs
            const pending = frames.splice(0)
            act(() => pending.forEach((cb) => cb(now)))
        }

        const text = 'the quick brown fox jumps over the lazy dog'
        render(<Probe text={text} streaming />)
        expect(out()).toBe('') // nothing revealed before the first frame

        flush(16) // one ~frame → a partial prefix of the text
        const partial = out() ?? ''
        expect(partial.length).toBeGreaterThan(0)
        expect(partial.length).toBeLessThan(text.length)
        expect(text.startsWith(partial)).toBe(true)

        flush(1000) // a large step clears the remaining backlog
        expect(out()).toBe(text)
    })

    it('finishes revealing after the stream ends (streaming -> false), never snapping', () => {
        const frames: FrameRequestCallback[] = []
        let now = 0
        vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => frames.push(cb))
        vi.stubGlobal('cancelAnimationFrame', () => {})
        vi.spyOn(performance, 'now').mockImplementation(() => now)
        const flush = (dtMs: number) => {
            now += dtMs
            const pending = frames.splice(0)
            act(() => pending.forEach((cb) => cb(now)))
        }

        const text = 'answer complete'
        const { rerender } = render(<Probe text={text} streaming />)
        flush(16)
        expect((out() ?? '').length).toBeLessThan(text.length) // still mid-reveal

        // The stream ends while the reveal is still catching up — it must finish, not snap.
        rerender(<Probe text={text} streaming={false} />)
        flush(1000)
        expect(out()).toBe(text)
    })
})
