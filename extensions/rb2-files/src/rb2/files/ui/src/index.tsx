/**
 * The files extension's frontend plugin, two halves:
 *
 * - **render-only** — a `custom['files.generated']` renderer gives the event a face in the timeline
 *   (the lowest-coupling path: no fold change, the event survives replay as a custom item);
 * - **shell** — a "Generated files" section at the foot of the sidebar rail listing what the open
 *   conversation produced, fetched from `GET /api/files` when a conversation is opened. Owner-only
 *   on the server, so a conversation shared *with* the caller lists nothing and the section hides.
 *
 * Lives with the extension that owns the routes; `ragbits-ui build` compiles it into the bundle and
 * the server enables it by listing `files` in `ui.plugins`.
 */
import { useEffect, useMemo, useState } from 'react'
import { createPortal } from 'react-dom'
import type { CustomItem } from '@ragbits/agui'
import { useAssetBaseUrl, useAssetHeaders, useChatSelector } from '@ragbits/agui-react'
import type { ChatPlugin, ChatPluginUiContext } from '@ragbits/chat'
import { GENERATED_EVENT, listGeneratedFiles, parseGeneratedFile, type GeneratedFile } from './api'
import { GeneratedFileCard } from './GeneratedFileCard'

/** The timeline renderer: the event's value is the file payload. Reads the asset base/headers the
 *  widget's provider installs, so cookie and bearer modes both work. */
function GeneratedFileBlock({ item }: { item: CustomItem }) {
    const baseUrl = useAssetBaseUrl()
    const headers = useAssetHeaders()
    const file = useMemo(() => parseGeneratedFile(item.data), [item.data])
    if (!file) return null
    return <GeneratedFileCard file={file} access={{ baseUrl, headers }} />
}

function parseConfig(featureConfig: unknown): { enabled: boolean } {
    const raw = (featureConfig ?? {}) as { enabled?: unknown }
    return { enabled: raw.enabled === true }
}

function FilesUi({ ctx }: { ctx: ChatPluginUiContext }) {
    const config = useMemo(() => parseConfig(ctx.featureConfig), [ctx.featureConfig])
    const conversationId = useChatSelector(ctx.store, (state) => state.conversation.threadId)
    const [files, setFiles] = useState<GeneratedFile[]>([])
    const streaming = useChatSelector(ctx.store, (state) => state.connection === 'streaming')

    // Refetch when the conversation changes and when a turn finishes (a tool may have just
    // produced a file) — never during streaming, and never for someone else's conversation.
    useEffect(() => {
        if (!config.enabled || !conversationId || ctx.sharedWithMe || streaming) return
        const controller = new AbortController()
        void listGeneratedFiles(
            { apiUrl: ctx.apiUrl, authHeaders: ctx.authHeaders, onAuthError: ctx.onAuthError },
            conversationId,
            controller.signal
        )
            .then((found) => {
                if (!controller.signal.aborted) setFiles(found)
            })
            .catch(() => {
                /* aborted or unreachable — the timeline card still shows the live event */
            })
        return () => controller.abort()
    }, [config.enabled, conversationId, ctx.sharedWithMe, streaming, ctx.apiUrl, ctx.authHeaders, ctx.onAuthError])

    useEffect(() => {
        if (!conversationId) setFiles([])
    }, [conversationId])

    if (!config.enabled || !ctx.slots.sidebar || files.length === 0 || ctx.sharedWithMe) return null
    return createPortal(
        <section aria-label="Generated files" className="agui-generated-files flex flex-col gap-2 p-3">
            <h3 className="text-xs font-semibold uppercase tracking-wide text-ink-faint">Generated files</h3>
            {files
                .slice()
                .reverse()
                .map((file) => (
                    <GeneratedFileCard
                        key={file.fileId}
                        file={file}
                        access={{ baseUrl: ctx.apiUrl, headers: ctx.authHeaders }}
                        showPages={false}
                    />
                ))}
        </section>,
        ctx.slots.sidebar
    )
}

const plugin: ChatPlugin = {
    name: 'files',
    renderers: { custom: { [GENERATED_EVENT]: GeneratedFileBlock } },
    Ui: FilesUi,
}
export default plugin

export { GeneratedFileCard, PageImage, resolveUrl, type AssetAccess, type GeneratedFileCardProps } from './GeneratedFileCard'
export {
    GENERATED_EVENT,
    formatSize,
    listGeneratedFiles,
    parseGeneratedFile,
    type FilesApiConfig,
    type GeneratedFile,
} from './api'
