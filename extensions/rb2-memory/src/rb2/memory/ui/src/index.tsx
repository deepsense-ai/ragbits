/**
 * The memory extension's frontend plugin: the "Memory" workspace entry, its panel, and the face
 * of the `memory.saved` event a turn emits for each entry it stored.
 *
 * Lives with the extension that owns the `/api/memory` routes; `ragbits-ui build` compiles it into
 * the app bundle, and the server enables it by listing `memory` in `ui.plugins`. Renders nothing
 * until the server publishes `features.memory.enabled` — an installed extension with no cipher
 * configured announces `{}`, and a panel whose routes 404 is worse than no panel.
 */
import { useMemo, useState } from 'react'
import { WorkspaceItem, WorkspacePortal, type ChatPlugin, type ChatPluginUiContext } from '@ragbits/chat'
import { createMemoryClient, parseMemoryConfig } from './api'
import { MemoryPanel } from './MemoryPanel'
import { MemorySavedNotice } from './MemorySavedNotice'

function MemoryUi({ ctx }: { ctx: ChatPluginUiContext }) {
    const config = useMemo(() => parseMemoryConfig(ctx.featureConfig), [ctx.featureConfig])
    const client = useMemo(
        () => createMemoryClient(ctx.apiUrl, ctx.authHeaders, ctx.onAuthError),
        [ctx.apiUrl, ctx.authHeaders, ctx.onAuthError]
    )
    const [open, setOpen] = useState(false)

    if (!config) return null
    return (
        <>
            <WorkspacePortal ctx={ctx}>
                <WorkspaceItem icon="sparkles" label="Memory" testId="memory-workspace-item" onPress={() => setOpen(true)} />
            </WorkspacePortal>
            <MemoryPanel
                client={client}
                maxContentChars={config.maxContentChars}
                shell={ctx.shell}
                open={open}
                onClose={() => setOpen(false)}
            />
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
