/**
 * One sub-agent run, opened over the conversation from the tray or from its card in the timeline.
 *
 * The panel holds run ids, not items: it finds the run in the store on every flush, so a run still
 * streaming keeps filling the panel. Opening a sub-agent that run called moves the panel to it and
 * back keeps the way out — `runIds` is that path, the open run last.
 */
import type { ChatStore, DocumentSourceItem } from '@ragbits/agui'
import { findSubagent } from '@ragbits/agui'
import {
    AguiProvider,
    SubagentDetail,
    subagentBrief,
    subagentTitle,
    useChatSelector,
    type AguiRenderers,
} from '@ragbits/agui-react'
import { ShellSurface, type ShellSurfaces } from '../extension/surfaces'

export function SubagentPanel({
    store,
    runIds,
    shell,
    renderers,
    onOpenDocumentSource,
    assetBaseUrl,
    assetHeaders,
    onOpenNested,
    onBack,
    onClose,
}: {
    store: ChatStore
    /** The runs opened, outermost first; the panel shows the last. Never empty. */
    runIds: readonly string[]
    shell: ShellSurfaces
    /** The widget's renderers, so the run's activity renders as the timeline does. */
    renderers?: AguiRenderers
    onOpenDocumentSource?: (source: DocumentSourceItem) => void
    assetBaseUrl?: string
    assetHeaders?: Record<string, string>
    /** Open a sub-agent the shown run called. */
    onOpenNested: (runId: string) => void
    /** Go back to the run that called the shown one. */
    onBack: () => void
    onClose: () => void
}) {
    const runId = runIds[runIds.length - 1]
    const parentId = runIds.length > 1 ? runIds[runIds.length - 2] : null
    // The fold path-copies, so the item found keeps its identity until the run changes.
    const item = useChatSelector(store, (state) => findSubagent(state.conversation.items, runId))
    const parent = useChatSelector(store, (state) =>
        parentId === null ? null : findSubagent(state.conversation.items, parentId)
    )
    return (
        <ShellSurface
            shell={shell}
            kind="panel"
            id="subagent.panel"
            open
            onClose={onClose}
            title={item ? subagentTitle(item) : 'Sub-agent'}
            subtitle={(item && subagentBrief(item)) ?? 'Sub-agent run'}
        >
            {parentId !== null && (
                <button
                    type="button"
                    className="agui-button agui-subagent-panel-back"
                    data-variant="light"
                    data-size="sm"
                    onClick={onBack}
                >
                    ← Back to {parent ? subagentTitle(parent) : 'the calling run'}
                </button>
            )}
            {item ? (
                <AguiProvider
                    renderers={renderers}
                    onOpenDocumentSource={onOpenDocumentSource}
                    onOpenSubagent={onOpenNested}
                    assetBaseUrl={assetBaseUrl}
                    assetHeaders={assetHeaders}
                >
                    <div className="agui-subagent-panel">
                        <SubagentDetail item={item} />
                    </div>
                </AguiProvider>
            ) : (
                <p role="status">This sub-agent run is no longer in the conversation.</p>
            )}
        </ShellSurface>
    )
}
