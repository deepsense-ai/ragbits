/**
 * The project's theme, worn by the console (ADR 0272).
 *
 * A project that added a theme extension publishes the console's half of it in
 * `/api/console/feature-config`; the launcher passes it on as `/api/plugins`' `theme`. It is data —
 * the console's own token names mapped to values — and this module is the one place it touches the
 * page: each token is set on `<html>` as an inline custom property, nothing else. A project cannot
 * hand the console a stylesheet, so it can recolour the operator's controls but never hide, move or
 * overlay them. The checks below hold that line again on this side:
 *
 * - only the tokens the console's stylesheets read ({@link CONSOLE_TOKENS}) are set;
 * - a value is a colour, a `color-mix()`/`calc()` over them, a font list or a length — no `url()`,
 *   no `;`, no braces, nothing that could reach the network or close the declaration.
 *
 * The last theme worn is remembered per browser, so a reload does not flash the console's own look
 * for the second `/api/plugins` takes; the sign-in gate, before any project is readable, wears it too.
 */
import { useEffect, useState } from 'react'

export type ConsoleScheme = 'light' | 'dark' | 'system'

export type ConsoleTheme = {
    id: string
    label: string
    scheme: ConsoleScheme
    tokens: { light: Record<string, string>; dark: Record<string, string> | null }
}

/** Every custom property the console's stylesheets read that a theme may set. */
export const CONSOLE_TOKENS: ReadonlySet<string> = new Set([
    '--accent', '--accent-hover', '--accent-soft', '--accent-line', '--accent-wash', '--on-accent',
    '--ink', '--body', '--ink-dim', '--ink-faint', '--ink-mute',
    '--ground', '--surface', '--wash', '--line', '--line-soft', '--line-strong',
    '--ok', '--ok-bg', '--warn', '--warn-bg', '--warn-line', '--bad', '--bad-bg', '--bad-wash', '--bad-line',
    '--font-sans', '--font-mono', '--ctl-radius', '--radius',
])

const SAFE_VALUE = /^[#\w\s%(),.'"*+/-]{1,200}$/
const FETCHING = /\b(?:url|image|image-set|cross-fade|element|expression|attr|src|paint)\s*\(/i

/** Whether `value` may be set as a console token: see the module note. */
export const safeTokenValue = (value: unknown): value is string =>
    typeof value === 'string' && SAFE_VALUE.test(value) && !FETCHING.test(value)

const tokenMap = (value: unknown): Record<string, string> | null => {
    if (typeof value !== 'object' || value === null || Array.isArray(value)) return null
    return Object.fromEntries(
        Object.entries(value).filter(([name, token]) => CONSOLE_TOKENS.has(name) && safeTokenValue(token)),
    ) as Record<string, string>
}

/** `/api/plugins`' `theme`, or null for anything that is not a well-formed one. */
export function parseConsoleTheme(value: unknown): ConsoleTheme | null {
    if (typeof value !== 'object' || value === null) return null
    const { id, label, scheme, tokens } = value as Record<string, unknown>
    if (typeof id !== 'string' || !/^[a-z][a-z0-9_]*$/.test(id)) return null
    const halves = (typeof tokens === 'object' && tokens !== null ? tokens : {}) as Record<string, unknown>
    const light = tokenMap(halves.light)
    if (light === null) return null
    return {
        id,
        label: typeof label === 'string' && label ? label : id,
        scheme: scheme === 'dark' || scheme === 'system' ? scheme : 'light',
        tokens: { light, dark: tokenMap(halves.dark) },
    }
}

/** The half to wear: a theme without a dark half is worn light whatever its scheme says. */
export const wearsDark = (theme: ConsoleTheme, prefersDark: boolean): boolean =>
    theme.tokens.dark !== null && (theme.scheme === 'dark' || (theme.scheme === 'system' && prefersDark))

const applied = new WeakMap<HTMLElement, string[]>()

/** Wear `theme` on `root` (or take the last one off, for null). */
export function applyConsoleTheme(theme: ConsoleTheme | null, prefersDark: boolean, root: HTMLElement = document.documentElement): void {
    for (const name of applied.get(root) ?? []) root.style.removeProperty(name)
    if (theme === null) {
        applied.delete(root)
        delete root.dataset.consoleTheme
        root.style.removeProperty('color-scheme')
        return
    }
    const dark = wearsDark(theme, prefersDark)
    const tokens = (dark ? theme.tokens.dark : theme.tokens.light) ?? {}
    const names: string[] = []
    for (const [name, value] of Object.entries(tokens)) {
        if (!CONSOLE_TOKENS.has(name) || !safeTokenValue(value)) continue
        root.style.setProperty(name, value)
        names.push(name)
    }
    applied.set(root, names)
    root.dataset.consoleTheme = theme.id
    root.style.setProperty('color-scheme', dark ? 'dark' : 'light')
}

const STORAGE_KEY = 'ragbits.console.theme'

/** The theme this browser last wore, for the first paint before any project has answered. */
export const rememberedConsoleTheme = (): ConsoleTheme | null => {
    try {
        const raw = localStorage.getItem(STORAGE_KEY)
        return raw ? parseConsoleTheme(JSON.parse(raw)) : null
    } catch {
        return null
    }
}

const remember = (theme: ConsoleTheme | null) => {
    try {
        if (theme) localStorage.setItem(STORAGE_KEY, JSON.stringify(theme))
        else localStorage.removeItem(STORAGE_KEY)
    } catch {
        // Storage refused (a private window): the theme still applies, it just is not remembered.
    }
}

export const PREFERS_DARK = '(prefers-color-scheme: dark)'

/**
 * Keep `<html>` wearing the project's theme. `theme` is `undefined` until `/api/plugins` first
 * answers — the remembered theme holds meanwhile — and `null` once it answered without one.
 */
export function useConsoleTheme(theme: ConsoleTheme | null | undefined): void {
    const [prefersDark, setPrefersDark] = useState(() => typeof matchMedia === 'function' && matchMedia(PREFERS_DARK).matches)
    useEffect(() => {
        if (typeof matchMedia !== 'function') return
        const query = matchMedia(PREFERS_DARK)
        const onChange = () => setPrefersDark(query.matches)
        query.addEventListener?.('change', onChange)
        return () => query.removeEventListener?.('change', onChange)
    }, [])
    const key = theme === undefined ? undefined : JSON.stringify(theme)
    useEffect(() => {
        const worn = theme === undefined ? rememberedConsoleTheme() : theme
        applyConsoleTheme(worn, prefersDark)
        if (theme !== undefined) remember(theme)
        // `key` stands for `theme`: a fresh object with the same content every 5s poll changes nothing.
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [key, prefersDark])
}
