import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { CONFIG, FakeStore, Host, TRANSCRIPT, fakePreview, previewTurn } from './fixtures'

Element.prototype.scrollTo = () => {}

afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
    document.body.innerHTML = ''
})

const json = (body: unknown, init: ResponseInit = {}) =>
    new Response(JSON.stringify(body), { status: 200, headers: { 'content-type': 'application/json' }, ...init })

function stubReports(answer: () => Response | Promise<Response> = () => json({ id: 7, status: 'new', external_ref: null, shared_conversation_id: 'excerpt-1' }, { status: 201 })) {
    const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => (init?.method === 'DELETE' ? new Response(null, { status: 204 }) : answer()))
    vi.stubGlobal('fetch', fetchMock)
    return fetchMock
}

const reportBody = (fetchMock: ReturnType<typeof stubReports>) => {
    const call = fetchMock.mock.calls.find(([url]) => String(url).endsWith('/api/bug-reports'))!
    return JSON.parse(String((call[1] as RequestInit).body))
}

const turnBox = (n: number) => screen.getByRole('checkbox', { name: new RegExp(`^Include turn ${n} `) })
const describeIt = () => screen.getByLabelText('Description')
const sendButton = () => screen.getByRole('button', { name: /Send report|Try sending again/ })

function setup(options: Partial<Parameters<typeof Host>[0]> = {}) {
    const store = options.store ?? new FakeStore('c1', TRANSCRIPT)
    const source = options.source ?? fakePreview()
    const view = render(<Host store={store} source={source} {...options} />)
    return { store, source: source as ReturnType<typeof fakePreview>, ...view }
}

const startReport = () => fireEvent.click(screen.getByRole('button', { name: 'Report' }))
const next = () => fireEvent.click(screen.getByRole('button', { name: 'Next' }))

describe('report flow', () => {
    it('selects turns on the transcript, previews exactly those, and sends them with consent', async () => {
        const fetchMock = stubReports()
        const { source } = setup()
        startReport()

        // Nothing is chosen for the reader.
        expect(screen.getByTestId('bugreports-selection-bar')).toHaveTextContent('0 selected')
        fireEvent.click(turnBox(1))
        fireEvent.click(turnBox(3))
        expect(screen.getByTestId('bugreports-selection-bar')).toHaveTextContent('2 selected')
        next()

        expect(await screen.findByTestId('bugreports-preview')).toBeInTheDocument()
        expect(source.preview).toHaveBeenLastCalledWith('c1', ['u1', 'u3'], expect.anything())
        const preview = within(screen.getByTestId('bugreports-preview'))
        expect(preview.getByText('answer one')).toBeInTheDocument()
        expect(preview.getByText('answer three')).toBeInTheDocument()
        expect(preview.queryByText('answer two')).toBeNull()
        expect(screen.getByTestId('bugreports-shared-note')).toHaveTextContent(/Only the messages are shared/)

        fireEvent.change(describeIt(), { target: { value: 'wrong answer' } })
        expect(sendButton()).toBeDisabled()
        fireEvent.click(screen.getByRole('checkbox', { name: CONFIG.consentLabel }))
        fireEvent.click(sendButton())

        expect(await screen.findByTestId('bugreports-receipt')).toHaveTextContent(/Report sent/)
        expect(reportBody(fetchMock)).toMatchObject({
            kind: 'bug',
            description: 'wrong answer',
            conversation_id: 'c1',
            include_conversation: true,
            message_ids: ['u1', 'u3'],
        })
        expect(screen.getByRole('button', { name: 'View what was shared' })).toBeInTheDocument()
    })

    it('files a report with no conversation when nothing is selected', async () => {
        const fetchMock = stubReports(() => json({ id: 8, status: 'new', external_ref: null, shared_conversation_id: null }, { status: 201 }))
        const { source } = setup()
        startReport()
        next()

        expect(screen.queryByRole('checkbox', { name: CONFIG.consentLabel })).toBeNull()
        expect(screen.queryByTestId('bugreports-preview')).toBeNull()
        expect(screen.getByText(/No messages are shared/)).toBeInTheDocument()
        fireEvent.change(describeIt(), { target: { value: 'the app is slow' } })
        fireEvent.click(sendButton())

        expect(await screen.findByTestId('bugreports-receipt')).toBeInTheDocument()
        expect(source.preview).not.toHaveBeenCalled()
        const body = reportBody(fetchMock)
        expect(body.include_conversation).toBe(false)
        expect(body).not.toHaveProperty('message_ids')
        expect(screen.queryByRole('button', { name: 'Take it back' })).toBeNull()
    })

    it('goes straight to the form for a report about the app itself', () => {
        setup({ store: new FakeStore(null, []) })
        startReport()
        expect(screen.queryByTestId('bugreports-selection-bar')).toBeNull()
        expect(screen.getByRole('dialog', { name: /Report a bug/ })).toBeInTheDocument()
        expect(screen.getByText(/no conversation to attach/)).toBeInTheDocument()
    })

    it('needs a description of the right length, and consent when turns are selected', async () => {
        setup()
        startReport()
        fireEvent.click(turnBox(2))
        next()
        await screen.findByTestId('bugreports-preview')
        const consent = screen.getByRole('checkbox', { name: CONFIG.consentLabel })

        expect(sendButton()).toBeDisabled()
        fireEvent.change(describeIt(), { target: { value: '   ' } })
        fireEvent.click(consent)
        expect(sendButton()).toBeDisabled()
        fireEvent.change(describeIt(), { target: { value: 'x'.repeat(CONFIG.maxChars! + 1) } })
        expect(sendButton()).toBeDisabled()
        fireEvent.change(describeIt(), { target: { value: 'fine' } })
        expect(sendButton()).toBeEnabled()
        fireEvent.click(consent)
        expect(sendButton()).toBeDisabled()
    })

    it('does not offer consent until the preview has loaded', async () => {
        let release: (turns: ReturnType<typeof previewTurn>[]) => void = () => {}
        const source = { preview: vi.fn(() => new Promise<ReturnType<typeof previewTurn>[]>((resolve) => (release = resolve))) }
        setup({ source })
        startReport()
        fireEvent.click(turnBox(1))
        next()
        expect(screen.getByRole('checkbox', { name: CONFIG.consentLabel })).toBeDisabled()
        expect(screen.getByText(/Loading what would be shared/)).toBeInTheDocument()
        await act(async () => release([previewTurn(1)]))
        expect(screen.getByRole('checkbox', { name: CONFIG.consentLabel })).toBeEnabled()
    })

    it('takes a turn out of the selection and the preview with its x, and keeps consent only if nothing was added', async () => {
        setup()
        startReport()
        fireEvent.click(turnBox(1))
        fireEvent.click(turnBox(2))
        next()
        await screen.findByTestId('bugreports-preview')
        fireEvent.click(screen.getByRole('checkbox', { name: CONFIG.consentLabel }))
        fireEvent.click(screen.getByRole('button', { name: 'Remove turn 1 from the report' }))
        const preview = () => within(screen.getByTestId('bugreports-preview'))
        await waitFor(() => expect(preview().queryByText('answer one')).toBeNull())
        expect(preview().getByText('answer two')).toBeInTheDocument()
        expect(screen.getByRole('checkbox', { name: CONFIG.consentLabel })).toBeChecked()

        fireEvent.click(screen.getByRole('button', { name: 'Back' }))
        fireEvent.click(turnBox(3))
        next()
        await within(await screen.findByTestId('bugreports-preview')).findByText('answer three')
        expect(screen.getByRole('checkbox', { name: CONFIG.consentLabel })).not.toBeChecked()
    })

    it('blocks the send when the server’s excerpt lacks a selected turn', async () => {
        const source = { preview: vi.fn(async () => [previewTurn(1)]) }
        setup({ source })
        startReport()
        fireEvent.click(turnBox(1))
        fireEvent.click(turnBox(2))
        next()
        expect(await screen.findByRole('alert')).toHaveTextContent(/cannot be shared/)
        fireEvent.change(describeIt(), { target: { value: 'x' } })
        expect(screen.getByRole('checkbox', { name: CONFIG.consentLabel })).toBeDisabled()
        expect(sendButton()).toBeDisabled()
        fireEvent.click(screen.getByRole('button', { name: 'Remove it' }))
        await waitFor(() => expect(screen.getByRole('checkbox', { name: CONFIG.consentLabel })).toBeEnabled())
    })

    it('offers a retry when the preview cannot load, and sends nothing meanwhile', async () => {
        const source = {
            preview: vi.fn().mockRejectedValueOnce(new Error('offline')).mockResolvedValue([previewTurn(1)]),
        }
        setup({ source })
        startReport()
        fireEvent.click(turnBox(1))
        next()
        expect(await screen.findByRole('alert')).toHaveTextContent(/Could not load what would be shared/)
        expect(sendButton()).toBeDisabled()
        fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
        expect(await within(await screen.findByTestId('bugreports-preview')).findByText('answer one')).toBeInTheDocument()
    })

    it('lists the selected turns without asking for a preview where the server shares no excerpt', async () => {
        const fetchMock = stubReports(() => json({ id: 9, status: 'new', external_ref: null, shared_conversation_id: null }, { status: 201 }))
        const { source } = setup({ config: { ...CONFIG, excerptPreview: false } })
        startReport()
        fireEvent.click(turnBox(1))
        fireEvent.click(turnBox(2))
        next()

        const listed = within(screen.getByTestId('bugreports-selected'))
        expect(listed.getByText('question one')).toBeInTheDocument()
        expect(listed.getByText('question two')).toBeInTheDocument()
        expect(screen.getByTestId('bugreports-shared-note')).toHaveTextContent(/The text of these turns is shared/)
        expect(source.preview).not.toHaveBeenCalled()

        fireEvent.click(listed.getByRole('button', { name: 'Remove turn 1 from the report' }))
        expect(within(screen.getByTestId('bugreports-selected')).queryByText('question one')).toBeNull()
        fireEvent.change(describeIt(), { target: { value: 'wrong answer' } })
        expect(sendButton()).toBeDisabled()
        fireEvent.click(screen.getByRole('checkbox', { name: CONFIG.consentLabel }))
        fireEvent.click(sendButton())

        expect(await screen.findByTestId('bugreports-receipt')).toBeInTheDocument()
        expect(fetchMock.mock.calls.some(([url]) => String(url).includes('excerpt-preview'))).toBe(false)
        expect(reportBody(fetchMock)).toMatchObject({ include_conversation: true, message_ids: ['u2'] })
    })
})

describe('report flow: the draft', () => {
    it('survives closing the panel and going back to the selection, and is cleared by a send', async () => {
        stubReports()
        setup()
        startReport()
        fireEvent.click(turnBox(2))
        next()
        await screen.findByTestId('bugreports-preview')
        fireEvent.click(screen.getByRole('button', { name: /Feedback/ }))
        fireEvent.change(describeIt(), { target: { value: 'half written' } })

        fireEvent.keyDown(describeIt(), { key: 'Escape' })
        expect(screen.queryByRole('dialog')).toBeNull()
        startReport()
        expect(screen.getByTestId('bugreports-selection-bar')).toHaveTextContent('1 selected')
        expect(turnBox(2)).toBeChecked()
        next()
        expect(describeIt()).toHaveValue('half written')
        expect(screen.getByRole('button', { name: /Feedback/ })).toHaveAttribute('aria-pressed', 'true')

        fireEvent.click(screen.getByRole('button', { name: 'Back' }))
        expect(turnBox(2)).toBeChecked()
        next()
        expect(describeIt()).toHaveValue('half written')
        await screen.findByTestId('bugreports-preview')
        fireEvent.click(screen.getByRole('checkbox', { name: CONFIG.consentLabel }))
        fireEvent.click(sendButton())
        await screen.findByTestId('bugreports-receipt')
        fireEvent.click(screen.getByRole('button', { name: 'Done' }))

        startReport()
        expect(screen.getByTestId('bugreports-selection-bar')).toHaveTextContent('0 selected')
        next()
        expect(describeIt()).toHaveValue('')
    })

    it('is cleared by an explicit cancel', () => {
        setup()
        startReport()
        fireEvent.click(turnBox(1))
        fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
        expect(screen.queryByTestId('bugreports-selection-bar')).toBeNull()
        startReport()
        expect(screen.getByTestId('bugreports-selection-bar')).toHaveTextContent('0 selected')
    })

    it('is kept per conversation', () => {
        const { store } = setup()
        startReport()
        fireEvent.click(turnBox(1))
        act(() => store.set({ conversation: { ...store.getState().conversation, threadId: 'c2' } }))
        expect(screen.queryByTestId('bugreports-selection-bar')).toBeNull()
        act(() => store.set({ conversation: { ...store.getState().conversation, threadId: 'c1' } }))
        startReport()
        expect(turnBox(1)).toBeChecked()
    })
})

describe('report flow: failures', () => {
    const FAILURES: [string, () => Response, RegExp][] = [
        ['403', () => json({ detail: 'verified account required' }, { status: 403 }), /verified account is required/],
        ['404', () => json({ detail: 'unknown message u2' }, { status: 404 }), /Turn 2 .* cannot be shared/],
        ['404 with no turn named', () => json({ detail: 'unknown conversation' }, { status: 404 }), /One of the selected messages cannot be shared/],
        ['422', () => json({ detail: [{ msg: 'too long' }] }, { status: 422 }), /refused this report as invalid/],
        ['429', () => json({ detail: 'slow down' }, { status: 429, headers: { 'Retry-After': '3600' } }), /Try again in about 60 minutes/],
        ['500', () => new Response('boom', { status: 500 }), /server had a problem \(HTTP 500\)/],
    ]

    it.each(FAILURES)('says what a %s means and keeps the draft', async (_name, answer, message) => {
        stubReports(answer)
        setup()
        startReport()
        fireEvent.click(turnBox(2))
        next()
        await screen.findByTestId('bugreports-preview')
        fireEvent.change(describeIt(), { target: { value: 'keep me' } })
        fireEvent.click(screen.getByRole('checkbox', { name: CONFIG.consentLabel }))
        fireEvent.click(sendButton())

        expect(await screen.findByRole('alert')).toHaveTextContent(message)
        expect(describeIt()).toHaveValue('keep me')
        expect(screen.getByRole('checkbox', { name: CONFIG.consentLabel })).toBeChecked()
        expect(sendButton()).toBeEnabled()
    })

    it('names a network failure and lets the same draft be sent again', async () => {
        let online = false
        stubReports(() => {
            if (!online) throw new TypeError('Failed to fetch')
            return json({ id: 9, status: 'new', external_ref: null, shared_conversation_id: null }, { status: 201 })
        })
        setup()
        startReport()
        next()
        fireEvent.change(describeIt(), { target: { value: 'offline report' } })
        fireEvent.click(sendButton())
        expect(await screen.findByRole('alert')).toHaveTextContent(/Could not reach the server/)
        expect(describeIt()).toHaveValue('offline report')
        online = true
        fireEvent.click(screen.getByRole('button', { name: 'Try sending again' }))
        expect(await screen.findByTestId('bugreports-receipt')).toBeInTheDocument()
    })
})

describe('report flow: the receipt', () => {
    const file = async (open?: (id: string) => Promise<boolean>) => {
        const fetchMock = stubReports()
        setup({ openConversation: open })
        startReport()
        fireEvent.click(turnBox(1))
        next()
        await screen.findByTestId('bugreports-preview')
        fireEvent.change(describeIt(), { target: { value: 'wrong' } })
        fireEvent.click(screen.getByRole('checkbox', { name: CONFIG.consentLabel }))
        fireEvent.click(sendButton())
        await screen.findByTestId('bugreports-receipt')
        return fetchMock
    }

    it('opens the shared copy', async () => {
        const open = vi.fn(async () => true)
        await file(open)
        fireEvent.click(screen.getByRole('button', { name: 'View what was shared' }))
        await waitFor(() => expect(open).toHaveBeenCalledWith('excerpt-1'))
        await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    })

    it('takes it back by deleting the copy, after a confirmation', async () => {
        const fetchMock = await file()
        fireEvent.click(screen.getByRole('button', { name: 'Take it back' }))
        expect(fetchMock.mock.calls.some(([, init]) => init?.method === 'DELETE')).toBe(false)
        fireEvent.click(screen.getByRole('button', { name: 'Keep it' }))
        fireEvent.click(screen.getByRole('button', { name: 'Take it back' }))
        fireEvent.click(screen.getByRole('button', { name: 'Delete the copy' }))
        await waitFor(() => expect(screen.getByText(/shared copy is deleted/)).toBeInTheDocument())
        const call = fetchMock.mock.calls.find(([, init]) => init?.method === 'DELETE')!
        expect(String(call[0])).toBe('http://api.test/api/conversations?conversation_id=excerpt-1')
    })
})

describe('report flow: availability', () => {
    it.each([{ readOnly: true }, { sharedWithMe: true }])('hides the entry for %o', (flags) => {
        setup(flags)
        expect(screen.queryByRole('button', { name: 'Report' })).toBeNull()
    })

    it('is disabled while the agent streams, and ends selecting when a run starts', () => {
        const { store } = setup()
        startReport()
        expect(screen.getByTestId('bugreports-selection-bar')).toBeInTheDocument()
        act(() => store.set({ connection: 'streaming' }))
        expect(screen.queryByTestId('bugreports-selection-bar')).toBeNull()
        expect(screen.getByRole('button', { name: 'Report' })).toBeDisabled()
    })

    it('stops selecting when the widget ends the selection, and keeps the draft', () => {
        const onSelection = vi.fn()
        setup({ onSelection })
        startReport()
        fireEvent.click(turnBox(1))
        const contribution = onSelection.mock.calls.map(([given]) => given).filter(Boolean).at(-1)
        act(() => contribution.onEnd())
        expect(screen.queryByTestId('bugreports-selection-bar')).toBeNull()
        startReport()
        expect(screen.getByTestId('bugreports-selection-bar')).toHaveTextContent('1 selected')
    })

    it('leaves a report that is open when the conversation becomes read-only', () => {
        const store = new FakeStore('c1', TRANSCRIPT)
        const source = fakePreview()
        const view = render(<Host store={store} source={source} />)
        startReport()
        view.rerender(<Host store={store} source={source} readOnly />)
        expect(screen.queryByTestId('bugreports-selection-bar')).toBeNull()
    })
})

describe('report flow: selecting', () => {
    it('offers All, Last and None, and extends a range with shift', () => {
        setup()
        startReport()
        const bar = within(screen.getByTestId('bugreports-selection-bar'))
        fireEvent.click(bar.getByRole('button', { name: 'All' }))
        expect(bar.getByRole('status')).toHaveTextContent('3 selected')
        fireEvent.click(bar.getByRole('button', { name: 'Last' }))
        expect(turnBox(3)).toBeChecked()
        expect(turnBox(1)).not.toBeChecked()
        fireEvent.click(bar.getByRole('button', { name: 'None' }))
        fireEvent.click(turnBox(1))
        fireEvent.click(turnBox(3), { shiftKey: true })
        expect(bar.getByRole('status')).toHaveTextContent('3 selected')
    })

    it('leaves a turn without a stored id unselectable, and says so', () => {
        const legacy = TRANSCRIPT.map((entry) =>
            entry.type === 'USER_MESSAGE' && entry.id === 'u2' ? { ...entry, stored: false as const } : entry
        )
        setup({ store: new FakeStore('c1', legacy) })
        startReport()
        expect(screen.getByRole('checkbox', { name: /^Turn 2 cannot be included/ })).toBeDisabled()
        expect(screen.getByTestId('bugreports-selection-bar')).toHaveTextContent(/cannot be included/)
        fireEvent.click(within(screen.getByTestId('bugreports-selection-bar')).getByRole('button', { name: 'All' }))
        expect(screen.getByTestId('bugreports-selection-bar')).toHaveTextContent('2 selected')
    })

    it('is cancelled by Escape', () => {
        setup()
        startReport()
        fireEvent.keyDown(document, { key: 'Escape' })
        expect(screen.queryByTestId('bugreports-selection-bar')).toBeNull()
    })

    it('selects the whole turn of the answer a report was started from', () => {
        let actions: { onSelect: (id: string) => void }[] = []
        setup({ onMessageActions: (given) => (actions = (given as typeof actions) ?? actions) })
        act(() => actions[0].onSelect('a-2'))
        expect(screen.getByTestId('bugreports-selection-bar')).toHaveTextContent('1 selected')
        expect(turnBox(2)).toBeChecked()
        expect(turnBox(1)).not.toBeChecked()
    })

    it('offers no per-answer action when the application turned it off', () => {
        const onMessageActions = vi.fn()
        setup({ config: { ...CONFIG, messageAction: false }, onMessageActions })
        expect(onMessageActions).not.toHaveBeenCalled()
        expect(screen.getByRole('button', { name: 'Report' })).toBeInTheDocument()
    })
})

describe('report flow: focus and names', () => {
    it('moves focus into the panel on Next and back to the bar on Back', () => {
        setup()
        startReport()
        expect(screen.getByTestId('bugreports-selection-bar')).toHaveFocus()
        next()
        expect(describeIt()).toHaveFocus()
        fireEvent.click(screen.getByRole('button', { name: 'Back' }))
        expect(screen.getByTestId('bugreports-selection-bar')).toHaveFocus()
    })

    it('gives every control an accessible name', async () => {
        setup()
        startReport()
        fireEvent.click(turnBox(1))
        const named = () =>
            document.querySelectorAll('button, input, textarea').forEach((element) => expect(element).toHaveAccessibleName())
        named()
        next()
        await screen.findByTestId('bugreports-preview')
        named()
    })
})
