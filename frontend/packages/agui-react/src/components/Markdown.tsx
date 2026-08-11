/**
 * Markdown — GitHub-flavored markdown rendered to sanitized HTML.
 *
 * `marked` parses (GFM tables, task lists, autolinks), DOMPurify strips
 * anything executable before it reaches the DOM. Links open in a new tab.
 * Styling rides on the `agui-md` class in styles/base.css.
 */
import { useMemo } from 'react'
import DOMPurify from 'dompurify'
import { marked } from 'marked'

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
