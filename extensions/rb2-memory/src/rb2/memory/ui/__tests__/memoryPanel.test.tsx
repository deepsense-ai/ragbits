import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ApiResponseError } from '@ragbits/agui'
import { ShellSurfaces } from '@ragbits/chat'
import type { Category, ConsentMode, Memory, MemoryClient, MemoryProposal } from '../src/api'
import { parseMemoryConfig } from '../src/api'
import { COPY } from '../src/copy'
import { MemoryPanel } from '../src/MemoryPanel'
import { MemoryProposalCard } from '../src/MemoryProposalCard'
import { MemoryProposedNotice } from '../src/MemoryProposedNotice'
import { MemorySavedNotice } from '../src/MemorySavedNotice'
import { MemoryWithheldNotice } from '../src/MemoryWithheldNotice'
import plugin from '../src/index'
import { PendingProposals } from '../src/PendingProposals'
import { ProposalStore } from '../src/pending'

afterEach(cleanup)

const entry = (id: string, content: string, extra: Partial<Memory> = {}): Memory => ({
    id,
    type: 'fact',
    layer: 'explicit',
    content,
    provenance: 'user_edit',
    source_conversation_id: null,
    source_available: true,
    confidence: 1,
    use_count: 0,
    last_used_at: '2026-09-12T00:00:00Z',
    reinforce_count: 0,
    last_reinforced_at: null,
    inactive: false,
    expires_at: null,
    valid_from: '2026-09-12T00:00:00Z',
    created_at: '2026-09-12T00:00:00Z',
    updated_at: '2026-09-12T00:00:00Z',
    shareable: false,
    ...extra,
})

const proposal = (id: string, content: string, extra: Partial<MemoryProposal> = {}): MemoryProposal => ({
    id,
    conversation_id: 'conv-1',
    action: 'create',
    type: 'preference',
    content,
    target_id: null,
    created_at: '2026-10-16T00:00:00Z',
    expires_at: '2026-10-23T00:00:00Z',
    ...extra,
})

const CATEGORIES: Category[] = [
    { type: 'preference', lifetimeDays: null },
    { type: 'fact', lifetimeDays: null },
    { type: 'note', lifetimeDays: 30 },
    { type: 'decision', lifetimeDays: 180 },
]

const apiError = (status: number, detail: string) =>
    new ApiResponseError(detail, status, new Response(null, { status }))

function fakeClient(
    memories: Memory[],
    enabled = true,
    { consent, proposals = [] }: { consent?: ConsentMode; proposals?: MemoryProposal[] } = {}
): MemoryClient {
    // The server's answer to a switch change: whether memory is on, and the consent mode beside it.
    let on = enabled
    let applies: ConsentMode = consent ?? 'auto'
    return {
        list: vi.fn().mockResolvedValue({ enabled, consent, memories }),
        create: vi.fn().mockImplementation(async (content: string) => entry('new', content)),
        update: vi.fn().mockImplementation(async (id: string, patch) => entry(id, patch.content ?? 'x', patch)),
        remove: vi.fn().mockResolvedValue(undefined),
        clear: vi.fn().mockResolvedValue(undefined),
        setEnabled: vi.fn().mockImplementation(async (next: boolean) => {
            on = next
            return { enabled: on, consent: applies }
        }),
        setConsent: vi.fn().mockImplementation(async (next: ConsentMode) => {
            applies = next
            return { enabled: on, consent: applies }
        }),
        proposals: vi.fn().mockResolvedValue(proposals),
        accept: vi.fn().mockImplementation(async (id: string) => entry(`saved-${id}`, 'Saved text')),
        dismiss: vi.fn().mockResolvedValue(undefined),
    }
}

describe('MemoryPanel', () => {
    it('lists what the server holds, ordered by priority, with the switch as stored', async () => {
        const client = fakeClient([entry('a', 'Prefers tea', { confidence: 0.4 }), entry('b', 'Reviews PRs early')], false)
        render(<MemoryPanel client={client} maxContentChars={280} categories={CATEGORIES} shell={new ShellSurfaces()} open onClose={() => {}} />)

        await screen.findByText('Reviews PRs early')
        const cards = screen.getAllByTestId(/memory-card-/)
        expect(cards.map((card) => card.getAttribute('data-testid'))).toEqual(['memory-card-b', 'memory-card-a'])
        expect(screen.getByRole('switch', { name: COPY.panel.useMemory })).not.toBeChecked()
    })

    it('adds an entry through the form and shows it first', async () => {
        const client = fakeClient([])
        render(<MemoryPanel client={client} maxContentChars={280} categories={CATEGORIES} shell={new ShellSurfaces()} open onClose={() => {}} />)
        await screen.findByText(/Nothing remembered yet/)

        fireEvent.click(screen.getByRole('button', { name: 'Add memory' }))
        fireEvent.change(screen.getByRole('textbox'), { target: { value: '  Call me Ada  ' } })
        fireEvent.click(screen.getByRole('button', { name: 'Save' }))

        await waitFor(() => expect(client.create).toHaveBeenCalledWith('Call me Ada', 'fact'))
        expect(await screen.findByText('Call me Ada')).toBeInTheDocument()
    })

    it('adds an entry with the category picked in the form', async () => {
        const client = fakeClient([])
        render(<MemoryPanel client={client} maxContentChars={280} categories={CATEGORIES} shell={new ShellSurfaces()} open onClose={() => {}} />)
        await screen.findByText(/Nothing remembered yet/)

        fireEvent.click(screen.getByRole('button', { name: 'Add memory' }))
        fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Ship on Friday' } })
        fireEvent.change(screen.getByRole('combobox', { name: COPY.panel.category }), { target: { value: 'decision' } })
        fireEvent.click(screen.getByRole('button', { name: 'Save' }))

        await waitFor(() => expect(client.create).toHaveBeenCalledWith('Ship on Friday', 'decision'))
    })

    it("changes an entry's category on its card", async () => {
        const client = fakeClient([entry('a', 'Prefers tea')])
        render(<MemoryPanel client={client} maxContentChars={280} categories={CATEGORIES} shell={new ShellSurfaces()} open onClose={() => {}} />)
        await screen.findByText('Prefers tea')

        const card = screen.getByTestId('memory-card-a')
        fireEvent.change(within(card).getByRole('combobox', { name: COPY.panel.category }), {
            target: { value: 'preference' },
        })

        await waitFor(() => expect(client.update).toHaveBeenCalledWith('a', { type: 'preference' }))
        await waitFor(() =>
            expect(within(screen.getByTestId('memory-card-a')).getByRole('combobox', { name: COPY.panel.category })).toHaveValue(
                'preference'
            )
        )
    })

    it('shares an entry with group chats from its card', async () => {
        const client = fakeClient([entry('a', 'I lead the Atlas project')])
        render(<MemoryPanel client={client} maxContentChars={280} categories={CATEGORIES} shell={new ShellSurfaces()} open onClose={() => {}} />)
        await screen.findByText('I lead the Atlas project')

        const toggle = within(screen.getByTestId('memory-card-a')).getByRole('switch', { name: COPY.panel.sharing.share })
        expect(toggle).not.toBeChecked()
        fireEvent.click(toggle)

        await waitFor(() => expect(client.update).toHaveBeenCalledWith('a', { shareable: true }))
        await waitFor(() =>
            expect(
                within(screen.getByTestId('memory-card-a')).getByRole('switch', { name: COPY.panel.sharing.share })
            ).toBeChecked()
        )
    })

    it('sends one change at a time, so a second click waits for the first answer', async () => {
        const client = fakeClient([entry('a', 'I lead the Atlas project')])
        let answer: (memory: Memory) => void = () => {}
        ;(client.update as ReturnType<typeof vi.fn>).mockImplementation(
            () => new Promise<Memory>((resolve) => (answer = resolve))
        )
        render(<MemoryPanel client={client} maxContentChars={280} categories={CATEGORIES} shell={new ShellSurfaces()} open onClose={() => {}} />)
        await screen.findByText('I lead the Atlas project')
        const toggle = () => within(screen.getByTestId('memory-card-a')).getByRole('switch', { name: COPY.panel.sharing.share })

        fireEvent.click(toggle())
        fireEvent.click(toggle())

        expect(client.update).toHaveBeenCalledTimes(1)
        await waitFor(() => expect(toggle()).toBeDisabled())
        answer(entry('a', 'I lead the Atlas project', { shareable: true }))
        await waitFor(() => expect(toggle()).toBeEnabled())
        expect(toggle()).toBeChecked()
    })

    it('offers the categories the deployment announces, each with its lifetime', async () => {
        const client = fakeClient([entry('a', 'Prefers tea', { type: 'note' })])
        const categories: Category[] = [
            { type: 'note', lifetimeDays: 14 },
            { type: 'fact', lifetimeDays: null },
        ]
        render(
            <MemoryPanel client={client} maxContentChars={280} categories={categories} shell={new ShellSurfaces()} open onClose={() => {}} />
        )
        await screen.findByText('Prefers tea')

        const picker = within(screen.getByTestId('memory-card-a')).getByRole('combobox', { name: COPY.panel.category })
        expect(within(picker).getAllByRole('option').map((option) => option.textContent)).toEqual([
            'Note · 14 days',
            'Fact',
        ])
    })

    it('keeps the sharing control one fixed icon with one name, whichever way it is set', async () => {
        const client = fakeClient([entry('a', 'I lead the Atlas project'), entry('b', 'Prefers tea', { confidence: 0.4, shareable: true })])
        render(<MemoryPanel client={client} maxContentChars={280} categories={CATEGORIES} shell={new ShellSurfaces()} open onClose={() => {}} />)
        await screen.findByText('I lead the Atlas project')

        const controls = ['a', 'b'].map((id) =>
            within(screen.getByTestId(`memory-card-${id}`)).getByRole('switch', { name: COPY.panel.sharing.share })
        )

        expect(controls.map((control) => control.textContent)).toEqual(['', ''])
        expect(controls.every((control) => control.hasAttribute('data-icon-only'))).toBe(true)
        expect(controls.map((control) => control.getAttribute('title'))).toEqual([
            COPY.panel.sharing.private,
            COPY.panel.sharing.shared,
        ])
    })

    it('holds an edit or a delete while another change to the entry is on its way', async () => {
        const client = fakeClient([entry('a', 'I lead the Atlas project')])
        let answer: (memory: Memory) => void = () => {}
        ;(client.update as ReturnType<typeof vi.fn>).mockImplementation(
            () => new Promise<Memory>((resolve) => (answer = resolve))
        )
        render(<MemoryPanel client={client} maxContentChars={280} categories={CATEGORIES} shell={new ShellSurfaces()} open onClose={() => {}} />)
        await screen.findByText('I lead the Atlas project')
        const card = () => within(screen.getByTestId('memory-card-a'))

        fireEvent.click(card().getByRole('switch', { name: COPY.panel.sharing.share }))

        await waitFor(() => expect(card().getByRole('button', { name: COPY.panel.editLabel })).toBeDisabled())
        expect(card().getByRole('button', { name: COPY.panel.deleteMemory })).toBeDisabled()
        answer(entry('a', 'I lead the Atlas project', { shareable: true }))
        await waitFor(() => expect(card().getByRole('button', { name: COPY.panel.editLabel })).toBeEnabled())
        expect(card().getByRole('button', { name: COPY.panel.deleteMemory })).toBeEnabled()
    })

    it("shows an instruction's category without offering a change", async () => {
        const client = fakeClient([entry('a', 'Answer in Polish', { type: 'instruction' })])
        render(<MemoryPanel client={client} maxContentChars={280} categories={CATEGORIES} shell={new ShellSurfaces()} open onClose={() => {}} />)
        await screen.findByText('Answer in Polish')

        expect(within(screen.getByTestId('memory-card-a')).queryByRole('combobox')).toBeNull()
    })

    it('deletes only after confirmation and rolls the switch back on failure', async () => {
        const client = fakeClient([entry('a', 'Prefers tea')])
        ;(client.setEnabled as ReturnType<typeof vi.fn>).mockRejectedValue(new Error('nope'))
        render(<MemoryPanel client={client} maxContentChars={280} categories={CATEGORIES} shell={new ShellSurfaces()} open onClose={() => {}} />)
        await screen.findByText('Prefers tea')

        fireEvent.click(screen.getByRole('button', { name: 'Delete memory' }))
        expect(client.remove).not.toHaveBeenCalled()
        fireEvent.click(screen.getByRole('button', { name: 'Confirm delete' }))
        await waitFor(() => expect(client.remove).toHaveBeenCalledWith('a'))
        await waitFor(() => expect(screen.queryByText('Prefers tea')).toBeNull())

        fireEvent.click(screen.getByRole('switch', { name: COPY.panel.useMemory }))
        await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('nope'))
        expect(screen.getByRole('switch', { name: COPY.panel.useMemory })).toBeChecked()
    })

    it('wipes the corpus only after naming what goes', async () => {
        const client = fakeClient([entry('a', 'one'), entry('b', 'two')])
        render(<MemoryPanel client={client} maxContentChars={280} categories={CATEGORIES} shell={new ShellSurfaces()} open onClose={() => {}} />)
        await screen.findByText('one')

        fireEvent.click(screen.getByRole('button', { name: 'Delete all' }))
        expect(screen.getByText(/Forget all 2 memories\?/)).toBeInTheDocument()
        fireEvent.click(screen.getAllByRole('button', { name: 'Delete all' })[0])
        await waitFor(() => expect(client.clear).toHaveBeenCalled())
    })
})

describe('MemorySavedNotice', () => {
    it('shows what landed and can undo it through its supplied client', async () => {
        const client = fakeClient([])
        render(<MemorySavedNotice client={client} item={{ kind: 'custom', key: 'k', name: 'memory.saved', data: { memory_id: 'm1', summary: 'Likes tea' } }} />)

        expect(screen.getByText('Likes tea')).toBeInTheDocument()
        fireEvent.click(screen.getByRole('button', { name: 'Delete' }))
        await waitFor(() => expect(client.remove).toHaveBeenCalledWith('m1'))
        expect(await screen.findByText('Removed')).toBeInTheDocument()
    })
})

describe('MemoryWithheldNotice', () => {
    const reason = "This holds client details, so it can't be kept as a memory."

    it('tells the person a memory was not saved, and why', () => {
        render(<MemoryWithheldNotice item={{ kind: 'custom', key: 'k', name: 'memory.withheld', data: { reason } }} />)

        const notice = screen.getByRole('status')
        expect(notice).toHaveTextContent(`${COPY.withheld}:`)
        expect(notice).toHaveTextContent(reason)
        expect(within(notice).queryByRole('button')).toBeNull()
        expect(notice).toHaveClass('border-alert', 'bg-alert-soft')
    })

    it('shows nothing for an event without a reason', () => {
        const { container } = render(
            <MemoryWithheldNotice item={{ kind: 'custom', key: 'k', name: 'memory.withheld', data: {} }} />,
        )

        expect(container).toBeEmptyDOMElement()
    })

    it('is the face the plugin gives the event', () => {
        expect(plugin.renderers?.custom?.['memory.withheld']).toBe(MemoryWithheldNotice)
    })
})

describe('parseMemoryConfig', () => {
    it('mounts only on an enabled announcement', () => {
        expect(parseMemoryConfig({})).toBeNull()
        expect(parseMemoryConfig(undefined)).toBeNull()
        expect(parseMemoryConfig({ enabled: true, max_content_chars: 120 })).toEqual({
            enabled: true,
            maxContentChars: 120,
            consentModes: ['auto'],
            defaultConsent: 'auto',
            categories: [],
        })
    })

    it('reads the categories a person picks with the lifetime the server gives each', () => {
        const config = parseMemoryConfig({
            enabled: true,
            panel_types: ['fact', 'note', 'unknown'],
            type_lifetimes: { fact: null, note: 30, instruction: null },
        })
        expect(config?.categories).toEqual([
            { type: 'fact', lifetimeDays: null },
            { type: 'note', lifetimeDays: 30 },
        ])
    })

    it('reads the consent modes and keeps the default among them', () => {
        const config = parseMemoryConfig({ enabled: true, consent: { default: 'ask', allowed: ['ask', 'auto', 'off'] } })
        expect(config?.consentModes).toEqual(['ask', 'auto'])
        expect(config?.defaultConsent).toBe('ask')
        expect(parseMemoryConfig({ enabled: true, consent: { default: 'ask', allowed: ['auto'] } })?.defaultConsent).toBe('auto')
    })
})

describe('MemoryPanel consent', () => {
    const renderPanel = (client: MemoryClient, consentModes: ConsentMode[], defaultConsent?: ConsentMode) =>
        render(
            <MemoryPanel
                client={client}
                maxContentChars={280}
                categories={CATEGORIES}
                consentModes={consentModes}
                defaultConsent={defaultConsent}
                shell={new ShellSurfaces()}
                open
                onClose={() => {}}
            />
        )
    const checked = () => screen.getAllByRole('radio').map((radio) => (radio as HTMLInputElement).checked)

    it('shows the mode the server applies once memory is turned back on', async () => {
        const client = fakeClient([], false, { consent: 'ask' })
        renderPanel(client, ['ask', 'auto'], 'ask')
        const toggle = await screen.findByRole('switch')
        await waitFor(() => expect(toggle).not.toBeDisabled())

        fireEvent.click(toggle)

        await waitFor(() => expect(client.setEnabled).toHaveBeenCalledWith(true))
        await waitFor(() => expect(checked()).toEqual([true, false]))
    })

    it('falls back to the deployment default for a server that reports no consent mode', async () => {
        const client = fakeClient([], false)
        ;(client.setEnabled as ReturnType<typeof vi.fn>).mockResolvedValue({ enabled: true })
        renderPanel(client, ['ask', 'auto'], 'ask')
        const toggle = await screen.findByRole('switch')
        await waitFor(() => expect(toggle).not.toBeDisabled())

        fireEvent.click(toggle)

        await waitFor(() => expect(checked()).toEqual([true, false]))
    })

    it('asks for no proposals where the deployment only saves at once', async () => {
        const client = fakeClient([entry('a', 'Prefers tea')], true, { consent: 'auto' })
        renderPanel(client, ['auto'])
        await screen.findByText('Prefers tea')
        expect(client.proposals).not.toHaveBeenCalled()
    })

    it('keeps the memories listed when the proposals fail to load', async () => {
        const client = fakeClient([entry('a', 'Prefers tea')], true, { consent: 'ask' })
        ;(client.proposals as ReturnType<typeof vi.fn>).mockRejectedValue(new Error('down'))
        renderPanel(client, ['ask', 'auto'])
        expect(await screen.findByText('Prefers tea')).toBeInTheDocument()
        expect(screen.queryByRole('alert')).toBeNull()
    })

    it('offers the choice only when the deployment allows more than one mode', async () => {
        renderPanel(fakeClient([entry('a', 'Prefers tea')], true, { consent: 'auto' }), ['auto'])
        await screen.findByText('Prefers tea')
        expect(screen.queryByTestId('memory-consent')).toBeNull()
    })

    it('stores the chosen mode and rolls it back when the server refuses', async () => {
        const client = fakeClient([], true, { consent: 'ask' })
        renderPanel(client, ['ask', 'auto'])
        const radios = await screen.findAllByRole('radio')
        expect(radios.map((radio) => (radio as HTMLInputElement).checked)).toEqual([true, false])

        fireEvent.click(radios[1])
        await waitFor(() => expect(client.setConsent).toHaveBeenCalledWith('auto'))
        expect((radios[1] as HTMLInputElement).checked).toBe(true)

        ;(client.setConsent as ReturnType<typeof vi.fn>).mockRejectedValue(new Error('nope'))
        fireEvent.click(radios[0])
        await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('nope'))
        expect((radios[1] as HTMLInputElement).checked).toBe(true)
    })

    it('lists what waits for an answer and adds a saved one to the memories', async () => {
        const client = fakeClient([], true, { consent: 'ask', proposals: [proposal('p1', 'Prefers tables')] })
        renderPanel(client, ['ask', 'auto'])
        const waiting = await screen.findByTestId('memory-waiting')
        expect(waiting).toHaveTextContent('Prefers tables')

        fireEvent.click(screen.getByRole('button', { name: 'Save' }))

        await waitFor(() => expect(client.accept).toHaveBeenCalledWith('p1'))
        expect(await screen.findByTestId('memory-card-saved-p1')).toBeInTheDocument()
    })
})

describe('MemoryProposedNotice', () => {
    const item = (data: Record<string, unknown>) => ({ kind: 'custom' as const, key: 'k', name: 'memory.proposed', data })

    it('saves the proposal through its supplied client', async () => {
        const client = fakeClient([])
        render(<MemoryProposedNotice client={client} item={item({ proposal_id: 'p1', summary: 'Likes tea', action: 'create' })} />)

        fireEvent.click(screen.getByRole('button', { name: 'Save' }))

        await waitFor(() => expect(client.accept).toHaveBeenCalledWith('p1'))
        await waitFor(() => expect(screen.getByTestId('memory-proposal')).toHaveAttribute('data-state', 'saved'))
    })

    it('dismisses, and shows the server message when an answer fails', async () => {
        const client = fakeClient([])
        ;(client.accept as ReturnType<typeof vi.fn>).mockRejectedValue(new Error('Memory is turned off'))
        render(<MemoryProposedNotice client={client} item={item({ proposal_id: 'p1', summary: 'Likes tea' })} />)

        fireEvent.click(screen.getByRole('button', { name: 'Save' }))
        await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('Memory is turned off'))

        fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }))
        await waitFor(() => expect(client.dismiss).toHaveBeenCalledWith('p1'))
        await waitFor(() => expect(screen.getByTestId('memory-proposal')).toHaveAttribute('data-state', 'dismissed'))
    })

    it('renders nothing for a malformed event', () => {
        const { container } = render(<MemoryProposedNotice client={fakeClient([])} item={item({ summary: 'x' })} />)
        expect(container).toBeEmptyDOMElement()
    })
})

describe('PendingProposals', () => {
    it("reads the user's whole list and shows what the open conversation still waits on", async () => {
        const client = fakeClient([], true, {
            proposals: [proposal('p1', 'Prefers tables'), proposal('p2', 'Works from Krakow', { conversation_id: 'conv-2' })],
        })
        const pending = new ProposalStore(client)
        await pending.load('conv-1')
        render(<PendingProposals pending={pending} conversationId="conv-1" shownIds={new Set()} />)

        expect(await screen.findByText('Prefers tables')).toBeInTheDocument()
        expect(screen.queryByText('Works from Krakow')).toBeNull()
        expect(client.proposals).toHaveBeenCalledWith(undefined, expect.any(AbortSignal))
    })

    it('leaves out a proposal the conversation already shows as a card', async () => {
        const pending = new ProposalStore(fakeClient([], true, { proposals: [proposal('p1', 'Prefers tables')] }))
        await pending.load('conv-1')
        const { container } = render(
            <PendingProposals pending={pending} conversationId="conv-1" shownIds={new Set(['p1'])} />
        )
        expect(container).toBeEmptyDOMElement()
    })
})

describe('MemoryProposalCard', () => {
    const card = (pending: ProposalStore, extra: Partial<Parameters<typeof MemoryProposalCard>[0]> = {}) => (
        <MemoryProposalCard pending={pending} proposalId="p1" summary="Likes coffee" action="create" {...extra} />
    )

    it('settles every card of the same proposal when one is answered', async () => {
        const pending = new ProposalStore(fakeClient([]))
        render(
            <>
                {card(pending)}
                {card(pending)}
            </>
        )

        fireEvent.click(screen.getAllByRole('button', { name: COPY.proposal.save })[0])

        await waitFor(() =>
            expect(screen.getAllByTestId('memory-proposal').map((node) => node.dataset.state)).toEqual(['saved', 'saved'])
        )
    })

    it.each([
        [404, 'unknown proposal', COPY.proposal.closedDetail],
        [410, 'The memory this would change was deleted.', 'The memory this would change was deleted.'],
    ])('treats a %i as final and offers nothing more to press', async (status, detail, shown) => {
        const client = fakeClient([])
        ;(client.accept as ReturnType<typeof vi.fn>).mockRejectedValue(apiError(status, detail))
        render(card(new ProposalStore(client)))

        fireEvent.click(screen.getByRole('button', { name: COPY.proposal.save }))

        const node = await screen.findByTestId('memory-proposal')
        await waitFor(() => expect(node).toHaveAttribute('data-state', 'closed'))
        expect(within(node).queryByRole('button')).toBeNull()
        expect(node).toHaveTextContent(shown)
    })

    it('keeps a proposal being saved elsewhere answerable, and reads the list again', async () => {
        const client = fakeClient([], true, { proposals: [proposal('p1', 'Likes coffee')] })
        const pending = new ProposalStore(client)
        await pending.load('conv-1')
        ;(client.accept as ReturnType<typeof vi.fn>).mockRejectedValue(apiError(409, 'proposal is being saved'))
        render(card(pending))

        fireEvent.click(screen.getByRole('button', { name: COPY.proposal.save }))

        expect(await screen.findByRole('alert')).toHaveTextContent(COPY.proposal.busy)
        expect(screen.getByTestId('memory-proposal')).not.toHaveAttribute('data-state', 'closed')
        await waitFor(() => expect(client.proposals).toHaveBeenCalledTimes(2))
    })

    it('ignores a list read before the answer, and trusts one read after it', async () => {
        let resolveRead: (proposals: MemoryProposal[]) => void = () => {}
        const client = fakeClient([])
        ;(client.proposals as ReturnType<typeof vi.fn>).mockImplementation(
            () => new Promise<MemoryProposal[]>((resolve) => { resolveRead = resolve })
        )
        ;(client.accept as ReturnType<typeof vi.fn>).mockRejectedValue(apiError(404, 'unknown proposal'))
        const pending = new ProposalStore(client)

        const before = pending.load('conv-1')
        await expect(pending.accept('p1')).rejects.toBeInstanceOf(ApiResponseError)
        resolveRead([proposal('p1', 'Likes coffee')])
        await before
        expect(pending.getSnapshot().waiting).toEqual([])
        expect(pending.getSnapshot().outcomes.get('p1')?.outcome).toBe('closed')

        const after = pending.load('conv-1')
        resolveRead([proposal('p1', 'Likes coffee')])
        await after
        expect(pending.getSnapshot().waiting?.map((waiting) => waiting.id)).toEqual(['p1'])
        expect(pending.getSnapshot().outcomes.has('p1')).toBe(false)
    })

    it('keeps a proposal that moved to another conversation answerable', async () => {
        const moved = proposal('p1', 'Likes coffee', { conversation_id: 'conv-2' })
        const client = fakeClient([])
        ;(client.proposals as ReturnType<typeof vi.fn>).mockImplementation(async (conversationId?: string) =>
            [moved].filter((waiting) => conversationId === undefined || waiting.conversation_id === conversationId)
        )
        const pending = new ProposalStore(client)

        await pending.load('conv-1')

        expect(pending.getSnapshot().waiting?.map((waiting) => waiting.id)).toEqual(['p1'])
    })

    it('shows the text an update would replace', () => {
        render(card(new ProposalStore(fakeClient([])), { action: 'update', previous: 'Likes tea' }))
        expect(screen.getByTestId('memory-proposal-previous')).toHaveTextContent('Likes tea')
    })
})

describe('MemorySavedNotice, when the entry is already gone', () => {
    it('reads a 404 on Delete as removed', async () => {
        const client = fakeClient([])
        ;(client.remove as ReturnType<typeof vi.fn>).mockRejectedValue(apiError(404, 'unknown memory'))
        render(<MemorySavedNotice client={client} item={{ kind: 'custom', key: 'k', name: 'memory.saved', data: { memory_id: 'm', summary: 'Gone' } }} />)

        fireEvent.click(screen.getByRole('button', { name: COPY.saved.delete }))

        await waitFor(() => expect(screen.getByTestId('memory-saved-notice')).toHaveAttribute('data-state', 'deleted'))
    })
})
