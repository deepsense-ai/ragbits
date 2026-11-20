import { describe, expect, it, vi } from 'vitest'
import type { ComponentType } from 'react'
import {
    activeChatPlugins,
    eventPluginsOf,
    mergeSlashCommands,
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

    it('a host plugin that follows a feature is on only while the server enables it', () => {
        const follower: ChatPlugin = { name: 'test.follower', feature: 'test.feature' }
        expect(activeChatPlugins(['test.feature'], [follower])).toEqual([follower])
        expect(activeChatPlugins([], [follower])).toEqual([])
    })

    it('a replacement that follows its feature displaces the registered plugin only while on', () => {
        const registered: ChatPlugin = { name: 'test.replaced' }
        registerChatPlugin(registered)
        const replacement: ChatPlugin = { name: 'test.replaced', feature: 'test.replaced' }
        expect(activeChatPlugins(['test.replaced'], [replacement])).toEqual([replacement])
        expect(activeChatPlugins([], [replacement])).toEqual([])
        const elsewhere: ChatPlugin = { name: 'test.replaced', feature: 'test.other' }
        expect(activeChatPlugins(['test.replaced'], [elsewhere])).toEqual([registered])
    })

    it('a registered plugin that follows another feature waits for it', () => {
        const dependent: ChatPlugin = { name: 'test.dependent', feature: 'test.base' }
        registerChatPlugin(dependent)
        expect(activeChatPlugins(['test.dependent'])).toEqual([])
        expect(activeChatPlugins(['test.dependent', 'test.base'])).toEqual([dependent])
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

    it('renderersOf takes the conversation title renderer of the last plugin that brings one', () => {
        // eslint-disable-next-line @typescript-eslint/no-explicit-any -- distinct identity from Block
        const Title: ComponentType<any> = () => null
        const merged = renderersOf([
            { name: 'a', renderers: { conversationTitle: Block } },
            { name: 'b', renderers: { conversationTitle: Title } },
        ])
        expect(merged?.conversationTitle).toBe(Title)
    })

    it('renderersOf carries the dependents wording of the last plugin that brings one', () => {
        const first = () => ({ question: 'a', ifKept: 'a', ifDeleted: 'a' })
        const last = () => ({ question: 'b', ifKept: 'b', ifDeleted: 'b' })
        const merged = renderersOf([
            { name: 'a', renderers: { describeDependents: first } },
            { name: 'b', renderers: { describeDependents: last } },
        ])
        expect(merged?.describeDependents).toBe(last)
    })

    it('renderersOf carries the code copy labels of the last plugin that brings them', () => {
        const last = { copy: 'b', copied: 'b' }
        const merged = renderersOf([
            { name: 'a', renderers: { codeCopyLabels: { copy: 'a' } } },
            { name: 'b', renderers: { codeCopyLabels: last } },
        ])
        expect(merged?.codeCopyLabels).toBe(last)
    })

    it('renderersOf is undefined when no plugin brings UI', () => {
        expect(renderersOf(activeChatPlugins([]))).toBeUndefined()
    })
})

describe('mergeSlashCommands', () => {
    const skill = { name: 'weekly-status', description: 'A skill.', skill: true }
    const compact = { name: 'compact', description: 'Compact the conversation.', hint: '[focus]' }

    it('offers nothing while no plugin contributes', () => {
        expect(mergeSlashCommands(['skills'], {})).toBeUndefined()
    })

    it('reads only what was contributed, whatever a plugin is called', () => {
        expect(mergeSlashCommands(['constructor', 'toString'], {})).toBeUndefined()
    })

    it("offers every plugin's commands before the skills, whatever the plugin order", () => {
        expect(
            mergeSlashCommands(['skills', 'app'], { skills: [skill], app: [compact] })
        ).toEqual([compact, skill])
    })

    it('gives a command name two plugins contribute to the later plugin', () => {
        const otherCompact = { name: 'compact', description: 'Another compact.' }
        expect(
            mergeSlashCommands(['app', 'other'], { app: [compact], other: [otherCompact] })
        ).toEqual([otherCompact])
    })

    it('leaves out a skill named like a command', () => {
        const skillNamedCompact = { name: 'compact', description: 'A skill.', skill: true }
        expect(
            mergeSlashCommands(['app', 'skills'], { app: [compact], skills: [skillNamedCompact, skill] })
        ).toEqual([compact, skill])
    })

    it('keeps the commands of a contributor outside the plugin list', () => {
        expect(mergeSlashCommands(['skills'], { renderer: [compact] })).toEqual([compact])
    })
})
