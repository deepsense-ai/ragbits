import { describe, expect, it } from 'vitest'
import { registerChatPlugin } from '@ragbits/chat'
import { EMPTY_UI_CONFIG } from '@ragbits/agui'
import { moduleBase, preparePlugins } from './runtimePlugins'

const digest = 'a'.repeat(64)
const entry = { apiVersion: 1, css: false, digest }

describe('runtime web surfaces', () => {
    it('uses the launcher project prefix and a content-addressed directory', () => {
        expect(moduleBase('/travel/', 'trip_notes', digest)).toBe(
            location.origin + '/travel/api/ui-modules/trip_notes/' + digest + '/'
        )
    })

    it('rejects external URLs, path components and malformed digests', () => {
        expect(() => moduleBase('//other.example', 'probe', digest)).toThrow('same-origin')
        expect(() => moduleBase('', '../probe', digest)).toThrow('identifier')
        expect(() => moduleBase('', 'probe', digest + '/')).toThrow('identifier')
    })

    it('never imports unrequested or incompatible modules', async () => {
        const modules = { probe: { ...entry, apiVersion: 2 } }
        await preparePlugins({ ...EMPTY_UI_CONFIG, modules }, '')
        await expect(preparePlugins({ ...EMPTY_UI_CONFIG, modules, plugins: ['probe'] }, '')).rejects.toThrow('Incompatible')
    })

    it('only uses bundled plugins for an explicit remote API', async () => {
        registerChatPlugin({ name: 'feedback' })
        const modules = { probe: entry, feedback: entry }
        const config = { ...EMPTY_UI_CONFIG, modules }
        await preparePlugins({ ...config, plugins: ['feedback'] }, 'https://other.example')
        await expect(preparePlugins({ ...config, plugins: ['probe'] }, 'https://other.example')).rejects.toThrow('same-origin')
    })
})
