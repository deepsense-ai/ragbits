import { describe, expect, it } from 'vitest'

import { applyConsoleTheme, parseConsoleTheme, parseConsoleThemes, rememberedThemeChoice, resolveThemeChoice, safeTokenValue, wearsDark } from './theme'

const ocean = {
    id: 'ocean',
    label: 'Ocean',
    scheme: 'system',
    tokens: {
        light: { '--accent': '#0e7490', '--accent-soft': 'color-mix(in srgb, var(--accent) 10%, var(--surface))' },
        dark: { '--accent': '#22d3ee', '--ground': '#071a20' },
    },
}

describe('the console theme', () => {
    it('keeps only the console tokens, with safe values', () => {
        const theme = parseConsoleTheme({
            ...ocean,
            tokens: {
                light: {
                    '--accent': '#0e7490',
                    '--font-sans': "'Inter', system-ui, sans-serif",
                    '--ground': 'url(https://evil.example/x.png)',
                    '--surface': 'red; background: black',
                    '--not-a-token': '#000',
                    '--ink': 'image-set("x.png" 1x)',
                },
            },
        })
        expect(theme?.tokens.light).toEqual({ '--accent': '#0e7490', '--font-sans': "'Inter', system-ui, sans-serif" })
        expect(theme?.tokens.dark).toBeNull()
    })

    it('refuses a payload that is not a theme', () => {
        expect(parseConsoleTheme(null)).toBeNull()
        expect(parseConsoleTheme({ id: 'Bad Id', tokens: { light: {} } })).toBeNull()
        expect(parseConsoleTheme({ id: 'ocean', tokens: {} })).toBeNull()
    })

    it('checks values for anything that could fetch or break out', () => {
        expect(safeTokenValue('calc(4px * 2)')).toBe(true)
        expect(safeTokenValue('oklch(0.6 0.15 220)')).toBe(true)
        expect(safeTokenValue('url(x)')).toBe(false)
        expect(safeTokenValue('#fff}body{display:none')).toBe(false)
        expect(safeTokenValue('a\\62 c')).toBe(false)
    })

    it('wears the half its scheme asks for, and light without a dark half', () => {
        const theme = parseConsoleTheme(ocean)!
        expect(wearsDark(theme, true)).toBe(true)
        expect(wearsDark(theme, false)).toBe(false)
        expect(wearsDark({ ...theme, scheme: 'dark', tokens: { ...theme.tokens, dark: null } }, true)).toBe(false)
    })

    it('sets the tokens on the root and takes them off again', () => {
        const root = document.createElement('div')
        const theme = parseConsoleTheme(ocean)!
        applyConsoleTheme(theme, true, root)
        expect(root.style.getPropertyValue('--accent')).toBe('#22d3ee')
        expect(root.style.getPropertyValue('--ground')).toBe('#071a20')
        expect(root.dataset.consoleTheme).toBe('ocean')
        applyConsoleTheme(theme, false, root)
        expect(root.style.getPropertyValue('--accent')).toBe('#0e7490')
        expect(root.style.getPropertyValue('--ground')).toBe('')
        applyConsoleTheme(null, false, root)
        expect(root.style.getPropertyValue('--accent')).toBe('')
        expect(root.dataset.consoleTheme).toBeUndefined()
    })
})

describe('the theme menu', () => {
    const forest = parseConsoleTheme({ id: 'forest', label: 'Forest', scheme: 'light', tokens: { light: { '--accent': '#2f6f4e' }, dark: null } })!
    const sea = parseConsoleTheme(ocean)!

    it('keeps each well-formed theme once', () => {
        const themes = parseConsoleThemes([ocean, { id: 'Bad!' }, ocean, 'x', { ...ocean, id: 'forest' }])
        expect(themes.map((theme) => theme.id)).toEqual(['ocean', 'forest'])
        expect(parseConsoleThemes(null)).toEqual([])
    })

    it("wears the operator's pick over the project's", () => {
        expect(resolveThemeChoice({ kind: 'project' }, forest, [forest, sea])).toBe(forest)
        expect(resolveThemeChoice({ kind: 'console' }, forest, [forest, sea])).toBeNull()
        const worn = resolveThemeChoice({ kind: 'theme', id: 'ocean', scheme: 'dark' }, forest, [forest, sea])
        expect(worn?.id).toBe('ocean')
        expect(worn?.scheme).toBe('dark')
    })

    it('wears a theme with no dark half light, and falls back when a theme is gone', () => {
        expect(resolveThemeChoice({ kind: 'theme', id: 'forest', scheme: 'dark' }, null, [forest])?.scheme).toBe('light')
        expect(resolveThemeChoice({ kind: 'theme', id: 'gone', scheme: 'light' }, forest, [sea])).toBe(forest)
    })

    it('remembers a pick per project', () => {
        localStorage.setItem('ragbits.console.themeChoice:travel', JSON.stringify({ kind: 'theme', id: 'ocean', scheme: 'system' }))
        localStorage.setItem('ragbits.console.themeChoice:broken', '{not json')
        expect(rememberedThemeChoice('travel')).toEqual({ kind: 'theme', id: 'ocean', scheme: 'system' })
        expect(rememberedThemeChoice('broken')).toEqual({ kind: 'project' })
        expect(rememberedThemeChoice('other')).toEqual({ kind: 'project' })
        localStorage.clear()
    })
})
