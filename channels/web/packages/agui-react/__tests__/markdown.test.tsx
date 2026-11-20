import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { Markdown } from '../src/components/Markdown'
import { AguiProvider } from '../src/registry'

afterEach(() => {
    cleanup()
    Reflect.deleteProperty(navigator, 'clipboard')
})

function stubClipboard() {
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
    return writeText
}

const fenced = 'Run this:\n\n```python\nprint("hi")\nprint("there")\n```\n'

describe('Markdown code blocks carry a copy button', () => {
    it('copies the code text, not the language, and says it did', async () => {
        const writeText = stubClipboard()
        render(<Markdown text={fenced} />)
        fireEvent.click(screen.getByRole('button', { name: 'Copy code' }))
        expect(writeText).toHaveBeenCalledWith('print("hi")\nprint("there")')
        expect(await screen.findByRole('button', { name: 'Copied' })).toBeInTheDocument()
    })

    it('gives every code block its own button inside a wrapper around the pre', () => {
        const { container } = render(<Markdown text={`${fenced}\n\`\`\`\nsecond\n\`\`\`\n`} />)
        const wrappers = container.querySelectorAll('.agui-md > .agui-md-code')
        expect(wrappers).toHaveLength(2)
        for (const wrapper of wrappers) {
            expect(wrapper.querySelector(':scope > pre')).not.toBeNull()
            expect(wrapper.querySelector(':scope > button.agui-md-copy')).not.toBeNull()
        }
    })

    it('keeps one button per block while the text streams in', async () => {
        const writeText = stubClipboard()
        const { container, rerender } = render(<Markdown text={'```\nconst a'} />)
        rerender(<Markdown text={'```\nconst a = 1\n'} />)
        rerender(<Markdown text={'```\nconst a = 1\n```\nDone.'} />)
        await waitFor(() => expect(container.querySelectorAll('.agui-md-copy')).toHaveLength(1))
        fireEvent.click(screen.getByRole('button', { name: 'Copy code' }))
        expect(writeText).toHaveBeenCalledWith('const a = 1')
    })

    it('adds nothing to markdown without code blocks', () => {
        render(<Markdown text="Just `inline` code." />)
        expect(screen.queryByRole('button')).toBeNull()
    })

    it('uses the labels the app words', async () => {
        stubClipboard()
        render(
            <AguiProvider renderers={{ codeCopyLabels: { copy: 'Kopiuj kod', copied: 'Skopiowano' } }}>
                <Markdown text={fenced} />
            </AguiProvider>
        )
        fireEvent.click(screen.getByRole('button', { name: 'Kopiuj kod' }))
        expect(await screen.findByRole('button', { name: 'Skopiowano' })).toBeInTheDocument()
    })
})
