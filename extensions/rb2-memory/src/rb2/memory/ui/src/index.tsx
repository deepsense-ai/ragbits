/**
 * The memory extension's frontend plugin: the "Memory" workspace entry, its panel, and the face
 * of the `memory.saved` event a turn emits for each entry it stored.
 *
 * Lives with the extension that owns the `/api/memory` routes; `ragbits-ui build` compiles it into
 * the app bundle, and the server enables it by listing `memory` in `ui.plugins`. Renders nothing
 * until the server publishes `features.memory.enabled` — an installed extension with no cipher
 * configured announces `{}`, and a panel whose routes 404 is worse than no panel.
 */
import { useEffect, useMemo, useState } from 'react'
import { createPortal } from 'react-dom'
import { Icon } from '@ragbits/agui-react'
import type { ChatPlugin, ChatPluginUiContext } from '@ragbits/chat'
import { bindMemoryClient, createMemoryClient, parseMemoryConfig } from './api'
import { MemoryPanel } from './MemoryPanel'
import { MemorySavedNotice } from './MemorySavedNotice'

function MemoryUi({ ctx }: { ctx: ChatPluginUiContext }) {
    const config = useMemo(() => parseMemoryConfig(ctx.featureConfig), [ctx.featureConfig])
    const client = useMemo(
        () => createMemoryClient(ctx.apiUrl, ctx.authHeaders, ctx.onAuthError),
        [ctx.apiUrl, ctx.authHeaders, ctx.onAuthError]
    )
    const [open, setOpen] = useState(false)

    // The saved-marker renderer lives in the timeline and reaches the client through this binding.
    useEffect(() => {
        bindMemoryClient(config ? client : null)
        return () => bindMemoryClient(null)
    }, [client, config])

    if (!config) return null
    // The rail while it is up, the header's overflow menu otherwise — reachable at every width.
    const slot = ctx.slots.sidebar ?? ctx.slots.menu
    return (
        <>
            {slot &&
                createPortal(
                    <button
                        type="button"
                        className="agui-button w-full justify-start"
                        data-variant="light"
                        onClick={() => setOpen(true)}
                        title="Memory"
                    >
                        <Icon name="sparkles" />
                        <span>Memory</span>
                    </button>,
                    slot
                )}
            {open && <MemoryPanel client={client} maxContentChars={config.maxContentChars} onClose={() => setOpen(false)} />}
        </>
    )
}

const plugin: ChatPlugin = {
    name: 'memory',
    Ui: MemoryUi,
    renderers: { custom: { 'memory.saved': MemorySavedNotice } },
}
export default plugin

export { MemoryPanel } from './MemoryPanel'
export { MemorySavedNotice } from './MemorySavedNotice'
export { createMemoryClient, parseMemoryConfig } from './api'
export type { Memory, MemoryClient, MemoryListing, MemoryPatch } from './api'
