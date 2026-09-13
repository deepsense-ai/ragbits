import { describe, expect, it } from 'vitest'
import { resolveTheme } from '../src/theme'

describe('resolveTheme', () => {
    it('reads a bare name as the light half of that token set', () => {
        expect(resolveTheme('ragbits', true)).toEqual({ base: 'deepsense', scheme: 'light', dark: false })
    })

    it('reads -dark as the dark half regardless of the OS', () => {
        expect(resolveTheme('deepsense-dark', false)).toEqual({ base: 'deepsense', scheme: 'dark', dark: true })
    })

    it('reads -system as whichever half the OS asks for', () => {
        expect(resolveTheme('deepsense-system', true)).toEqual({ base: 'deepsense', scheme: 'system', dark: true })
        expect(resolveTheme('deepsense-system', false)).toEqual({ base: 'deepsense', scheme: 'system', dark: false })
    })

    it('maps default to no token set, in every scheme', () => {
        expect(resolveTheme('default', false).base).toBeNull()
        expect(resolveTheme('default-dark', false)).toMatchObject({ base: null, dark: true })
        expect(resolveTheme('default-system', true)).toMatchObject({ base: null, dark: true })
    })
})
