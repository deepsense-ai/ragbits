/**
 * Timeline blocks: one pure component per TimelineItem kind. Props in,
 * markup out — the only local state is ephemeral open/closed UI state.
 *
 * Styling contract: components emit semantic `agui-*` class names only; all
 * visuals live in styles/base.css (tokens + rules) and are overridable by
 * themes (styles/themes/*.css) or the host app's own CSS.
 */
import { useEffect, useState } from 'react'
import type {
    ActivityItem,
    AnnotationsItem,
    ArtifactItem,
    ConfirmationItem,
    CustomItem,
    ErrorItem,
    EscalationItem,
    ImageItem,
    ModelUsage,
    PlanTask,
    PlanItem,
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
} from '../../registry'
import { hostnameLabel, safeHref } from '../../url'
import { useSmoothText } from '../../useSmoothText'
import { Icon, type IconName } from '../Icon'
import { JsonView, tryFormatJson } from '../JsonView'
import { Markdown } from '../Markdown'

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

export function UserBlock({ item }: { item: UserItem }) {
    return (
        <div className="agui-user">
            {/* Only present when someone other than the owner wrote the turn — a conversation
                shared with write access has more than one possible author (@nb/adr/0022). Without
                it a write-shared transcript reads as if every message were the reader's own. */}
            {item.authorName && (
                <Eyebrow text={item.authorName} category="author" />
            )}
            {item.text && (
                <p className="agui-user-text">
                    <span aria-hidden className="agui-user-marker">
                        ❯
                    </span>
                    {item.text}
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
                <p className="agui-reasoning-body">
                    {shown}
                    {item.streaming && <StreamingCaret />}
                </p>
            ) : (
                <p className="agui-reasoning-preview">
                    {item.text.slice(0, 90)}
                    {item.text.length > 90 ? '…' : ''}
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

export function ToolCallBlock({ item }: { item: ToolItem }) {
    const running = item.phase !== 'complete'
    return (
        <details className="agui-tool" data-live={running || undefined}>
            <summary className="agui-tool-summary">
                <span aria-hidden className="agui-tool-chevron">
                    <Icon name="chevron-right" />
                </span>
                <code className="agui-tool-name">{item.name}</code>
                <span className="agui-tool-phase">
                    {TOOL_PHASE_LABEL[item.phase]}
                </span>
            </summary>
            <div className="agui-tool-detail">
                {item.args !== '' && (
                    <pre className="agui-json">{tryFormatJson(item.args)}</pre>
                )}
                {item.result !== null && (
                    <p className="agui-tool-result">{item.result}</p>
                )}
                {item.args === '' && item.result === null && (
                    <p className="agui-tool-empty">
                        No arguments or result yet.
                    </p>
                )}
            </div>
        </details>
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
    onRespond?: (confirmationId: string, confirmed: boolean) => void
}

export function ConfirmationBlock({ item, onRespond }: ConfirmationBlockProps) {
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
                        className="agui-button agui-button-primary"
                    >
                        Run {item.toolName}
                    </button>
                    <button
                        type="button"
                        disabled={!onRespond}
                        onClick={() => onRespond?.(item.confirmationId, false)}
                        className="agui-button agui-button-secondary"
                    >
                        Don't run
                    </button>
                </div>
            ) : (
                <p
                    className="agui-confirmation-verdict"
                    data-decision={item.decision}
                >
                    {item.decision === 'confirmed'
                        ? '✓ Approved — the agent continued with the tool.'
                        : '✕ Declined — the tool was not run.'}
                </p>
            )}
        </div>
    )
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
    return (
        <div className="agui-error">
            <Eyebrow text="run error" category="error" />
            <p className="agui-error-message">{item.message}</p>
            {item.code && (
                <code className="agui-error-code">{item.code}</code>
            )}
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
