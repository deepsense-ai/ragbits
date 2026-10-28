import { act, renderHook } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { HistoryApiError, HistoryClient, type ReplayTurn } from '@ragbits/agui'
import { describeExcerpt, foldPreview, historyExcerptPreview, useExcerptPreview } from '../src/excerpt'
import { describePreviewFailure, waitPhrase } from '../src/failure'
import { previewTurn } from './fixtures'

afterEach(() => vi.unstubAllGlobals())

describe('describeExcerpt', () => {
    it('says text only for an excerpt of messages alone', () => {
        const items = foldPreview([previewTurn(1), previewTurn(2)])
        expect(describeExcerpt(items)).toMatch(/Only the messages are shared/)
    })

    it('names what an app’s wider policy adds, rather than claiming text only', () => {
        const turn = previewTurn(1)
        turn.events = [
            ...(turn.events ?? []),
            { type: 'TOOL_CALL_START', toolCallId: 't1', toolCallName: 'search' },
            { type: 'TOOL_CALL_END', toolCallId: 't1' },
            { type: 'TOOL_CALL_RESULT', toolCallId: 't1', messageId: 'm', content: '' },
            { type: 'RUN_ERROR', message: 'boom' },
        ] as never
        const note = describeExcerpt(foldPreview([turn]))
        expect(note).not.toMatch(/Only the messages/)
        expect(note).toMatch(/tool names/)
        expect(note).toMatch(/error messages/)
    })
})

describe('historyExcerptPreview', () => {
    const source = (onAuthError?: () => void) =>
        historyExcerptPreview(new HistoryClient({ baseUrl: 'http://api.test', headers: { Authorization: 'Bearer t' } }), onAuthError)

    it('asks the preview route for the selection with the plugin’s auth headers', async () => {
        const fetchMock = vi.fn(async () => new Response(JSON.stringify({ turns: [previewTurn(1)] }), { status: 200 }))
        vi.stubGlobal('fetch', fetchMock)
        const turns = await source().preview('c1', ['u1'])
        expect(turns).toHaveLength(1)
        const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit]
        expect(url).toBe('http://api.test/api/bug-reports/excerpt-preview')
        expect(init).toMatchObject({ method: 'POST', headers: expect.objectContaining({ Authorization: 'Bearer t' }) })
        expect(JSON.parse(String(init.body))).toEqual({ conversation_id: 'c1', message_ids: ['u1'] })
    })

    it('fails with the status and the server’s reason', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ detail: 'unknown conversation' }), { status: 404 })))
        const failure = await source().preview('c1', ['u1']).catch((error: unknown) => error)
        expect(failure).toBeInstanceOf(HistoryApiError)
        expect(failure).toMatchObject({ status: 404, message: 'unknown conversation' })
    })

    it('routes a rejected credential into the widget’s auth-expiry flow', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => new Response(null, { status: 401 })))
        const onAuthError = vi.fn()
        await source(onAuthError).preview('c1', ['u1']).catch(() => {})
        expect(onAuthError).toHaveBeenCalled()
    })

    it('hands the request the signal that cancels it', async () => {
        const fetchMock = vi.fn(async () => new Response(JSON.stringify({ turns: [] }), { status: 200 }))
        vi.stubGlobal('fetch', fetchMock)
        const controller = new AbortController()
        await source().preview('c1', ['u1'], controller.signal)
        expect((fetchMock.mock.calls[0] as unknown as [string, RequestInit])[1].signal).toBe(controller.signal)
    })
})

describe('useExcerptPreview', () => {
    /** A source whose answers the test releases, keyed by the ids asked for. */
    function heldSource() {
        const answers: Record<string, (turns: readonly ReplayTurn[]) => void> = {}
        const preview = vi.fn(
            (_conversationId: string, ids: readonly string[], _signal?: AbortSignal) =>
                new Promise<readonly ReplayTurn[]>((resolve) => {
                    answers[ids.join()] = resolve
                })
        )
        return { source: { preview }, answers }
    }

    it('drops an answer that arrives after the newer selection’s', async () => {
        const { source, answers } = heldSource()
        const { result, rerender } = renderHook(({ ids }) => useExcerptPreview(source, 'c1', ids), {
            initialProps: { ids: ['u1', 'u2'] },
        })
        rerender({ ids: ['u1'] })
        expect(source.preview.mock.calls[0][2]?.aborted).toBe(true)

        await act(async () => answers['u1']([previewTurn(1)]))
        await act(async () => answers['u1,u2']([previewTurn(1), previewTurn(2)]))

        const { state } = result.current
        if (state.status !== 'ready') throw new Error(`expected the newer answer, got ${state.status}`)
        expect(state.turns.map((turn) => turn.id)).toEqual(['u1'])
    })

    it('asks nothing without a source', () => {
        const { result } = renderHook(() => useExcerptPreview(null, 'c1', ['u1']))
        expect(result.current.state.status).toBe('idle')
    })
})

describe('describePreviewFailure', () => {
    it('reads a 404 as the conversation, not a selected message', () => {
        const message = describePreviewFailure(new HistoryApiError(404, 'unknown conversation'))
        expect(message).toMatch(/conversation can no longer be shared/)
        expect(message).not.toMatch(/selected messages/)
    })
})

describe('waitPhrase', () => {
    it.each([
        [undefined, 'a little while'],
        [30, 'a minute'],
        [600, 'about 10 minutes'],
        [7200, 'about 2 hours'],
    ])('reads %s seconds as %s', (seconds, phrase) => expect(waitPhrase(seconds)).toBe(phrase))
})
