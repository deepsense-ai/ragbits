/**
 * Theme names, as the server's `ui.themes` lists them and the switcher cycles them.
 *
 * A name is a base theme (`deepsense`, `ragbits`, `default`) plus an optional scheme suffix:
 *
 *   ragbits          the theme's light half
 *   deepsense-dark     its dark half — a `dark` class on the widget root
 *   deepsense-system   whichever half the OS asks for (`prefers-color-scheme`), re-resolved live
 *
 * `default` is the base palette with no `data-agui-theme` attribute at all.
 *
 * A base may also be a theme *extension* the server added (`ui.themes.custom`, ADR 0272): then
 * `data-agui-theme` is the built-in look it extends and `data-ragbits-theme` its own id, which its
 * generated stylesheet (`/api/themes/{id}.css`) keys every token on.
 */
import type { CustomTheme } from '@ragbits/agui'

export type ColorScheme = 'light' | 'dark' | 'system'

export interface ResolvedTheme {
    /** The token set: the value of `data-agui-theme`, or null for the base palette. */
    base: string | null
    /** An added theme's id — the value of `data-ragbits-theme` — or null for a built-in look. */
    theme: string | null
    scheme: ColorScheme
    /** Whether the `dark` class goes on the root right now. */
    dark: boolean
}

const SUFFIX = /-(dark|system)$/

export function resolveTheme(
    name: string,
    prefersDark: boolean,
    custom: Record<string, CustomTheme> = {}
): ResolvedTheme {
    const suffix = SUFFIX.exec(name)?.[1] as 'dark' | 'system' | undefined
    const scheme: ColorScheme = suffix ?? 'light'
    const stem = name.replace(SUFFIX, '')
    const added = Object.prototype.hasOwnProperty.call(custom, stem) ? custom[stem] : undefined
    return {
        base: added ? added.extends : stem === 'default' || stem === '' ? null : stem,
        theme: added ? stem : null,
        scheme,
        dark: scheme === 'dark' || (scheme === 'system' && prefersDark),
    }
}

/** The media query a `-system` theme follows. */
export const PREFERS_DARK = '(prefers-color-scheme: dark)'

/**
 * Link every added theme's stylesheet into `doc`'s head, once each. All of them, not only the one
 * on screen, so switching never shows a frame of the base look. Each sheet keys its tokens on
 * `[data-ragbits-theme='<id>']`, so linking it into a host page restyles nothing but this widget.
 */
export function linkThemeStylesheets(custom: Record<string, CustomTheme>, doc: Document = document): void {
    for (const [id, theme] of Object.entries(custom)) {
        const linked = Array.from(doc.head.querySelectorAll<HTMLLinkElement>('link[data-ragbits-theme]')).some(
            (link) => link.dataset.ragbitsTheme === id && link.href === theme.stylesheet
        )
        if (linked) continue
        const link = doc.createElement('link')
        link.rel = 'stylesheet'
        link.href = theme.stylesheet
        link.dataset.ragbitsTheme = id
        doc.head.appendChild(link)
    }
}
