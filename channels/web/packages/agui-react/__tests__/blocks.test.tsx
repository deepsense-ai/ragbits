import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { ConfirmationItem, ImageItem, ReasoningItem, ReferenceItem, UserItem } from '@ragbits/agui'
import {
    ConfirmationBlock,
    ImageBlock,
    ReasoningBlock,
    ReferenceBlock,
    UserBlock,
} from '../src/components/timeline/blocks'
import { plainText } from '../src/components/Markdown'
import { AguiProvider } from '../src/registry'

afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
})

function reference(url: string | null): ReferenceItem {
    return { kind: 'reference', key: 'k', title: 'Read the source', content: '', url }
}

describe('ReferenceBlock refuses to render a dangerous scheme as a link (XSS via sharing)', () => {
    it('renders a javascript: url as plain title text, with no anchor', () => {
        const { container } = render(
            <ReferenceBlock item={reference('javascript:alert(document.cookie)')} />
        )
        expect(container.querySelector('a')).toBeNull()
        expect(screen.getByText('Read the source')).toBeTruthy()
    })

    it('still links out for a normal https url', () => {
        const { container } = render(
            <ReferenceBlock item={reference('https://example.com/doc')} />
        )
        const anchor = container.querySelector('a')
        expect(anchor?.getAttribute('href')).toBe('https://example.com/doc')
    })
})

describe('ImageBlock distinguishes a failed authenticated fetch from "no image"', () => {
    const image: ImageItem = { kind: 'image', key: 'k', id: 'i', url: '/blobs/abc' }

    it('renders a placeholder when the auth fetch fails, not a silent blank', async () => {
        vi.stubGlobal(
            'fetch',
            vi.fn(async () => {
                throw new Error('401')
            })
        )
        render(
            <AguiProvider assetHeaders={{ Authorization: 'Bearer expired' }}>
                <ImageBlock item={image} />
            </AguiProvider>
        )
        await waitFor(() =>
            expect(screen.getByLabelText('Image failed to load')).toBeTruthy()
        )
    })

    it('renders the image directly in non-authenticated (cookie) mode', () => {
        const { container } = render(<ImageBlock item={image} />)
        expect(container.querySelector('img')?.getAttribute('src')).toBe('/blobs/abc')
    })
})

describe('UserBlock attributes a write-shared turn to its author', () => {
    const turn = (authorName?: string): UserItem => ({
        kind: 'user',
        key: 'k',
        id: 'm1',
        text: 'can you also check the returns policy?',
        ...(authorName ? { authorName } : {}),
    })

    it('names the writer when the turn was not written by the owner', () => {
        render(<UserBlock item={turn('Dana Okafor')} />)
        expect(screen.getByText('Dana Okafor')).toBeTruthy()
    })

    it('renders no author label for the owner, so an unshared transcript is unchanged', () => {
        const { container } = render(<UserBlock item={turn()} />)
        expect(
            container.querySelector('[data-category="author"]')
        ).toBeNull()
    })
})

describe('UserBlock text', () => {
    it('reads as the markup a host renderer passes, inside the same bubble', () => {
        const item: UserItem = { kind: 'user', key: 'k', id: 'm1', text: 'call ⟦client⟧' }
        const { container } = render(
            <UserBlock item={item}>
                call <mark>client</mark>
            </UserBlock>
        )
        expect(container.querySelector('.agui-user-text mark')).toHaveTextContent('client')
        expect(container.querySelector('.agui-user-text')).not.toHaveTextContent('⟦')
    })
})

describe('UserBlock sets a leading slash command apart', () => {
    const say = (text: string) => render(<UserBlock item={{ kind: 'user', key: 'k', id: 'm1', text }} />)

    it.each([
        ['/plan a launch', '/plan'],
        ['/schedule', '/schedule'],
        ['/skill:weekly-report for team A', '/skill:weekly-report'],
    ])('shows %s with %s as a chip', (text, command) => {
        const { container } = say(text)
        expect(container.querySelector('.agui-user-command')).toHaveTextContent(command)
        expect(container.querySelector('.agui-user-text')).toHaveTextContent(text)
    })

    it.each(['see /plan later', '/ alone', '/usr/bin is a path', 'plain words'])('leaves %s as prose', (text) => {
        const { container } = say(text)
        expect(container.querySelector('.agui-user-command')).toBeNull()
    })
})

describe('ReasoningBlock renders its summary as markdown', () => {
    const summary = '**Checking divisibility**\n\n- try `2`\n- try 3'

    function reasoning(streaming: boolean): ReasoningItem {
        return { kind: 'reasoning', key: 'k', messageId: 'm', text: summary, streaming }
    }

    it('formats the open body while streaming', async () => {
        const { container } = render(<ReasoningBlock item={reasoning(true)} />)
        await waitFor(() => {
            const body = container.querySelector('.agui-reasoning-body')
            expect(body?.querySelector('strong')?.textContent).toBe('Checking divisibility')
            expect(body?.querySelectorAll('li')).toHaveLength(2)
            expect(body?.querySelector('code')?.textContent).toBe('2')
        })
        expect(container.querySelector('.agui-caret')).not.toBeNull()
    })

    it('formats a replayed body once reopened', () => {
        const { container } = render(<ReasoningBlock item={reasoning(false)} />)
        fireEvent.click(screen.getByRole('button'))
        expect(container.querySelector('.agui-reasoning-body strong')).not.toBeNull()
        expect(container.querySelector('.agui-caret')).toBeNull()
    })

    it('shows the folded preview as plain text, with no markdown markers', () => {
        const { container } = render(<ReasoningBlock item={reasoning(false)} />)
        expect(container.querySelector('.agui-reasoning-preview')?.textContent).toBe(
            'Checking divisibility try 2 try 3'
        )
    })
})

describe('plainText', () => {
    it.each([
        ['**Bold** and _em_ with `code`', 'Bold and em with code'],
        ['## Heading\n\nBody text', 'Heading Body text'],
        ['1. one\n2. two', 'one two'],
        ['[a link](https://example.com) and ![alt](x.png)', 'a link and alt'],
        ['a\nb', 'a b'],
        ['```\nconst x = 1\n```', 'const x = 1'],
        ['5 \\* 3 < 7 & <b>tag</b>', '5 * 3 < 7 & tag'],
        ['AT&amp;T &copy; x &lt; y, but `&amp;` in code', 'AT&T © x < y, but &amp; in code'],
        ['6.', '6.'],
        ['2026)\n', '2026)'],
        ['6. Yes', 'Yes'],
    ])('strips %j to %j', (markdown, expected) => {
        expect(plainText(markdown)).toBe(expected)
    })
})

describe('ConfirmationBlock says what became of the question', () => {
    const card = (decision: ConfirmationItem['decision']): ConfirmationItem => ({
        kind: 'confirmation',
        key: 'k',
        confirmationId: 'c1',
        toolName: 'pick_flight',
        description: 'Which flight?',
        args: {},
        decision,
    })

    it('shows an answered question as answered, never as declined', () => {
        const { container } = render(<ConfirmationBlock item={card('answered')} />)
        const verdict = container.querySelector('.agui-confirmation-verdict')
        expect(verdict?.getAttribute('data-decision')).toBe('answered')
        expect(verdict?.textContent).toContain('Answered')
        expect(verdict?.textContent).not.toContain('Declined')
    })

    it('still shows a decline as declined and an approval as approved', () => {
        const declined = render(<ConfirmationBlock item={card('declined')} />)
        expect(declined.container.querySelector('.agui-confirmation-verdict')?.textContent).toContain('Declined')
        cleanup()
        const approved = render(<ConfirmationBlock item={card('confirmed')} />)
        expect(approved.container.querySelector('.agui-confirmation-verdict')?.textContent).toContain('Approved')
    })

    it('says a queued answer is not sent yet, and stops saying so once it is', () => {
        const queued = render(<ConfirmationBlock item={{ ...card('confirmed'), queued: true }} />)
        expect(queued.container.querySelector('.agui-confirmation-verdict')?.textContent).toContain('other cards')
        cleanup()
        const sent = render(<ConfirmationBlock item={{ ...card('confirmed'), queued: false }} />)
        expect(sent.container.querySelector('.agui-confirmation-verdict')?.textContent).not.toContain('other cards')
    })

    it('says a skipped card did not run, without offering to answer it', () => {
        const { container } = render(<ConfirmationBlock item={card('skipped')} onRespond={() => {}} />)
        expect(container.querySelector('.agui-confirmation-verdict')?.getAttribute('data-decision')).toBe('skipped')
        expect(container.querySelectorAll('button')).toHaveLength(0)
    })

    it('says an approval was made with edits', () => {
        const { container } = render(<ConfirmationBlock item={{ ...card('confirmed'), edited: true }} />)
        expect(container.querySelector('.agui-confirmation-verdict')?.textContent).toContain('edits')
    })
})

describe('ConfirmationBlock renders a questionnaire as a form', () => {
    const form = (over: Partial<ConfirmationItem> = {}): ConfirmationItem => ({
        kind: 'confirmation',
        key: 'k',
        confirmationId: 'ask-1',
        toolName: 'questionnaire',
        description: 'Your trip',
        args: {},
        decision: 'pending',
        questionnaire: {
            title: 'Your trip',
            questions: [
                { id: 'airport', question: 'Flying from?', options: ['WAW', 'KRK'], multiple: false },
                { id: 'interests', question: 'Interests?', options: ['food', 'museums'], multiple: true },
                { id: 'budget', question: 'Budget?', options: [], multiple: false, hint: 'Rough is fine' },
            ],
        },
        ...over,
    })

    it('sends picked options and own words as the answer', () => {
        const onRespond = vi.fn()
        render(<ConfirmationBlock item={form()} onRespond={onRespond} />)
        const send = screen.getByRole('button', { name: 'Send answers' })
        expect(send).toHaveProperty('disabled', true)

        fireEvent.click(screen.getByRole('button', { name: 'WAW' }))
        fireEvent.click(screen.getByRole('button', { name: 'KRK' })) // single choice: replaces WAW
        fireEvent.click(screen.getByRole('button', { name: 'food' }))
        fireEvent.click(screen.getByRole('button', { name: 'museums' }))
        fireEvent.change(screen.getByPlaceholderText('Your answer'), { target: { value: '  2k  ' } })
        fireEvent.click(send)

        expect(onRespond).toHaveBeenCalledWith('ask-1', false, undefined, {
            airport: 'KRK',
            interests: ['food', 'museums'],
            budget_other: '2k',
        })
    })

    it('shows each answer once answered, and a blank one as not answered', () => {
        const { container } = render(
            <ConfirmationBlock
                item={form({ decision: 'answered', answer: { airport: 'KRK', interests_other: 'wine' } })}
            />
        )
        const answers = [...container.querySelectorAll('.agui-questionnaire-answer')].map((node) => node.textContent)
        expect(answers).toEqual(['KRK', 'wine', 'Not answered'])
        expect(container.querySelector('.agui-confirmation-verdict')?.textContent).toContain('Answered')
        expect(screen.queryByRole('button', { name: 'Send answers' })).toBeNull()
    })
})
