/**
 * Static Tailwind class names per event category (full literals so the
 * class scanner sees them). The hue system lives in theme.css.
 */
import type { EventCategory } from '@ragbits/agui'

export const CATEGORY_TEXT: Record<EventCategory, string> = {
    lifecycle: 'text-cat-lifecycle',
    text: 'text-cat-text',
    reasoning: 'text-cat-reasoning',
    tool: 'text-cat-tool',
    state: 'text-cat-state',
    custom: 'text-cat-custom',
}

export const CATEGORY_BG: Record<EventCategory, string> = {
    lifecycle: 'bg-cat-lifecycle',
    text: 'bg-cat-text',
    reasoning: 'bg-cat-reasoning',
    tool: 'bg-cat-tool',
    state: 'bg-cat-state',
    custom: 'bg-cat-custom',
}

export const CATEGORY_BG_SOFT: Record<EventCategory, string> = {
    lifecycle: 'bg-cat-lifecycle/10',
    text: 'bg-cat-text/10',
    reasoning: 'bg-cat-reasoning/10',
    tool: 'bg-cat-tool/10',
    state: 'bg-cat-state/10',
    custom: 'bg-cat-custom/10',
}
