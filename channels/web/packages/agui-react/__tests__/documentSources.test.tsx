import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { foldLog, RAGBITS_CUSTOM, type LogEntry } from '@ragbits/agui'
import { AguiProvider, ConversationView } from '../src'

afterEach(cleanup)

const source = (messageId = 'a1', title = 'Handbook'): LogEntry => ({
    type: 'CUSTOM', name: RAGBITS_CUSTOM.documentSource,
    value: { id: 'handbook', messageId, title, metadata: { page: 12 } },
})
const answer = (messageId: string): LogEntry[] => [
    { type: 'TEXT_MESSAGE_START', messageId },
    { type: 'TEXT_MESSAGE_CONTENT', messageId, delta: `Answer ${messageId}` },
    { type: 'TEXT_MESSAGE_END', messageId },
]

describe('document sources', () => {
    it('places early and late sources below their own messages and forwards their locator', () => {
        const open = vi.fn()
        const items = foldLog([source(), ...answer('a1'), ...answer('a2'), source('a2', 'Another citation')]).items
        const { container } = render(
            <AguiProvider onOpenDocumentSource={open}><ConversationView items={items} /></AguiProvider>,
        )
        const rows = container.querySelectorAll('[data-kind="text"]')
        expect(within(rows[0] as HTMLElement).getByRole('button', { name: 'Handbook' })).toBeTruthy()
        expect(within(rows[1] as HTMLElement).getByRole('button', { name: 'Another citation' })).toBeTruthy()
        expect(container.querySelector('[data-kind="document_source"]')).toBeNull()
        fireEvent.click(screen.getByRole('button', { name: 'Handbook' }))
        expect(open).toHaveBeenCalledWith(expect.objectContaining({ id: 'handbook', messageId: 'a1', metadata: { page: 12 } }))
    })

    it('keeps an unmatched source visible and attaches it when the message starts streaming', () => {
        const view = render(<ConversationView items={foldLog([source()]).items} />)
        expect(view.container.querySelector('[data-kind="document_source"]')).toHaveTextContent('Handbook')
        view.rerender(<ConversationView items={foldLog([source(), { type: 'TEXT_MESSAGE_START', messageId: 'a1' }]).items} />)
        expect(view.container.querySelector('[data-kind="text"]')).toHaveTextContent('Handbook')
        expect(screen.queryByRole('button', { name: 'Handbook' })).toBeNull()
    })

    it('updates a repeated document citation without duplicating it, independently for each answer', () => {
        const documents = foldLog([source(), source('a1', 'Revised title'), source('a2')]).items
        expect(documents).toHaveLength(2)
        expect(documents[0]).toMatchObject({ title: 'Revised title', messageId: 'a1' })
        expect(documents[1]).toMatchObject({ title: 'Handbook', messageId: 'a2' })
    })

    it('preserves host block overrides beneath a custom answer renderer', () => {
        render(
            <AguiProvider renderers={{ blocks: {
                text: () => <p>Custom answer</p>,
                document_source: ({ item }) => <p>Custom source: {item.title}</p>,
            } }}><ConversationView items={foldLog([...answer('a1'), source()]).items} /></AguiProvider>,
        )
        expect(screen.getByRole('list', { name: 'Document sources' })).toHaveTextContent('Custom source: Handbook')
    })

    it.each([{}, { id: 123, messageId: 'a1', title: 'Bad' }, { id: 'd', messageId: 'a1', title: 'Bad', metadata: [] }])(
        'keeps malformed events visible instead of producing a broken source: %j', (value) => {
            expect(foldLog([{ type: 'CUSTOM', name: RAGBITS_CUSTOM.documentSource, value }]).items[0].kind).toBe('event')
        },
    )
})
