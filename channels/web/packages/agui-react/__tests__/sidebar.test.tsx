import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { HistoryApiError, MAX_TITLE_LENGTH, type HistoryClient } from '@ragbits/agui'
import { ConversationSidebar } from '@ragbits/agui-react'

afterEach(cleanup)

/** Share/rename/delete live behind one ⋯ trigger per row — open it, then click the item. */
const openMenu = (label = 'Flights to Tokyo') => {
    const trigger = screen.getByRole('button', { name: `Actions for ${label}` })
    if (trigger.getAttribute('aria-expanded') !== 'true') fireEvent.click(trigger)
}

/** Opens the row's menu if it isn't already open, then clicks the named item. */
const clickAction = (name: string | RegExp, label?: string) => {
    openMenu(label)
    fireEvent.click(screen.getByRole('menuitem', { name }))
}

function fakeClient(overrides: Partial<HistoryClient> = {}): HistoryClient {
    const client = {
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
    // The sidebar reads `listWithSections()`; these rows are all flat, so it is `list()` with no sections.
    client.listWithSections ??= async () => ({ conversations: await client.list(), sections: [] })
    return client
}

describe('ConversationSidebar delete action', () => {
    it('is opt-in: no onDeleted prop, no delete button', async () => {
        render(<ConversationSidebar client={fakeClient()} onSelect={() => {}} />)
        await screen.findByText('Flights to Tokyo')
        expect(screen.queryByRole('menuitem', { name: /delete/i })).toBeNull()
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

        clickAction('Delete Flights to Tokyo')
        expect(client.delete).not.toHaveBeenCalled() // armed, not deleted
        expect(
            screen.getByRole('menuitem', { name: /confirm deleting/i })
        ).toBeInTheDocument()

        clickAction(/confirm deleting/i)
        await waitFor(() => expect(client.delete).toHaveBeenCalledWith('c1'))
        expect(onDeleted).toHaveBeenCalledWith('c1')
        expect(screen.queryByText('Flights to Tokyo')).toBeNull()
    })

    it('disarms when the menu is dismissed', async () => {
        const client = fakeClient()
        render(
            <ConversationSidebar
                client={client}
                onSelect={() => {}}
                onDeleted={() => {}}
            />
        )
        await screen.findByText('Flights to Tokyo')
        clickAction('Delete Flights to Tokyo')

        // Clicking away closes the menu; the armed confirmation must not survive out of sight
        // and turn the next visit to the row into a one-click delete.
        fireEvent.pointerDown(document.body)
        expect(screen.queryByRole('menu')).toBeNull()

        clickAction('Delete Flights to Tokyo')
        expect(client.delete).not.toHaveBeenCalled() // armed again, not deleted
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
        clickAction('Delete Flights to Tokyo')
        clickAction(/confirm deleting/i)

        await screen.findByText('HTTP 500')
        expect(screen.getByText('Flights to Tokyo')).toBeInTheDocument()
    })
})

describe('ConversationSidebar rename action', () => {
    it('is opt-in: no onRenamed prop, no rename button', async () => {
        render(<ConversationSidebar client={fakeClient()} onSelect={() => {}} />)
        await screen.findByText('Flights to Tokyo')
        expect(screen.queryByRole('menuitem', { name: /rename/i })).toBeNull()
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
        clickAction('Rename Flights to Tokyo')

        // Accessible name, not just a placeholder — a screen-reader user landing on the
        // field needs a real label, since placeholder text isn't a substitute for one.
        const input = screen.getByRole('textbox', {
            name: 'Rename Flights to Tokyo',
        }) as HTMLInputElement
        expect(input.value).toBe('Flights to Tokyo')
        expect(input.maxLength).toBe(MAX_TITLE_LENGTH)
    })

    it('hides the actions trigger while the row is being renamed', async () => {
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
        openMenu()
        expect(
            screen.getByRole('menuitem', { name: 'Delete Flights to Tokyo' })
        ).toBeInTheDocument()

        clickAction('Rename Flights to Tokyo')
        // The editor owns the row: no menu left open over it, and no trigger to reopen one.
        expect(screen.queryByRole('menu')).toBeNull()
        expect(
            screen.queryByRole('button', { name: /Actions for/ })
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

        clickAction('Delete Flights to Tokyo')
        expect(
            screen.getByRole('menuitem', { name: /confirm deleting/i })
        ).toBeInTheDocument()

        clickAction('Rename Flights to Tokyo')
        fireEvent.keyDown(screen.getByRole('textbox'), { key: 'Escape' })

        // Back to the un-armed delete item — a stray click must not delete.
        openMenu()
        expect(
            screen.getByRole('menuitem', { name: 'Delete Flights to Tokyo' })
        ).toBeInTheDocument()
        clickAction('Delete Flights to Tokyo')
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
        clickAction('Rename Flights to Tokyo')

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
        clickAction('Rename Flights to Tokyo')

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
        clickAction('Rename Flights to Tokyo')
        fireEvent.blur(screen.getByRole('textbox'))
        expect(client.rename).not.toHaveBeenCalled()

        clickAction('Rename Flights to Tokyo')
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
        clickAction('Rename Flights to Tokyo')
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

        clickAction('Rename Flights to Tokyo')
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

        clickAction('Delete Flights to Tokyo')
        clickAction(/confirm deleting/i)
        await screen.findByText('HTTP 500')

        clickAction('Delete Flights to Tokyo')
        clickAction(/confirm deleting/i)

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
        clickAction('Rename Flights to Tokyo')
        fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Tokyo trip' } })
        fireEvent.blur(screen.getByRole('textbox'))

        await waitFor(() => expect(screen.queryByText('Flights to Tokyo')).toBeNull())
        expect(screen.queryByRole('textbox')).toBeNull()
        expect(screen.queryByText('unknown conversation')).toBeNull()
    })
})

describe('ConversationSidebar actions menu', () => {
    const twoRows = () =>
        fakeClient({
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
                {
                    conversationId: 'c2',
                    title: 'Hotels in Kyoto',
                    sdk: 'stub',
                    status: 'active',
                    createdAt: null,
                    updatedAt: null,
                    owned: true,
                    sharedBy: null,
                },
            ],
        } as Partial<HistoryClient>)

    it('collapses the three row actions into one trigger', async () => {
        render(
            <ConversationSidebar
                client={fakeClient()}
                onSelect={() => {}}
                onDeleted={() => {}}
                onRenamed={() => {}}
                onShare={() => {}}
            />
        )
        await screen.findByText('Flights to Tokyo')

        // The row itself carries the title and one trigger — nothing else competing for width.
        expect(screen.queryByRole('menu')).toBeNull()
        openMenu()
        expect(
            screen.getAllByRole('menuitem').map((el) => el.getAttribute('aria-label'))
        ).toEqual([
            'Share Flights to Tokyo',
            'Rename Flights to Tokyo',
            'Delete Flights to Tokyo',
        ])
    })

    it('opens one menu at a time', async () => {
        render(
            <ConversationSidebar
                client={twoRows()}
                onSelect={() => {}}
                onDeleted={() => {}}
                onRenamed={() => {}}
            />
        )
        await screen.findByText('Hotels in Kyoto')

        openMenu('Flights to Tokyo')
        openMenu('Hotels in Kyoto')
        expect(screen.getAllByRole('menu')).toHaveLength(1)
        expect(
            screen.getByRole('menuitem', { name: 'Delete Hotels in Kyoto' })
        ).toBeInTheDocument()
    })

    it('Escape closes the menu and hands focus back to the trigger', async () => {
        render(
            <ConversationSidebar
                client={fakeClient()}
                onSelect={() => {}}
                onDeleted={() => {}}
                onRenamed={() => {}}
            />
        )
        await screen.findByText('Flights to Tokyo')
        openMenu()

        fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' })
        expect(screen.queryByRole('menu')).toBeNull()
        // Focus must not fall to the document — the keyboard stays where it was.
        expect(screen.getByRole('button', { name: 'Actions for Flights to Tokyo' })).toHaveFocus()
    })

    it('opens outside the scrolling list, so a short list cannot clip it', async () => {
        // The regression this guards: laid out inside the row, the menu was clipped by the list's
        // own `overflow-y: auto` box — with one conversation in the list, reaching Rename or Delete
        // meant scrolling a menu that was taller than the list containing it.
        const { container } = render(
            <ConversationSidebar
                client={fakeClient()}
                onSelect={() => {}}
                onDeleted={() => {}}
                onRenamed={() => {}}
            />
        )
        await screen.findByText('Flights to Tokyo')
        openMenu()

        const menu = screen.getByRole('menu')
        expect(container.querySelector('.agui-sidebar')).not.toContainElement(menu)
        expect(menu.parentElement).toBe(document.body)
        // Both enabled actions are reachable at once — neither behind a scroll.
        expect(
            screen.getAllByRole('menuitem').map((el) => el.textContent)
        ).toEqual(['Rename', 'Delete'])
    })

    it('stays open when something else in the page scrolls', async () => {
        // The regression: the dismiss listener is capture-phase (scroll does not bubble), so it
        // heard *every* scroll — including the transcript scrolling itself down as a reply
        // streams, which shut the menu the moment the agent said anything.
        const { container } = render(
            <ConversationSidebar
                client={fakeClient()}
                onSelect={() => {}}
                onDeleted={() => {}}
                onRenamed={() => {}}
            />
        )
        await screen.findByText('Flights to Tokyo')
        openMenu()

        const elsewhere = document.createElement('div')
        document.body.appendChild(elsewhere)
        fireEvent.scroll(elsewhere)
        expect(screen.getByRole('menu')).toBeInTheDocument()

        // What still closes it: a scroll that actually moves the row it is pinned to.
        fireEvent.scroll(container.querySelector('.agui-sidebar-list')!)
        await waitFor(() => expect(screen.queryByRole('menu')).toBeNull())
    })

    it('follows its row when a refresh re-sorts the list', async () => {
        // Coordinates are taken when the menu opens; a refresh can move the row under it (a reply
        // lands and its conversation jumps to the top). Left alone the panel sits beside whichever
        // row slid under it while its actions still target the one it was opened for.
        const ids: Record<string, string> = {
            'Flights to Tokyo': 'c1',
            'Hotels in Kyoto': 'c2',
        }
        let order = ['Flights to Tokyo', 'Hotels in Kyoto']
        const client = fakeClient({
            list: async () =>
                order.map((title) => ({
                    conversationId: ids[title],
                    title,
                    sdk: 'stub',
                    status: 'active',
                    createdAt: null,
                    updatedAt: null,
                    owned: true,
                    sharedBy: null,
                })),
        } as Partial<HistoryClient>)
        // jsdom gives every element a zero rect, so the row's position has to be modelled: each
        // trigger sits 40px below the one before it, in DOM order — which is what re-sorting
        // changes.
        const rect = vi
            .spyOn(HTMLElement.prototype, 'getBoundingClientRect')
            .mockImplementation(function (this: HTMLElement) {
                const triggers = Array.from(
                    document.querySelectorAll('[aria-label^="Actions for"]')
                )
                const top = triggers.indexOf(this) * 40
                return {
                    top,
                    bottom: top + 20,
                    left: 0,
                    right: 200,
                    width: 200,
                    height: 20,
                    x: 0,
                    y: top,
                    toJSON: () => ({}),
                } as DOMRect
            })
        try {
            const { rerender } = render(
                <ConversationSidebar
                    client={client}
                    onSelect={() => {}}
                    onDeleted={() => {}}
                    refreshKey="1"
                />
            )
            await screen.findByText('Hotels in Kyoto')
            openMenu('Hotels in Kyoto')
            // Second row: 40 + 20 (its height) + 4 (the gap).
            expect(screen.getByRole('menu')).toHaveStyle({ top: '64px' })

            order = ['Hotels in Kyoto', 'Flights to Tokyo']
            rerender(
                <ConversationSidebar
                    client={client}
                    onSelect={() => {}}
                    onDeleted={() => {}}
                    refreshKey="2"
                />
            )

            // Still open, and now beside the row it belongs to: first row, 0 + 20 + 4.
            await waitFor(() =>
                expect(screen.getByRole('menu')).toHaveStyle({ top: '24px' })
            )
            expect(screen.getByRole('menu')).toHaveAccessibleName(
                'Actions for Hotels in Kyoto'
            )
        } finally {
            rect.mockRestore()
        }
    })

    it('renders no trigger when the host enabled no actions', async () => {
        render(<ConversationSidebar client={fakeClient()} onSelect={() => {}} />)
        await screen.findByText('Flights to Tokyo')
        expect(screen.queryByRole('button', { name: /^Actions for / })).toBeNull()
    })
})

/**
 * The menu portals to `document.body`, but React sends its synthetic focus up its *own* tree. So
 * anything on the `<li>` that listens for focus hears the menu's `autoFocus` — and while the hover
 * tip was bound there, opening a row's actions opened the tip of a row nobody had pointed at.
 *
 * The rows here carry reach (`sharedWith`), which is what gives them a tip to open at all.
 */
describe('ConversationSidebar actions menu and the hover tip', () => {
    const sharedRow = () =>
        fakeClient({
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
                    sharedWith: 2,
                    orgLink: false,
                },
            ],
        } as Partial<HistoryClient>)

    it('still opens the tip when the row itself is pointed at', async () => {
        // The guard below is only worth anything if the tip works at all here.
        render(
            <ConversationSidebar client={sharedRow()} onSelect={() => {}} onShare={() => {}} />
        )
        await screen.findByText('Flights to Tokyo')

        // By title, not by name: the row's control and its ⋯ trigger both name the conversation.
        fireEvent.mouseEnter(screen.getByTitle('Flights to Tokyo'))

        expect(await screen.findByRole('tooltip')).toHaveTextContent(
            'shared with 2 people'
        )
    })

    it('opens no tip when the menu takes focus', async () => {
        render(
            <ConversationSidebar
                client={sharedRow()}
                onSelect={() => {}}
                onShare={() => {}}
                onRenamed={() => {}}
            />
        )
        await screen.findByText('Flights to Tokyo')

        openMenu()

        expect(screen.getByRole('menu')).toBeInTheDocument()
        expect(screen.queryByRole('tooltip')).toBeNull()
    })

    it('opens no tip when renaming takes focus', async () => {
        // Same shape, other `autoFocus`: the rename input replaces the row's control rather than
        // nesting inside it, so focusing it cannot reach a binding on that control either.
        render(
            <ConversationSidebar
                client={sharedRow()}
                onSelect={() => {}}
                onRenamed={() => {}}
            />
        )
        await screen.findByText('Flights to Tokyo')

        clickAction(/^Rename /)

        expect(screen.getByRole('textbox', { name: /^Rename / })).toHaveFocus()
        expect(screen.queryByRole('tooltip')).toBeNull()
    })
})

describe('ConversationSidebar answering mark', () => {
    it('marks only the conversations the host reports as still answering', async () => {
        const { rerender } = render(
            <ConversationSidebar client={fakeClient()} onSelect={() => {}} />
        )
        await screen.findByText('Flights to Tokyo')
        expect(screen.queryByLabelText('still answering')).toBeNull()

        rerender(
            <ConversationSidebar client={fakeClient()} onSelect={() => {}} busyIds={['c1']} />
        )
        expect(await screen.findByLabelText('still answering')).toBeInTheDocument()

        rerender(
            <ConversationSidebar client={fakeClient()} onSelect={() => {}} busyIds={['other']} />
        )
        expect(screen.queryByLabelText('still answering')).toBeNull()
    })
})

describe('ConversationSidebar title renderer', () => {
    it('renders each title through the Title renderer the host passes', async () => {
        const Title = ({ title }: { title: string }) => <em data-testid="title">{title.toUpperCase()}</em>
        render(<ConversationSidebar client={fakeClient()} onSelect={() => {}} Title={Title} />)

        expect(await screen.findByTestId('title')).toHaveTextContent('FLIGHTS TO TOKYO')
    })

    it('shows the stored title on hover, not the conversation id', async () => {
        const Title = ({ title }: { title: string }) => <em>{title.toUpperCase()}</em>
        render(<ConversationSidebar client={fakeClient()} onSelect={() => {}} Title={Title} />)

        const row = (await screen.findByText('FLIGHTS TO TOKYO')).closest('button')
        expect(row).toHaveAttribute('title', 'Flights to Tokyo')
    })
})
