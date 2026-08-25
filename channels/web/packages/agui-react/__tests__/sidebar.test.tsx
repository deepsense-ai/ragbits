import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { HistoryApiError, MAX_TITLE_LENGTH, type HistoryClient } from '@ragbits/agui'
import { ConversationSidebar } from '@ragbits/agui-react'

afterEach(cleanup)

function fakeClient(overrides: Partial<HistoryClient> = {}): HistoryClient {
    return {
        list: async () => [
            {
                conversationId: 'c1',
                title: 'Flights to Tokyo',
                sdk: 'stub',
                status: 'active',
                createdAt: null,
                updatedAt: null,
                owned: true,
                sharedBy: null,
            },
        ],
        load: async () => [],
        delete: vi.fn(async () => undefined),
        rename: vi.fn(async (_id: string, title: string) => ({ title })),
        ...overrides,
    } as unknown as HistoryClient
}

describe('ConversationSidebar delete action', () => {
    it('is opt-in: no onDeleted prop, no delete button', async () => {
        render(<ConversationSidebar client={fakeClient()} onSelect={() => {}} />)
        await screen.findByText('Flights to Tokyo')
        expect(screen.queryByRole('button', { name: /delete/i })).toBeNull()
    })

    it('arms on first click, deletes on the second, removes the row and notifies', async () => {
        const client = fakeClient()
        const onDeleted = vi.fn()
        render(
            <ConversationSidebar
                client={client}
                onSelect={() => {}}
                onDeleted={onDeleted}
            />
        )
        await screen.findByText('Flights to Tokyo')

        const del = screen.getByRole('button', { name: 'Delete Flights to Tokyo' })
        fireEvent.click(del)
        expect(client.delete).not.toHaveBeenCalled() // armed, not deleted
        expect(
            screen.getByRole('button', { name: /confirm deleting/i })
        ).toBeInTheDocument()

        fireEvent.click(screen.getByRole('button', { name: /confirm deleting/i }))
        await waitFor(() => expect(client.delete).toHaveBeenCalledWith('c1'))
        expect(onDeleted).toHaveBeenCalledWith('c1')
        expect(screen.queryByText('Flights to Tokyo')).toBeNull()
    })

    it('disarms when the pointer leaves the row', async () => {
        const client = fakeClient()
        render(
            <ConversationSidebar
                client={client}
                onSelect={() => {}}
                onDeleted={() => {}}
            />
        )
        await screen.findByText('Flights to Tokyo')
        fireEvent.click(screen.getByRole('button', { name: 'Delete Flights to Tokyo' }))
        fireEvent.mouseLeave(screen.getByText('Flights to Tokyo').closest('li')!)

        fireEvent.click(screen.getByRole('button', { name: 'Delete Flights to Tokyo' }))
        expect(client.delete).not.toHaveBeenCalled() // still only re-armed — never a one-click delete
    })

    it('keeps the row and shows the error when the server refuses', async () => {
        const client = fakeClient({
            delete: vi.fn(async () => {
                throw new Error('HTTP 500')
            }),
        })
        render(
            <ConversationSidebar
                client={client}
                onSelect={() => {}}
                onDeleted={() => {}}
            />
        )
        await screen.findByText('Flights to Tokyo')
        const del = screen.getByRole('button', { name: 'Delete Flights to Tokyo' })
        fireEvent.click(del)
        fireEvent.click(screen.getByRole('button', { name: /confirm deleting/i }))

        await screen.findByText('HTTP 500')
        expect(screen.getByText('Flights to Tokyo')).toBeInTheDocument()
    })
})

describe('ConversationSidebar rename action', () => {
    it('is opt-in: no onRenamed prop, no rename button', async () => {
        render(<ConversationSidebar client={fakeClient()} onSelect={() => {}} />)
        await screen.findByText('Flights to Tokyo')
        expect(screen.queryByRole('button', { name: /rename/i })).toBeNull()
    })

    it('clicking the rename button swaps the title for an editable input pre-filled with the current title', async () => {
        const client = fakeClient()
        render(
            <ConversationSidebar
                client={client}
                onSelect={() => {}}
                onRenamed={() => {}}
            />
        )
        await screen.findByText('Flights to Tokyo')
        fireEvent.click(screen.getByRole('button', { name: 'Rename Flights to Tokyo' }))

        // Accessible name, not just a placeholder — a screen-reader user landing on the
        // field needs a real label, since placeholder text isn't a substitute for one.
        const input = screen.getByRole('textbox', {
            name: 'Rename Flights to Tokyo',
        }) as HTMLInputElement
        expect(input.value).toBe('Flights to Tokyo')
        expect(input.maxLength).toBe(MAX_TITLE_LENGTH)
    })

    it('hides the delete button while the row is being renamed', async () => {
        const client = fakeClient()
        render(
            <ConversationSidebar
                client={client}
                onSelect={() => {}}
                onDeleted={() => {}}
                onRenamed={() => {}}
            />
        )
        await screen.findByText('Flights to Tokyo')
        expect(
            screen.getByRole('button', { name: 'Delete Flights to Tokyo' })
        ).toBeInTheDocument()

        fireEvent.click(screen.getByRole('button', { name: 'Rename Flights to Tokyo' }))
        expect(
            screen.queryByRole('button', { name: /delete/i })
        ).toBeNull()
    })

    it('starting a rename disarms a pending delete confirmation on the same row', async () => {
        const client = fakeClient()
        render(
            <ConversationSidebar
                client={client}
                onSelect={() => {}}
                onDeleted={() => {}}
                onRenamed={() => {}}
            />
        )
        await screen.findByText('Flights to Tokyo')

        fireEvent.click(screen.getByRole('button', { name: 'Delete Flights to Tokyo' }))
        expect(
            screen.getByRole('button', { name: /confirm deleting/i })
        ).toBeInTheDocument()

        fireEvent.click(screen.getByRole('button', { name: 'Rename Flights to Tokyo' }))
        fireEvent.keyDown(screen.getByRole('textbox'), { key: 'Escape' })

        // Back to the un-armed delete button — a stray click must not delete.
        expect(
            screen.getByRole('button', { name: 'Delete Flights to Tokyo' })
        ).toBeInTheDocument()
        fireEvent.click(screen.getByRole('button', { name: 'Delete Flights to Tokyo' }))
        expect(client.delete).not.toHaveBeenCalled() // armed again, not deleted
    })

    it('Enter commits the rename and swaps back to the title button', async () => {
        const client = fakeClient()
        const onRenamed = vi.fn()
        render(
            <ConversationSidebar
                client={client}
                onSelect={() => {}}
                onRenamed={onRenamed}
            />
        )
        await screen.findByText('Flights to Tokyo')
        fireEvent.click(screen.getByRole('button', { name: 'Rename Flights to Tokyo' }))

        const input = screen.getByRole('textbox')
        fireEvent.change(input, { target: { value: 'Tokyo trip' } })
        // Enter alone must trigger the commit (via the wired e.currentTarget.blur()) — no
        // manual blur here, or this test would stay green even if that wiring were removed.
        fireEvent.keyDown(input, { key: 'Enter' })

        await waitFor(() => expect(client.rename).toHaveBeenCalledWith('c1', 'Tokyo trip'))
        expect(onRenamed).toHaveBeenCalledWith('c1', 'Tokyo trip')
        expect(await screen.findByText('Tokyo trip')).toBeInTheDocument()
        expect(screen.queryByRole('textbox')).toBeNull()
    })

    it('Escape cancels without calling rename', async () => {
        const client = fakeClient()
        render(
            <ConversationSidebar
                client={client}
                onSelect={() => {}}
                onRenamed={() => {}}
            />
        )
        await screen.findByText('Flights to Tokyo')
        fireEvent.click(screen.getByRole('button', { name: 'Rename Flights to Tokyo' }))

        const input = screen.getByRole('textbox')
        fireEvent.change(input, { target: { value: 'Discarded' } })
        fireEvent.keyDown(input, { key: 'Escape' })

        expect(client.rename).not.toHaveBeenCalled()
        expect(screen.getByText('Flights to Tokyo')).toBeInTheDocument()
        expect(screen.queryByRole('textbox')).toBeNull()
    })

    it('blurring with an unchanged or blank value does not call rename', async () => {
        const client = fakeClient()
        render(
            <ConversationSidebar
                client={client}
                onSelect={() => {}}
                onRenamed={() => {}}
            />
        )
        await screen.findByText('Flights to Tokyo')
        fireEvent.click(screen.getByRole('button', { name: 'Rename Flights to Tokyo' }))
        fireEvent.blur(screen.getByRole('textbox'))
        expect(client.rename).not.toHaveBeenCalled()

        fireEvent.click(screen.getByRole('button', { name: 'Rename Flights to Tokyo' }))
        fireEvent.change(screen.getByRole('textbox'), { target: { value: '   ' } })
        fireEvent.blur(screen.getByRole('textbox'))
        expect(client.rename).not.toHaveBeenCalled()
        expect(screen.getByText('Flights to Tokyo')).toBeInTheDocument()
    })

    it('on failure, keeps the editor open with the typed value and shows the real server message', async () => {
        const client = fakeClient({
            rename: vi.fn(async () => {
                throw new HistoryApiError(400, 'title must be at most 80 characters')
            }),
        })
        render(
            <ConversationSidebar
                client={client}
                onSelect={() => {}}
                onRenamed={() => {}}
            />
        )
        await screen.findByText('Flights to Tokyo')
        fireEvent.click(screen.getByRole('button', { name: 'Rename Flights to Tokyo' }))
        fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Tokyo trip' } })
        fireEvent.blur(screen.getByRole('textbox'))

        await screen.findByText('title must be at most 80 characters')
        // The editor is still open with exactly what the user typed — nothing to retype.
        const input = screen.getByRole('textbox') as HTMLInputElement
        expect(input.value).toBe('Tokyo trip')
    })

    it('clears a previously shown error banner on a successful rename', async () => {
        const rename = vi
            .fn()
            .mockRejectedValueOnce(new Error('HTTP 500'))
            .mockResolvedValueOnce({ title: 'Tokyo trip' })
        const client = fakeClient({ rename })
        render(
            <ConversationSidebar
                client={client}
                onSelect={() => {}}
                onRenamed={() => {}}
            />
        )
        await screen.findByText('Flights to Tokyo')

        fireEvent.click(screen.getByRole('button', { name: 'Rename Flights to Tokyo' }))
        fireEvent.change(screen.getByRole('textbox'), { target: { value: 'first try' } })
        fireEvent.blur(screen.getByRole('textbox'))
        await screen.findByText('HTTP 500')

        fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Tokyo trip' } })
        fireEvent.blur(screen.getByRole('textbox'))

        await screen.findByText('Tokyo trip')
        expect(screen.queryByText('HTTP 500')).toBeNull()
    })

    it('clears a previously shown error banner on a successful delete', async () => {
        const del = vi
            .fn()
            .mockRejectedValueOnce(new Error('HTTP 500'))
            .mockResolvedValueOnce(undefined)
        const client = fakeClient({ delete: del })
        render(
            <ConversationSidebar
                client={client}
                onSelect={() => {}}
                onDeleted={() => {}}
            />
        )
        await screen.findByText('Flights to Tokyo')

        fireEvent.click(screen.getByRole('button', { name: 'Delete Flights to Tokyo' }))
        fireEvent.click(screen.getByRole('button', { name: /confirm deleting/i }))
        await screen.findByText('HTTP 500')

        fireEvent.click(screen.getByRole('button', { name: 'Delete Flights to Tokyo' }))
        fireEvent.click(screen.getByRole('button', { name: /confirm deleting/i }))

        await waitFor(() =>
            expect(screen.queryByText('Flights to Tokyo')).toBeNull()
        )
        expect(screen.queryByText('HTTP 500')).toBeNull()
    })

    it('a 404 on rename means the conversation is already gone — drops the row instead of erroring', async () => {
        const client = fakeClient({
            rename: vi.fn(async () => {
                throw new HistoryApiError(404, 'unknown conversation')
            }),
        })
        render(
            <ConversationSidebar
                client={client}
                onSelect={() => {}}
                onRenamed={() => {}}
            />
        )
        await screen.findByText('Flights to Tokyo')
        fireEvent.click(screen.getByRole('button', { name: 'Rename Flights to Tokyo' }))
        fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Tokyo trip' } })
        fireEvent.blur(screen.getByRole('textbox'))

        await waitFor(() => expect(screen.queryByText('Flights to Tokyo')).toBeNull())
        expect(screen.queryByRole('textbox')).toBeNull()
        expect(screen.queryByText('unknown conversation')).toBeNull()
    })
})
