import { cleanup, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { ImageItem, ReferenceItem, UserItem } from '@ragbits/agui'
import { ImageBlock, ReferenceBlock, UserBlock } from '../src/components/timeline/blocks'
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

describe('UserBlock attributes a write-shared turn to its author (ADR 0017)', () => {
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
