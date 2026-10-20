/**
 * Markdown — GitHub-flavored markdown rendered to sanitized HTML.
 *
 * `marked` parses (GFM tables, task lists, autolinks), DOMPurify strips
 * anything executable before it reaches the DOM. Links open in a new tab.
 * Styling rides on the `agui-md` class in styles/base.css. `plainText` is
 * the same markdown reduced to its words, for one-line previews.
 */
import { useMemo } from 'react'
import DOMPurify from 'dompurify'
import { marked, type Token } from 'marked'

marked.use({ gfm: true, breaks: true })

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
}: {
    text: string
    className?: string
}) {
    // DOMPurify's default config permits <img src> from any origin, so markdown from the agent or a
    // shared conversation can beacon the reader's IP/UA on render (no click). Accepted here as the
    // standard chat-app trade-off — blocking remote images would drop legitimate agent/CDN images.
    // An opt-in same-origin/`/blobs/`/`data:` restriction (a DOMPurify uponSanitize hook) is a
    // product decision tracked in the audit's UNFINISHED notes, not applied silently.
    const html = useMemo(
        () => DOMPurify.sanitize(marked.parse(text, { async: false })),
        [text]
    )
    return (
        <div
            className={`agui-md ${className ?? ''}`.trim()}
            dangerouslySetInnerHTML={{ __html: html }}
        />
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
    return tokenWords(marked.lexer(markdown)).replace(/\s+/g, ' ').trim()
}
