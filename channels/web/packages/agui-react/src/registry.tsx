/**
 * The renderer registry — how an application extends (or overrides) what the
 * timeline renders, without forking the components.
 *
 * Two extension points, mirroring the two halves of the pipeline:
 *
 *   - `blocks`: one component per timeline item `kind`. Overrides the built-in
 *     block for that kind (pass `user`, `text`, `tool`, … to reskin built-ins),
 *     or renders the `custom` items an EventPlugin produced.
 *   - `custom`: one component per CUSTOM event `name`. Covers both `custom`
 *     items from plugins and unknown CUSTOM events that fell back to plain
 *     `event` items — so rendering a new `myapp.*` event needs no reducer
 *     plugin at all unless it also has to touch conversation state.
 *
 * Resolution order in ConversationView: `blocks[kind]` → (`custom[name]` for
 * custom/CUSTOM-event items) → built-in block → visible JSON fallback.
 *
 *   <AguiProvider renderers={{ custom: { 'myapp.chart': ChartBlock } }}>
 *       <ConversationView items={items} />
 *   </AguiProvider>
 */
import { createContext, useContext, type ComponentType, type ReactNode } from 'react'
import type {
    CustomItem,
    DependentConversation,
    DocumentSourceItem,
    QuestionnaireAnswer,
    TimelineItem,
} from '@ragbits/agui'
import type { DependentsCopy } from './components/dependentsCopy'

/**
 * Answer a confirmation card. `editedArgs` approves the call with those arguments instead of the
 * ones it proposed (the AG-UI `editedArgs` payload); the server decides whether it accepts them.
 */
/**
 * Answers a confirmation card. A questionnaire card passes `answer` (its answers, the resume payload
 * verbatim) with `confirmed: false`; the card is then `answered`, not declined.
 */
export type RespondToConfirmation = (
    confirmationId: string,
    confirmed: boolean,
    editedArgs?: Record<string, unknown>,
    answer?: QuestionnaireAnswer
) => void

export interface BlockProps<Item extends TimelineItem = TimelineItem> {
    item: Item
    /** Present when the host wires confirmations; forwarded to every block. */
    onRespondToConfirmation?: RespondToConfirmation
}

/* eslint-disable @typescript-eslint/no-explicit-any -- heterogeneous registry */
export interface AguiRenderers {
    /** Per-kind overrides/additions, keyed by `TimelineItem['kind']`. */
    blocks?: Partial<Record<TimelineItem['kind'], ComponentType<BlockProps<any>>>>
    /** Per-name renderers for CUSTOM events / `custom` items. */
    custom?: Record<string, ComponentType<{ item: CustomItem }>>
    /**
     * How a conversation's title reads wherever it is listed: the sidebar rows and the share
     * dialog. An app whose stored titles carry markup of its own (e.g. redaction markers) renders
     * them here; without one the title is plain text.
     */
    conversationTitle?: ConversationTitleRenderer
    /**
     * The words of the sidebar's "also delete the related conversations?" question, for an app that
     * says more than the default (who a report excerpt is shared with, say). Called with the
     * dependents of the conversation being deleted, never with none.
     */
    describeDependents?: (dependents: readonly DependentConversation[]) => DependentsCopy
    /** The words of the copy button on a code block in an answer, for an app that words them
     *  itself (its own language, say). Each one left out keeps the default. */
    codeCopyLabels?: CodeCopyLabels
}

/** The copy button's accessible name and tooltip, before and just after a copy. */
export interface CodeCopyLabels {
    /** Default `Copy code`. */
    copy?: string
    /** Default `Copied`. */
    copied?: string
}

/** Renders one conversation title, inline: it sits in a single truncated line. */
export type ConversationTitleRenderer = ComponentType<{ title: string }>

const AguiRenderersContext = createContext<AguiRenderers>({})

/**
 * Origin that server-relative asset URLs (artifact downloads, uploaded-file previews on
 * `/blobs/{id}`) resolve against — the AG-UI server, not the frontend origin. Undefined when the
 * host renders same-origin or with self-contained `data:` URIs (fixtures, the event browser).
 */
const AssetBaseUrlContext = createContext<string | undefined>(undefined)

/**
 * Auth headers to send when fetching server-hosted assets (`/blobs/{id}` artifact downloads and
 * agent-produced images). In embedded mode the widget authenticates with `Authorization: Bearer …`,
 * which a plain `<a href>`/`<img src>` navigation cannot carry — so blocks fetch the bytes with
 * these headers and render from an object URL. Undefined when the host relies on a session cookie.
 */
const AssetHeadersContext = createContext<Record<string, string> | undefined>(undefined)
const DocumentSourceContext = createContext<((source: DocumentSourceItem) => void) | undefined>(undefined)
const SubagentContext = createContext<((runId: string) => void) | undefined>(undefined)

export interface AguiProviderProps {
    renderers?: AguiRenderers
    /** Open a cited document in the host's viewer. Omit to show sources as plain labels. */
    onOpenDocumentSource?: (source: DocumentSourceItem) => void
    /**
     * Open a sub-agent run (by its `runId`) in the host's own view — the chat's panel. Omit and a
     * sub-agent card opens its run in place, below the card (a read-only render, the console).
     */
    onOpenSubagent?: (runId: string) => void
    /** Origin for server-relative asset URLs (see `AssetBaseUrlContext`). */
    assetBaseUrl?: string
    /** Auth headers for server asset fetches (see `AssetHeadersContext`). */
    assetHeaders?: Record<string, string>
    children: ReactNode
}

/** Provides renderer overrides to every ConversationView/EventCard below it. */
export function AguiProvider({
    renderers, onOpenDocumentSource, onOpenSubagent, assetBaseUrl, assetHeaders, children,
}: AguiProviderProps) {
    return (
        <AssetBaseUrlContext.Provider value={assetBaseUrl}>
            <AssetHeadersContext.Provider value={assetHeaders}>
                <AguiRenderersContext.Provider value={renderers ?? {}}>
                    <DocumentSourceContext.Provider value={onOpenDocumentSource}>
                        <SubagentContext.Provider value={onOpenSubagent}>
                            {children}
                        </SubagentContext.Provider>
                    </DocumentSourceContext.Provider>
                </AguiRenderersContext.Provider>
            </AssetHeadersContext.Provider>
        </AssetBaseUrlContext.Provider>
    )
}

export function useOpenDocumentSource(): ((source: DocumentSourceItem) => void) | undefined {
    return useContext(DocumentSourceContext)
}

/** The host's way to open a sub-agent run, if it has one (see `onOpenSubagent`). */
export function useOpenSubagent(): ((runId: string) => void) | undefined {
    return useContext(SubagentContext)
}

export function useAguiRenderers(): AguiRenderers {
    return useContext(AguiRenderersContext)
}

export function useAssetBaseUrl(): string | undefined {
    return useContext(AssetBaseUrlContext)
}

export function useAssetHeaders(): Record<string, string> | undefined {
    return useContext(AssetHeadersContext)
}

/** Resolve a possibly server-relative asset URL against the provider's asset base. */
export function resolveAssetUrl(url: string, baseUrl: string | undefined): string {
    if (!baseUrl || /^(https?:|data:|blob:)/.test(url)) return url
    return `${baseUrl.replace(/\/$/, '')}/${url.replace(/^\//, '')}`
}

/** The registered renderer for a CUSTOM name, if any. */
export function useCustomRenderer(
    name: string | undefined
): ComponentType<{ item: CustomItem }> | undefined {
    const { custom } = useAguiRenderers()
    return name !== undefined ? custom?.[name] : undefined
}
