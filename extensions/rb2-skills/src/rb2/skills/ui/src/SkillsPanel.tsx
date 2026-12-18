/**
 * SkillsPanel — the body of the "Skills" workspace panel: every skill this user can see, what
 * parts of each will not run here (decision 6), and — for their own — write, edit, import, export
 * and delete.
 *
 * Nothing here executes anything: the badges say what the server will *not* do with a bundle,
 * which is the point. Writing and editing happen in the drawer the plugin opens (`SkillEditor`);
 * this component only asks for it through `onEdit`.
 *
 * The surface around it — the right-hand sheet, Esc, focus — is the shell's `ShellSurface`,
 * mounted by the plugin in `index.tsx`; this component is the content alone, so a host with its
 * own shell can place it anywhere.
 */
import { useEffect, useRef, useState, type ReactNode } from 'react'
import { Icon, type IconName } from '@ragbits/agui-react'
import { bundleFromPicked, fileToBase64, suggestName, type CompanySkill, type SkillSummary, type SkillsListing, type Submission } from './api'
import { Chip, type EditorTarget } from './SkillEditor'

export interface SkillsPanelProps {
    listing: SkillsListing | null
    error: string | null
    busy: boolean
    /** Both resolve to what the import became: a new skill, or the next revision of one by that name. */
    onImportZip: (zipBase64: string, name?: string) => Promise<SkillSummary>
    onImportFiles: (name: string, entries: { path: string; content_base64: string }[]) => Promise<SkillSummary>
    onExport: (skill: SkillSummary) => Promise<void>
    onDelete: (skill: SkillSummary) => Promise<void>
    /** Open the editor drawer: a new skill, one of the user's own, or a shipped one read-only. */
    onEdit?: (target: EditorTarget) => void
    /** Whether the server can publish: Publish, Publish new version and Edit hide without it. */
    publishing?: boolean
    /** The company skills; `null` until loaded (the tab asks through `onShowCompany`). */
    company?: CompanySkill[] | null
    onShowCompany?: () => void
    /** Open the pull request: for a personal skill, or a new version of the author's company skill. */
    onPublish?: (name: string, notes: string) => Promise<void>
    /** Make the author's working copy of a company skill and open it in the editor. */
    onEditCompany?: (skill: CompanySkill) => Promise<void>
    onSetAdded?: (skill: CompanySkill, added: boolean) => Promise<void>
}

const SUBMISSION_LABEL: Record<Exclude<Submission['state'], 'merged'>, string> = {
    open: 'In review',
    changes_requested: 'Changes requested',
    checks_failed: 'Checks failed',
    closed: 'Not accepted',
}

/** The state of a skill's pull request, linking to it; nothing once merged. */
function SubmissionBadge({ name, submission }: { name: string; submission: Submission }) {
    if (submission.state === 'merged') return null
    const text = SUBMISSION_LABEL[submission.state]
    const chip = <Chip tone={submission.state === 'open' ? undefined : 'alert'}>{text}</Chip>
    const common = { 'data-testid': `submission-${name}`, 'data-state': submission.state }
    if (!SubmissionBadge.isWebUrl(submission.url)) return <span {...common}>{chip}</span>
    return (
        <a
            {...common}
            href={submission.url}
            target="_blank"
            rel="noreferrer"
            aria-label={`${text}, open pull request #${submission.number}`}
            className="underline decoration-dotted"
        >
            {chip}
        </a>
    )
}

/** Only http(s) pull request URLs become links: anything else from the server stays text. */
SubmissionBadge.isWebUrl = (url: string): boolean => {
    try {
        return ['http:', 'https:'].includes(new URL(url).protocol)
    } catch {
        return false
    }
}

const MODE_LABEL: Record<SkillSummary['mode'], string> = {
    both: 'you and the agent',
    user: 'you only',
    agent: 'agent only',
    neither: 'nobody (disabled)',
}

function IconButton({ label, icon, onClick, disabled, tone }: { label: string; icon: IconName; onClick: () => void; disabled?: boolean; tone?: 'danger' }) {
    return (
        <button
            type="button"
            onClick={onClick}
            disabled={disabled}
            className="agui-button"
            data-variant="light"
            data-size="sm"
            data-icon-only
            data-tone={tone}
            title={label}
            aria-label={label}
        >
            <Icon name={icon} />
        </button>
    )
}

function SkillRow({
    skill,
    busy,
    onExport,
    onDelete,
    onEdit,
    onPublish,
}: {
    skill: SkillSummary
    busy: boolean
    onPublish?: () => void
    onExport: SkillsPanelProps['onExport']
    onDelete: SkillsPanelProps['onDelete']
    onEdit: SkillsPanelProps['onEdit']
}) {
    const [confirming, setConfirming] = useState(false)
    const personal = skill.namespace === 'personal'
    const executes = skill.unavailable.filter((item) => item.executes)
    const settings = skill.unavailable.filter((item) => !item.executes)
    const facts: ReactNode[] = [<span key="mode">invoked by {MODE_LABEL[skill.mode]}</span>]
    if (skill.argument_hint) facts.push(<span key="hint" className="font-mono">{skill.argument_hint}</span>)
    if (skill.files.length > 0) {
        facts.push(
            <span key="files" title={skill.files.map((f) => f.path).join('\n')}>
                {skill.files.length} bundled file{skill.files.length === 1 ? '' : 's'}
            </span>
        )
    }
    if (skill.unknown_fields.length > 0) facts.push(<span key="unknown">unknown fields kept: {skill.unknown_fields.join(', ')}</span>)
    return (
        <li className="agui-card p-3" data-testid={`skill-${skill.namespace}-${skill.name}`}>
            <div className="flex items-start gap-3">
                <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-2">
                        <span className="font-mono text-sm font-medium">/{skill.menu_name}</span>
                        <Chip>{personal ? 'yours' : 'shipped'}</Chip>
                        {executes.length > 0 && <Chip tone="alert">parts not run</Chip>}
                        {skill.submission && <SubmissionBadge name={skill.name} submission={skill.submission} />}
                    </div>
                    <p className="mt-1 text-sm text-ink-muted">{skill.description}</p>
                    <div className="mt-2 flex flex-wrap gap-x-3 gap-y-1 text-xs text-ink-faint">{facts}</div>
                    {executes.length > 0 && (
                        <ul className="mt-2 space-y-0.5 text-xs text-alert" aria-label={`Not run for ${skill.name}`}>
                            {executes.map((item) => (
                                <li key={item.kind}>⚠ Not run here: {item.detail}</li>
                            ))}
                        </ul>
                    )}
                    {settings.length > 0 && (
                        <ul className="mt-1 space-y-0.5 text-xs text-ink-faint" aria-label={`Not applied for ${skill.name}`}>
                            {settings.map((item) => (
                                <li key={item.kind}>· Not applied: {item.detail}</li>
                            ))}
                        </ul>
                    )}
                </div>
                <div className="flex shrink-0 items-center gap-0.5">
                    {onEdit &&
                        (personal ? (
                            <IconButton label={`Edit ${skill.name}`} icon="pencil" onClick={() => onEdit({ kind: 'edit', skill })} disabled={busy} />
                        ) : (
                            <button type="button" onClick={() => onEdit({ kind: 'view', skill })} className="agui-button" data-variant="light" data-size="sm" aria-label={`View ${skill.name}`}>
                                View
                            </button>
                        ))}
                    {personal && (
                        <>
                            {onPublish && skill.submission?.state !== 'open' && (
                                <button type="button" onClick={onPublish} disabled={busy} className="agui-button" data-variant="bordered" data-size="sm" data-testid={`publish-${skill.name}`}>
                                    Publish
                                </button>
                            )}
                            <IconButton label={`Export ${skill.name}`} icon="download" onClick={() => void onExport(skill)} disabled={busy} />
                            {confirming ? (
                                <span className="ml-1 flex items-center gap-1">
                                    <button
                                        type="button"
                                        onClick={() => onDelete(skill).finally(() => setConfirming(false))}
                                        disabled={busy}
                                        className="agui-button"
                                        data-variant="solid"
                                        data-tone="danger"
                                        data-size="sm"
                                        aria-label={`Confirm delete ${skill.name}`}
                                    >
                                        Delete
                                    </button>
                                    <button type="button" onClick={() => setConfirming(false)} className="agui-button" data-variant="light" data-size="sm">
                                        Keep
                                    </button>
                                </span>
                            ) : (
                                <IconButton label={`Delete ${skill.name}`} icon="trash" tone="danger" onClick={() => setConfirming(true)} disabled={busy} />
                            )}
                        </>
                    )}
                </div>
            </div>
        </li>
    )
}

function CompanyRow({ skill, busy, publishing, onEditCompany, onPublish, onSetAdded }: {
    skill: CompanySkill
    busy: boolean
    publishing: boolean
    onEditCompany: (skill: CompanySkill) => void
    onPublish: (name: string, notes: string) => void
    onSetAdded: (skill: CompanySkill, added: boolean) => void
}) {
    const [notes, setNotes] = useState('')
    const submission = skill.submission
    // The author may publish into their own pull request again unless it is waiting for a reviewer or merged.
    const inReview = submission?.state === 'open' || submission?.state === 'merged'
    return (
        <li className="agui-card p-3" data-testid={`company-skill-${skill.name}`} data-tier={skill.tier}>
            <div className="flex items-start gap-3">
                <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-2">
                        <span className="font-mono text-sm font-medium">/{skill.name}</span>
                        <Chip>{skill.tier === 'core' ? 'Core' : 'Contrib'}</Chip>
                        <span className="text-xs text-ink-faint">v{skill.version}</span>
                        {skill.draft && <Chip testId={`draft-${skill.name}`}>Draft</Chip>}
                        {submission && (
                            <SubmissionBadge name={skill.name} submission={submission} />
                        )}
                    </div>
                    <p className="mt-1 text-sm text-ink-muted">{skill.description}</p>
                    {publishing && skill.mine && skill.draft && !inReview && (
                        <div className="mt-2 flex items-center gap-2">
                            <input
                                type="text"
                                value={notes}
                                onChange={(event) => setNotes(event.target.value)}
                                placeholder="What changed?"
                                aria-label={`What changed in ${skill.name}`}
                                data-testid={`notes-${skill.name}`}
                                className="min-w-0 flex-1 rounded-md border border-line bg-surface px-2 py-1 text-xs"
                            />
                            <button type="button" onClick={() => onPublish(skill.name, notes.trim())} disabled={busy} className="agui-button" data-variant="solid" data-size="sm" data-testid={`publish-version-${skill.name}`}>
                                Publish new version
                            </button>
                        </div>
                    )}
                </div>
                <div className="flex shrink-0 items-center gap-1">
                    {publishing && skill.mine && !skill.draft && (
                        <button type="button" onClick={() => onEditCompany(skill)} disabled={busy} className="agui-button" data-variant="light" data-size="sm" data-testid={`edit-company-${skill.name}`}>
                            Edit
                        </button>
                    )}
                    {skill.tier === 'core' ? (
                        <span className="text-xs text-ink-faint">Always on</span>
                    ) : (
                        <button
                            type="button"
                            onClick={() => onSetAdded(skill, !skill.added)}
                            disabled={busy}
                            aria-pressed={skill.added}
                            className="agui-button"
                            data-variant={skill.added ? 'light' : 'bordered'}
                            data-size="sm"
                            data-testid={`added-toggle-${skill.name}`}
                        >
                            {skill.added ? 'Remove' : 'Add'}
                        </button>
                    )}
                </div>
            </div>
        </li>
    )
}

function SectionHeading({ title, count, children }: { title: string; count?: string; children?: ReactNode }) {
    return (
        <div className="flex flex-wrap items-center justify-between gap-2">
            <h3 className="flex items-baseline gap-2 text-sm font-semibold">
                {title}
                {count && <span className="text-xs font-normal text-ink-faint">{count}</span>}
            </h3>
            {children}
        </div>
    )
}

/** The panel alone — the lists and the import controls — for hosts with their own shell. */
export function SkillsPanel({ listing, error, busy, onImportZip, onImportFiles, onExport, onDelete, onEdit, publishing = false, company = null, onShowCompany, onPublish, onEditCompany, onSetAdded }: SkillsPanelProps) {
    const [tab, setTab] = useState<'yours' | 'company'>('yours')
    const [localError, setLocalError] = useState<string | null>(null)
    const [notice, setNotice] = useState<string | null>(null)
    const zipRef = useRef<HTMLInputElement>(null)
    const dirRef = useRef<HTMLInputElement>(null)

    // An import by an existing name is a new revision, not a new row — said here, or the list
    // looks untouched. The input is cleared so the same pick fires again next time.
    const attempt = async (input: HTMLInputElement, work: () => Promise<SkillSummary>) => {
        setLocalError(null)
        setNotice(null)
        try {
            const imported = await work()
            const revision = imported.revision_number ?? 1
            setNotice(revision > 1 ? `Imported /${imported.menu_name} as revision ${revision}.` : `Imported /${imported.menu_name}.`)
        } catch (caught) {
            setLocalError(caught instanceof Error ? caught.message : String(caught))
        } finally {
            input.value = ''
        }
    }
    // A rejected action (name taken, already in review, no pull request) says why in the panel's own alert.
    const act = async (work: () => Promise<void>) => {
        setLocalError(null)
        setNotice(null)
        try {
            await work()
        } catch (caught) {
            setLocalError(caught instanceof Error ? caught.message : String(caught))
        }
    }
    useEffect(() => {
        if (tab === 'company') onShowCompany?.()
    }, [tab, onShowCompany])
    const importZip = (input: HTMLInputElement, file: File) => attempt(input, async () => onImportZip(await fileToBase64(file), suggestName(file.name) || undefined))
    const importDir = (input: HTMLInputElement, files: FileList) =>
        attempt(input, async () => {
            const picked = await Promise.all(
                Array.from(files).map(async (file) => ({
                    relativePath: (file as File & { webkitRelativePath?: string }).webkitRelativePath || file.name,
                    content_base64: await fileToBase64(file),
                }))
            )
            const bundle = bundleFromPicked(picked)
            if (!bundle.name) throw new Error('Pick the folder that holds SKILL.md — its name becomes the skill’s.')
            return onImportFiles(bundle.name, bundle.entries)
        })

    const shipped = listing?.skills.filter((skill) => skill.namespace === 'shipped') ?? []
    const personal = listing?.skills.filter((skill) => skill.namespace === 'personal') ?? []
    const limit = listing?.limits.max_personal_skills
    const atLimit = listing !== null && limit !== undefined && personal.length >= limit
    const shown = localError ?? error

    const pickers = (
        <>
            <input ref={zipRef} type="file" accept=".zip,application/zip" className="hidden" data-testid="zip-input" onChange={(event) => event.target.files?.[0] && void importZip(event.target, event.target.files[0])} />
            <input
                ref={dirRef}
                type="file"
                multiple
                className="hidden"
                data-testid="dir-input"
                // @ts-expect-error — non-standard but the only directory pick browsers have
                webkitdirectory=""
                onChange={(event) => event.target.files && event.target.files.length > 0 && void importDir(event.target, event.target.files)}
            />
        </>
    )
    const actions = (
        <div className="flex flex-wrap items-center gap-1.5">
            {onEdit && (
                <button type="button" onClick={() => onEdit({ kind: 'new' })} disabled={busy || atLimit} className="agui-button" data-variant="solid" data-size="sm">
                    <Icon name="plus" /> New skill
                </button>
            )}
            <button type="button" onClick={() => zipRef.current?.click()} disabled={busy || atLimit} className="agui-button" data-variant="bordered" data-size="sm">
                Import zip
            </button>
            <button type="button" onClick={() => dirRef.current?.click()} disabled={busy || atLimit} className="agui-button" data-variant="bordered" data-size="sm">
                Import folder
            </button>
        </div>
    )

    const alert = shown && (
        <p role="alert" className="rounded-md border border-alert bg-alert-soft px-2.5 py-1.5 text-xs text-alert">
            {shown}
        </p>
    )
    const tabs = (
        <div role="tablist" className="flex gap-1">
            {(['yours', 'company'] as const).map((id) => (
                <button key={id} type="button" role="tab" aria-selected={tab === id} onClick={() => setTab(id)} className="agui-button" data-variant={tab === id ? 'solid' : 'light'} data-size="sm">
                    {id === 'yours' ? 'Yours' : 'Company'}
                </button>
            ))}
        </div>
    )

    if (tab === 'company') {
        return (
            <div className="space-y-4 text-sm">
                {tabs}
                {alert}
                {company === null && !shown && <p className="text-xs text-ink-faint">Loading…</p>}
                {company?.length === 0 && <p className="text-xs text-ink-muted">No company skills yet.</p>}
                {company && company.length > 0 && (
                    <ul className="space-y-2">
                        {company.map((skill) => (
                            <CompanyRow
                                key={skill.name}
                                skill={skill}
                                busy={busy}
                                publishing={publishing}
                                onEditCompany={(target) => void act(() => onEditCompany?.(target) ?? Promise.resolve())}
                                onPublish={(name, notes) => void act(() => onPublish?.(name, notes) ?? Promise.resolve())}
                                onSetAdded={(target, added) => void act(() => onSetAdded?.(target, added) ?? Promise.resolve())}
                            />
                        ))}
                    </ul>
                )}
            </div>
        )
    }

    return (
        <div className="space-y-6 text-sm">
            {tabs}
            {pickers}
            <section className="space-y-3">
                <SectionHeading title="Your skills" count={listing ? `${personal.length}${limit ? ` of ${limit}` : ''}` : undefined}>
                    {personal.length > 0 && actions}
                </SectionHeading>
                {listing === null && !shown && <p className="text-xs text-ink-faint">Loading…</p>}
                {listing !== null && personal.length === 0 && (
                    <div className="flex flex-col items-center gap-3 rounded-lg border border-dashed border-line px-6 py-10 text-center">
                        <span className="flex size-10 items-center justify-center rounded-full bg-surface-sunken text-ink-muted">
                            <Icon name="bookmark" />
                        </span>
                        <div className="space-y-1">
                            <p className="font-medium">No skills of your own yet</p>
                            <p className="max-w-md text-xs text-ink-muted">
                                A skill is a procedure the agent follows when you send <span className="font-mono">/name</span>, or when it decides
                                the moment fits. Write one here, or import a Claude Code skill bundle — a folder with{' '}
                                <span className="font-mono">SKILL.md</span> and anything beside it, or a zip of one.
                            </p>
                        </div>
                        {actions}
                    </div>
                )}
                {atLimit && <p className="text-xs text-alert">You keep the most skills allowed ({limit}); delete one first.</p>}
                {alert}
                {notice && !shown && (
                    <p role="status" className="rounded-md border border-line bg-surface-sunken px-2.5 py-1.5 text-xs text-ink-muted" data-testid="skill-import-notice">
                        {notice}
                    </p>
                )}
                {personal.length > 0 && (
                    <ul className="space-y-2">
                        {personal.map((skill) => (
                            <SkillRow
                                key={skill.name}
                                skill={skill}
                                busy={busy}
                                onExport={onExport}
                                onDelete={onDelete}
                                onEdit={onEdit}
                                onPublish={publishing && onPublish && !company?.some((c) => c.name === skill.name && c.mine && c.draft) ? () => void act(() => onPublish(skill.name, '')) : undefined}
                            />
                        ))}
                    </ul>
                )}
                {personal.length > 0 && (
                    <p className="text-xs text-ink-faint">
                        Skills run with this agent’s own tools only — shell commands, hooks and scripts in a bundle are kept but never run.
                    </p>
                )}
            </section>
            {shipped.length > 0 && (
                <section className="space-y-3">
                    <SectionHeading title="Shipped with this agent" count={String(shipped.length)} />
                    <ul className="space-y-2">
                        {shipped.map((skill) => (
                            <SkillRow key={skill.name} skill={skill} busy={busy} onExport={onExport} onDelete={onDelete} onEdit={onEdit} />
                        ))}
                    </ul>
                </section>
            )}
        </div>
    )
}
