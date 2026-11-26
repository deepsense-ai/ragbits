import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { ChatPluginUiContext } from '@ragbits/chat'
import plugin, { parseConfig } from '../src/index'

afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
    document.body.innerHTML = ''
})

describe('parseConfig', () => {
    it('reads the selection capability, absent on an older server', () => {
        expect(parseConfig({ enabled: true, selection: true }).selection).toBe(true)
        expect(parseConfig({ enabled: true }).selection).toBe(false)
        expect(parseConfig({ enabled: true, selection: 'yes' }).selection).toBe(false)
    })

    it('reads the per-answer action as on unless the server turned it off', () => {
        expect(parseConfig({ enabled: true }).messageAction).toBe(true)
        expect(parseConfig({ enabled: true, message_action: false }).messageAction).toBe(false)
    })

    it('reads the excerpt preview, published only where an excerpt is shared', () => {
        expect(parseConfig({ enabled: true, selection: true, excerpt_preview: true }).excerptPreview).toBe(true)
        expect(parseConfig({ enabled: true, selection: true }).excerptPreview).toBe(false)
    })
})

describe('against a server without selection', () => {
    it('hides reporting when the agent omits selection support', () => {
        const Ui = plugin.Ui!
        const ctx = { featureConfig: { enabled: true } } as ChatPluginUiContext
        render(<Ui ctx={ctx} />)
        expect(screen.queryByRole('button')).toBeNull()
    })
})
