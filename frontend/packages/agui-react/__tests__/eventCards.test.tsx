import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import { AGUI_EVENT_TYPES, RAGBITS_CUSTOM_NAMES } from '@ragbits/agui'
import type { AguiEvent } from '@ragbits/agui'
import { CUSTOM_EXAMPLES, EVENT_EXAMPLES } from '@ragbits/agui/fixtures'
import { EventCard } from '@ragbits/agui-react'

afterEach(cleanup)

describe('EventCard catalog coverage', () => {
    it('has at least one fixture for every protocol event type', () => {
        for (const type of AGUI_EVENT_TYPES) {
            expect(
                EVENT_EXAMPLES[type],
                `missing fixture for ${type}`
            ).toBeDefined()
            expect(EVENT_EXAMPLES[type].length).toBeGreaterThan(0)
        }
    })

    it('has a fixture for every reserved ragbits.* custom name', () => {
        for (const name of RAGBITS_CUSTOM_NAMES) {
            expect(
                CUSTOM_EXAMPLES[name],
                `missing fixture for ${name}`
            ).toBeDefined()
        }
    })

    it('renders a labeled card for every event type fixture', () => {
        for (const [type, examples] of Object.entries(EVENT_EXAMPLES)) {
            for (const example of examples) {
                const { container, unmount } = render(
                    <EventCard event={example} />
                )
                expect(
                    container.textContent,
                    `card for ${type} should show its type`
                ).toContain(type)
                unmount()
            }
        }
    })

    it('renders a labeled card for every ragbits.* fixture', () => {
        for (const [name, examples] of Object.entries(CUSTOM_EXAMPLES)) {
            for (const example of examples) {
                const { container, unmount } = render(
                    <EventCard event={example} />
                )
                expect(container.textContent).toContain(name)
                unmount()
            }
        }
    })

    it('renders unknown event types via the visible fallback', () => {
        render(
            <EventCard
                event={{ type: 'SOME_FUTURE_EVENT' } as unknown as AguiEvent}
            />
        )
        expect(screen.getByText('SOME_FUTURE_EVENT')).toBeInTheDocument()
        expect(screen.getByText(/kept visible/i)).toBeInTheDocument()
    })
})
