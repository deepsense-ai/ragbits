import { describe, expect, it, vi } from 'vitest'
import { fireEvent, render, within } from '@testing-library/react'
import { Composer } from '../src/components/Composer'

/**
 * Slash suggestions (ADR 0124): a `/` at the start of the message opens the commands a plugin
 * contributed, filtered as the name is typed; picking one puts `/name ` under the cursor and
 * leaves sending to the writer.
 */
const commands = [
    { name: 'weekly-status', description: 'Shipped, blocked and next for a team.', hint: '[team]' },
    { name: 'say-my-name', description: 'Who the agent thinks you are.' },
    { name: 'refund', description: 'When money is owed.', hint: '[order]' },
]

function mount() {
    const onSend = vi.fn()
    const view = render(<Composer sendBlocked={false} onSend={onSend} onStop={() => {}} slashCommands={commands} />)
    const ui = within(view.container)
    const box = ui.getByLabelText('Message the agent') as HTMLTextAreaElement
    return { ui, box, onSend }
}

describe('Composer slash suggestions', () => {
    it('lists the commands above the skills, divided, even when a skill matches the name better', () => {
        const view = render(
            <Composer
                sendBlocked={false}
                onSend={() => {}}
                onStop={() => {}}
                slashCommands={[
                    { name: 'plot', description: 'A skill.', skill: true },
                    { name: 'replan', description: 'A command.' },
                ]}
            />
        )
        const ui = within(view.container)
        fireEvent.change(ui.getByLabelText('Message the agent'), { target: { value: '/pl' } })
        const items = [...ui.getByRole('listbox').children]
        expect(items.map((item) => item.getAttribute('role'))).toEqual(['option', 'presentation', 'option'])
        expect(items[0]).toHaveTextContent('/replan')
        expect(items[2]).toHaveTextContent('/plot')
    })

    it('draws no divider when only skills match', () => {
        const view = render(
            <Composer
                sendBlocked={false}
                onSend={() => {}}
                onStop={() => {}}
                slashCommands={[{ name: 'plot', description: 'A skill.', skill: true }]}
            />
        )
        const ui = within(view.container)
        fireEvent.change(ui.getByLabelText('Message the agent'), { target: { value: '/' } })
        expect(ui.getByRole('listbox').children).toHaveLength(1)
    })

    it('lists matching commands with their descriptions while a command is being typed', () => {
        const { ui, box } = mount()
        expect(ui.queryByRole('listbox')).toBeNull()
        fireEvent.change(box, { target: { value: '/' } })
        expect(ui.getAllByRole('option')).toHaveLength(3)
        fireEvent.change(box, { target: { value: '/we' } })
        const options = ui.getAllByRole('option')
        expect(options).toHaveLength(1)
        expect(options[0]).toHaveTextContent('/weekly-status')
        expect(options[0]).toHaveTextContent('[team]')
        expect(options[0]).toHaveTextContent('Shipped, blocked and next for a team.')
        fireEvent.change(box, { target: { value: '/we now' } })
        expect(ui.queryByRole('listbox')).toBeNull()
    })

    it('inserts the highlighted command on Enter instead of sending, and sends on the next Enter', () => {
        const { ui, box, onSend } = mount()
        fireEvent.change(box, { target: { value: '/s' } })
        fireEvent.keyDown(box, { key: 'Enter' })
        expect(onSend).not.toHaveBeenCalled()
        expect(box.value).toBe('/say-my-name ')
        expect(ui.queryByRole('listbox')).toBeNull()
        fireEvent.keyDown(box, { key: 'Enter' })
        expect(onSend).toHaveBeenCalledWith('/say-my-name ', undefined)
    })

    it('moves the highlight with the arrow keys, picks with Tab or the pointer, and closes on Escape', () => {
        const { ui, box, onSend } = mount()
        fireEvent.change(box, { target: { value: '/' } })
        expect(ui.getAllByRole('option')[0]).toHaveAttribute('aria-selected', 'true')
        fireEvent.keyDown(box, { key: 'ArrowDown' })
        expect(ui.getAllByRole('option')[1]).toHaveAttribute('aria-selected', 'true')
        fireEvent.keyDown(box, { key: 'Tab' })
        expect(box.value).toBe('/say-my-name ')

        fireEvent.change(box, { target: { value: '/' } })
        fireEvent.keyDown(box, { key: 'Escape' })
        expect(ui.queryByRole('listbox')).toBeNull()
        fireEvent.keyDown(box, { key: 'Enter' })
        expect(onSend).toHaveBeenCalledWith('/', undefined)

        fireEvent.change(box, { target: { value: '/w' } })
        fireEvent.mouseDown(ui.getByRole('option'))
        expect(box.value).toBe('/weekly-status ')
    })

    it('offers the word being typed after prose and moves the picked command to the front', () => {
        const { ui, box, onSend } = mount()
        fireEvent.change(box, { target: { value: 'please tell me about ' } })
        expect(ui.queryByRole('listbox')).toBeNull()
        fireEvent.change(box, { target: { value: 'please tell me about /re' } })
        const options = ui.getAllByRole('option')
        expect(options).toHaveLength(1)
        expect(options[0]).toHaveTextContent('/refund')
        fireEvent.keyDown(box, { key: 'Enter' })
        expect(box.value).toBe('/refund please tell me about ')
        expect(ui.queryByRole('listbox')).toBeNull()
        fireEvent.keyDown(box, { key: 'Enter' })
        expect(onSend).toHaveBeenCalledWith('/refund please tell me about ', undefined)
        fireEvent.change(box, { target: { value: 'see /nothing-matches' } })
        expect(ui.queryByRole('listbox')).toBeNull()
    })

    it('renders nothing for a slash when no command matches or none were contributed', () => {
        const { ui, box } = mount()
        fireEvent.change(box, { target: { value: '/zzz' } })
        expect(ui.queryByRole('listbox')).toBeNull()
        const bare = render(<Composer sendBlocked={false} onSend={() => {}} onStop={() => {}} />)
        fireEvent.change(within(bare.container).getByLabelText('Message the agent'), { target: { value: '/' } })
        expect(within(bare.container).queryByRole('listbox')).toBeNull()
    })
})
