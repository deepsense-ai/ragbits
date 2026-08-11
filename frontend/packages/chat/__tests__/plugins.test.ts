import { describe, expect, it, vi } from 'vitest'
import type { ComponentType } from 'react'
import {
    activeChatPlugins,
    eventPluginsOf,
    registerChatPlugin,
    renderersOf,
    type ChatPlugin,
} from '../src/plugins'

// eslint-disable-next-line @typescript-eslint/no-explicit-any -- stand-in for any renderer slot
const Block: ComponentType<any> = () => null

describe('activeChatPlugins', () => {
    it('an empty list (no server config yet) enables nothing', () => {
        expect(activeChatPlugins([])).toEqual([])
    })

    it('resolves registered names and warns once for unknown server names', () => {
        const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
        registerChatPlugin({ name: 'test.chart', renderers: { custom: { 'test.chart': Block } } })
        const names = activeChatPlugins(['test.chart', 'test.unknown']).map((p) => p.name)
        expect(names).toEqual(['test.chart'])
        expect(warn).toHaveBeenCalledOnce()
        expect(warn).toHaveBeenCalledWith(
            '[ragbits] server enabled unknown chat plugin "test.unknown"; ' +
                'this frontend bundle was not built with it (ragbits-ui build)'
        )

        activeChatPlugins(['test.unknown'])
        expect(warn).toHaveBeenCalledOnce()
        warn.mockRestore()
    })

    it('host plugins are always on and win name collisions', () => {
        registerChatPlugin({ name: 'test.dup' })
        const host: ChatPlugin = { name: 'test.dup', renderers: { custom: { x: Block } } }
        const active = activeChatPlugins(['test.dup'], [host])
        expect(active).toEqual([host])
    })
})

describe('the two halves', () => {
    it('eventPluginsOf builds only the fold sides that exist', () => {
        const plugins: ChatPlugin[] = [
            { name: 'a', events: () => ({ name: 'a.ev', reduce: (conv) => conv }) },
            { name: 'b', renderers: { custom: { 'b.el': Block } } },
        ]
        expect(eventPluginsOf(plugins).map((p) => p.name)).toEqual(['a.ev'])
    })

    it('renderersOf merges custom and blocks maps, later plugin winning per key', () => {
        // eslint-disable-next-line @typescript-eslint/no-explicit-any -- distinct identity from Block
        const Later: ComponentType<any> = () => null
        const merged = renderersOf([
            { name: 'a', renderers: { custom: { el: Block }, blocks: { text: Block } } },
            { name: 'b', renderers: { custom: { el: Later } } },
        ])
        expect(merged?.custom?.el).toBe(Later)
        expect(merged?.blocks?.text).toBe(Block)
    })

    it('renderersOf is undefined when no plugin brings UI', () => {
        expect(renderersOf(activeChatPlugins([]))).toBeUndefined()
    })
})
