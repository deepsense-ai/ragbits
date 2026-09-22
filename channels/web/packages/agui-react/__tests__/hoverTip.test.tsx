/**
 * The hover tip's own behaviour, which nothing covered: which side it opens on, what it does when
 * the page moves under it, and that it does not exist at all where hover does not.
 *
 * All three come from the same place — it is pinned in *viewport* coordinates, in a portal, because
 * the list it belongs to clips on both axes. That buys it out of the clipping and into every problem
 * a fixed-position element has.
 */
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import {
    HoverTip,
    tipPosition,
    useHoverTip,
} from '../src/components/HoverTip'

afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
})

/** One row that explains itself, driven the way the sidebar drives it. */
function Row({ text = 'shared by alice' }: { text?: string | null }) {
    const { tip, bind } = useHoverTip()
    return (
        <>
            <button type="button" {...bind(text)}>
                Alice’s plan
            </button>
            <HoverTip tip={tip} />
        </>
    )
}

/** jsdom gives every element a zero rect; this is the row's, wherever we want it. */
const rowAt = (left: number, right: number) =>
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockReturnValue({
        top: 100,
        bottom: 140,
        left,
        right,
        width: right - left,
        height: 40,
        x: left,
        y: 100,
        toJSON: () => ({}),
    } as DOMRect)

describe('HoverTip placement', () => {
    it('opens to the right of the row, centred on it', () => {
        vi.stubGlobal('innerWidth', 1200)
        vi.stubGlobal('innerHeight', 800)
        const rect = rowAt(0, 240)
        try {
            render(<Row />)
            fireEvent.mouseEnter(screen.getByRole('button'))

            const tip = screen.getByRole('tooltip')
            expect(tip).toHaveStyle({ left: '248px', top: '120px' })
            expect(tip.style.right).toBe('')
        } finally {
            rect.mockRestore()
        }
    })

    it('flips to the left rather than opening off the screen', () => {
        // The compact history panel renders this same list full-width, so the row's right edge is
        // the viewport's — and a 15rem tip opened 8px past it was simply not on screen.
        vi.stubGlobal('innerWidth', 400)
        vi.stubGlobal('innerHeight', 800)
        const rect = rowAt(16, 384)
        try {
            render(<Row />)
            fireEvent.mouseEnter(screen.getByRole('button'))

            const tip = screen.getByRole('tooltip')
            expect(tip.style.left).toBe('')
            // Measured from the viewport's right edge, so it sits left of the row: 400 - 16 + 8.
            expect(tip).toHaveStyle({ right: '392px' })
        } finally {
            rect.mockRestore()
        }
    })

    it('keeps the tip inside the viewport vertically', () => {
        vi.stubGlobal('innerWidth', 1200)
        vi.stubGlobal('innerHeight', 300)
        // A row scrolled most of the way off the bottom. `translateY(-50%)` centres the tip on
        // `top`, so an unclamped centre puts half of it past the edge.
        expect(tipPosition({ top: 600, bottom: 640, left: 0, right: 240 }).top).toBe(292)
        expect(tipPosition({ top: -80, bottom: -40, left: 0, right: 240 }).top).toBe(8)
    })
})

describe('HoverTip dismissal', () => {
    const open = () => {
        vi.stubGlobal('innerWidth', 1200)
        vi.stubGlobal('innerHeight', 800)
        render(<Row />)
        fireEvent.mouseEnter(screen.getByRole('button'))
        expect(screen.getByRole('tooltip')).toBeInTheDocument()
    }

    it('closes when anything scrolls', () => {
        // Pinned in viewport coordinates, so a scroll has already moved the row out from under it.
        // Closing rather than following is the actions menu's decision too — a hint stranded beside
        // the wrong row is worse than no hint.
        const rect = rowAt(0, 240)
        try {
            open()
            fireEvent.scroll(document)
            expect(screen.queryByRole('tooltip')).toBeNull()
        } finally {
            rect.mockRestore()
        }
    })

    it('closes when the window resizes', () => {
        const rect = rowAt(0, 240)
        try {
            open()
            fireEvent(window, new Event('resize'))
            expect(screen.queryByRole('tooltip')).toBeNull()
        } finally {
            rect.mockRestore()
        }
    })

    it('opens nothing for a row with nothing to say', () => {
        const rect = rowAt(0, 240)
        try {
            render(<Row text={null} />)
            fireEvent.mouseEnter(screen.getByRole('button'))
            expect(screen.queryByRole('tooltip')).toBeNull()
        } finally {
            rect.mockRestore()
        }
    })
})

describe('HoverTip where there is no hover', () => {
    it('opens no tip at all on a device that cannot hover', () => {
        // A tap synthesises `mouseenter` and never sends `mouseleave`, so a tip opened by a finger
        // stayed open indefinitely. It is also the wrong place for the text on such a device, which
        // is why the row carries it there instead (`.agui-sidebar-item-subtitle`).
        vi.stubGlobal(
            'matchMedia',
            vi.fn((query: string) => ({
                matches: query === '(hover: none)',
                addEventListener: () => {},
                removeEventListener: () => {},
            }))
        )
        const rect = rowAt(0, 240)
        try {
            render(<Row />)
            fireEvent.mouseEnter(screen.getByRole('button'))

            expect(screen.queryByRole('tooltip')).toBeNull()
        } finally {
            rect.mockRestore()
        }
    })
})
