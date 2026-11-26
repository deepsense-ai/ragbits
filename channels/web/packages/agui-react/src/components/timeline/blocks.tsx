/**
 * Timeline blocks: one pure component per TimelineItem kind. Props in,
 * markup out — the only local state is ephemeral open/closed UI state.
 *
 * Styling contract: components emit semantic `agui-*` class names only; all
 * visuals live in styles/base.css (tokens + rules) and are overridable by
 * themes (styles/themes/*.css) or the host app's own CSS.
 */
import { useEffect, useId, useRef, useState, type ReactNode } from 'react'
import type {
    ActivityItem,
    AnnotationsItem,
    ArtifactItem,
    CompactionItem,
    ConfirmationDecision,
    ConfirmationItem,
    ContextUsage,
    CustomItem,
    ErrorItem,
    EscalationItem,
    ImageItem,
    ModelUsage,
    PlanTask,
    PlanItem,
    Questionnaire,
    QuestionnaireAnswer,
    QuestionnaireQuestion,
    ReasoningItem,
    ReferenceItem,
    StepItem,
    SubagentRow,
    SubagentsItem,
    TextItem,
    ToolItem,
    UserItem,
} from '@ragbits/agui'
import {
    resolveAssetUrl,
    useAssetBaseUrl,
    useAssetHeaders,
    type RespondToConfirmation,
} from '../../registry'
import { hostnameLabel, safeHref } from '../../url'
import { useSmoothText } from '../../useSmoothText'
import { Icon, type IconName } from '../Icon'
import { JsonView, tryFormatJson } from '../JsonView'
import { Markdown, plainText } from '../Markdown'
import { toolStatus, type ToolStatus } from './runs'

export function StreamingCaret() {
    return <span aria-hidden className="agui-caret" />
}

/** Small-caps mono label above a block ("reasoning", "reference", …). */
function Eyebrow({ text, category }: { text: string; category: string }) {
    return (
        <span className="agui-eyebrow" data-category={category}>
            {text}
        </span>
    )
}

// ---------------------------------------------------------------------------

/** A message that opens with a slash command (`/plan …`, a skill): the command, and the rest. The
 *  composer only offers commands at the start of a message, so only a leading token counts. */
const LEADING_SLASH_COMMAND = /^(\/[A-Za-z][\w:-]*)(?=\s|$)/

export function leadingSlashCommand(text: string): { command: string; rest: string } | null {
    const match = LEADING_SLASH_COMMAND.exec(text)
    return match ? { command: match[1], rest: text.slice(match[1].length) } : null
}

/** A slash command as the user typed it, set apart from the words around it. */
export function SlashCommandChip({ command }: { command: string }) {
    return <span className="agui-user-command">{command}</span>
}

/** A user message's words, with a leading slash command shown as a chip. */
export function UserText({ text }: { text: string }) {
    const parts = leadingSlashCommand(text)
    if (!parts) return <>{text}</>
    return (
        <>
            <SlashCommandChip command={parts.command} />
            {parts.rest}
        </>
    )
}

/** `children`, when given, is how the text reads — a host renderer's markup over `item.text`
 *  (an application may show its redaction placeholders as chips); the bubble around it stays this one. */
export function UserBlock({ item, children }: { item: UserItem; children?: ReactNode }) {
    return (
        <div className="agui-user">
            {/* Only present when someone other than the owner wrote the turn — a conversation
                shared with write access has more than one possible author (ADR 0017). Without
                it a write-shared transcript reads as if every message were the reader's own. */}
            {item.authorName && (
                <Eyebrow text={item.authorName} category="author" />
            )}
            {item.text && (
                <p className="agui-user-text">
                    <span aria-hidden className="agui-user-marker">
                        ❯
                    </span>
                    {children ?? <UserText text={item.text} />}
                </p>
            )}
            {item.attachments && item.attachments.length > 0 && (
                <ul className="agui-attachments">
                    {item.attachments.map((att, index) => (
                        <li
                            key={`${att.name}-${index}`}
                            className="agui-attachment"
                            title={att.mimeType}
                        >
                            <span aria-hidden className="agui-attachment-icon">
                                📎
                            </span>
                            {att.name}
                        </li>
                    ))}
                </ul>
            )}
        </div>
    )
}

export function TextBlock({ item }: { item: TextItem }) {
    // Reveal the streamed text token-by-token (smooth like ChatGPT) regardless of how coarsely the
    // SDK/store delivered it; a finished/replayed message renders in full at once.
    const shown = useSmoothText(item.text, item.streaming)
    return (
        <div className="agui-text">
            <Markdown text={shown} />
            {item.streaming && <StreamingCaret />}
        </div>
    )
}

export function ReasoningBlock({ item }: { item: ReasoningItem }) {
    // Open while streaming, folds shut when the reasoning ends; the reader
    // can always reopen it.
    const [open, setOpen] = useState(item.streaming)
    useEffect(() => {
        setOpen(item.streaming)
    }, [item.streaming])
    // Same token-by-token reveal as the main answer, so streamed reasoning doesn't jump in chunks.
    const shown = useSmoothText(item.text, item.streaming)
    // The folded line has no room for formatting, so it shows the words without the markers.
    // Only a folded block needs it; an open one would re-lex the summary on every delta.
    const preview = open ? '' : plainText(item.text)

    return (
        <div className="agui-reasoning">
            <button
                type="button"
                onClick={() => setOpen((value) => !value)}
                aria-expanded={open}
                className="agui-reasoning-toggle"
            >
                <Eyebrow text="reasoning" category="reasoning" />
                <span aria-hidden className="agui-reasoning-chevron">
                    <Icon name="chevron-right" />
                </span>
            </button>
            {open ? (
                <div className="agui-reasoning-body">
                    <Markdown text={shown} />
                    {item.streaming && <StreamingCaret />}
                </div>
            ) : (
                <p className="agui-reasoning-preview">
                    {preview.slice(0, 90)}
                    {preview.length > 90 ? '…' : ''}
                </p>
            )}
        </div>
    )
}

const TOOL_PHASE_LABEL: Record<ToolItem['phase'], string> = {
    'streaming-args': 'assembling arguments',
    executing: 'running',
    complete: 'done',
}

/** The arguments and result of one call, as its expanded row shows them. */
function ToolCallDetail({ item }: { item: ToolItem }) {
    return (
        <div className="agui-tool-detail">
            {item.args !== '' && (
                <pre className="agui-json">{tryFormatJson(item.args)}</pre>
            )}
            {item.result !== null && item.result !== '' && (
                <p className="agui-tool-result">{item.result}</p>
            )}
            {item.args === '' && (item.result === null || item.result === '') && (
                <p className="agui-tool-empty">No arguments or result yet.</p>
            )}
        </div>
    )
}

/** One tool call on its own, for a host's `blocks.tool` renderer; the timeline groups calls
 *  (`ToolGroupBlock`). */
export function ToolCallBlock({ item }: { item: ToolItem }) {
    const running = item.phase !== 'complete'
    return (
        <details className="agui-tool" data-live={running || undefined}>
            <summary className="agui-tool-summary">
                <span aria-hidden className="agui-tool-chevron">
                    <Icon name="chevron-right" />
                </span>
                {item.label ? (
                    <span className="agui-tool-label">{item.label}</span>
                ) : (
                    <code className="agui-tool-name">{item.name}</code>
                )}
                <span className="agui-tool-phase" data-failed={item.failed || undefined}>
                    {item.failed ? 'failed' : TOOL_PHASE_LABEL[item.phase]}
                </span>
            </summary>
            <ToolCallDetail item={item} />
        </details>
    )
}

/** How many calls of a group show before "Show earlier". */
const VISIBLE_TOOL_CALLS = 3

const TOOL_STATUS_GLYPH: Record<ToolStatus, IconName> = {
    running: 'circle-running',
    done: 'circle-done',
    failed: 'circle-failed',
    awaiting: 'circle-pending',
    declined: 'circle-failed',
    skipped: 'circle-pending',
}

const TOOL_STATUS_NOTE: Partial<Record<ToolStatus, string>> = {
    failed: 'failed',
    awaiting: 'waiting for approval',
    declined: 'declined',
    skipped: 'skipped',
}

/** "Google Drive", "Google Drive and Gmail", "Google Drive, Gmail and 2 more". */
function toolGroupTitle(tools: readonly ToolItem[]): string {
    const labels = [...new Set(tools.map((tool) => tool.label || tool.name))]
    if (labels.length <= 2) return labels.join(' and ')
    return `${labels[0]}, ${labels[1]} and ${labels.length - 2} more`
}

function ToolCallRow({
    item,
    status,
    nested,
}: {
    item: ToolItem
    status: ToolStatus
    /** The calls that run under this one, shown indented below its row. */
    nested?: ReactNode
}) {
    const note = TOOL_STATUS_NOTE[status]
    const [open, setOpen] = useState(false)
    const head = (
        <>
            <span aria-hidden className="agui-tools-call-glyph" data-status={status}>
                <Icon name={TOOL_STATUS_GLYPH[status]} />
            </span>
            {item.label ? (
                <span className="agui-tools-call-label">{item.label}</span>
            ) : (
                <code className="agui-tool-name">{item.name}</code>
            )}
            {item.detail && (
                <span className="agui-tools-call-detail" title={item.detail}>
                    {item.detail}
                </span>
            )}
            {note && <span className="agui-tools-call-note">{note}</span>}
        </>
    )
    // A call with nothing to show beyond its row (an app that sends neither its arguments nor
    // its result) is not a disclosure: opening it would only say there is nothing there.
    const hasDetail = item.args !== '' || (item.result !== null && item.result !== '')
    return (
        <li className="agui-tools-call" data-status={status}>
            {hasDetail ? (
                <details
                    className="agui-tools-call-disclosure"
                    onToggle={(event) => setOpen(event.currentTarget.open)}
                >
                    <summary className="agui-tools-call-head">{head}</summary>
                    {open && <ToolCallDetail item={item} />}
                </details>
            ) : (
                <div className="agui-tools-call-head" tabIndex={-1}>
                    {head}
                </div>
            )}
            {nested}
        </li>
    )
}

/** A call of a tool group, with the calls that run under it. */
interface CallNode {
    tool: ToolItem
    status: ToolStatus
    children: CallNode[]
}

/** The group's calls as a tree, in order. A call nests under its parent only when the parent
 *  started before it, as a parent always does: a link to a later call, a missing one or a cycle
 *  leaves the call at the top. */
function callTree(tools: readonly ToolItem[], statuses: readonly ToolStatus[]): CallNode[] {
    const top: CallNode[] = []
    const started = new Map<string, CallNode>()
    tools.forEach((tool, index) => {
        const node: CallNode = { tool, status: statuses[index], children: [] }
        const parent = tool.parentToolCallId ? started.get(tool.parentToolCallId) : undefined
        ;(parent ? parent.children : top).push(node)
        started.set(tool.toolCallId, node)
    })
    return top
}

/** Calls at one depth: the latest ones, the rest behind "Show earlier", each with its own nested
 *  calls indented under it. */
function CallList({ nodes, nested = false }: { nodes: readonly CallNode[]; nested?: boolean }) {
    const [showAll, setShowAll] = useState(false)
    const [revealed, setRevealed] = useState(0)
    const listRef = useRef<HTMLOListElement>(null)
    const hidden = showAll ? 0 : Math.max(0, nodes.length - VISIBLE_TOOL_CALLS)
    // "Show earlier" removes itself: hand focus to the first call it revealed.
    useEffect(() => {
        if (revealed === 0) return
        listRef.current
            ?.querySelector<HTMLElement>('.agui-tools-call-head')
            ?.focus()
    }, [revealed])
    const calls = (
        <>
            {hidden > 0 && (
                <button
                    type="button"
                    className="agui-tools-more"
                    onClick={() => {
                        setShowAll(true)
                        setRevealed(hidden)
                    }}
                >
                    Show {hidden} earlier
                </button>
            )}
            <ol ref={listRef} className="agui-tools-list">
                {nodes.slice(hidden).map((node) => (
                    <ToolCallRow
                        key={node.tool.key}
                        item={node.tool}
                        status={node.status}
                        nested={node.children.length > 0 && <CallList nodes={node.children} nested />}
                    />
                ))}
            </ol>
        </>
    )
    return nested ? <div className="agui-tools-nested">{calls}</div> : calls
}

/**
 * Consecutive tool calls as one node: a header that names and counts them, and the latest
 * calls under it, the rest behind "Show earlier". A call that runs under another call of the
 * group shows indented under it; the header counts it apart. Open while a call runs or waits on
 * the user, closed once they are all settled, until the user toggles it.
 */
export function ToolGroupBlock({
    tools,
    confirmations = {},
}: {
    tools: readonly ToolItem[]
    confirmations?: Readonly<Record<string, ConfirmationDecision>>
}) {
    const statuses = tools.map((tool) => toolStatus(tool, confirmations[tool.toolCallId]))
    const top = callTree(tools, statuses)
    const nestedCalls = tools.length - top.length
    const count = (wanted: ToolStatus) => statuses.filter((status) => status === wanted).length
    const running = count('running')
    const failed = count('failed')
    const awaiting = count('awaiting')
    const [toggled, setToggled] = useState<boolean | null>(null)
    const listId = useId()
    const open = toggled ?? (running > 0 || awaiting > 0)
    const title = toolGroupTitle(top.map((node) => node.tool))
    const facts: Array<[tone: string, fact: string]> = [
        ['count', `${top.length} call${top.length === 1 ? '' : 's'}`],
    ]
    if (nestedCalls > 0) facts.push(['nested', `${nestedCalls} nested`])
    if (running > 0) facts.push(['running', `${running} running`])
    if (awaiting > 0) facts.push(['awaiting', `${awaiting} waiting for approval`])
    if (failed > 0) facts.push(['failed', `${failed} failed`])
    return (
        <div className="agui-tools" data-live={running > 0 || undefined}>
            <button
                type="button"
                className="agui-tools-head"
                aria-expanded={open}
                aria-controls={listId}
                aria-label={[title, ...facts.map(([, fact]) => fact)].join(', ')}
                onClick={() => setToggled(!open)}
            >
                <span className="agui-tools-title">{title}</span>
                <span className="agui-tools-facts">
                    {facts.map(([tone, fact], index) => (
                        <span key={tone} className="agui-tools-fact" data-tone={tone}>
                            {index > 0 && ' · '}
                            {fact}
                        </span>
                    ))}
                </span>
                <span aria-hidden className="agui-tools-chevron" data-open={open || undefined}>
                    <Icon name="chevron-right" />
                </span>
            </button>
            <div id={listId} className="agui-tools-body" hidden={!open}>
                <CallList nodes={top} />
            </div>
        </div>
    )
}

/**
 * The DOM event a host dispatches (bubbling, cancelable) on a row it is about to scroll to. A
 * closed trail around the row opens at once, without its animation, and cancels the event, so the
 * host knows to wait a frame for the row to be laid out before scrolling.
 */
export const REVEAL_EVENT = 'agui-reveal'

/**
 * A run's earlier work, folded: a header that counts it and the steps under it, closed until the
 * reader opens it. The steps stay rendered while closed (inert), so a host can still find a row in
 * them, and so opening animates their height rather than mounting them.
 */
export function TrailBlock({
    facts,
    children,
}: {
    /** Tone and words of each fact the header shows, e.g. `['count', '2 thoughts']`. */
    facts: ReadonlyArray<readonly [tone: string, fact: string]>
    children: ReactNode
}) {
    const [open, setOpen] = useState(false)
    // Opened for a host's reveal: no animation, so the row is where it will stay when scrolled to.
    const [instant, setInstant] = useState(false)
    const root = useRef<HTMLDivElement>(null)
    const bodyId = useId()
    const title = 'Earlier steps'
    useEffect(() => {
        const element = root.current
        if (!element) return
        const reveal = (event: Event) => {
            if (open) return
            event.preventDefault()
            setInstant(true)
            setOpen(true)
        }
        element.addEventListener(REVEAL_EVENT, reveal)
        return () => element.removeEventListener(REVEAL_EVENT, reveal)
    }, [open])
    return (
        <div ref={root} className="agui-trail">
            <button
                type="button"
                className="agui-trail-head"
                aria-expanded={open}
                aria-controls={bodyId}
                aria-label={[title, ...facts.map(([, fact]) => fact)].join(', ')}
                onClick={() => {
                    setInstant(false)
                    setOpen(!open)
                }}
            >
                <span className="agui-trail-title">{title}</span>
                <span className="agui-trail-facts">
                    {facts.map(([tone, fact], index) => (
                        <span key={tone} className="agui-trail-fact" data-tone={tone}>
                            {index > 0 && ' · '}
                            {fact}
                        </span>
                    ))}
                </span>
                <span aria-hidden className="agui-trail-chevron" data-open={open || undefined}>
                    <Icon name="chevron-right" />
                </span>
            </button>
            <div
                id={bodyId}
                className="agui-trail-body"
                data-open={open || undefined}
                data-instant={instant || undefined}
                inert={!open}
            >
                <div className="agui-trail-inner">{children}</div>
            </div>
        </div>
    )
}

/** The mark against a plan task or a subagent row. Keyed by the same status vocabulary both use. */
const TASK_GLYPH: Record<string, IconName> = {
    completed: 'circle-done',
    in_progress: 'circle-running',
    failed: 'circle-failed',
    pending: 'circle-pending',
}

export function PlanBlock({ item }: { item: PlanItem }) {
    const ordered = [...item.tasks].sort(
        (a, b) => (a.order ?? 0) - (b.order ?? 0)
    )
    return (
        <div className="agui-plan">
            <Eyebrow text="plan" category="state" />
            <ol className="agui-plan-list">
                {ordered.map((task: PlanTask, index) => {
                    const status = task.status ?? 'pending'
                    return (
                        <li
                            key={task.id ?? index}
                            className="agui-plan-task"
                            data-status={status}
                        >
                            <span
                                aria-hidden
                                className="agui-plan-glyph"
                                data-status={status}
                            >
                                <Icon
                                    name={TASK_GLYPH[status] ?? TASK_GLYPH.pending}
                                />
                            </span>
                            <span className="agui-plan-desc">
                                {task.description ?? task.id}
                            </span>
                        </li>
                    )
                })}
            </ol>
        </div>
    )
}

function hasFindings(detail: SubagentRow['detail']): boolean {
    if (!detail) return false
    return (
        (detail.praise?.length ?? 0) +
            (detail.complaints?.length ?? 0) +
            (detail.sources?.length ?? 0) >
        0
    )
}

function FindingGroup({
    label,
    items,
    asLink,
}: {
    label: string
    items?: string[]
    asLink?: boolean
}) {
    if (!items || items.length === 0) return null
    return (
        <div className="agui-subagent-group" data-group={label}>
            <span className="agui-subagent-group-label">{label}</span>
            <ul className="agui-subagent-group-list">
                {items.map((text, index) => {
                    // Source URLs are agent-controlled: only render a link for a safe scheme, and
                    // show the hostname (not the full URL) so a spoofed domain is easier to spot.
                    const href = asLink ? safeHref(text) : null
                    return (
                        <li key={index}>
                            {href ? (
                                <a
                                    href={href}
                                    target="_blank"
                                    rel="noreferrer"
                                    className="agui-subagent-source"
                                >
                                    {hostnameLabel(text)}
                                </a>
                            ) : (
                                text
                            )}
                        </li>
                    )
                })}
            </ul>
        </div>
    )
}

function SubagentRowView({ row }: { row: SubagentRow }) {
    const status = row.status ?? 'pending'
    const head = (
        <>
            <span
                aria-hidden
                className="agui-subagent-glyph"
                data-status={status}
            >
                <Icon name={TASK_GLYPH[status] ?? TASK_GLYPH.pending} />
            </span>
            <span className="agui-subagent-label">{row.label ?? row.id}</span>
            {row.summary && (
                <span className="agui-subagent-summary">{row.summary}</span>
            )}
        </>
    )

    // Only rows that carry findings expand; the rest are plain status lines.
    if (!hasFindings(row.detail)) {
        return (
            <li className="agui-subagent" data-status={status}>
                <span className="agui-subagent-head">{head}</span>
            </li>
        )
    }
    return (
        <li className="agui-subagent" data-status={status}>
            <details className="agui-subagent-disclosure">
                <summary className="agui-subagent-head">
                    <span aria-hidden className="agui-subagent-chevron">
                        <Icon name="chevron-right" />
                    </span>
                    {head}
                </summary>
                <div className="agui-subagent-findings">
                    <FindingGroup label="pros" items={row.detail?.praise} />
                    <FindingGroup label="cons" items={row.detail?.complaints} />
                    <FindingGroup label="sources" items={row.detail?.sources} asLink />
                </div>
            </details>
        </li>
    )
}

export function SubagentsBlock({ item }: { item: SubagentsItem }) {
    const totalSources = item.rows.reduce(
        (sum, row) => sum + (row.detail?.sources?.length ?? 0),
        0
    )
    const label =
        totalSources > 0
            ? `research · ${totalSources} source${totalSources === 1 ? '' : 's'}`
            : 'research'
    return (
        <div className="agui-subagents agui-card">
            <Eyebrow text={label} category="state" />
            <ol className="agui-subagent-list">
                {item.rows.map((row, index) => (
                    <SubagentRowView key={row.id ?? index} row={row} />
                ))}
            </ol>
        </div>
    )
}

export function StepBlock({ item }: { item: StepItem }) {
    return (
        <p className="agui-step">
            step <span className="agui-step-name">{item.stepName}</span> —{' '}
            {item.status}
        </p>
    )
}

/** URL schemes that are already fetchable as-is — never routed through an authenticated fetch. */
const ASSET_ABSOLUTE = /^(https?:|data:|blob:)/

/**
 * Fetch a server-hosted asset with the provider's auth headers and return an object URL for its
 * bytes. Needed in embedded/bearer mode, where a plain `<a href>`/`<img src>` navigation cannot
 * carry `Authorization` (see AssetHeadersContext). `credentials: 'include'` keeps the cookie path
 * working too. Callers revoke the returned URL.
 */
async function fetchAssetObjectUrl(
    url: string,
    headers: Record<string, string>
): Promise<string> {
    const res = await fetch(url, { headers, credentials: 'include' })
    if (!res.ok) throw new Error(`asset fetch failed: ${res.status}`)
    return URL.createObjectURL(await res.blob())
}

interface ResolvedAsset {
    /** The `src` to render, or `undefined` while an authenticated fetch is still in flight. */
    src: string | undefined
    /** True once an authenticated fetch has failed — distinct from "still loading". */
    failed: boolean
}

/**
 * The `src` a block should use for a server asset. When the host configured auth headers and the URL
 * is server-relative (a `/blobs/{id}` reference), fetch the bytes with those headers and hand back an
 * object URL; otherwise the resolved URL is fetchable directly (cookie mode, `data:`, absolute).
 * `failed` distinguishes a failed authenticated fetch (expired token, 404 after erasure) from one
 * still in flight, so a caller can show a broken-asset placeholder instead of rendering nothing.
 */
function useResolvedAssetSrc(url: string): ResolvedAsset {
    const baseUrl = useAssetBaseUrl()
    const headers = useAssetHeaders()
    const resolved = resolveAssetUrl(url, baseUrl)
    const authFetch = headers !== undefined && !ASSET_ABSOLUTE.test(url)
    const [objectUrl, setObjectUrl] = useState<string | undefined>(undefined)
    const [failed, setFailed] = useState(false)
    useEffect(() => {
        if (!authFetch) return
        let created: string | undefined
        let cancelled = false
        setFailed(false)
        void fetchAssetObjectUrl(resolved, headers).then(
            (u) => {
                if (cancelled) {
                    URL.revokeObjectURL(u)
                    return
                }
                created = u
                setObjectUrl(u)
            },
            () => {
                if (!cancelled) setFailed(true)
            }
        )
        return () => {
            cancelled = true
            if (created) URL.revokeObjectURL(created)
        }
    }, [authFetch, resolved, headers])
    if (!authFetch) return { src: resolved, failed: false }
    return { src: objectUrl, failed }
}

export function ImageBlock({ item }: { item: ImageItem }) {
    const { src, failed } = useResolvedAssetSrc(item.url)
    if (failed) {
        // The fetch failed (expired token, erased blob) — show a placeholder rather than vanishing,
        // so "image failed to load" is distinguishable from "no image", like ArtifactBlock's error.
        return (
            <span
                role="img"
                aria-label="Image failed to load"
                className="agui-image-error"
            >
                ⚠ image unavailable
            </span>
        )
    }
    if (!src) return null // authenticated fetch still in flight
    return <img src={src} alt="Image sent by the agent" className="agui-image" />
}

export function ArtifactBlock({ item }: { item: ArtifactItem }) {
    const baseUrl = useAssetBaseUrl()
    const headers = useAssetHeaders()
    const resolved = resolveAssetUrl(item.url, baseUrl)
    const authFetch = headers !== undefined && !ASSET_ABSOLUTE.test(item.url)
    const [failed, setFailed] = useState(false)

    // In cookie/data/absolute mode the plain `<a download href>` navigation handles the download;
    // only in bearer mode do we intercept to fetch the bytes with the auth header and download the
    // resulting object URL (a plain navigation can't send `Authorization`).
    async function download(): Promise<void> {
        if (!headers) return
        setFailed(false)
        try {
            const objectUrl = await fetchAssetObjectUrl(resolved, headers)
            const link = document.createElement('a')
            link.href = objectUrl
            link.download = item.name
            document.body.appendChild(link)
            link.click()
            link.remove()
            URL.revokeObjectURL(objectUrl)
        } catch {
            setFailed(true)
        }
    }

    return (
        <a
            // A `ragbits.artifact` url can be agent-emitted (function adapters may yield raw events);
            // guard the navigation href against a `javascript:`/`data:` scheme. The authFetch download
            // path below is unaffected — fetch never executes a `javascript:` URL.
            href={safeHref(resolved) ?? undefined}
            download={item.name}
            target="_blank"
            rel="noreferrer"
            onClick={
                authFetch
                    ? (e) => {
                          e.preventDefault()
                          void download()
                      }
                    : undefined
            }
            className="agui-artifact agui-card"
        >
            <Eyebrow text="artifact" category="custom" />
            <span aria-hidden className="agui-artifact-icon">
                ⬇
            </span>
            <span className="agui-artifact-name">{item.name}</span>
            <span className="agui-artifact-type">{item.mimeType}</span>
            {failed && (
                <span className="agui-artifact-error" role="alert">
                    download failed
                </span>
            )}
        </a>
    )
}

export function ReferenceBlock({ item }: { item: ReferenceItem }) {
    // `item.url` is agent-controlled (a `ragbits.reference` event): only link out for a safe scheme,
    // otherwise show the title as plain text so a `javascript:` URL can't run on click.
    const href = item.url ? safeHref(item.url) : null
    return (
        <div className="agui-reference agui-card">
            <Eyebrow text="reference" category="custom" />
            <p className="agui-reference-title">
                {href ? (
                    <a
                        href={href}
                        target="_blank"
                        rel="noreferrer"
                        className="agui-reference-link"
                    >
                        {item.title}
                    </a>
                ) : (
                    item.title
                )}
            </p>
            {item.content && (
                <p className="agui-reference-content">{item.content}</p>
            )}
        </div>
    )
}

/** Every reference of a run in one card, a link per source (`ReferenceBlock` shows one alone). */
export function SourcesBlock({ items }: { items: readonly ReferenceItem[] }) {
    return (
        <div className="agui-sources agui-card">
            <Eyebrow
                text={items.length === 1 ? 'source' : `sources · ${items.length}`}
                category="custom"
            />
            <ul className="agui-sources-list">
                {items.map((item) => {
                    const href = item.url ? safeHref(item.url) : null
                    return (
                        <li key={item.key} className="agui-sources-item">
                            {href ? (
                                <a
                                    href={href}
                                    target="_blank"
                                    rel="noreferrer"
                                    className="agui-reference-link"
                                >
                                    {item.title}
                                </a>
                            ) : (
                                <span>{item.title}</span>
                            )}
                            {item.content && (
                                <span className="agui-sources-snippet">{item.content}</span>
                            )}
                        </li>
                    )
                })}
            </ul>
        </div>
    )
}

/**
 * Write-time classification labels for the turn (`ragbits.annotations`), one row of
 * non-interactive chips per dimension. Emitted as a follow-up after the reply.
 */
export function AnnotationsBlock({ item }: { item: AnnotationsItem }) {
    const dimensions = Object.entries(item.annotations).filter(
        ([, labels]) => labels.length > 0
    )
    if (dimensions.length === 0) return null
    return (
        <div className="agui-annotations agui-card">
            <Eyebrow text="annotations" category="custom" />
            <dl className="agui-annotations-list">
                {dimensions.map(([dimension, labels]) => (
                    <div key={dimension} className="agui-annotations-row">
                        <dt className="agui-annotations-dimension">{dimension}</dt>
                        <dd className="agui-chips">
                            {labels.map((label) => (
                                <span key={label} className="agui-chip">
                                    {label}
                                </span>
                            ))}
                        </dd>
                    </div>
                ))}
            </dl>
        </div>
    )
}

export interface ConfirmationBlockProps {
    item: ConfirmationItem
    /** Omit to render read-only (e.g. in the event browser). */
    onRespond?: RespondToConfirmation
}

export function ConfirmationBlock({ item, onRespond }: ConfirmationBlockProps) {
    if (item.questionnaire) return <QuestionnaireBlock item={item} questionnaire={item.questionnaire} onRespond={onRespond} />
    return (
        <div className="agui-confirmation agui-card">
            <Eyebrow text="confirmation required" category="custom" />
            <p className="agui-confirmation-desc">
                <code className="agui-mono">{item.toolName}</code>{' '}
                <span className="agui-confirmation-text">
                    {item.description}
                </span>
            </p>
            {Object.keys(item.args).length > 0 && (
                <JsonView value={item.args} className="agui-confirmation-args" />
            )}
            {item.decision === 'pending' ? (
                <div className="agui-confirmation-actions">
                    <button
                        type="button"
                        disabled={!onRespond}
                        onClick={() => onRespond?.(item.confirmationId, true)}
                        className="agui-button"
                        data-variant="solid"
                    >
                        Run {item.toolName}
                    </button>
                    <button
                        type="button"
                        disabled={!onRespond}
                        onClick={() => onRespond?.(item.confirmationId, false)}
                        className="agui-button"
                        data-variant="bordered"
                    >
                        Don't run
                    </button>
                </div>
            ) : (
                <p
                    className="agui-confirmation-verdict"
                    data-decision={item.decision}
                >
                    {confirmationVerdict(item)}
                </p>
            )}
        </div>
    )
}

/**
 * The agent's questions, as a form: each question's options are chips (one, or several when it is
 * `multiple`), and every question also takes the user's own words. Sending needs at least one answer;
 * a question left blank goes back unanswered. Once answered, each question shows what was said.
 */
function QuestionnaireBlock({
    item,
    questionnaire,
    onRespond,
}: ConfirmationBlockProps & { questionnaire: Questionnaire }) {
    const [picked, setPicked] = useState<Record<string, string[]>>({})
    const [words, setWords] = useState<Record<string, string>>({})
    const baseId = useId()
    const pending = item.decision === 'pending'
    const toggle = (question: QuestionnaireQuestion, option: string) =>
        setPicked((current) => {
            const was = current[question.id] ?? []
            const next = was.includes(option)
                ? was.filter((value) => value !== option)
                : question.multiple
                  ? [...was, option]
                  : [option]
            return { ...current, [question.id]: next }
        })
    const answer = questionnaireAnswer(questionnaire, picked, words)
    const canSend = Object.keys(answer).length > 0
    return (
        <form
            className="agui-confirmation agui-questionnaire agui-card"
            onSubmit={(event) => {
                event.preventDefault()
                if (pending && canSend) onRespond?.(item.confirmationId, false, undefined, answer)
            }}
        >
            <Eyebrow text="questions" category="custom" />
            {questionnaire.title && <p className="agui-questionnaire-title">{questionnaire.title}</p>}
            <ol className="agui-questionnaire-list">
                {questionnaire.questions.map((question) => {
                    const id = `${baseId}-${question.id}`
                    return (
                        <li key={question.id} className="agui-questionnaire-question">
                            <p className="agui-questionnaire-text" id={`${id}-label`}>
                                {question.question}
                            </p>
                            {question.hint && <p className="agui-questionnaire-hint">{question.hint}</p>}
                            {pending ? (
                                <>
                                    {question.options.length > 0 && (
                                        <div
                                            className="agui-questionnaire-options"
                                            role="group"
                                            aria-labelledby={`${id}-label`}
                                        >
                                            {question.options.map((option) => {
                                                const selected = (picked[question.id] ?? []).includes(option)
                                                return (
                                                    <button
                                                        key={option}
                                                        type="button"
                                                        className="agui-chip agui-questionnaire-option"
                                                        aria-pressed={selected}
                                                        data-selected={selected || undefined}
                                                        disabled={!onRespond}
                                                        onClick={() => toggle(question, option)}
                                                    >
                                                        {option}
                                                    </button>
                                                )
                                            })}
                                        </div>
                                    )}
                                    <input
                                        type="text"
                                        className="agui-questionnaire-other"
                                        aria-labelledby={`${id}-label`}
                                        placeholder={
                                            question.options.length > 0 ? 'Or answer in your own words' : 'Your answer'
                                        }
                                        maxLength={2000}
                                        disabled={!onRespond}
                                        value={words[question.id] ?? ''}
                                        onChange={(event) =>
                                            setWords((current) => ({ ...current, [question.id]: event.target.value }))
                                        }
                                    />
                                </>
                            ) : (
                                <p className="agui-questionnaire-answer">
                                    {answerText(question, item.answer) ?? (
                                        <span className="agui-questionnaire-unanswered">Not answered</span>
                                    )}
                                </p>
                            )}
                        </li>
                    )
                })}
            </ol>
            {pending ? (
                <div className="agui-confirmation-actions">
                    <button
                        type="submit"
                        disabled={!onRespond || !canSend}
                        className="agui-button"
                        data-variant="solid"
                    >
                        Send answers
                    </button>
                </div>
            ) : (
                <p className="agui-confirmation-verdict" data-decision={item.decision}>
                    {questionnaireVerdict(item)}
                </p>
            )}
        </form>
    )
}

/**
 * The resume payload: `<id>` the picked option(s), `<id>_other` the user's own words — the shape the
 * server's `ask_user` tool reads and its `response_schema` advertises. Blank questions have no key.
 */
function questionnaireAnswer(
    questionnaire: Questionnaire,
    picked: Record<string, string[]>,
    words: Record<string, string>
): QuestionnaireAnswer {
    const answer: QuestionnaireAnswer = {}
    for (const question of questionnaire.questions) {
        const options = (picked[question.id] ?? []).filter((option) => question.options.includes(option))
        if (options.length > 0) answer[question.id] = question.multiple ? options : options[0]
        const text = (words[question.id] ?? '').trim()
        if (text !== '') answer[`${question.id}_other`] = text
    }
    return answer
}

/** One question's answer as a line, or `null` when it was left blank. */
function answerText(question: QuestionnaireQuestion, answer: QuestionnaireAnswer | undefined): string | null {
    if (!answer) return null
    const value = answer[question.id]
    const options = (Array.isArray(value) ? value : [value]).filter(
        (option): option is string => typeof option === 'string' && option !== ''
    )
    const other = answer[`${question.id}_other`]
    const parts = [...options, ...(typeof other === 'string' && other.trim() !== '' ? [other.trim()] : [])]
    return parts.length > 0 ? parts.join(' · ') : null
}

function questionnaireVerdict(item: ConfirmationItem): string {
    if (item.queued) return '✓ Answered — sent once you answer the other cards.'
    if (item.decision === 'skipped') return '– Skipped — you replied in the chat instead.'
    if (item.decision === 'declined') return '✕ Declined — the questions went unanswered.'
    return '✓ Answered — the agent continued with your answers.'
}

/** What became of an answered card, including one held for the run's other cards (ADR 0217). */
function confirmationVerdict(item: ConfirmationItem): string {
    if (item.queued)
        return item.decision === 'confirmed'
            ? '✓ Approved — sent once you answer the other cards.'
            : '✕ Declined — sent once you answer the other cards.'
    if (item.decision === 'answered') return '✓ Answered — the agent continued with the answer given.'
    if (item.decision === 'declined') return '✕ Declined — the tool was not run.'
    if (item.decision === 'skipped') return '– Skipped — you continued without answering, so the tool was not run.'
    return item.edited
        ? '✓ Approved with your edits — the agent continued with the tool.'
        : '✓ Approved — the agent continued with the tool.'
}

export function EscalationBlock({ item }: { item: EscalationItem }) {
    return (
        <div className="agui-escalation agui-card">
            <Eyebrow text="escalated" category="custom" />
            <p className="agui-escalation-target">
                Handed off to{' '}
                <code className="agui-mono">
                    {item.queue ?? 'a human agent'}
                </code>
                {item.skill && (
                    <span className="agui-escalation-skill">
                        {' '}
                        · {item.skill}
                    </span>
                )}
                {item.priority && (
                    <span className="agui-escalation-priority">
                        {item.priority}
                    </span>
                )}
            </p>
            {item.summary && (
                <p className="agui-escalation-summary">{item.summary}</p>
            )}
        </div>
    )
}

export function ErrorBlock({ item }: { item: ErrorItem }) {
    // `context_limit` (ADR 0157): the server's message already tells the writer what to do.
    const contextLimit = item.code === 'context_limit'
    return (
        <div className="agui-error" data-code={item.code ?? undefined}>
            <Eyebrow
                text={contextLimit ? 'conversation too long' : 'run error'}
                category="error"
            />
            <p className="agui-error-message">{item.message}</p>
            {item.code && !contextLimit && (
                <code className="agui-error-code">{item.code}</code>
            )}
        </div>
    )
}

/** A token count the way a reader skims it: `950`, `41k`, `1.2M`. */
export function formatTokens(tokens: number): string {
    const trimmed = (value: number) =>
        value >= 100 ? String(Math.round(value)) : String(Number(value.toFixed(1)))
    if (tokens < 1000) return String(tokens)
    if (tokens < 1_000_000) return `${trimmed(tokens / 1000)}k`
    return `${trimmed(tokens / 1_000_000)}M`
}

const COMPACTION_LABEL: Record<CompactionItem['reason'], string> = {
    auto: 'Conversation compacted',
    manual: 'Compacted on request',
}

/**
 * A compaction of the history (ADR 0157), at the place it ran: a live status while it runs, then a
 * divider between the turns the model now sees only as a summary and the ones after. The transcript
 * above stays as it was — compaction changes what the model reads, not what the writer sees.
 *
 * The markup is the same in every phase, so `running` → `done` is one element changing state: the
 * label is swapped in place and the details below the rule open by height rather than appearing.
 */
export function CompactionBlock({ item }: { item: CompactionItem }) {
    const [open, setOpen] = useState(false)
    const summaryId = useId()
    const done = item.phase === 'done'
    const tokens =
        item.beforeTokens !== null && item.afterTokens !== null
            ? `${formatTokens(item.beforeTokens)} → ${formatTokens(item.afterTokens)} tokens`
            : null
    return (
        <div className="agui-compaction" data-phase={item.phase}>
            <div
                className="agui-compaction-divider"
                role={item.phase === 'running' ? 'status' : undefined}
                aria-live={item.phase === 'running' ? 'polite' : undefined}
            >
                <span aria-hidden className="agui-compaction-rule" />
                {/* Keyed by phase so the new label eases in rather than snapping over the old. */}
                <span key={item.phase} className="agui-compaction-label">
                    {item.phase === 'running' && (
                        <>
                            <span aria-hidden className="agui-pending-dots">
                                <span />
                                <span />
                                <span />
                            </span>
                            Compacting conversation…
                        </>
                    )}
                    {done && (
                        <>
                            {COMPACTION_LABEL[item.reason]}
                            {tokens && (
                                <span className="agui-compaction-tokens"> · {tokens}</span>
                            )}
                            {item.prepared && (
                                <span className="agui-compaction-prepared">
                                    {' '}
                                    · summary prepared in advance
                                </span>
                            )}
                        </>
                    )}
                    {item.phase === 'interrupted' && 'Compaction did not finish'}
                </span>
                <span aria-hidden className="agui-compaction-rule" />
            </div>
            <div className="agui-compaction-more" inert={!done}>
                <div className="agui-compaction-more-inner">
                    {item.summary !== null && (
                        <>
                            <button
                                type="button"
                                className="agui-compaction-toggle"
                                aria-expanded={open}
                                aria-controls={summaryId}
                                onClick={() => setOpen((value) => !value)}
                            >
                                <span aria-hidden className="agui-compaction-chevron">
                                    <Icon name="chevron-right" />
                                </span>
                                {open ? 'Hide summary' : 'Show summary'}
                            </button>
                            <div
                                id={summaryId}
                                className="agui-compaction-summary"
                                data-open={open || undefined}
                                inert={!open}
                            >
                                <div className="agui-compaction-summary-inner">
                                    <Markdown text={item.summary} />
                                </div>
                            </div>
                        </>
                    )}
                    <p className="agui-compaction-note">
                        Long conversations and repeated compactions can make answers less
                        accurate. Consider starting a new chat.
                    </p>
                </div>
            </div>
        </div>
    )
}

export function ActivityBlock({ item }: { item: ActivityItem }) {
    return (
        <div className="agui-activity agui-card">
            <Eyebrow
                text={`activity · ${item.activityType}`}
                category="state"
            />
            <JsonView value={item.content} />
        </div>
    )
}

/**
 * Default rendering for `custom` items no renderer is registered for: the
 * event name plus its data, visible and labeled — never dropped.
 */
export function CustomBlock({ item }: { item: CustomItem }) {
    return (
        <div className="agui-custom agui-card">
            <Eyebrow text={item.name} category="custom" />
            {item.data !== undefined && item.data !== null && (
                <JsonView value={item.data} />
            )}
        </div>
    )
}

// ---------------------------------------------------------------------------
// Conversation-level extras (not timeline items)
// ---------------------------------------------------------------------------

export function FollowupChips({
    suggestions,
    onPick,
}: {
    suggestions: string[]
    onPick?: (text: string) => void
}) {
    if (suggestions.length === 0) return null
    return (
        <div className="agui-chips">
            {suggestions.map((suggestion) => (
                <button
                    key={suggestion}
                    type="button"
                    disabled={!onPick}
                    onClick={() => onPick?.(suggestion)}
                    className="agui-chip"
                >
                    {suggestion}
                </button>
            ))}
        </div>
    )
}

/** From here on the gauge is drawn as a warning: compaction is near. */
const CONTEXT_WARN_PERCENT = 80

/**
 * The context gauge (ADR 0157): how much of the conversation's token budget the model's context
 * fills. 100% is the budget, which is also where the conversation is compacted on its own, so the
 * track ends at a mark rather than at the model's window. The token counts, the window and whether
 * it is only an estimate are in the tooltip — the percentage is what a reader acts on.
 *
 * `onCompact` offers compacting now; omit it where the server does not take `/compact`.
 */
export function ContextGauge({
    usage,
    onCompact,
    compactDisabled = false,
}: {
    usage: ContextUsage | null
    onCompact?: () => void
    compactDisabled?: boolean
}) {
    if (!usage) return null
    const percent = Math.round((usage.usedTokens / usage.budgetTokens) * 100)
    const level =
        percent >= 100 ? 'full' : percent >= CONTEXT_WARN_PERCENT ? 'warn' : 'ok'
    const detail = [
        `${formatTokens(usage.usedTokens)} of ${formatTokens(usage.budgetTokens)} tokens`,
        `compacts automatically at 100%`,
        usage.resolved
            ? `model window ${formatTokens(usage.windowTokens)}`
            : `model window ${formatTokens(usage.windowTokens)}, window is estimated`,
    ].join(' · ')
    return (
        <div className="agui-context" data-level={level} title={detail}>
            <span
                className="agui-context-meter"
                role="meter"
                aria-label="Context used"
                aria-valuemin={0}
                aria-valuemax={Math.max(percent, 100)}
                aria-valuenow={percent}
                aria-valuetext={`${percent}% context used. ${detail}`}
            >
                <span
                    className="agui-context-fill"
                    style={{ width: `${Math.min(percent, 100)}%` }}
                />
            </span>
            {/* `~`: the window is estimated, said where the tooltip cannot be read (touch). */}
            <span className="agui-context-label">
                {usage.resolved ? '' : '~'}
                {percent}% context used
            </span>
            {onCompact && (
                <button
                    type="button"
                    className="agui-context-compact"
                    disabled={compactDisabled}
                    onClick={onCompact}
                >
                    Compact
                </button>
            )}
        </div>
    )
}

export function UsageLine({
    usage,
}: {
    usage: Record<string, ModelUsage> | null
}) {
    if (!usage) return null
    const parts = Object.entries(usage).map(([model, stats]) => {
        const tokens =
            stats.total_tokens !== undefined
                ? `${stats.total_tokens} tok`
                : null
        const cost =
            stats.estimated_cost !== undefined
                ? `$${stats.estimated_cost.toFixed(4)}`
                : null
        return [model, tokens, cost].filter(Boolean).join(' · ')
    })
    return <p className="agui-usage">{parts.join('  ·  ')}</p>
}
