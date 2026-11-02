import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { CompactionItem, TextItem, TimelineItem, UserItem } from '@ragbits/agui'
import { AguiProvider, ConversationView } from '@ragbits/agui-react'
import type { BlockProps, TurnSelectionApi } from '@ragbits/agui-react'

afterEach(cleanup)

const user = (id: string): UserItem => ({ kind: 'user', key: `user:${id}`, id, text: `question ${id}` })
const text = (id: string): TextItem => ({
    kind: 'text',
    key: `text:${id}`,
    messageId: id,
    text: `answer ${id}`,
    streaming: false,
})
const compaction: CompactionItem = {
    kind: 'compaction',
    key: 'compaction:1',
    phase: 'done',
    reason: 'manual',
    beforeTokens: null,
    afterTokens: null,
    summary: null,
    prepared: false,
}
const TWO_TURNS: TimelineItem[] = [user('a'), text('1'), user('b'), text('2')]

function api(overrides: Partial<TurnSelectionApi> = {}): TurnSelectionApi {
    return { active: true, onToggle: vi.fn(), ...overrides }
}

const userRows = (container: HTMLElement) =>
    Array.from(container.querySelectorAll<HTMLElement>('li.agui-row-user'))
const runs = (container: HTMLElement) => Array.from(container.querySelectorAll<HTMLElement>('li.agui-run'))

describe('without the selection seam', () => {
    it('renders the same DOM whether the seam is omitted, inactive, or given a set', () => {
        const plain = render(<ConversationView items={TWO_TURNS} />).container.innerHTML
        cleanup()
        const inactive = render(
            <ConversationView
                items={TWO_TURNS}
                selection={api({ active: false })}
                selected={new Set(['a'])}
            />
        ).container.innerHTML
        expect(inactive).toBe(plain)
    })

    it('keeps the two-column user row: no checkbox, no selection attributes', () => {
        const { container } = render(<ConversationView items={TWO_TURNS} />)
        for (const row of userRows(container)) {
            expect(row.className).toBe('agui-row agui-row-user')
            expect(row.hasAttribute('data-selecting')).toBe(false)
            expect(row.hasAttribute('data-selected')).toBe(false)
            expect(row.querySelector('.agui-select')).toBeNull()
            expect(Array.from(row.children).map((child) => child.className)).toEqual([
                'agui-spine',
                'agui-row-body',
            ])
        }
        expect(screen.queryAllByRole('checkbox')).toHaveLength(0)
    })
})

describe('with the selection seam active', () => {
    it('puts a checkbox in the gutter of every user turn, before the avatar column', () => {
        const { container } = render(<ConversationView items={TWO_TURNS} selection={api()} />)
        const rows = userRows(container)
        expect(rows).toHaveLength(2)
        for (const row of rows) {
            expect(row.getAttribute('data-selecting')).toBe('true')
            expect(Array.from(row.children).map((child) => child.className)).toEqual([
                'agui-select',
                'agui-spine',
                'agui-row-body',
            ])
        }
        expect(screen.getAllByRole('checkbox')).toHaveLength(2)
    })

    it('shows the selected turns checked, marked with the run that answers them', () => {
        const { container } = render(
            <ConversationView items={TWO_TURNS} selection={api()} selected={new Set(['b'])} />
        )
        const [first, second] = screen.getAllByRole('checkbox')
        expect(first).not.toBeChecked()
        expect(second).toBeChecked()
        const [rowA, rowB] = userRows(container)
        expect(rowA.hasAttribute('data-selected')).toBe(false)
        expect(rowB.getAttribute('data-selected')).toBe('true')
        const [runA, runB] = runs(container)
        expect(runA.hasAttribute('data-selected')).toBe(false)
        expect(runB.getAttribute('data-selected')).toBe('true')
    })

    it('keeps a run with its turn across a compaction, and marks no run before the first turn', () => {
        const { container } = render(
            <ConversationView
                items={[text('orphan'), user('a'), compaction, text('1')]}
                selection={api()}
                selected={new Set(['a'])}
            />
        )
        const [orphan, answer] = runs(container)
        expect(orphan.hasAttribute('data-selected')).toBe(false)
        expect(answer.getAttribute('data-selected')).toBe('true')
    })

    it('names every checkbox, from the host when it describes the turn and from the turn otherwise', () => {
        render(
            <ConversationView
                items={TWO_TURNS}
                selection={api({ describe: (id) => `Include ${id}` })}
            />
        )
        expect(screen.getAllByRole('checkbox').map((box) => box.getAttribute('aria-label'))).toEqual([
            'Include a',
            'Include b',
        ])
        cleanup()
        render(<ConversationView items={TWO_TURNS} selection={api()} />)
        for (const box of screen.getAllByRole('checkbox')) {
            expect(box).toHaveAccessibleName(/question/)
        }
    })

    it('states selection through the checkbox, not only through colour', () => {
        render(<ConversationView items={TWO_TURNS} selection={api()} selected={new Set(['a'])} />)
        const [first, second] = screen.getAllByRole('checkbox') as HTMLInputElement[]
        expect([first.checked, second.checked]).toEqual([true, false])
    })

    it('reports a click as a toggle of that turn, and a Shift-click as a range toggle', () => {
        const selection = api()
        render(<ConversationView items={TWO_TURNS} selection={selection} />)
        const [first, second] = screen.getAllByRole('checkbox')
        fireEvent.click(first)
        expect(selection.onToggle).toHaveBeenLastCalledWith('a', { range: false })
        fireEvent.click(second, { shiftKey: true })
        expect(selection.onToggle).toHaveBeenLastCalledWith('b', { range: true })
    })

    it('toggles a turn on a click anywhere in its question or its answer, Shift for a range', () => {
        const selection = api()
        render(<ConversationView items={TWO_TURNS} selection={selection} />)
        fireEvent.click(screen.getByText('question a'))
        expect(selection.onToggle).toHaveBeenLastCalledWith('a', { range: false })
        fireEvent.click(screen.getByText('answer 2'), { shiftKey: true })
        expect(selection.onToggle).toHaveBeenLastCalledWith('b', { range: true })
        expect(selection.onToggle).toHaveBeenCalledTimes(2)
    })

    it('leaves a click on a control inside a turn to the control', () => {
        const Linked = ({ item }: BlockProps) => (
            <p>
                {item.kind === 'text' ? item.text : null} <a href="#source">source</a>{' '}
                <button type="button">copy</button>
            </p>
        )
        const selection = api()
        render(
            <AguiProvider renderers={{ blocks: { text: Linked } }}>
                <ConversationView items={TWO_TURNS} selection={selection} />
            </AguiProvider>
        )
        fireEvent.click(screen.getAllByText('source')[0])
        fireEvent.click(screen.getAllByRole('button', { name: 'copy' })[0])
        expect(selection.onToggle).not.toHaveBeenCalled()
        fireEvent.click(screen.getAllByRole('checkbox')[0])
        expect(selection.onToggle).toHaveBeenCalledTimes(1)
    })

    it('picks nothing when the click ends a drag over text', () => {
        const selection = api()
        render(<ConversationView items={TWO_TURNS} selection={selection} />)
        const answer = screen.getByText('answer 1')
        window.getSelection()?.selectAllChildren(answer)
        fireEvent.click(answer)
        window.getSelection()?.removeAllRanges()
        expect(selection.onToggle).not.toHaveBeenCalled()
    })

    it('marks only selectable turns as click targets, and only while selecting', () => {
        const turns = (container: HTMLElement) =>
            Array.from(container.querySelectorAll<HTMLElement>('[data-turn]')).map(
                (row) => `${row.className}:${row.dataset.turn}`
            )
        const selection = api({ isSelectable: (id) => id !== 'a' })
        const { container } = render(<ConversationView items={TWO_TURNS} selection={selection} />)
        expect(turns(container)).toEqual(['agui-row agui-row-user:b', 'agui-run:b'])
        fireEvent.click(screen.getByText('answer 1'))
        expect(selection.onToggle).not.toHaveBeenCalled()
        cleanup()
        const idle = render(<ConversationView items={TWO_TURNS} selection={api({ active: false })} />)
        expect(turns(idle.container)).toEqual([])
    })

    it('disables the checkbox of a turn the host cannot address', () => {
        const selection = api({ isSelectable: (id) => id !== 'a' })
        render(<ConversationView items={TWO_TURNS} selection={selection} />)
        const [first, second] = screen.getAllByRole('checkbox')
        expect(first).toBeDisabled()
        expect(second).toBeEnabled()
        fireEvent.click(first)
        expect(selection.onToggle).not.toHaveBeenCalled()
    })

    it('disables the checkbox of a turn whose id the client made up, whatever the host says', () => {
        const items = [{ ...user('a'), stored: false }, text('1'), user('b'), text('2')]
        const selection = api({ isSelectable: () => true })
        render(<ConversationView items={items} selection={selection} />)
        const [first, second] = screen.getAllByRole('checkbox')
        expect(first).toBeDisabled()
        expect(second).toBeEnabled()
        fireEvent.click(first)
        expect(selection.onToggle).not.toHaveBeenCalled()
    })

    it('keeps the checkbox when the app overrides the user block', () => {
        const Mine = ({ item }: BlockProps) => <p>{item.kind === 'user' ? `mine ${item.id}` : null}</p>
        render(
            <AguiProvider renderers={{ blocks: { user: Mine } }}>
                <ConversationView items={TWO_TURNS} selection={api()} />
            </AguiProvider>
        )
        expect(screen.getByText('mine a')).toBeInTheDocument()
        expect(screen.getAllByRole('checkbox')).toHaveLength(2)
    })

    it('re-renders only the toggled turn when the selected set changes', () => {
        const renders = new Map<string, number>()
        const Counting = ({ item }: BlockProps) => {
            renders.set(item.key, (renders.get(item.key) ?? 0) + 1)
            return <p>{item.key}</p>
        }
        const selection = api()
        const renderers = { blocks: { user: Counting, text: Counting } }
        const view = (selected: ReadonlySet<string>) => (
            <AguiProvider renderers={renderers}>
                <ConversationView items={TWO_TURNS} selection={selection} selected={selected} />
            </AguiProvider>
        )
        const { rerender } = render(view(new Set()))
        const before = new Map(renders)
        rerender(view(new Set(['b'])))
        const rendered = (key: string) => (renders.get(key) ?? 0) - (before.get(key) ?? 0)
        expect(rendered('user:b')).toBe(1)
        expect(rendered('user:a')).toBe(0)
        expect(rendered('text:1')).toBe(0)
        expect(rendered('text:2')).toBe(0)
    })
})
