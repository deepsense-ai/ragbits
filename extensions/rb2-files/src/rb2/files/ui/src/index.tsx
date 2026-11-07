/**
 * The files extension's frontend plugin, two halves:
 *
 * - **render-only** — a `custom['files.generated']` renderer gives the event a face in the timeline
 *   (the lowest-coupling path: no fold change, the event survives replay as a custom item);
 * - **shell** — a *Files* conversation action in the header, counting what the open conversation
 *   produced (fetched from `GET /api/files` when a conversation is opened) and opening the list
 *   as a shell panel. The files are this conversation's, which is why the way in is a
 *   conversation action and not a workspace entry (ADR 0142). Owner-only on the server, so a conversation
 *   shared *with* the caller lists nothing and the action hides.
 *
 * Lives with the extension that owns the routes; `ragbits-ui build` compiles it into the bundle and
 * the server enables it by listing `files` in `ui.plugins`.
 */
import { useEffect, useMemo, useState } from 'react'
import type { CustomItem } from '@ragbits/agui'
import { useAssetBaseUrl, useAssetHeaders, useChatSelector } from '@ragbits/agui-react'
import { HeaderAction, HeaderActionPortal, ShellSurface, type ChatPlugin, type ChatPluginUiContext } from '@ragbits/chat'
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

/** `features.files`: on, and whether the conversation's Files action is offered (ADR 0248). */
export function parseConfig(featureConfig: unknown): { enabled: boolean; conversationAction: boolean } {
    const raw = (featureConfig ?? {}) as { enabled?: unknown; conversation_action?: unknown }
    return { enabled: raw.enabled === true, conversationAction: raw.conversation_action !== false }
}

function FilesUi({ ctx }: { ctx: ChatPluginUiContext }) {
    const config = useMemo(() => parseConfig(ctx.featureConfig), [ctx.featureConfig])
    // Without the action there is nothing to list the files in: the timeline card stays.
    return config.conversationAction ? <FilesAction ctx={ctx} config={config} /> : null
}

/** The header's Files action and its panel: every file this conversation produced. */
function FilesAction({ ctx, config }: { ctx: ChatPluginUiContext; config: { enabled: boolean } }) {
    const conversationId = useChatSelector(ctx.store, (state) => state.conversation.threadId)
    const [files, setFiles] = useState<GeneratedFile[]>([])
    const [open, setOpen] = useState(false)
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

    // A different conversation is a different list: drop the old one (rather than showing it
    // under the new conversation until the fetch lands) and close the panel.
    useEffect(() => {
        setFiles([])
        setOpen(false)
    }, [conversationId])

    const offered = config.enabled && files.length > 0 && !ctx.sharedWithMe
    // The panel closes with the last file (a purge after a turn); `open` follows so it does not
    // spring back the next time a file appears.
    useEffect(() => {
        if (!offered) setOpen(false)
    }, [offered])
    return (
        <>
            {offered && (
                <HeaderActionPortal ctx={ctx}>
                    <HeaderAction
                        icon="download"
                        label="Files"
                        badge={files.length}
                        testId="files-header-action"
                        onPress={() => setOpen(true)}
                    />
                </HeaderActionPortal>
            )}
            <ShellSurface
                shell={ctx.shell}
                kind="panel"
                id="files.panel"
                open={offered && open}
                onClose={() => setOpen(false)}
                title="Generated files"
                subtitle="What this conversation produced, newest first."
                testId="files-panel"
            >
                <section aria-label="Generated files" className="agui-generated-files flex flex-col gap-2">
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
                </section>
            </ShellSurface>
        </>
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
