import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { MessageFeedback, TextItem, TimelineItem, UserItem } from '@ragbits/agui'
import { AguiProvider, ConversationView } from '@ragbits/agui-react'
import type { BlockProps, FeedbackApi, MessageActionItem } from '@ragbits/agui-react'

afterEach(cleanup)

const user = (id: string): UserItem => ({ kind: 'user', key: `user:${id}`, id, text: `question ${id}` })
const text = (id: string, streaming = false): TextItem => ({
    kind: 'text',
    key: `text:${id}`,
    messageId: id,
    text: `answer ${id}`,
    streaming,
})
const TWO_TURNS: TimelineItem[] = [user('a'), text('1'), user('b'), text('2')]

const feedback = (): FeedbackApi => ({ allowUp: true, allowDown: true, categories: [], onRate: vi.fn() })
const action = (overrides: Partial<MessageActionItem> = {}): MessageActionItem => ({
    id: 'report',
    label: 'Report this answer',
    icon: 'flag',
    onSelect: vi.fn(),
    ...overrides,
})
const actionButtons = () => screen.queryAllByRole('button', { name: 'Report this answer' })

describe('without message actions', () => {
    it('renders the same DOM whether the seam is omitted or empty, with and without the thumbs', () => {
        for (const api of [undefined, feedback()]) {
            const plain = render(<ConversationView items={TWO_TURNS} feedback={api} />).container.innerHTML
            cleanup()
            const empty = render(
                <ConversationView items={TWO_TURNS} feedback={api} messageActions={[]} />
            ).container.innerHTML
            cleanup()
            const allHidden = render(
                <ConversationView
                    items={TWO_TURNS}
                    feedback={api}
                    messageActions={[action({ isVisible: () => false })]}
                />
            ).container.innerHTML
            cleanup()
            expect(empty).toBe(plain)
            expect(allHidden).toBe(plain)
        }
    })

    it('says no note was saved when there are no thumbs to have saved it', () => {
        const ratings = new Map<string, MessageFeedback>([
            ['1', { rating: 'down', category: null, comment: 'wrong' }],
        ])
        render(<ConversationView items={TWO_TURNS} ratings={ratings} messageActions={[action()]} />)
        expect(actionButtons()).toHaveLength(2)
        expect(screen.queryByText('note saved')).toBeNull()
    })

    it('renders no action area at all without feedback', () => {
        const { container } = render(<ConversationView items={TWO_TURNS} />)
        expect(container.querySelector('.agui-actions')).toBeNull()
    })
})

describe('with a message action', () => {
    it('renders it after the thumbs, in the same action row', () => {
        const { container } = render(
            <ConversationView items={[user('a'), text('1')]} feedback={feedback()} messageActions={[action()]} />
        )
        const row = container.querySelector('.agui-actions-row')
        expect(Array.from(row?.querySelectorAll('button') ?? []).map((button) => button.getAttribute('aria-label'))).toEqual([
            'Good response',
            'Bad response',
            'Report this answer',
        ])
    })

    it('renders without any feedback contribution, one per finished answer', () => {
        render(<ConversationView items={TWO_TURNS} messageActions={[action()]} />)
        expect(actionButtons()).toHaveLength(2)
        expect(screen.queryByRole('button', { name: 'Good response' })).toBeNull()
    })

    it('gives none to a streaming answer, a user turn or any other item', () => {
        render(
            <ConversationView
                items={[user('a'), { kind: 'reasoning', key: 'r', text: 'hm', streaming: false } as TimelineItem, text('1', true)]}
                messageActions={[action()]}
            />
        )
        expect(actionButtons()).toHaveLength(0)
    })

    it('hides the action on the answers its isVisible refuses', () => {
        render(<ConversationView items={TWO_TURNS} messageActions={[action({ isVisible: (id) => id === '2' })]} />)
        expect(actionButtons()).toHaveLength(1)
    })

    it('reports the assistant message id of the row it was pressed on', () => {
        const onSelect = vi.fn()
        render(<ConversationView items={TWO_TURNS} messageActions={[action({ onSelect })]} />)
        fireEvent.click(actionButtons()[1])
        expect(onSelect).toHaveBeenCalledExactlyOnceWith('2')
    })

    it('is a native button: named, focusable, and activated from the keyboard', () => {
        render(<ConversationView items={[user('a'), text('1')]} messageActions={[action(), action({ id: 'copy', label: 'Copy', icon: undefined })]} />)
        const [report, copy] = screen.getAllByRole('button')
        expect(report).toHaveAccessibleName('Report this answer')
        expect(report).toHaveAttribute('title', 'Report this answer')
        expect(report.tagName).toBe('BUTTON')
        report.focus()
        expect(report).toHaveFocus()
        expect(copy).toHaveTextContent('Copy')
        expect(copy).toHaveAccessibleName('Copy')
    })

    it('draws an element icon as given', () => {
        render(
            <ConversationView
                items={[user('a'), text('1')]}
                messageActions={[action({ icon: <b data-testid="mine" /> })]}
            />
        )
        expect(screen.getByTestId('mine')).toBeInTheDocument()
    })

    it('keeps the action when the app overrides the text block', () => {
        const Mine = ({ item }: BlockProps) => <p>{item.kind === 'text' ? `mine ${item.text}` : null}</p>
        render(
            <AguiProvider renderers={{ blocks: { text: Mine } }}>
                <ConversationView items={[user('a'), text('1')]} messageActions={[action()]} />
            </AguiProvider>
        )
        expect(screen.getByText('mine answer 1')).toBeInTheDocument()
        expect(actionButtons()).toHaveLength(1)
    })

    it('leaves the thumbs working beside it', () => {
        const api = feedback()
        render(<ConversationView items={[user('a'), text('1')]} feedback={api} messageActions={[action()]} />)
        fireEvent.click(screen.getByRole('button', { name: 'Good response' }))
        expect(api.onRate).toHaveBeenCalledWith('1', 'up')
    })
})

describe('with several actions', () => {
    it('renders every action, in the order given', () => {
        render(
            <ConversationView
                items={[user('a'), text('1')]}
                messageActions={[action({ id: 'x', label: 'First' }), action({ id: 'y', label: 'Second' })]}
            />
        )
        expect(screen.getAllByRole('button').map((button) => button.getAttribute('aria-label'))).toEqual(['First', 'Second'])
    })
})

describe('message action rows', () => {
    it('re-render only for their own visibility', () => {
        const renders = new Map<string, number>()
        const Counting = ({ item }: BlockProps) => {
            renders.set(item.key, (renders.get(item.key) ?? 0) + 1)
            return <p>{item.key}</p>
        }
        const visibleOn = new Set(['1'])
        const items = [user('a'), text('1'), user('b'), text('2')]
        const actions = [action({ isVisible: (id) => visibleOn.has(id) })]
        const renderers = { blocks: { text: Counting } }
        const view = () => (
            <AguiProvider renderers={renderers}>
                <ConversationView items={items} messageActions={actions} />
            </AguiProvider>
        )
        const { rerender } = render(view())
        expect(actionButtons()).toHaveLength(1)
        const before = new Map(renders)
        visibleOn.add('2')
        rerender(view())
        const rendered = (key: string) => (renders.get(key) ?? 0) - (before.get(key) ?? 0)
        expect(actionButtons()).toHaveLength(2)
        expect(rendered('text:2')).toBe(1)
        expect(rendered('text:1')).toBe(0)
    })

    it('do not re-render for a rebuilt array around the same actions', () => {
        const renders = new Map<string, number>()
        const Counting = ({ item }: BlockProps) => {
            renders.set(item.key, (renders.get(item.key) ?? 0) + 1)
            return <p>{item.key}</p>
        }
        const report = action()
        const renderers = { blocks: { text: Counting } }
        const view = () => (
            <AguiProvider renderers={renderers}>
                <ConversationView items={TWO_TURNS} messageActions={[report]} />
            </AguiProvider>
        )
        const { rerender } = render(view())
        const before = new Map(renders)
        rerender(view())
        expect(actionButtons()).toHaveLength(2)
        expect(renders).toEqual(before)
    })
})
