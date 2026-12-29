/**
 * SkillPage — one skill, read-only, as a state of the skills panel's body: its files on the left;
 * About, Popularity and "Try it out" on the right. "Try it out" holds the switch that puts the
 * skill in this app's chat, then the other clients the app declares (`features.skills.ui.clients`);
 * where the skill works (`works_in`) greys the rows it rules out.
 *
 * The page loads the skill's text itself (`load`) and each file when it is opened (`loadFile`).
 * What the lists already know (owner, version, whether it is on) comes in as `company` or `summary`.
 *
 * The caller's own skill gets a control panel: Edit, Delete, and Pull for a copy of their company
 * skill or Submit for one only in Personal. A skill they do not own offers Fork instead. A copy and
 * its marketplace version switch between their two pages and the Submission view (`ManagePage`).
 * All three share one header (`SkillHeader`) and one grid (`PageGrid`), so switching keeps the
 * layout.
 */
import { useEffect, useState, type ReactNode } from 'react'
import { Icon, Markdown, type IconName } from '@ragbits/agui-react'
import { ShellSurfaces } from '@ragbits/chat'
import {
    clientCommand,
    composeSkillMd,
    DEFAULT_UI_TEXT,
    isTextFile,
    isWebUrl,
    OPEN_SUBMISSION_STATES,
    renameRefusal,
    type BundleFile,
    type CompanySkill,
    type PublishCheck,
    type SkillClientRow,
    type SkillDetail,
    type SkillFile,
    type SkillSummary,
    type SkillsUiText,
} from './api'
import { capitalised, COMING_SOON, CONTROL_BORDER, coreLocked, FOCUS_RING, NARROW, Placeholder, shippedLocked, SOMEONE_ELSE, StatusBadge, Switch, SyncPill, WithTip } from './controls'
import { ConfirmDialog, ForkDialog } from './SkillDialogs'
import { FileBlock } from './FileCard'
import type { EditorTarget } from './SkillEditor'
import { companyStatus, personalStatus, relativeTime } from './status'
import { asksToRename, CHECKING, MERGED, nameRuleText, nameTaken, refusalText, SCRIPTS_REFUSED, usePublishCheck } from './submit'

export type SkillNamespace = SkillSummary['namespace']

/** Which skill the page shows, and the tab its back link returns to. */
export interface SkillPageTarget {
    namespace: SkillNamespace
    name: string
    from: 'marketplace' | 'core' | 'personal' | 'submissions'
    /** `manage`: the skill's Submission side (`ManagePage`) instead of its page. */
    view?: 'manage'
}

export interface SkillPageProps {
    target: SkillPageTarget
    /** The company list's entry for a company skill; `null` until the list is loaded. */
    company: CompanySkill | null
    /** The listing's entry for a personal or shipped skill. */
    summary: SkillSummary | null
    /** The caller's personal skill names: a company skill of the same name gets a note. */
    personalNames: readonly string[]
    /** On a personal page, the company skill of the same name, the caller's or not. */
    marketplace?: CompanySkill | null
    /** On a company page, the caller's personal skill of the same name. */
    copy?: SkillSummary | null
    /** The widget's surfaces, for the page's modals; the page keeps its own without it. */
    shell?: ShellSurfaces
    /** Whether the server can open pull requests: Submit says "Coming soon" without it. */
    publishing?: boolean
    /** Why no new personal skill can be made now (the limit): Fork shows it. */
    newBlocked?: string | null
    ui: SkillsUiText
    busy: boolean
    load: (namespace: SkillNamespace, name: string) => Promise<SkillDetail>
    loadFile?: (namespace: SkillNamespace, name: string, path: string) => Promise<SkillFile>
    onSetAdded?: (skill: CompanySkill, added: boolean) => void
    onEdit?: (target: EditorTarget) => void
    /** Delete the caller's own skill; resolves `true` when it is gone. */
    onDelete?: (skill: SkillSummary) => Promise<boolean>
    onExport?: (namespace: SkillNamespace, name: string) => void
    /** Replace the caller's copy with the marketplace version; resolves `true` when it is done. */
    onPull?: (name: string) => Promise<boolean>
    /** Open the Submit dialog for the caller's personal skill. */
    onSubmit?: (name: string) => void
    /** The server's dry run of a Submit, for the reason Submit is disabled. */
    checkPublish?: (name: string) => Promise<PublishCheck>
    /** Fork a skill the caller does not own; rejects with the reason it was refused. */
    onFork?: (namespace: 'company' | 'shipped', name: string, newName: string) => Promise<void>
    /** Make the working copy of the caller's own company skill and open it in the editor. The page no longer offers it: Pull makes the copy. */
    onEditCompany?: (skill: CompanySkill) => void
    /** Show another side of the caller's own skill: its marketplace version, the personal copy or its submission. */
    onSwitch?: (side: VersionSide) => void
}

const PERSONAL_LOCKED = 'Switching personal skills off is coming soon.'
const SECTION_TITLE = 'mb-2 text-base font-semibold'
const CARD = 'rounded-lg border border-line'


const IN_REVIEW: readonly string[] = OPEN_SUBMISSION_STATES
export const NO_COPY = 'Nothing to show: you have no personal copy. Pull makes one.'
export const NOT_IN_MARKETPLACE = 'Nothing to show: it is not in the marketplace yet.'

/**
 * Why a personal skill cannot be submitted, or `null` when it can: what the panel knows first, then
 * the server's dry run. One in review is offered: the Submit updates its open pull request.
 */
export function submitBlocked(summary: SkillSummary, marketplace: CompanySkill | null | undefined, publishing: boolean, check: PublishCheck | null = null): string | null {
    if (!publishing) return COMING_SOON
    if (marketplace && !marketplace.mine) return nameTaken(marketplace)
    if (summary.unavailable.some((item) => item.executes)) return SCRIPTS_REFUSED
    if (summary.submission?.state === 'merged') return MERGED
    if (check) return refusalText(check, marketplace ?? null)
    // Without the server's dry run, the name rules the panel can tell by itself.
    return nameRuleText(summary.name)
}

/** The page's own button for an action, or the same button blocked with its reason. */
export function Action({
    label,
    ariaLabel,
    reason,
    onClick,
    busy,
    variant = 'bordered',
    danger,
    side,
    loading = false,
    testId,
}: {
    label: string
    ariaLabel: string
    reason?: string | null
    onClick: () => void
    busy: boolean
    /** What the button does is not known yet: shown disabled, marked busy, saying what it waits for. */
    loading?: boolean
    variant?: string
    danger?: boolean
    /** Where the reason opens; `below` in the page header, which the panel header sits over. */
    side?: 'above' | 'below'
    testId: string
}) {
    if (reason) return <Placeholder label={label} reason={reason} ariaLabel={ariaLabel} variant={variant} size="md" side={side} testId={testId} />
    const button = (describedBy?: string) => (
        <button
            type="button"
            onClick={onClick}
            disabled={busy || loading}
            aria-busy={loading || undefined}
            aria-describedby={describedBy}
            className={`agui-button ${NARROW}`}
            data-variant={variant}
            data-tone={danger ? 'danger' : undefined}
            aria-label={ariaLabel}
            data-testid={testId}
        >
            {label}
        </button>
    )
    if (!loading) return button()
    return (
        <WithTip text={CHECKING} side={side} testId={`${testId}-tip`}>
            {(describedBy) => button(describedBy)}
        </WithTip>
    )
}

export type VersionSide = 'company' | 'personal' | 'submission'

/**
 * Marketplace / Personal / Submission: the sides of the caller's own skill, the one shown marked
 * current. A side with a reason, or with nowhere to go, is disabled and says why.
 */
export function VersionSwitch({ current, reasons, onSwitch }: { current: VersionSide; reasons: Partial<Record<VersionSide, string | null>>; onSwitch?: (side: VersionSide) => void }) {
    // The light button's look is unlayered base CSS, so the current segment's accent needs `!` to show.
    // No overflow-hidden on the group: it would clip the reasons, which open below.
    const corner: Record<VersionSide, string> = { company: 'rounded-l-md!', personal: '', submission: 'rounded-r-md!' }
    const item = (side: VersionSide, label: string) => {
        const reason = reasons[side] ?? null
        const segment = `border-0 px-3 rounded-none! ${corner[side]}`
        return current === side ? (
            <button type="button" aria-current="page" className={`agui-button ${segment} bg-accent-soft! text-accent! font-semibold`} data-variant="light" data-testid={`version-${side}`}>
                {label}
            </button>
        ) : reason || !onSwitch ? (
            <Placeholder label={label} reason={reason ?? COMING_SOON} width={segment} variant="light" size="md" side="below" testId={`version-${side}`} />
        ) : (
            <button type="button" onClick={() => onSwitch(side)} className={`agui-button ${segment} ${FOCUS_RING}`} data-variant="light" data-testid={`version-${side}`}>
                {label}
            </button>
        )
    }
    return (
        <div role="group" aria-label="Version" className={`inline-flex divide-x divide-line rounded-md border ${CONTROL_BORDER}`} data-testid="version-switch">
            {item('company', 'Marketplace')}
            {item('personal', 'Personal')}
            {item('submission', 'Submission')}
        </div>
    )
}

/**
 * The top of a skill's page: its name (focused when the page opens), pills after it, the
 * description with the tags, and the actions on the right.
 */
export function SkillHeader({ name, description, tags = [], pills, actions }: { name: string; description: string; tags?: readonly string[]; pills?: ReactNode; actions?: ReactNode }) {
    return (
        <div className="flex flex-wrap items-start justify-between gap-4">
            <div className="min-w-0 space-y-1">
                <div className="flex flex-wrap items-center gap-2">
                    <h3 tabIndex={-1} className="text-2xl font-semibold tracking-tight focus:outline-none" data-page-title>
                        {name}
                    </h3>
                    {pills}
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
    )
}

/** The body of a skill's page: a wide main column and a 340px side column, the same on every side of a skill. */
export function PageGrid({ main, side }: { main: ReactNode; side: ReactNode }) {
    return (
        <div className="grid grid-cols-[minmax(0,1fr)_340px] items-start gap-8" data-testid="page-grid">
            <div className="min-w-0 space-y-6" data-testid="page-main">
                {main}
            </div>
            <div className="space-y-6" data-testid="page-side">
                {side}
            </div>
        </div>
    )
}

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

export function SkillPage({
    target,
    company,
    summary,
    personalNames,
    marketplace = null,
    copy = null,
    shell,
    publishing = false,
    newBlocked = null,
    ui,
    busy,
    load,
    loadFile,
    onSetAdded,
    onEdit,
    onDelete,
    onExport,
    onPull,
    onSubmit,
    checkPublish,
    onFork,
    onSwitch,
}: SkillPageProps) {
    const { namespace, name } = target
    const [detail, setDetail] = useState<SkillDetail | null>(null)
    const [error, setError] = useState<string | null>(null)
    const [dialog, setDialog] = useState<'delete' | 'pull' | 'fork' | null>(null)
    const [ownShell] = useState(() => new ShellSurfaces())
    const surfaces = shell ?? ownShell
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
    const ownCompany = namespace === 'company' && company?.mine === true
    // Ownership is known once the company list is loaded; the caller's personal skill of the
    // same name as their own company skill is their copy of it, not a clash.
    const theirs = namespace === 'shipped' || (namespace === 'company' && company !== null && !company.mine)
    const sameName = namespace === 'company' && theirs && personalNames.includes(name)
    const loadingCompany = namespace === 'company' && company === null
    // A copy: the caller's personal skill named like their own company skill.
    const copyOf = namespace === 'personal' && marketplace?.mine ? marketplace : null
    const taken = namespace === 'personal' && marketplace && !marketplace.mine ? marketplace : null
    const sync = copyOf ? summary?.sync : ownCompany ? copy?.sync : null
    const syncVersion = copyOf?.version ?? company?.version ?? 0
    const forkedFrom = typeof summary?.source?.from === 'string' ? summary.source.from : null
    // A fork's `company_version` is the version of the skill it was forked from, not of this one.
    const baseVersion = summary?.base_version ?? (forkedFrom === null && typeof summary?.source?.company_version === 'number' ? summary.source.company_version : null)
    const tier = namespace === 'company' ? (company?.tier ?? null) : namespace
    const check = usePublishCheck(name, `${summary?.revision ?? ''}:${summary?.submission?.state ?? ''}`, namespace === 'personal' && !copyOf && publishing ? checkPublish : undefined)
    const ownSkill = ownCompany ? company : copyOf
    // A copy shows the votes and installs of its marketplace version, so both sides have the same sections.
    const popular = namespace === 'company' ? (company?.tier === 'contrib' ? company : null) : copyOf?.tier === 'contrib' ? copyOf : null

    const about: [string, string][] = []
    if (namespace === 'company') {
        const owner = company?.tier === 'core' ? ui.core_owner : company?.mine ? 'You' : company ? (company.author.display_name ?? SOMEONE_ELSE) : null
        if (owner) about.push(['Owner', owner])
        if (company) about.push(['Version', String(company.version)])
        const updated = company?.updated_at ?? company?.synced_at
        if (updated) about.push(['Updated', capitalised(relativeTime(updated))])
        if (company?.tier === 'core') about.push(['For', 'Everyone'])
    } else if (namespace === 'shipped') {
        about.push(['Owner', ui.shipped_owner], ['For', 'Everyone'])
    } else {
        about.push(['Owner', 'You'])
        if (copyOf && baseVersion !== null) about.push(['Version', `Copy of version ${baseVersion}`])
        else if (summary?.revision_number) about.push(['Version', String(summary.revision_number)])
        if (forkedFrom) {
            const version = summary?.source?.from_namespace === 'company' ? summary.source.company_version : undefined
            about.push(['Forked from', typeof version === 'number' ? `${forkedFrom}, version ${version}` : forkedFrom])
        }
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

    const source = company?.source_url && isWebUrl(company.source_url) && (
        <a href={company.source_url} target="_blank" rel="noreferrer" className={`agui-button ${NARROW}`} data-variant="bordered" data-testid="page-source">
            {ui.source_label ?? DEFAULT_UI_TEXT.source_label}
        </a>
    )
    const inReview = IN_REVIEW.includes(summary?.submission?.state ?? '')
    // A personal skill sent for its first review has a Submission side, and no Marketplace one yet.
    const firstSubmission = namespace === 'personal' && !marketplace && summary?.submission != null && summary.submission.state !== 'merged'
    // The caller's own skill shows its review status on each of its sides, worked out as `ManagePage` does.
    const status = ownSkill ? companyStatus(ownSkill) : firstSubmission && summary ? personalStatus(summary, null) : null
    const statusSubmission = (namespace === 'personal' ? summary?.submission : copy?.submission) ?? ownSkill?.submission ?? null
    const controls: ReactNode =
        namespace === 'personal' && summary ? (
            <>
                {onEdit && <Action label="Edit" ariaLabel={`Edit ${name}`} variant="solid" busy={busy} onClick={() => onEdit({ kind: 'edit', skill: summary })} testId="page-edit" />}
                {copyOf
                    ? onPull && (
                          <Action
                              label="Pull"
                              ariaLabel={`Pull ${name}`}
                              reason={sync === 'in_sync' ? `Nothing to pull: your copy is the same as version ${copyOf.version}.` : null}
                              busy={busy}
                              onClick={() => setDialog('pull')}
                              testId="page-pull"
                          />
                      )
                    : onSubmit && (
                          <>
                              {(taken || (check ? asksToRename(check) : nameRuleText(name) !== null)) && onEdit && (
                                  <Action
                                      label="Rename"
                                      ariaLabel={`Rename ${name}`}
                                      reason={renameRefusal(summary, null)}
                                      busy={busy}
                                      onClick={() => onEdit({ kind: 'edit', skill: summary, focus: 'name' })}
                                      testId="page-rename"
                                  />
                              )}
                              <Action
                                  label="Submit"
                                  ariaLabel={`Submit ${name}`}
                                  reason={submitBlocked(summary, marketplace, publishing, check ?? null)}
                                  busy={busy}
                                  loading={check === undefined}
                                  onClick={() => onSubmit(name)}
                                  testId="page-submit"
                              />
                          </>
                      )}
                {onExport && <Action label="Export" ariaLabel={`Export ${name}`} busy={busy} onClick={() => onExport(namespace, name)} testId="page-export" />}
                {onDelete && (
                    <Action
                        label="Delete"
                        ariaLabel={`Delete ${name}`}
                        reason={inReview ? 'Not allowed: it is in review. You can delete it after the review ends.' : null}
                        danger
                        busy={busy}
                        onClick={() => setDialog('delete')}
                        testId="page-delete"
                    />
                )}
            </>
        ) : ownCompany && company && ((!copy && onPull) || source) ? (
            <>
                {/* With a copy, the Marketplace | Personal switch leads to it; without one, Pull makes it. */}
                {!copy && onPull && (
                    <Action
                        label="Pull"
                        ariaLabel={`Pull ${name}`}
                        variant="solid"
                        busy={busy}
                        onClick={() => void onPull(name).then((done) => done && onSwitch?.('personal'))}
                        testId="page-pull"
                    />
                )}
                {source}
            </>
        ) : null

    const headerActions: ReactNode =
        copyOf || ownCompany || firstSubmission ? (
            <VersionSwitch
                current={namespace === 'personal' ? 'personal' : 'company'}
                reasons={{
                    company: firstSubmission ? NOT_IN_MARKETPLACE : null,
                    personal: ownCompany && !copy ? NO_COPY : null,
                    submission: publishing ? null : COMING_SOON,
                }}
                onSwitch={onSwitch}
            />
        ) : namespace === 'personal' ? null : (
            <>
                {onFork && (
                    <Action label="Fork" ariaLabel={`Fork ${name}`} reason={newBlocked} busy={busy} side="below" onClick={() => setDialog('fork')} testId="page-fork" />
                )}
                {source}
                {theirs && <Placeholder label="Report" ariaLabel={`Report ${name}`} variant="bordered" size="md" side="below" testId="page-report" />}
            </>
        )

    return (
        <div className="space-y-6" data-testid="skill-page" data-namespace={namespace}>
            <SkillHeader
                name={name}
                description={description}
                tags={tags}
                pills={
                    <>
                        {sync && <SyncPill name={name} sync={sync} version={syncVersion} align="left" side="below" />}
                        {taken && (
                            <WithTip text={nameTaken(taken)} align="left" side="below" testId="name-taken-tip">
                                {(describedBy) => (
                                    <button
                                        type="button"
                                        aria-describedby={describedBy}
                                        className={`inline-flex cursor-default items-center rounded-full border border-alert/40 bg-alert-soft px-2 py-0.5 text-xs text-alert ${FOCUS_RING}`}
                                        data-testid="name-taken"
                                    >
                                        Name taken
                                    </button>
                                )}
                            </WithTip>
                        )}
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
                        {status && <StatusBadge name={name} status={status} submission={statusSubmission} reviewNoun={ui.review_noun} />}
                    </>
                }
                actions={headerActions}
            />
            {error && (
                <p role="alert" className="rounded-md border border-alert bg-alert-soft px-2.5 py-1.5 text-xs text-alert">
                    {error}
                </p>
            )}
            <PageGrid
                main={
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
                }
                side={
                    <>
                        {controls && (
                            <section aria-label="Control panel">
                                <h4 className={SECTION_TITLE}>Control panel</h4>
                                <div className="flex flex-wrap items-center gap-2" data-testid="page-controls">
                                    {controls}
                                </div>
                            </section>
                        )}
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
                        {popular && (
                            <section aria-label="Popularity">
                                <h4 className={SECTION_TITLE}>Popularity</h4>
                                <div className="grid grid-cols-2 gap-3" data-testid="page-popularity">
                                    {(
                                        [
                                            ['Votes', popular.counts?.votes],
                                            ['Installs', popular.counts?.installs],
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
                    </>
                }
            />
            {summary && onDelete && (
                <ConfirmDialog
                    shell={surfaces}
                    id="skills.delete"
                    open={dialog === 'delete'}
                    title={`Delete ${name}?`}
                    text={
                        copyOf
                            ? `Your personal copy goes. Version ${copyOf.version} stays in the marketplace.`
                            : 'It is only in Personal, so it is gone for good.'
                    }
                    action="Delete"
                    actionLabel={`Confirm delete ${name}`}
                    danger
                    busy={busy}
                    onConfirm={() => {
                        setDialog(null)
                        void onDelete(summary)
                    }}
                    onClose={() => setDialog(null)}
                    testId="skill-delete-confirm"
                />
            )}
            {copyOf && onPull && (
                <ConfirmDialog
                    shell={surfaces}
                    id="skills.pull"
                    open={dialog === 'pull'}
                    title={`Pull version ${copyOf.version}?`}
                    text={`Your personal copy is replaced with version ${copyOf.version} from the marketplace.${
                        sync === 'personal_ahead' || sync === 'both_changed' ? ' Your changes in it are lost.' : ''
                    }`}
                    action="Pull"
                    actionLabel={`Confirm pull ${name}`}
                    busy={busy}
                    onConfirm={() => {
                        setDialog(null)
                        void onPull(name)
                    }}
                    onClose={() => setDialog(null)}
                    testId="skill-pull-confirm"
                />
            )}
            {onFork && namespace !== 'personal' && dialog === 'fork' && (
                <ForkDialog shell={surfaces} open name={name} busy={busy} onFork={(newName) => onFork(namespace, name, newName)} onClose={() => setDialog(null)} />
            )}
        </div>
    )
}
