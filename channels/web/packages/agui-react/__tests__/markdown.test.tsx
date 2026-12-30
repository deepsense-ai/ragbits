import { readFileSync } from 'node:fs'
import { join } from 'node:path'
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

describe('Markdown keeps a lone number as text', () => {
    it.each(['6.', '6)', '2026.', ' 6.\n'])('renders %j as text, not as an empty list', (text) => {
        const { container } = render(<Markdown text={text} />)
        expect(container.querySelector('ol')).toBeNull()
        expect(container.textContent?.trim()).toBe(text.trim())
    })

    it('still renders a numbered item as a list', () => {
        const { container } = render(<Markdown text="6. Yes" />)
        const list = container.querySelector('ol')
        expect(list?.getAttribute('start')).toBe('6')
        expect(list?.querySelector('li')?.textContent).toBe('Yes')
    })

    it('keeps a number that starts a streaming list a list, and text once the answer ends there', () => {
        const { container, rerender } = render(<Markdown text="1." streaming />)
        expect(container.querySelector('ol')).not.toBeNull()
        rerender(<Markdown text="1. First" streaming />)
        expect(container.querySelector('ol > li')?.textContent).toBe('First')
        rerender(<Markdown text="1." />)
        expect(container.querySelector('ol')).toBeNull()
    })

    it('still renders numbers on several lines as a list', () => {
        const { container } = render(<Markdown text={'1.\n2.'} />)
        expect(container.querySelectorAll('ol > li')).toHaveLength(2)
    })
})

describe('Markdown makes room for long list numbers', () => {
    const digits = (text: string) => {
        const { container } = render(<Markdown text={text} />)
        return [...container.querySelectorAll('ol')].map((list) => list.style.getPropertyValue('--agui-md-digits'))
    }

    it.each([
        ['two digits, which fit', '98. a\n99. b', ['']],
        ['a long start', '2026. a', ['4']],
        ['a list that grows past 99', '99. a\n100. b', ['3']],
        ['a short list inside a long one', '2026. a\n      1. b', ['4', '']],
    ])('%s', (_name, text, expected) => {
        expect(digits(text)).toEqual(expected)
    })
})

it('keeps the letters and roman numerals raw HTML asks for', () => {
    const { container } = render(<Markdown text={['a', 'A', 'i', 'I', '1'].map((type) => `<ol type="${type}"><li>x</li></ol>`).join('')} />)
    const numberings = [...container.querySelectorAll('ol')].map((list) => list.style.listStyleType)
    expect(numberings).toEqual(['lower-alpha', 'upper-alpha', 'lower-roman', 'upper-roman', ''])
})

// jsdom applies no stylesheet, so these read base.css and match its selectors against what `marked`
// renders. A CSS reset takes the markers off every list, so base.css has to give each one back.
describe('base.css gives markdown lists their markers', () => {
    const css = readFileSync(join(__dirname, '../src/styles/base.css'), 'utf8').replace(/\/\*[\s\S]*?\*\//g, '')
    const rules = [...css.matchAll(/([^{}]+)\{([^{}]*)\}/g)].flatMap(([, selector, body]) => {
        const marker = body.match(/list-style:\s*([^;]+);/)?.[1]
        return marker && selector.includes('.agui-md') ? [{ selector: selector.trim(), marker }] : []
    })
    /** The marker of `item`: the last rule for the item itself, or for the list it sits in. */
    const markerOf = (item: Element) =>
        [item, item.parentElement!]
            .map((element) => rules.filter(({ selector }) => element.matches(selector)).at(-1)?.marker)
            .find(Boolean)
    const markers = (text: string) => {
        const { container } = render(<Markdown text={text} />)
        return [...container.querySelectorAll('li')].map(markerOf)
    }

    it.each([
        ['a numbered list', '1. a\n2. b', ['decimal', 'decimal']],
        ['a bulleted list', '- a\n- b', ['disc', 'disc']],
        ['a bulleted list in a bulleted one', '- a\n  - b', ['disc', 'circle']],
        ['a bulleted list in a numbered one', '1. a\n   - b', ['decimal', 'circle']],
        ['a numbered list in a bulleted one', '- a\n  1. b', ['disc', 'decimal']],
        ['tasks, whose checkbox is the marker', '- [ ] a\n- [x] b\n- c', ['none', 'none', 'disc']],
        ['tasks with blank lines between them', '- [ ] a\n\n- [x] b\n\n- c', ['none', 'none', 'disc']],
        ['items under a task', '- [ ] a\n  - b\n  - [x] c', ['none', 'circle', 'none']],
        ['numbered tasks, which keep their numbers', '1. [ ] a\n2. [x] b', ['decimal', 'decimal']],
    ])('%s', (_name, text, expected) => {
        expect(markers(text)).toEqual(expected)
    })
})
