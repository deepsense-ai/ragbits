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
 */
export type ColorScheme = 'light' | 'dark' | 'system'

export interface ResolvedTheme {
    /** The token set: the value of `data-agui-theme`, or null for the base palette. */
    base: string | null
    scheme: ColorScheme
    /** Whether the `dark` class goes on the root right now. */
    dark: boolean
}

const SUFFIX = /-(dark|system)$/

export function resolveTheme(name: string, prefersDark: boolean): ResolvedTheme {
    const suffix = SUFFIX.exec(name)?.[1] as 'dark' | 'system' | undefined
    const scheme: ColorScheme = suffix ?? 'light'
    const stem = name.replace(SUFFIX, '')
    return {
        base: stem === 'default' || stem === '' ? null : stem,
        scheme,
        dark: scheme === 'dark' || (scheme === 'system' && prefersDark),
    }
}

/** The media query a `-system` theme follows. */
export const PREFERS_DARK = '(prefers-color-scheme: dark)'
