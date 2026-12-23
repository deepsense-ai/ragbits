/**
 * SkillPage — one skill, read-only, as a state of the skills panel's body: its files on the left;
 * About, Popularity and "Try it out" on the right. "Try it out" holds the switch that puts the
 * skill in this app's chat, then the other clients the app declares (`features.skills.ui.clients`);
 * where the skill works (`works_in`) greys the rows it rules out.
 *
 * The page loads the skill's text itself (`load`) and each file when it is opened (`loadFile`).
 * What the lists already know (owner, version, whether it is on) comes in as `company` or `summary`.
 */
import { useEffect, useState, type ReactNode } from 'react'
import { Icon, Markdown, type IconName } from '@ragbits/agui-react'
import {
    clientCommand,
    composeSkillMd,
    DEFAULT_UI_TEXT,
    isTextFile,
    isWebUrl,
    type BundleFile,
    type CompanySkill,
    type SkillClientRow,
    type SkillDetail,
    type SkillFile,
    type SkillSummary,
    type SkillsUiText,
} from './api'
import { COMING_SOON, coreLocked, FOCUS_RING, NARROW, Placeholder, shippedLocked, Switch, WithTip } from './controls'
import { FileBlock } from './FileCard'
import type { EditorTarget } from './SkillEditor'
import { relativeTime } from './status'

export type SkillNamespace = SkillSummary['namespace']

/** Which skill the page shows, and the tab its back link returns to. */
export interface SkillPageTarget {
    namespace: SkillNamespace
    name: string
    from: 'marketplace' | 'core' | 'personal' | 'submissions'
}

export interface SkillPageProps {
    target: SkillPageTarget
    /** The company list's entry for a company skill; `null` until the list is loaded. */
    company: CompanySkill | null
    /** The listing's entry for a personal or shipped skill. */
    summary: SkillSummary | null
    /** The caller's personal skill names: a company skill of the same name gets a note. */
    personalNames: readonly string[]
    ui: SkillsUiText
    busy: boolean
    load: (namespace: SkillNamespace, name: string) => Promise<SkillDetail>
    loadFile?: (namespace: SkillNamespace, name: string, path: string) => Promise<SkillFile>
    onSetAdded?: (skill: CompanySkill, added: boolean) => void
    onEdit?: (target: EditorTarget) => void
    /** Delete the caller's own skill; resolves `true` when it is gone. */
    onDelete?: (skill: SkillSummary) => Promise<boolean>
    onExport?: (namespace: SkillNamespace, name: string) => void
}

const PERSONAL_LOCKED = 'Switching personal skills off is coming soon.'
const SECTION_TITLE = 'mb-2 text-base font-semibold'
const CARD = 'rounded-lg border border-line'

const capitalised = (text: string) => text.charAt(0).toUpperCase() + text.slice(1)

function sizeLabel(bytes: number): string {
    if (bytes < 1024) return `${bytes} B`
    if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

/** One row of "Try it out": what it is, a line about it, and its one control; greyed when it does not apply. */
function TryRow({ icon, label, text, greyed, control, children, testId }: { icon: IconName; label: string; text: ReactNode; greyed?: boolean; control?: ReactNode; children?: ReactNode; testId: string }) {
    return (
        <li className={`${CARD} px-4 py-3 ${greyed ? 'bg-surface-sunken text-ink-muted' : ''}`} data-testid={testId} data-greyed={greyed || undefined}>
            <div className="flex items-center gap-3">
                <span aria-hidden="true" className={greyed ? 'text-ink-faint' : 'text-accent'}>
                    <Icon name={icon} />
                </span>
                <div className="min-w-0 flex-1">
                    <p className="font-semibold">{label}</p>
                    <p className="text-xs text-ink-muted">{text}</p>
                </div>
                {control}
            </div>
            {children}
        </li>
    )
}

/** A command inside a fence longer than any backtick run in it, so the code block holds it whole. */
function fenced(command: string): string {
    const longest = Math.max(2, ...(command.match(/`+/g) ?? []).map((run) => run.length))
    const fence = '`'.repeat(longest + 1)
    return `${fence}\n${command}\n${fence}`
}

function ClientRow({
    row,
    index,
    name,
    tier,
    appName,
    onlyInApp,
    busy,
    onExport,
}: {
    row: SkillClientRow
    index: number
    name: string
    tier: string | null
    appName: string
    onlyInApp: boolean
    busy: boolean
    onExport?: () => void
}) {
    const testId = `client-${index}`
    if (row.action === 'soon') return <TryRow icon="clock" label={row.label} text={COMING_SOON} greyed testId={testId} />
    // A shipped skill comes with this app and is in no other client's reach; one that needs this app's tools neither.
    if (onlyInApp) return <TryRow icon="monitor" label={row.label} text={`Works only in ${appName}.`} greyed testId={testId} />
    if (row.action === 'link') {
        return (
            <TryRow
                icon="monitor"
                label={row.label}
                text={row.text}
                testId={testId}
                control={
                    <a href={row.url} target="_blank" rel="noreferrer" aria-label={`Open ${row.label}`} className={`agui-button ${NARROW}`} data-variant="bordered" data-testid={`${testId}-open`}>
                        Open
                    </a>
                }
            />
        )
    }
    if (row.action === 'export') {
        return (
            <TryRow
                icon="download"
                label={row.label}
                text={row.text}
                testId={testId}
                control={
                    onExport ? (
                        <button type="button" onClick={onExport} disabled={busy} aria-label={`Export for ${row.label}`} className={`agui-button ${NARROW}`} data-variant="bordered" data-testid={`${testId}-export`}>
                            Export
                        </button>
                    ) : (
                        <Placeholder label="Export" reason="Nothing to export here: this panel has no export." ariaLabel={`Export for ${row.label}`} variant="bordered" size="md" testId={`${testId}-export`} />
                    )
                }
            />
        )
    }
    // A command needs the tier, which a company skill has only once the company list is loaded.
    const command = tier === null ? null : clientCommand(row, name, tier)
    if (command === null) return null
    return (
        <TryRow icon="cpu" label={row.label} text={row.text} testId={testId}>
            {/* The command wraps anywhere, so all of it shows in the narrow column; room on the right for the copy button. */}
            <div className="mt-2 text-xs [&_pre]:whitespace-pre-wrap [&_pre]:break-all [&_pre]:pr-9!" data-testid={`${testId}-command`}>
                <Markdown text={fenced(command)} />
            </div>
        </TryRow>
    )
}

export function SkillPage({ target, company, summary, personalNames, ui, busy, load, loadFile, onSetAdded, onEdit, onDelete, onExport }: SkillPageProps) {
    const { namespace, name } = target
    const [detail, setDetail] = useState<SkillDetail | null>(null)
    const [error, setError] = useState<string | null>(null)
    const [confirmDelete, setConfirmDelete] = useState(false)
    // A new revision (an edit, a sync) loads the text again.
    const revision = namespace === 'company' ? (company ? `${company.version}:${company.commit}` : '') : (summary?.revision ?? '')

    useEffect(() => {
        let cancelled = false
        setError(null)
        load(namespace, name).then(
            (loaded) => {
                if (!cancelled) setDetail(loaded)
            },
            (caught: unknown) => {
                if (!cancelled) setError(caught instanceof Error ? caught.message : String(caught))
            }
        )
        return () => {
            cancelled = true
        }
    }, [load, namespace, name, revision])

    const description = company?.description ?? summary?.description ?? detail?.description ?? ''
    const unavailable = detail?.unavailable ?? company?.unavailable ?? summary?.unavailable ?? []
    const files: BundleFile[] = [...(detail?.files ?? company?.files ?? summary?.files ?? [])].sort((a, b) => a.path.localeCompare(b.path))
    const runsCode = unavailable.some((item) => item.executes)
    const tags = company?.tags ?? summary?.tags ?? detail?.tags ?? []
    const worksIn = company?.works_in ?? summary?.works_in ?? detail?.works_in ?? null
    // Ownership is known once the company list is loaded; the caller's personal skill of the
    // same name as their own company skill is their copy of it, not a clash.
    const theirs = namespace === 'shipped' || (namespace === 'company' && company !== null && !company.mine)
    const sameName = namespace === 'company' && theirs && personalNames.includes(name)
    const loadingCompany = namespace === 'company' && company === null
    const tier = namespace === 'company' ? (company?.tier ?? null) : namespace

    const about: [string, string][] = []
    if (namespace === 'company') {
        const owner = company?.tier === 'core' ? ui.core_owner : company?.mine ? 'You' : (company?.author.display_name ?? company?.author.id ?? null)
        if (owner) about.push(['Owner', owner])
        if (company) about.push(['Version', String(company.version)])
        if (company?.synced_at) about.push(['Updated', capitalised(relativeTime(company.synced_at))])
        if (company?.tier === 'core') about.push(['For', 'Everyone'])
    } else if (namespace === 'shipped') {
        about.push(['Owner', ui.shipped_owner], ['For', 'Everyone'])
    } else {
        about.push(['Owner', 'You'])
        if (summary?.revision_number) about.push(['Version', String(summary.revision_number)])
        if (summary?.updated_at) about.push(['Updated', capitalised(relativeTime(summary.updated_at))])
    }

    const partsDoNotRun = `Parts do not run in ${ui.app_name}.`
    // A skill made for other tools that is on here anyway (added earlier, or always on) keeps its
    // switch, so it can be switched off, and is not said to work only outside.
    const appOn = namespace === 'company' && company?.tier === 'contrib' ? company.added : true
    const outsideOnly = worksIn === 'outside_app'
    const appText = [outsideOnly ? `Made for use outside ${ui.app_name}.` : null, runsCode ? partsDoNotRun : null].filter(Boolean).join(' ') || 'Use it in chat.'
    // A skill that runs code cannot be switched on here, but one already on can always be switched off.
    const blockedOn = runsCode && namespace === 'company' && company?.tier === 'contrib' && !company.added
    const appSwitch =
        namespace === 'company' && company?.tier === 'contrib' ? (
            <Switch name={name} on={company.added} busy={busy} locked={blockedOn ? partsDoNotRun : undefined} onChange={(on) => onSetAdded?.(company, on)} />
        ) : namespace === 'company' ? (
            <Switch name={name} on locked={coreLocked(ui)} />
        ) : namespace === 'shipped' ? (
            <Switch name={name} on locked={shippedLocked(ui)} />
        ) : (
            <Switch name={name} on locked={PERSONAL_LOCKED} />
        )
    // Each row keeps its declared position as its key, so a row reads the same on every page.
    const clients = (ui.clients ?? []).map((row, index) => ({ row, index })).filter(({ row }) => row.namespaces.includes(namespace))

    const actions: ReactNode =
        namespace === 'personal' ? (
            <>
                {onEdit && summary && (
                    <button type="button" onClick={() => onEdit({ kind: 'edit', skill: summary })} disabled={busy} className={`agui-button ${NARROW}`} data-variant="bordered" aria-label={`Edit ${name}`} data-testid="page-edit">
                        Edit
                    </button>
                )}
                {onDelete && summary && (
                    <button type="button" onClick={() => setConfirmDelete(true)} disabled={busy} className={`agui-button ${NARROW}`} data-variant="bordered" data-tone="danger" aria-label={`Delete ${name}`} data-testid="page-delete">
                        Delete
                    </button>
                )}
            </>
        ) : (
            <>
                {company?.source_url && isWebUrl(company.source_url) && (
                    <a href={company.source_url} target="_blank" rel="noreferrer" className={`agui-button ${NARROW}`} data-variant="bordered" data-testid="page-source">
                        {ui.source_label ?? DEFAULT_UI_TEXT.source_label}
                    </a>
                )}
                {theirs && <Placeholder label="Report" ariaLabel={`Report ${name}`} variant="bordered" size="md" side="below" testId="page-report" />}
            </>
        )

    return (
        <div className="space-y-6" data-testid="skill-page" data-namespace={namespace}>
            <div className="flex flex-wrap items-start justify-between gap-4">
                <div className="min-w-0 space-y-1">
                    <div className="flex flex-wrap items-center gap-2">
                        <h3 tabIndex={-1} className="text-2xl font-semibold tracking-tight focus:outline-none" data-page-title>
                            {name}
                        </h3>
                        {sameName && (
                            <WithTip text={`In chat, /${name} runs your personal one; this one is company/${name}.`} align="left" side="below" testId="same-name-tip">
                                {(describedBy) => (
                                    <button
                                        type="button"
                                        aria-describedby={describedBy}
                                        className={`inline-flex cursor-default items-center rounded-full border border-alert/40 bg-alert-soft px-2 py-0.5 text-xs text-alert ${FOCUS_RING}`}
                                        data-testid="same-name"
                                    >
                                        You have a personal skill with this name
                                    </button>
                                )}
                            </WithTip>
                        )}
                    </div>
                    <p className="text-sm text-ink-muted">
                        {description}
                        {tags.length > 0 && (
                            <span className="ml-2 inline-flex flex-wrap gap-1 align-middle" data-testid="page-tags">
                                {tags.map((tag) => (
                                    <span key={tag} className="rounded-full bg-surface-sunken px-2 py-0.5 text-xs text-ink">
                                        {tag}
                                    </span>
                                ))}
                            </span>
                        )}
                    </p>
                </div>
                <div className="flex items-center gap-2" data-testid="page-actions">
                    {actions}
                </div>
            </div>
            {confirmDelete && summary && onDelete && (
                <div role="group" aria-label={`Delete ${name}?`} className="flex items-center gap-2 rounded-md border border-alert bg-alert-soft px-3 py-2 text-xs text-alert">
                    <span className="flex-1">Delete {name}? This cannot be undone.</span>
                    <button
                        type="button"
                        onClick={() => void onDelete(summary).then((gone) => !gone && setConfirmDelete(false))}
                        disabled={busy}
                        className={`agui-button ${NARROW}`}
                        data-variant="solid"
                        data-tone="danger"
                        data-size="sm"
                        aria-label={`Confirm delete ${name}`}
                    >
                        Delete
                    </button>
                    <button type="button" autoFocus onClick={() => setConfirmDelete(false)} className={`agui-button ${NARROW}`} data-variant="light" data-size="sm">
                        Keep
                    </button>
                </div>
            )}
            {error && (
                <p role="alert" className="rounded-md border border-alert bg-alert-soft px-2.5 py-1.5 text-xs text-alert">
                    {error}
                </p>
            )}
            <div className="grid grid-cols-[minmax(0,1fr)_340px] items-start gap-8">
                <section aria-label="Files">
                    <h4 className={SECTION_TITLE}>Files</h4>
                    {detail === null ? (
                        !error && <p className="text-xs text-ink-faint">Loading…</p>
                    ) : (
                        <div className="space-y-3">
                            <FileBlock path="SKILL.md" defaultOpen text={detail.skill_md ?? composeSkillMd(detail.frontmatter, detail.body)} />
                            {files.map((file) => (
                                <FileBlock
                                    key={`${revision}:${file.path}`}
                                    path={file.path}
                                    load={loadFile ? () => loadFile(namespace, name, file.path) : undefined}
                                    note={
                                        !isTextFile(file)
                                            ? `Not text (${sizeLabel(file.size)}), so it is not shown here.`
                                            : !loadFile
                                              ? 'Coming soon'
                                              : undefined
                                    }
                                />
                            ))}
                        </div>
                    )}
                </section>
                <div className="space-y-6">
                    <section aria-label="About">
                        <h4 className={SECTION_TITLE}>About</h4>
                        <dl className={`${CARD} grid grid-cols-[100px_minmax(0,1fr)] gap-x-4 gap-y-2 px-4 py-3 text-sm`} data-testid="page-about">
                            {about.map(([term, value]) => (
                                <div key={term} className="contents">
                                    <dt className="text-ink-muted">{term}</dt>
                                    <dd>{value}</dd>
                                </div>
                            ))}
                        </dl>
                    </section>
                    {namespace === 'company' && company?.tier === 'contrib' && (
                        <section aria-label="Popularity">
                            <h4 className={SECTION_TITLE}>Popularity</h4>
                            <div className="grid grid-cols-2 gap-3" data-testid="page-popularity">
                                {(
                                    [
                                        ['Votes', company.counts?.votes],
                                        ['Installs', company.counts?.installs],
                                    ] as const
                                ).map(([label, count]) => (
                                    <div key={label} className={`${CARD} px-4 py-3`}>
                                        <p className="text-xs text-ink-muted">{label}</p>
                                        <p className="font-semibold">{typeof count === 'number' ? count : COMING_SOON}</p>
                                    </div>
                                ))}
                            </div>
                        </section>
                    )}
                    <section aria-label="Try it out">
                        <h4 className={SECTION_TITLE}>Try it out</h4>
                        <ul className="space-y-3">
                            {loadingCompany ? (
                                <TryRow icon="sparkles" label={ui.app_name} text="Loading…" testId="client-app" />
                            ) : outsideOnly && !appOn ? (
                                <TryRow icon="sparkles" label={ui.app_name} text={`Works only outside ${ui.app_name}.`} greyed testId="client-app" />
                            ) : (
                                <TryRow icon="sparkles" label={ui.app_name} text={appText} greyed={blockedOn} control={appSwitch} testId="client-app" />
                            )}
                            {clients.map(({ row, index }) => (
                                <ClientRow
                                    key={index}
                                    row={row}
                                    index={index}
                                    name={name}
                                    tier={tier}
                                    appName={ui.app_name}
                                    onlyInApp={namespace === 'shipped' || worksIn === 'app_only'}
                                    busy={busy}
                                    onExport={onExport ? () => onExport(namespace, name) : undefined}
                                />
                            ))}
                        </ul>
                    </section>
                </div>
            </div>
        </div>
    )
}
