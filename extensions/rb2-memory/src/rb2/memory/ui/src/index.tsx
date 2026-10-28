/**
 * The memory extension's frontend plugin: the "Memory" workspace entry, its panel, the faces of
 * the `memory.saved`, `memory.proposed` and `memory.withheld` events a turn emits, and the strip of proposals a
 * reopened conversation still waits on.
 *
 * Lives with the extension that owns the `/api/memory` routes; `ragbits-ui build` compiles it into
 * the app bundle, and the server enables it by listing `memory` in `ui.plugins`. Renders nothing
 * until the server publishes `features.memory.enabled` — an installed extension with no cipher
 * configured announces `{}`, and a panel whose routes 404 is worse than no panel.
 */
import { useEffect, useMemo, useState } from 'react'
import { createPortal } from 'react-dom'
import { useChatSelector } from '@ragbits/agui-react'
import { WorkspaceItem, WorkspacePortal, type ChatPlugin, type ChatPluginUiContext } from '@ragbits/chat'
import { createMemoryClient, parseMemoryConfig } from './api'
import { MemoryPanel } from './MemoryPanel'
import { MemoryProposedNotice } from './MemoryProposedNotice'
import { MemorySavedNotice } from './MemorySavedNotice'
import { MemoryWithheldNotice } from './MemoryWithheldNotice'
import { PendingProposals } from './PendingProposals'
import { loggedProposalIds, proposalStoreFor } from './pending'

function MemoryUi({ ctx }: { ctx: ChatPluginUiContext }) {
    const config = useMemo(() => parseMemoryConfig(ctx.featureConfig), [ctx.featureConfig])
    const client = useMemo(
        () => createMemoryClient(ctx.apiUrl, ctx.authHeaders, ctx.onAuthError),
        [ctx.apiUrl, ctx.authHeaders, ctx.onAuthError]
    )
    const pending = useMemo(() => proposalStoreFor(ctx.store, client), [ctx.store, client])
    const threadId = useChatSelector(ctx.store, (state) => state.conversation.threadId ?? null)
    const conversationId = ctx.openedConversation?.id ?? threadId
    const streaming = useChatSelector(ctx.store, (state) => state.connection === 'streaming')
    const log = useChatSelector(ctx.store, (state) => state.log)
    const shownIds = useMemo(() => loggedProposalIds(log), [log])
    const [open, setOpen] = useState(false)
    // Only a deployment that can ask first has proposals to show.
    const asks = config?.consentModes.includes('ask') ?? false

    // The user's waiting proposals, read when a conversation opens and again once each turn has
    // finished (its proposals are stored by then) — never while a turn streams.
    useEffect(() => {
        if (!asks || streaming || ctx.sharedWithMe) return
        void pending.load(conversationId)
    }, [asks, streaming, ctx.sharedWithMe, pending, conversationId])

    if (!config) return null
    return (
        <>
            <WorkspacePortal ctx={ctx}>
                <WorkspaceItem icon="sparkles" label="Memory" testId="memory-workspace-item" onPress={() => setOpen(true)} />
            </WorkspacePortal>
            {asks &&
                ctx.slots.composerAbove &&
                conversationId &&
                !ctx.readOnly &&
                createPortal(
                    <PendingProposals pending={pending} conversationId={conversationId} shownIds={shownIds} />,
                    ctx.slots.composerAbove
                )}
            <MemoryPanel
                client={client}
                pending={pending}
                maxContentChars={config.maxContentChars}
                categories={config.categories}
                consentModes={config.consentModes}
                defaultConsent={config.defaultConsent}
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
    renderers: {
        custom: {
            'memory.saved': MemorySavedNotice,
            'memory.proposed': MemoryProposedNotice,
            'memory.withheld': MemoryWithheldNotice,
        },
    },
}
export default plugin

export { MemoryPanel } from './MemoryPanel'
export { MemoryProposalCard } from './MemoryProposalCard'
export { MemoryProposedNotice } from './MemoryProposedNotice'
export { MemorySavedNotice } from './MemorySavedNotice'
export { MemoryWithheldNotice } from './MemoryWithheldNotice'
export { PendingProposals } from './PendingProposals'
export { createMemoryClient, parseMemoryConfig, switchConsent } from './api'
export { ProposalStore, proposalStoreFor } from './pending'
export type {
    Category,
    ConsentMode,
    Memory,
    MemoryClient,
    MemoryConfig,
    MemoryListing,
    MemoryPatch,
    MemoryProposal,
    MemorySwitchState,
} from './api'
