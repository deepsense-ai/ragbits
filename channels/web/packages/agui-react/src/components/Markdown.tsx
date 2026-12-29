/**
 * Markdown — GitHub-flavored markdown rendered to sanitized HTML.
 *
 * `marked` parses (GFM tables, task lists, autolinks), DOMPurify strips
 * anything executable before it reaches the DOM. Links open in a new tab.
 * Styling rides on the `agui-md` class in styles/base.css. `plainText` is
 * the same markdown reduced to its words, for one-line previews.
 *
 * Each code block is wrapped in `div.agui-md-code` after render and given a
 * copy button (`button.agui-md-copy`), mounted by portal so it stays a React
 * control. The wrapping is redone whenever the HTML changes (every streamed
 * token), so nothing outlives the markup it was added to.
 */
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import DOMPurify from 'dompurify'
import { marked, type Token } from 'marked'
import { useAguiRenderers } from '../registry'
import { Icon } from './Icon'

marked.use({ gfm: true, breaks: true })

/**
 * A text that is only a number and its separator (`6.`, `2026)`) is an answer, but markdown reads
 * it as a list with one empty item. Escaping the separator keeps it a paragraph.
 */
function keepLoneNumber(markdown: string): string {
    return markdown.replace(/^\s*(\d{1,9})([.)])\s*$/, '$1\\$2')
}

// Open every rendered link in a new tab, with the usual rel hardening.
if (typeof window !== 'undefined') {
    DOMPurify.addHook('afterSanitizeAttributes', (node) => {
        if (node.tagName === 'A' && node.getAttribute('href')) {
            node.setAttribute('target', '_blank')
            node.setAttribute('rel', 'noreferrer noopener')
        }
    })
}

export function Markdown({
    text,
    className,
    streaming = false,
}: {
    text: string
    className?: string
    /** More text is coming: a lone `1.` is then the start of a list, and stays one as its item arrives. */
    streaming?: boolean
}) {
    // DOMPurify's default config permits <img src> from any origin, so markdown from the agent or a
    // shared conversation can beacon the reader's IP/UA on render (no click). Accepted here as the
    // standard chat-app trade-off — blocking remote images would drop legitimate agent/CDN images.
    // An opt-in same-origin/`/blobs/`/`data:` restriction (a DOMPurify uponSanitize hook) is a
    // product decision tracked in the audit's UNFINISHED notes, not applied silently.
    // One object per text: React 19 rewrites innerHTML whenever this prop is a new object, which
    // would drop the code-block wrappers on every re-render.
    const html = useMemo(
        () => ({
            __html: DOMPurify.sanitize(
                marked.parse(streaming ? text : keepLoneNumber(text), { async: false })
            ),
        }),
        [text, streaming]
    )
    const body = useRef<HTMLDivElement>(null)
    const [codeBlocks, setCodeBlocks] = useState<HTMLElement[]>([])
    useLayoutEffect(() => {
        body.current?.querySelectorAll('ol').forEach(fitNumbers)
        const blocks = [...(body.current?.querySelectorAll('pre') ?? [])].map(wrapCodeBlock)
        setCodeBlocks((current) => (current.length === 0 && blocks.length === 0 ? current : blocks))
    }, [html])
    return (
        <>
            <div
                ref={body}
                className={`agui-md ${className ?? ''}`.trim()}
                dangerouslySetInnerHTML={html}
            />
            {codeBlocks.map((block, index) =>
                createPortal(<CopyCodeButton block={block} />, block, String(index))
            )}
        </>
    )
}

// Raw HTML may ask for letters or roman numerals (`<ol type="a">`), which base.css's `decimal` would
// override. CSS cannot tell `a` from `A` in every browser, so the marker is set here.
const NUMBERINGS: Record<string, string> = {
    a: 'lower-alpha',
    A: 'upper-alpha',
    i: 'lower-roman',
    I: 'upper-roman',
}

/** Gives a list the numbering it asks for, and tells base.css the digits of a number too long for the usual indent. */
function fitNumbers(list: HTMLOListElement) {
    const numbering = NUMBERINGS[list.type]
    if (numbering) list.style.listStyleType = numbering
    const digits = String(list.start + list.children.length - 1).length
    if (digits > 2) list.style.setProperty('--agui-md-digits', String(digits))
}

/** The `div.agui-md-code` around `pre`, made once: a second pass (StrictMode) finds it in place. */
function wrapCodeBlock(pre: HTMLPreElement): HTMLElement {
    const parent = pre.parentElement
    if (parent?.classList.contains('agui-md-code')) return parent
    const wrapper = document.createElement('div')
    wrapper.className = 'agui-md-code'
    pre.before(wrapper)
    wrapper.append(pre)
    return wrapper
}

const COPIED_FOR_MS = 1500

/** Copies the code of the block it sits in: the `pre`'s text, without the trailing newline. */
function CopyCodeButton({ block }: { block: HTMLElement }) {
    const { codeCopyLabels } = useAguiRenderers()
    const [copied, setCopied] = useState(false)
    // The "Copied" reset timer, held so it can be cleared on unmount (no setState after).
    const timer = useRef<ReturnType<typeof setTimeout> | null>(null)
    useEffect(
        () => () => {
            if (timer.current) clearTimeout(timer.current)
        },
        []
    )
    const copy = async () => {
        const code = (block.querySelector('pre')?.textContent ?? '').replace(/\n$/, '')
        try {
            await navigator.clipboard.writeText(code)
        } catch {
            return // No clipboard (an insecure origin) or permission refused: the text stays selectable.
        }
        setCopied(true)
        if (timer.current) clearTimeout(timer.current)
        timer.current = setTimeout(() => setCopied(false), COPIED_FOR_MS)
    }
    const label = copied ? (codeCopyLabels?.copied ?? 'Copied') : (codeCopyLabels?.copy ?? 'Copy code')
    return (
        <button
            type="button"
            className="agui-action agui-md-copy"
            aria-label={label}
            title={label}
            data-copied={copied || undefined}
            onClick={copy}
        >
            <Icon name={copied ? 'check' : 'copy'} />
        </button>
    )
}

// Tokens that end a block: a space after each keeps the words of adjacent blocks apart.
const BLOCK_TOKENS = new Set([
    'blockquote',
    'code',
    'heading',
    'hr',
    'list_item',
    'paragraph',
    'space',
    'table',
])

// The lexer keeps an entity as written (`&amp;`); the rendered body shows its character.
const ENTITY = /&(?:#\d+|#x[\da-f]+|[a-z][a-z\d]*);/gi

function decodeEntities(text: string): string {
    return text.replace(
        ENTITY,
        (entity) =>
            new DOMParser().parseFromString(entity, 'text/html').body.textContent ?? entity
    )
}

function tokenWords(tokens: Token[]): string {
    return tokens
        .map((token) => {
            let words: string
            if (token.type === 'html') words = ''
            else if (token.type === 'br') words = ' '
            else if (token.type === 'list') words = tokenWords(token.items)
            else if (token.type === 'table')
                words = [...token.header, ...token.rows.flat()]
                    .map((cell) => tokenWords(cell.tokens))
                    .join(' ')
            else if ('tokens' in token && token.tokens) words = tokenWords(token.tokens)
            else if (token.type === 'text') words = decodeEntities(token.text)
            else words = 'text' in token ? token.text : ''
            return BLOCK_TOKENS.has(token.type) ? `${words} ` : words
        })
        .join('')
}

/** `markdown` as plain text: markers and raw HTML dropped, whitespace collapsed to single spaces. */
export function plainText(markdown: string): string {
    return tokenWords(marked.lexer(keepLoneNumber(markdown))).replace(/\s+/g, ' ').trim()
}
