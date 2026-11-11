import { describe, expect, it } from 'vitest'
import { linkThemeStylesheets, resolveTheme } from '../src/theme'

describe('resolveTheme', () => {
    it('reads a bare name as the light half of that token set', () => {
        expect(resolveTheme('deepsense', true)).toEqual({ base: 'deepsense', theme: null, scheme: 'light', dark: false })
    })

    it('reads -dark as the dark half regardless of the OS', () => {
        expect(resolveTheme('deepsense-dark', false)).toEqual({ base: 'deepsense', theme: null, scheme: 'dark', dark: true })
    })

    it('reads -system as whichever half the OS asks for', () => {
        expect(resolveTheme('deepsense-system', true)).toEqual({ base: 'deepsense', theme: null, scheme: 'system', dark: true })
        expect(resolveTheme('deepsense-system', false)).toEqual({ base: 'deepsense', theme: null, scheme: 'system', dark: false })
    })

    it('maps default to no token set, in every scheme', () => {
        expect(resolveTheme('default', false).base).toBeNull()
        expect(resolveTheme('default-dark', false)).toMatchObject({ base: null, dark: true })
        expect(resolveTheme('default-system', true)).toMatchObject({ base: null, dark: true })
    })

    it('wears an added theme over the built-in look it extends', () => {
        const custom = {
            ocean: { label: 'Ocean', extends: 'deepsense', dark: true, stylesheet: 'http://x/api/themes/ocean.css' },
            plain: { label: 'Plain', extends: null, dark: false, stylesheet: 'http://x/api/themes/plain.css' },
        }
        expect(resolveTheme('ocean-system', true, custom)).toEqual({
            base: 'deepsense',
            theme: 'ocean',
            scheme: 'system',
            dark: true,
        })
        expect(resolveTheme('plain', false, custom)).toMatchObject({ base: null, theme: 'plain' })
        expect(resolveTheme('toString', false, custom)).toMatchObject({ base: 'toString', theme: null })
    })
})

describe('linkThemeStylesheets', () => {
    it('links each added theme once', () => {
        const custom = { ocean: { label: 'Ocean', extends: 'deepsense', dark: true, stylesheet: 'http://x/api/themes/ocean.css' } }
        linkThemeStylesheets(custom)
        linkThemeStylesheets(custom)
        const links = document.head.querySelectorAll('link[data-ragbits-theme="ocean"]')
        expect(links).toHaveLength(1)
        expect((links[0] as HTMLLinkElement).href).toBe('http://x/api/themes/ocean.css')
    })
})
