/**
 * SkillsPanel — the body of the "Skills" workspace panel, in four tabs: Marketplace (the company's
 * contributed skills, turned on one by one), Core (the company's core skills and the ones shipped
 * with this agent, on for everyone), Personal (the user's own) and Submissions (what the user sent
 * for review). For their own skills it writes, edits, imports and sends them for review; it marks a
 * skill with parts that will not run here (decision 6). "Open" on a row shows the skill's page
 * (`SkillPage`): its files, the on/off switch, Edit and Delete for the user's own. On a Submissions
 * row it shows the skill's Submission side (`ManagePage`) instead. A host without `onLoadSkill` has
 * no page: its rows keep the switch and the Details, Edit or Manage button.
 *
 * Every tab lists its skills in the same fixed slots, so the columns line up when the reader
 * switches tabs: the skill, two slots of text and one button, and the switch for a host without pages.
 *
 * Nothing here executes anything. Writing and editing happen in the drawer the plugin opens
 * (`SkillEditor`); this component only asks for it through `onEdit`.
 *
 * The surface around it — the right-hand sheet, Esc, focus — is the shell's `ShellSurface`,
 * mounted by the plugin in `index.tsx`; this component is the content alone, so a host with its
 * own shell can place it anywhere.
 */
import { useEffect, useId, useRef, useState, type KeyboardEvent, type ReactNode } from 'react'
import { Icon } from '@ragbits/agui-react'
import { ShellSurfaces, useToast } from '@ragbits/chat'
import {
    bundleFromPicked,
    DEFAULT_UI_TEXT,
    fileToBase64,
    isWebUrl,
    OPEN_SUBMISSION_STATES,
    suggestName,
    worksInLabel,
    worksInOf,
    type CompanySkill,
    type PublishCheck,
    type SkillDetail,
    type SkillFile,
    type SkillSummary,
    type SkillsListing,
    type SkillsUiText,
    type Submission,
} from './api'
import { WORKS_IN, type WorksIn } from './frontmatter'
import { Chip, type EditorTarget } from './SkillEditor'
import { capitalised, COMING_SOON, CONTROL_BORDER, coreLocked, FOCUS_RING, NARROW, Placeholder, ROW_BUTTON, shippedLocked, SOMEONE_ELSE, StatusBadge, Switch, SyncPill, WithTip } from './controls'
import { ManagePage } from './ManagePage'
import { SkillPage, type SkillNamespace, type SkillPageTarget, type VersionSide } from './SkillPage'
import { byInstalls, byName, companyStatus, latestSync, personalStatus, relativeTime } from './status'
import { PickDialog, SubmitDialog, type SubmitTarget } from './submit'

export type SkillsTab = 'marketplace' | 'core' | 'personal' | 'submissions'

export interface SkillsPanelProps {
    listing: SkillsListing | null
    error: string | null
    busy: boolean
    /** Both resolve to what the import became: a new skill, or the next revision of one by that name. */
    onImportZip: (zipBase64: string, name?: string) => Promise<SkillSummary>
    onImportFiles: (name: string, entries: { path: string; content_base64: string }[]) => Promise<SkillSummary>
    /** Open the editor drawer: a new skill, one of the user's own, or a shipped one read-only. */
    onEdit?: (target: EditorTarget) => void
    /** @deprecated Export on personal rows of a host without `onLoadSkill` or `onEdit`; use `onExportSkill`. */
    onExport?: (skill: SkillSummary) => Promise<void>
    /** Delete on a personal skill's page, or on its row for a host without `onLoadSkill` or `onEdit`; the editor has it too. */
    onDelete?: (skill: SkillSummary) => Promise<void>
    /** Whether the server can publish: without it Submissions shows a placeholder instead of its list. */
    publishing?: boolean
    /** The company skills; `null` until loaded (the panel asks through `onShowCompany`). */
    company?: CompanySkill[] | null
    /** The company list failed to load: Submissions' New says so instead of "loading". */
    companyFailed?: boolean
    /** Asked on opening and on each tab: pass a stable function, or every render fetches again. */
    onShowCompany?: () => void
    /**
     * Open the pull request: for a personal skill, or a new version of the author's company skill.
     * Resolving to the submission lets the toast name the pull request; an older host's `void` still works.
     */
    onPublish?: (name: string, notes: string) => Promise<Submission | void>
    /**
     * The server's dry run of a publish: why Submit would be refused, before the person tries. A host
     * that passes it gets the Submit dialog and the Submission view; without it Submissions keeps the
     * row Manage menu and the New menu that submits at once.
     */
    onCheckPublish?: (name: string) => Promise<PublishCheck>
    /** Make the author's working copy of a company skill and open it in the editor. */
    onEditCompany?: (skill: CompanySkill) => Promise<void>
    onSetAdded?: (skill: CompanySkill, added: boolean) => Promise<void>
    /** The open tab, for a host that shows something per tab (the subtitle); the panel keeps its own without it. */
    tab?: SkillsTab
    onTabChange?: (tab: SkillsTab) => void
    /** The deployment's words (`features.skills.ui`): app name, owners, review noun. */
    ui?: SkillsUiText
    /** The skill page shown instead of the tabs, for a host that puts its back link in its own title; the panel keeps its own without it. */
    page?: SkillPageTarget | null
    onPageChange?: (page: SkillPageTarget | null) => void
    /** The skill page's text and files; without `onLoadSkill` there is no page. */
    onLoadSkill?: (namespace: SkillNamespace, name: string) => Promise<SkillDetail>
    onLoadFile?: (namespace: SkillNamespace, name: string, path: string) => Promise<SkillFile>
    /** Download a skill as a zip, for the page's export rows. */
    onExportSkill?: (namespace: SkillNamespace, name: string) => Promise<void>
    /** Replace the caller's copy of their company skill with the marketplace version. */
    onPull?: (name: string) => Promise<void>
    /** Fork a company or shipped skill as a new personal skill; rejects with the reason it was refused. */
    onFork?: (namespace: 'company' | 'shipped', name: string, newName: string) => Promise<void>
    /** The widget's surfaces, for the skill page's modals. */
    shell?: ShellSurfaces
}

/** The back link's words: "Marketplace", "Core"… */
export const tabLabel = (tab: SkillsTab): string => TABS.find((entry) => entry.id === tab)?.label ?? tab

const TABS: { id: SkillsTab; label: string }[] = [
    { id: 'marketplace', label: 'Marketplace' },
    { id: 'core', label: 'Core' },
    { id: 'personal', label: 'Personal' },
    { id: 'submissions', label: 'Submissions' },
]

function defaultSubtitle(tab: SkillsTab, ui: SkillsUiText): string {
    switch (tab) {
        case 'marketplace':
            return `Skills shared by people in ${ui.organization}. Switch on the ones you want to use.`
        case 'core':
            return `Core skills come from the ${ui.core_owner} or with ${ui.app_name} itself, and are on for everyone.`
        case 'personal':
            return 'Only you can see and use personal skills.'
        case 'submissions':
            return `Submit a personal skill to share it with ${ui.organization}. A reviewer checks it first; the marketplace version stays until a change is merged.`
    }
}

/** The line under the panel's title, per tab; Personal says how to share only where submitting works. */
export function tabSubtitle(tab: SkillsTab, publishing: boolean, ui: SkillsUiText = DEFAULT_UI_TEXT): string {
    const line = ui.subtitles[tab] ?? defaultSubtitle(tab, ui)
    if (tab === 'personal' && publishing) return `${line} To share one with ${ui.organization}, submit it.`
    return line
}

// "Not published" for a skill submitted for the first time; a copy shows its `SyncPill` instead.
function SyncSlot({ name, firstPublish }: { name: string; firstPublish?: Submission | null }) {
    if (!firstPublish) return null
    const tip = firstPublish.state === 'closed' ? 'Only in Personal. A reviewer declined it, so it is not in the marketplace.' : 'Only in Personal until a reviewer merges it.'
    return (
        <WithTip text={tip} testId={`not-published-tip-${name}`}>
            {(describedBy) => (
                <button
                    type="button"
                    aria-describedby={describedBy}
                    className="inline-flex cursor-default whitespace-nowrap rounded-full border border-dashed border-ink-faint bg-paper px-2 py-0.5 text-xs text-ink-muted"
                    data-testid={`not-published-${name}`}
                >
                    Not published
                </button>
            )}
        </WithTip>
    )
}

interface MenuItem {
    label: string
    onSelect?: () => void
    /** A link instead of an action: opens in a new tab. */
    href?: string
    tone?: 'danger'
    /** Shown but does nothing: says why the list has nothing to offer, or why this entry cannot be picked. */
    disabled?: boolean
    /** A second, smaller line under the label. */
    detail?: string
    testId?: string
}

/**
 * A button that opens a short list of actions. Arrow keys move between them, Esc closes the
 * list and leaves the panel open: the list is marked as its own surface, so the shell's Esc
 * handler skips keys pressed inside it.
 */
function Menu({
    label,
    ariaLabel,
    items,
    width = NARROW,
    variant = 'light',
    size = 'sm',
    disabled,
    testId,
}: {
    label: ReactNode
    ariaLabel: string
    items: MenuItem[]
    width?: string
    variant?: string
    size?: 'sm' | 'md'
    disabled?: boolean
    testId?: string
}) {
    const [open, setOpen] = useState(false)
    const wrapRef = useRef<HTMLDivElement>(null)
    const triggerRef = useRef<HTMLButtonElement>(null)
    const listRef = useRef<HTMLDivElement>(null)
    const menuId = useId()

    useEffect(() => {
        if (!open) return
        listRef.current?.querySelector<HTMLElement>('[role="menuitem"]')?.focus()
        const onPointer = (event: MouseEvent) => {
            if (!wrapRef.current?.contains(event.target as Node)) setOpen(false)
        }
        document.addEventListener('mousedown', onPointer)
        return () => document.removeEventListener('mousedown', onPointer)
    }, [open])

    const close = () => {
        setOpen(false)
        triggerRef.current?.focus()
    }
    const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
        const entries = Array.from(listRef.current?.querySelectorAll<HTMLElement>('[role="menuitem"]') ?? [])
        const at = entries.indexOf(document.activeElement as HTMLElement)
        const move = (to: number) => {
            event.preventDefault()
            entries[(to + entries.length) % entries.length]?.focus()
        }
        if (event.key === 'ArrowDown') move(at + 1)
        else if (event.key === 'ArrowUp') move(at - 1)
        else if (event.key === 'Home') move(0)
        else if (event.key === 'End') move(entries.length - 1)
        else if (event.key === 'Escape') {
            event.preventDefault()
            close()
        } else if (event.key === 'Tab') setOpen(false)
    }
    const itemClass = (item: MenuItem) =>
        `block w-full px-3 py-1.5 text-left text-sm hover:bg-surface-sunken focus:bg-surface-sunken focus:outline-none ${
            item.disabled ? 'cursor-not-allowed text-ink-faint' : item.tone === 'danger' ? 'text-alert' : 'text-ink'
        }`

    return (
        <div ref={wrapRef} className="relative inline-flex">
            <button
                ref={triggerRef}
                type="button"
                onClick={() => setOpen((was) => !was)}
                onKeyDown={(event) => {
                    if (event.key === 'ArrowDown' && !open) {
                        event.preventDefault()
                        setOpen(true)
                    }
                }}
                disabled={disabled}
                aria-haspopup="menu"
                aria-expanded={open}
                aria-controls={open ? menuId : undefined}
                aria-label={ariaLabel}
                className={`agui-button ${width}`}
                data-variant={variant}
                data-size={size === 'sm' ? 'sm' : undefined}
                data-testid={testId}
            >
                {label} <Icon name="chevron-down" />
            </button>
            {open && (
                <div
                    ref={listRef}
                    id={menuId}
                    role="menu"
                    aria-label={ariaLabel}
                    data-surface="menu"
                    onKeyDown={onKeyDown}
                    className="absolute right-0 top-full z-10 mt-1 min-w-44 rounded-md border border-line bg-paper py-1 shadow-lg"
                >
                    {items.map((item) =>
                        item.href ? (
                            <a key={item.label} role="menuitem" tabIndex={-1} href={item.href} target="_blank" rel="noreferrer" onClick={close} className={itemClass(item)} data-testid={item.testId}>
                                {item.label}
                            </a>
                        ) : (
                            <button
                                key={item.label}
                                type="button"
                                role="menuitem"
                                tabIndex={-1}
                                aria-disabled={item.disabled || undefined}
                                onClick={() => {
                                    if (item.disabled) return
                                    close()
                                    item.onSelect?.()
                                }}
                                className={itemClass(item)}
                                data-testid={item.testId}
                            >
                                {item.label}
                                {item.detail && <span className="block text-xs text-ink-faint">{item.detail}</span>}
                            </button>
                        )
                    )}
                </div>
            )}
        </div>
    )
}

/** The Skill slot: the name in bold with its chips, and the description on one line. */
function SkillCell({ title, description, badges }: { title: string; description: string; badges?: ReactNode }) {
    return (
        <>
            <div className="flex min-w-0 items-center gap-2">
                <span className="truncate font-semibold">{title}</span>
                {badges}
            </div>
            <p className="mt-0.5 truncate text-sm text-ink-muted" title={description}>
                {description}
            </p>
        </>
    )
}

/** Marks a personal or shipped skill with parts that will not run here; the parts are in its tooltip. */
function NotRunChip({ skill }: { skill: SkillSummary }) {
    const executes = skill.unavailable.filter((item) => item.executes)
    if (executes.length === 0) return null
    return (
        <WithTip text={executes.map((item) => `Not run here: ${item.detail}`).join('\n')} align="left" testId={`not-run-tip-${skill.name}`}>
            {(describedBy) => (
                <button type="button" aria-describedby={describedBy} className="inline-flex cursor-default" data-testid={`not-run-${skill.name}`}>
                    <Chip tone="alert">parts not run</Chip>
                </button>
            )}
        </WithTip>
    )
}

/** How many people added a contrib skill; nothing for none, or from a server that does not count. */
function Installs({ skill }: { skill: CompanySkill }) {
    const installs = skill.counts?.installs
    if (!installs) return null
    return (
        <span className="shrink-0 text-xs text-ink-faint" data-testid={`installs-${skill.name}`}>
            {installs} {installs === 1 ? 'install' : 'installs'}
        </span>
    )
}

/** One row in the fixed slots every tab shares; an empty slot keeps its width. A `toggle` slot is only there for a host without pages. */
function Row({ testId, tier, skill, a, b, button, toggle }: { testId: string; tier?: string; skill: ReactNode; a?: ReactNode; b?: ReactNode; button?: ReactNode; toggle?: ReactNode }) {
    if (toggle === undefined) {
        return (
            <li className="grid grid-cols-[minmax(0,1fr)_160px_172px_102px] items-center gap-4 py-3" data-testid={testId} data-tier={tier}>
                <div className="min-w-0">{skill}</div>
                <div className="min-w-0 truncate text-ink-muted">{a}</div>
                <div className="min-w-0 text-xs text-ink-faint">{b}</div>
                <div className="flex justify-end">{button}</div>
            </li>
        )
    }
    return (
        <li className="grid grid-cols-[minmax(0,1fr)_160px_172px_102px_64px] items-center gap-4 py-3" data-testid={testId} data-tier={tier}>
            <div className="min-w-0">{skill}</div>
            <div className="min-w-0 truncate text-ink-muted">{a}</div>
            <div className="min-w-0 text-xs text-ink-faint">{b}</div>
            <div>{button}</div>
            <div className="flex justify-end">{toggle}</div>
        </li>
    )
}

function Rows({ label, children }: { label: string; children: ReactNode }) {
    return (
        <ul aria-label={label} className="divide-y divide-line border-y border-line text-sm">
            {children}
        </ul>
    )
}

function Updated({ name, at }: { name: string; at: string | null | undefined }) {
    if (!at) return null
    return <span data-testid={`updated-${name}`}>Updated {relativeTime(at)}</span>
}

/** Opens a skill's page. */
function OpenButton({ namespace, name, onOpen }: { namespace: SkillNamespace; name: string; onOpen: () => void }) {
    return (
        <button
            type="button"
            onClick={onOpen}
            className={`agui-button ${ROW_BUTTON}`}
            data-variant="bordered"
            aria-label={`Open ${name}`}
            data-testid={`open-${name}`}
            data-opens={pageKey({ namespace, name })}
        >
            Open
        </button>
    )
}

/** Details of a company skill, for a host without pages: the server has no view of one there. */
function CompanyDetails({ skill }: { skill: CompanySkill }) {
    return <Placeholder label="Details" ariaLabel={`Details of ${skill.name}`} width={ROW_BUTTON} variant="bordered" size="md" testId={`details-${skill.name}`} />
}

const pageKey = (page: Pick<SkillPageTarget, 'namespace' | 'name'>) => `${page.namespace}/${page.name}`

type OnOff = 'all' | 'on' | 'off'

interface Filters {
    query: string
    onOff: OnOff
    owner: 'anyone' | 'me'
    worksIn: 'any' | WorksIn
    /** One tag, or `''` for any. */
    tag: string
}

const NO_FILTERS: Filters = { query: '', onOff: 'all', owner: 'anyone', worksIn: 'any', tag: '' }

function matches(filters: Filters, row: { name: string; description: string; on: boolean; mine: boolean; worksIn: WorksIn; tags: readonly string[] }): boolean {
    const query = filters.query.trim().toLowerCase()
    if (query && !row.name.toLowerCase().includes(query) && !row.description.toLowerCase().includes(query)) return false
    if (filters.onOff !== 'all' && row.on !== (filters.onOff === 'on')) return false
    if (filters.owner === 'me' && !row.mine) return false
    if (filters.worksIn !== 'any' && row.worksIn !== filters.worksIn) return false
    if (filters.tag !== '' && !row.tags.includes(filters.tag)) return false
    return true
}

const SELECT = `rounded-md border ${CONTROL_BORDER} bg-surface px-2 py-1 text-xs ${FOCUS_RING}`

type MarketSort = 'name' | 'popularity'

/** The order of the marketplace; votes are listed but cannot be picked until the server counts them. */
function SortSelect({ sort, onChange }: { sort: MarketSort; onChange: (sort: MarketSort) => void }) {
    const id = useId()
    return (
        <span className="flex items-center gap-1.5 text-xs text-ink-muted">
            <label htmlFor={id}>Sort by:</label>
            <select id={id} value={sort} onChange={(event) => onChange(event.target.value as MarketSort)} className={SELECT} data-testid="sort-marketplace">
                <option value="name">Name</option>
                <option value="popularity">Popularity</option>
                <option value="votes" disabled>
                    Votes ({COMING_SOON.toLowerCase()})
                </option>
            </select>
        </span>
    )
}

function Toolbar({
    filters,
    onChange,
    searchLabel,
    appName,
    onOffNote,
    tags,
    owner,
    children,
}: {
    filters: Filters
    onChange: (filters: Filters) => void
    searchLabel: string
    appName: string
    onOffNote?: string
    /** The configured tags; none hides the Tags filter. */
    tags: readonly string[]
    owner?: boolean
    children?: ReactNode
}) {
    const ownerId = useId()
    const worksInId = useId()
    const tagId = useId()
    return (
        <div className="flex flex-wrap items-center gap-2">
            <label
                className={`flex w-[272px] items-center gap-1.5 rounded-md border ${CONTROL_BORDER} bg-surface px-2 py-1 text-ink-faint focus-within:outline-2 focus-within:outline-offset-2 focus-within:outline-accent`}
            >
                <Icon name="search" />
                <input
                    type="search"
                    value={filters.query}
                    onChange={(event) => onChange({ ...filters, query: event.target.value })}
                    placeholder="Search by name or description"
                    aria-label={searchLabel}
                    className="min-w-0 flex-1 bg-transparent text-xs text-ink outline-none"
                />
            </label>
            <WithTip text={`On and Off apply to ${appName} only.${onOffNote ? ` ${onOffNote}` : ''}`} side="below" align="left" testId="on-off-tip">
                {(describedBy) => (
                    <div role="group" aria-label="Show" aria-describedby={describedBy} className={`inline-flex gap-0.5 rounded-md border ${CONTROL_BORDER} p-0.5`}>
                        {(['all', 'on', 'off'] as const).map((value) => (
                            <button key={value} type="button" aria-pressed={filters.onOff === value} onClick={() => onChange({ ...filters, onOff: value })} className="agui-button" data-variant="light" data-size="sm">
                                {value === 'all' ? 'All' : value === 'on' ? 'On' : 'Off'}
                            </button>
                        ))}
                    </div>
                )}
            </WithTip>
            {owner && (
                <span className="flex items-center gap-1.5 text-xs text-ink-muted">
                    <label htmlFor={ownerId}>Owner:</label>
                    <select id={ownerId} value={filters.owner} onChange={(event) => onChange({ ...filters, owner: event.target.value as Filters['owner'] })} className={SELECT}>
                        <option value="anyone">Anyone</option>
                        <option value="me">Me</option>
                    </select>
                </span>
            )}
            <span className="flex items-center gap-1.5 text-xs text-ink-muted">
                <label htmlFor={worksInId}>Works in:</label>
                <select id={worksInId} value={filters.worksIn} onChange={(event) => onChange({ ...filters, worksIn: event.target.value as Filters['worksIn'] })} className={SELECT} data-testid="filter-works-in">
                    <option value="any">Any</option>
                    {WORKS_IN.map((value) => (
                        <option key={value} value={value}>
                            {worksInLabel(value, appName)}
                        </option>
                    ))}
                </select>
            </span>
            {tags.length > 0 && (
                <span className="flex items-center gap-1.5 text-xs text-ink-muted">
                    <label htmlFor={tagId}>Tags:</label>
                    <select id={tagId} value={filters.tag} onChange={(event) => onChange({ ...filters, tag: event.target.value })} className={SELECT} data-testid="filter-tag">
                        <option value="">Any</option>
                        {tags.map((tag) => (
                            <option key={tag} value={tag}>
                                {tag}
                            </option>
                        ))}
                    </select>
                </span>
            )}
            <div className="ml-auto flex items-center gap-1.5">{children}</div>
        </div>
    )
}

function Empty({ children }: { children: ReactNode }) {
    return <p className="py-3 text-xs text-ink-muted">{children}</p>
}

const NO_MATCH = 'No skills match these filters.'

/** The author's draft of a new version, for a host without the publish check: notes and the button that sends it. */
function DraftNotes({ skill, busy, onPublish, onCancel }: { skill: CompanySkill; busy: boolean; onPublish: (notes: string) => void; onCancel: () => void }) {
    const [notes, setNotes] = useState('')
    return (
        <form
            className="mt-2 flex items-center gap-2"
            onSubmit={(event) => {
                event.preventDefault()
                if (!busy) onPublish(notes.trim())
            }}
        >
            <input
                type="text"
                autoFocus
                value={notes}
                onChange={(event) => setNotes(event.target.value)}
                placeholder="What changed?"
                aria-label={`What changed in ${skill.name}`}
                data-testid={`notes-${skill.name}`}
                className={`min-w-0 flex-1 rounded-md border ${CONTROL_BORDER} bg-surface px-2 py-1 text-xs ${FOCUS_RING}`}
            />
            <button type="submit" disabled={busy} className="agui-button" data-variant="solid" data-size="sm" data-testid={`publish-version-${skill.name}`}>
                Publish new version
            </button>
            <button type="button" onClick={onCancel} className="agui-button" data-variant="light" data-size="sm">
                Cancel
            </button>
        </form>
    )
}

/** What the row Manage menu offers on the caller's own company skill, for a host without the publish check. */
function companyItems(skill: CompanySkill, publishing: boolean, reviewNoun: string, onEditCompany: () => void, onSubmitVersion: () => void): MenuItem[] {
    const items: MenuItem[] = []
    if (publishing && !skill.draft) items.push({ label: 'Edit', onSelect: onEditCompany, testId: `edit-company-${skill.name}` })
    // The author may submit into their own pull request again unless it waits for a reviewer or is merged.
    const inReview = skill.submission?.state === 'open' || skill.submission?.state === 'merged'
    if (publishing && skill.draft && !inReview) items.push({ label: 'Submit new version', onSelect: onSubmitVersion, testId: `submit-version-${skill.name}` })
    if (skill.submission && isWebUrl(skill.submission.url)) items.push({ label: `Open ${reviewNoun}`, href: skill.submission.url, testId: `pull-request-${skill.name}` })
    return items
}

/** What the row Manage menu offers on a personal skill sent for its first review, for a host without the publish check. */
function firstPublishItems(skill: SkillSummary, submission: Submission, reviewNoun: string, onEdit: SkillsPanelProps['onEdit']): MenuItem[] {
    const items: MenuItem[] = []
    if (onEdit) items.push({ label: 'Edit', onSelect: () => onEdit({ kind: 'edit', skill }), testId: `edit-${skill.name}` })
    if (isWebUrl(submission.url)) items.push({ label: `Open ${reviewNoun}`, href: submission.url, testId: `pull-request-${skill.name}` })
    return items
}

/** A row of Submissions: the user's company skill, or a personal skill sent for its first review. */
type SubmissionRow = { kind: 'company'; skill: CompanySkill } | { kind: 'first'; skill: SkillSummary; submission: Submission }

/** The panel alone — the tabs, lists and the import controls — for hosts with their own shell. */
export function SkillsPanel({
    listing,
    error,
    busy,
    onImportZip,
    onImportFiles,
    onEdit,
    onExport,
    onDelete,
    publishing = false,
    company = null,
    companyFailed = false,
    onShowCompany,
    onPublish,
    onCheckPublish,
    onEditCompany,
    onSetAdded,
    tab: shownTab,
    onTabChange,
    ui = DEFAULT_UI_TEXT,
    page: shownPage,
    onPageChange,
    onLoadSkill,
    onLoadFile,
    onExportSkill,
    onPull,
    onFork,
    shell,
}: SkillsPanelProps) {
    const [ownTab, setOwnTab] = useState<SkillsTab>('marketplace')
    const tab = shownTab ?? ownTab
    const [ownPage, setOwnPage] = useState<SkillPageTarget | null>(null)
    const page = shownPage !== undefined ? shownPage : ownPage
    const openPage = (next: SkillPageTarget | null) => {
        setOwnPage(next)
        onPageChange?.(next)
    }
    // The page and the list replace each other, so focus would fall to the document: it goes to the
    // page's title on opening, and back to the row's Open on returning, whoever closed the page.
    const rootRef = useRef<HTMLDivElement>(null)
    // The Submission side of a skill is a page of its own, though it shares the row's Open.
    const managing = page?.view === 'manage'
    const shownKey = page && (managing || onLoadSkill) ? pageKey(page) : null
    const last = useRef<{ key: string | null; managing: boolean }>({ key: null, managing: false })
    useEffect(() => {
        const before = last.current
        last.current = { key: shownKey, managing }
        if (shownKey === before.key && managing === before.managing) return
        const root = rootRef.current
        if (shownKey) root?.querySelector<HTMLElement>('[data-page-title]')?.focus()
        else if (before.key) Array.from(root?.querySelectorAll<HTMLElement>('[data-opens]') ?? []).find((button) => button.dataset.opens === before.key)?.focus()
    }, [shownKey, managing])
    const [personalFilters, setPersonalFilters] = useState<Filters>(NO_FILTERS)
    const [marketFilters, setMarketFilters] = useState<Filters>(NO_FILTERS)
    const [marketSort, setMarketSort] = useState<MarketSort>('name')
    const [picking, setPicking] = useState(false)
    const [versionNotesFor, setVersionNotesFor] = useState<string | null>(null)
    const [deleteFor, setDeleteFor] = useState<string | null>(null)
    const [submitting, setSubmitting] = useState<{ name: string; fromPick: boolean } | null>(null)
    const [ownShell] = useState(() => new ShellSurfaces())
    const surfaces = shell ?? ownShell
    const { notify } = useToast()
    const [localError, setLocalError] = useState<string | null>(null)
    const [notice, setNotice] = useState<string | null>(null)
    const zipRef = useRef<HTMLInputElement>(null)
    const dirRef = useRef<HTMLInputElement>(null)
    const tabsId = useId()

    const selectTab = (next: SkillsTab) => {
        setLocalError(null)
        setNotice(null)
        setDeleteFor(null)
        setVersionNotesFor(null)
        setOwnTab(next)
        onTabChange?.(next)
    }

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
    // A rejected action says why in the panel's own alert.
    const act = async (work: () => Promise<void>): Promise<boolean> => {
        setLocalError(null)
        setNotice(null)
        try {
            await work()
            return true
        } catch (caught) {
            setLocalError(caught instanceof Error ? caught.message : String(caught))
            return false
        }
    }
    // Personal and Submissions need the company list too: which skills are the caller's own lives there.
    useEffect(() => {
        onShowCompany?.()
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

    const shipped = byName(listing?.skills.filter((skill) => skill.namespace === 'shipped') ?? [])
    const personal = byName(listing?.skills.filter((skill) => skill.namespace === 'personal') ?? [])
    const core = company ? byName(company.filter((skill) => skill.tier === 'core')) : null
    const market = company ? (marketSort === 'popularity' ? byInstalls : byName)(company.filter((skill) => skill.tier === 'contrib')) : null
    // A copy is a personal skill named like one of the caller's own company skills; it shows its
    // sync pill instead of when it was updated, and nothing from a server that does not send it.
    const ownCompany = (name: string) => company?.find((entry) => entry.name === name && entry.mine) ?? null
    const syncOf = (name: string): ReactNode => {
        const own = ownCompany(name)
        const copy = personal.find((entry) => entry.name === name)
        return own && copy?.sync ? <SyncPill name={name} sync={copy.sync} version={own.version} /> : null
    }
    // Merged first submissions are left out: the skill shows up as a company row after the next sync.
    const submissions: SubmissionRow[] | null =
        company && listing
            ? byName([
                  ...company.filter((skill) => skill.mine).map((skill): SubmissionRow & { name: string } => ({ kind: 'company', skill, name: skill.name })),
                  ...personal.flatMap((skill): (SubmissionRow & { name: string })[] =>
                      skill.submission && skill.submission.state !== 'merged' && !company.some((entry) => entry.name === skill.name)
                          ? [{ kind: 'first', skill, submission: skill.submission, name: skill.name }]
                          : []
                  ),
              ])
            : null
    const limit = listing?.limits.max_personal_skills
    const atLimit = listing !== null && limit !== undefined && personal.length >= limit
    const shown = localError ?? error
    const synced = company ? latestSync(company) : null

    const counts: Record<SkillsTab, number | undefined> = {
        marketplace: market?.length,
        core: core === null ? undefined : core.length + shipped.length,
        personal: listing ? personal.length : undefined,
        submissions: publishing ? submissions?.length : undefined,
    }

    // A host written before the skill page passes no `onLoadSkill`: its rows keep their own actions and switch.
    const openButton = onLoadSkill && ((namespace: SkillNamespace, name: string) => <OpenButton namespace={namespace} name={name} onOpen={() => openPage({ namespace, name, from: tab })} />)
    const setAdded = (target: CompanySkill, added: boolean) => void act(() => onSetAdded?.(target, added) ?? Promise.resolve())
    const manager = (namespace: 'company' | 'personal', name: string) => () => openPage({ namespace, name, from: 'submissions', view: 'manage' })
    // A host without the publish check keeps the Submissions tab it had: rows with Manage, and New as a menu.
    const legacySubmit = onCheckPublish === undefined
    const publish = (name: string, notes: string) =>
        act(async () => {
            await onPublish?.(name, notes)
        })
    // Personal skills not in the marketplace and not waiting for a reviewer or merged; changes requested
    // or failed checks are fixed by submitting again.
    const submittable = company
        ? personal.filter((skill) => !company.some((entry) => entry.name === skill.name) && !['open', 'merged'].includes(skill.submission?.state ?? ''))
        : []
    // The server refuses to publish a skill with parts that would run code: listed, but not offered.
    const submitItems: MenuItem[] = submittable.map((skill) =>
        skill.unavailable.some((item) => item.executes)
            ? { label: `/${skill.menu_name}`, detail: 'Has parts that would run code', disabled: true, testId: `submit-${skill.name}` }
            : { label: `/${skill.menu_name}`, onSelect: () => void publish(skill.name, ''), testId: `submit-${skill.name}` }
    )
    // What the Submit dialog says: a new version of the caller's own company skill, or a first
    // submission; and the pull request it updates, when one of theirs is still open.
    const submitTarget = (name: string): SubmitTarget => {
        const own = ownCompany(name)
        const pull = personal.find((entry) => entry.name === name)?.submission ?? own?.submission ?? null
        return {
            name,
            kind: own ? 'version' : 'publish',
            version: own?.version ?? null,
            openPull: pull && OPEN_SUBMISSION_STATES.includes(pull.state) ? pull : null,
        }
    }
    const submit = async (target: SubmitTarget, notes: string) => {
        if (!onPublish) return
        setLocalError(null)
        const opened = await onPublish(target.name, notes)
        setSubmitting(null)
        if (!opened) {
            notify(`${capitalised(ui.review_noun)} ${target.openPull ? 'updated' : 'opened'}.`)
            return
        }
        const updated = target.openPull !== null && target.openPull.number === opened.number
        notify(`${capitalised(ui.review_noun)} #${opened.number} ${updated ? 'updated' : 'opened'}.`)
    }

    const alert = shown && (
        <p role="alert" className="rounded-md border border-alert bg-alert-soft px-2.5 py-1.5 text-xs text-alert">
            {shown}
        </p>
    )
    const loading = <p className="text-xs text-ink-faint">Loading…</p>

    const limitReason = `You keep the most skills allowed (${limit}); delete one first.`
    const importButton = atLimit ? (
        <Placeholder label="Import" reason={limitReason} variant="bordered" testId="personal-import" />
    ) : (
        <Menu
            label="Import"
            ariaLabel="Import a skill"
            variant="bordered"
            disabled={busy}
            testId="personal-import"
            items={[
                { label: 'Import zip', onSelect: () => zipRef.current?.click(), testId: 'import-zip' },
                { label: 'Import folder', onSelect: () => dirRef.current?.click(), testId: 'import-folder' },
            ]}
        />
    )
    const newButton = !onEdit ? (
        <Placeholder label="New" variant="solid" testId="personal-new" />
    ) : atLimit ? (
        <Placeholder label="New" reason={limitReason} variant="solid" testId="personal-new" />
    ) : (
        <button type="button" onClick={() => onEdit({ kind: 'new' })} disabled={busy} className={`agui-button ${NARROW}`} data-variant="solid" data-size="sm" data-testid="personal-new">
            <Icon name="plus" /> New
        </button>
    )
    const submitButton =
        !publishing || !onPublish ? (
            <Placeholder label="New" variant="solid" testId="submissions-submit" />
        ) : company === null ? (
            <Placeholder
                label="New"
                reason={companyFailed ? 'Could not load the marketplace. Use Refresh to try again.' : 'Loading the skills you can submit.'}
                variant="solid"
                testId="submissions-submit"
            />
        ) : legacySubmit ? (
            <Menu
                label="New"
                ariaLabel="New submission"
                variant="solid"
                disabled={busy}
                testId="submissions-submit"
                items={submitItems.length > 0 ? submitItems : [{ label: 'No personal skills to submit', disabled: true, testId: 'submit-none' }]}
            />
        ) : (
            <button
                type="button"
                onClick={() => setPicking(true)}
                disabled={busy}
                aria-haspopup="dialog"
                aria-label="New submission"
                className={`agui-button ${NARROW}`}
                data-variant="solid"
                data-size="sm"
                data-testid="submissions-submit"
            >
                New
            </button>
        )

    const header = (
        <div className="flex flex-wrap items-center justify-between gap-2">
            <div role="tablist" aria-label="Skills" className="flex gap-1">
                {TABS.map(({ id, label }) => (
                    <button
                        key={id}
                        id={`${tabsId}-${id}`}
                        type="button"
                        role="tab"
                        aria-selected={tab === id}
                        aria-controls={`${tabsId}-panel`}
                        onClick={() => selectTab(id)}
                        className="agui-button"
                        data-variant={tab === id ? 'solid' : 'light'}
                        data-size="sm"
                        data-testid={`tab-${id}`}
                    >
                        {label}
                        {counts[id] !== undefined && <span className="text-xs opacity-70" data-testid={`tab-count-${id}`}>{counts[id]}</span>}
                    </button>
                ))}
            </div>
            <div className="ml-auto flex items-center gap-2" data-testid="tab-actions">
                {tab === 'personal' ? (
                    <>
                        {importButton}
                        {newButton}
                    </>
                ) : (
                    <>
                        {synced && (
                            <span className="text-xs text-ink-faint" data-testid="company-synced">
                                Synced {relativeTime(synced)}
                            </span>
                        )}
                        {onShowCompany && (
                            <button type="button" onClick={onShowCompany} disabled={busy} className="agui-button" data-variant="bordered" data-size="sm" data-testid="skills-refresh">
                                <Icon name="refresh" /> Refresh
                            </button>
                        )}
                        {tab === 'submissions' && submitButton}
                    </>
                )}
            </div>
        </div>
    )

    let body: ReactNode
    if (tab === 'core') {
        // Shipped skills do not wait for the company list: they stay reachable when it fails.
        const rows = byName([
            ...(core ?? []).map((skill) => ({
                name: skill.name,
                row: (
                    <Row
                        key={`core-${skill.name}`}
                        testId={`company-skill-${skill.name}`}
                        tier={skill.tier}
                        skill={<SkillCell title={`/${skill.name}`} description={skill.description} />}
                        a={ui.core_owner}
                        b={<Updated name={skill.name} at={skill.updated_at ?? skill.synced_at} />}
                        button={openButton ? openButton('company', skill.name) : <CompanyDetails skill={skill} />}
                        toggle={openButton ? undefined : <Switch name={skill.name} on locked={coreLocked(ui)} />}
                    />
                ),
            })),
            ...shipped.map((skill) => ({
                name: skill.name,
                row: (
                    <Row
                        key={`shipped-${skill.name}`}
                        testId={`skill-shipped-${skill.name}`}
                        skill={<SkillCell title={`/${skill.menu_name}`} description={skill.description} badges={<NotRunChip skill={skill} />} />}
                        a={ui.shipped_owner}
                        button={
                            openButton ? (
                                openButton('shipped', skill.name)
                            ) : onEdit ? (
                                <button type="button" onClick={() => onEdit({ kind: 'view', skill })} className={`agui-button ${ROW_BUTTON}`} data-variant="bordered" aria-label={`Details of ${skill.name}`}>
                                    Details
                                </button>
                            ) : (
                                <Placeholder label="Details" ariaLabel={`Details of ${skill.name}`} width={ROW_BUTTON} variant="bordered" size="md" testId={`details-${skill.name}`} />
                            )
                        }
                        toggle={openButton ? undefined : <Switch name={skill.name} on locked={shippedLocked(ui)} />}
                    />
                ),
            })),
        ])
        body = (
            <>
                {rows.length > 0 && <Rows label="Core skills">{rows.map(({ row }) => row)}</Rows>}
                {core === null && !shown && loading}
                {core !== null && rows.length === 0 && <Empty>No core skills yet.</Empty>}
            </>
        )
    } else if (tab === 'marketplace') {
        const rows =
            market?.filter((skill) =>
                matches(marketFilters, { name: skill.name, description: skill.description, on: skill.added, mine: skill.mine, worksIn: worksInOf(skill), tags: skill.tags ?? [] })
            ) ?? []
        body = (
            <>
                <Toolbar filters={marketFilters} onChange={setMarketFilters} searchLabel="Search the marketplace" appName={ui.app_name} onOffNote={ui.on_off_note} tags={ui.tags ?? []} owner>
                    <SortSelect sort={marketSort} onChange={setMarketSort} />
                </Toolbar>
                {market === null ? (
                    !shown && loading
                ) : market.length === 0 ? (
                    <Empty>No marketplace skills yet.</Empty>
                ) : rows.length === 0 ? (
                    <Empty>{NO_MATCH}</Empty>
                ) : (
                    <Rows label="Marketplace skills">
                        {rows.map((skill) => (
                            <Row
                                key={skill.name}
                                testId={`company-skill-${skill.name}`}
                                tier={skill.tier}
                                skill={<SkillCell title={`/${skill.name}`} description={skill.description} badges={<Installs skill={skill} />} />}
                                a={<span data-testid={`owner-${skill.name}`}>{skill.mine ? 'You' : (skill.author.display_name ?? SOMEONE_ELSE)}</span>}
                                b={skill.mine ? syncOf(skill.name) : <Updated name={skill.name} at={skill.updated_at ?? skill.synced_at} />}
                                button={openButton ? openButton('company', skill.name) : <CompanyDetails skill={skill} />}
                                toggle={openButton ? undefined : <Switch name={skill.name} on={skill.added} busy={busy} onChange={(on) => setAdded(skill, on)} />}
                            />
                        ))}
                    </Rows>
                )}
            </>
        )
    } else if (tab === 'personal') {
        // Personal skills are all on today, so Off shows the empty result.
        const rows = personal.filter((skill) =>
            matches(personalFilters, { name: skill.name, description: skill.description, on: true, mine: true, worksIn: worksInOf(skill), tags: skill.tags ?? [] })
        )
        body = (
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
                <Toolbar filters={personalFilters} onChange={setPersonalFilters} searchLabel="Search personal skills" appName={ui.app_name} onOffNote={ui.on_off_note} tags={ui.tags ?? []}>
                    {listing && limit ? (
                        <span className="text-xs text-ink-faint" data-testid="personal-limit">
                            {personal.length} of {limit} personal skills
                        </span>
                    ) : null}
                </Toolbar>
                {atLimit && <p className="text-xs text-alert">You keep the most skills allowed ({limit}); delete one first.</p>}
                {notice && !shown && (
                    <p role="status" className="rounded-md border border-line bg-surface-sunken px-2.5 py-1.5 text-xs text-ink-muted" data-testid="skill-import-notice">
                        {notice}
                    </p>
                )}
                {listing === null && !shown && loading}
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
                    </div>
                )}
                {personal.length > 0 && rows.length === 0 && <Empty>{NO_MATCH}</Empty>}
                {rows.length > 0 && (
                    <Rows label="Personal skills">
                        {rows.map((skill) => (
                            <Row
                                key={skill.name}
                                testId={`skill-personal-${skill.name}`}
                                skill={
                                    <>
                                        <SkillCell title={`/${skill.menu_name}`} description={skill.description} badges={<NotRunChip skill={skill} />} />
                                        {!openButton && deleteFor === skill.name && onDelete && (
                                            <span className="mt-2 inline-flex items-center gap-1.5">
                                                <button
                                                    type="button"
                                                    onClick={() => void act(() => onDelete(skill)).finally(() => setDeleteFor(null))}
                                                    disabled={busy}
                                                    className={`agui-button ${NARROW}`}
                                                    data-variant="solid"
                                                    data-tone="danger"
                                                    data-size="sm"
                                                    aria-label={`Confirm delete ${skill.name}`}
                                                >
                                                    Delete
                                                </button>
                                                <button type="button" autoFocus onClick={() => setDeleteFor(null)} className={`agui-button ${NARROW}`} data-variant="light" data-size="sm">
                                                    Keep
                                                </button>
                                            </span>
                                        )}
                                    </>
                                }
                                b={ownCompany(skill.name) ? syncOf(skill.name) : <Updated name={skill.name} at={skill.updated_at} />}
                                button={
                                    openButton ? (
                                        openButton('personal', skill.name)
                                    ) : onEdit ? (
                                        <button type="button" onClick={() => onEdit({ kind: 'edit', skill })} disabled={busy} className={`agui-button ${ROW_BUTTON}`} data-variant="bordered" aria-label={`Edit ${skill.name}`} data-testid={`edit-${skill.name}`}>
                                            Edit
                                        </button>
                                    ) : onExport || onDelete ? (
                                        <Menu
                                            label="Manage"
                                            ariaLabel={`Manage ${skill.name}`}
                                            width={ROW_BUTTON}
                                            variant="bordered"
                                            size="md"
                                            disabled={busy}
                                            testId={`manage-${skill.name}`}
                                            items={[
                                                ...(onExport ? [{ label: 'Export', onSelect: () => void act(() => onExport(skill)), testId: `export-${skill.name}` }] : []),
                                                ...(onDelete ? [{ label: 'Delete', onSelect: () => setDeleteFor(skill.name), tone: 'danger' as const, testId: `delete-${skill.name}` }] : []),
                                            ]}
                                        />
                                    ) : (
                                        <Placeholder label="Edit" ariaLabel={`Edit ${skill.name}`} width={ROW_BUTTON} variant="bordered" size="md" testId={`edit-${skill.name}`} />
                                    )
                                }
                                // Personal skills are always on; the switch is locked until the API can switch them off.
                                toggle={openButton ? undefined : <Switch name={skill.name} on locked="Switching personal skills off is coming soon." />}
                            />
                        ))}
                    </Rows>
                )}
            </>
        )
    } else {
        body = (
            <>
                {!publishing ? (
                    <div className="flex flex-col items-center gap-1 rounded-lg border border-dashed border-line px-6 py-10 text-center" data-testid="submissions-unavailable">
                        <p className="font-medium">Submitting is not available here yet</p>
                        <p className="max-w-md text-xs text-ink-muted">
                            We are working on it. Until then, your skills stay in Personal, and the marketplace shows the skills already shared in {ui.organization}.
                        </p>
                    </div>
                ) : submissions === null ? (
                    !shown && loading
                ) : submissions.length === 0 ? (
                    <Empty>No submissions yet.</Empty>
                ) : (
                    <Rows label="Submissions">
                        {submissions.map((row) => {
                            const name = row.skill.name
                            const isCompany = row.kind === 'company'
                            const items = !legacySubmit
                                ? []
                                : row.kind === 'company'
                                  ? companyItems(row.skill, publishing, ui.review_noun, () => void act(() => onEditCompany?.(row.skill) ?? Promise.resolve()), () => setVersionNotesFor(name))
                                  : firstPublishItems(row.skill, row.submission, ui.review_noun, onEdit)
                            const legacyButton =
                                items.length === 0 ? (
                                    <Placeholder label="Manage" reason="Nothing to do with this skill here yet." ariaLabel={`Manage ${name}`} width={ROW_BUTTON} variant="bordered" size="md" testId={`manage-${name}`} />
                                ) : (
                                    <Menu label="Manage" ariaLabel={`Manage ${name}`} items={items} width={ROW_BUTTON} variant="bordered" size="md" disabled={busy} testId={`manage-${name}`} />
                                )
                            return (
                                <Row
                                    key={`${row.kind}-${name}`}
                                    testId={`submission-${name}`}
                                    skill={
                                        legacySubmit && row.kind === 'company' ? (
                                            <>
                                                <SkillCell title={`/${name}`} description={row.skill.description} />
                                                {versionNotesFor === name && (
                                                    <DraftNotes
                                                        skill={row.skill}
                                                        busy={busy}
                                                        onPublish={(notes) =>
                                                            void publish(name, notes).then((sent) => {
                                                                if (sent) setVersionNotesFor(null)
                                                            })
                                                        }
                                                        onCancel={() => setVersionNotesFor(null)}
                                                    />
                                                )}
                                            </>
                                        ) : (
                                            <SkillCell title={`/${isCompany ? name : row.skill.menu_name}`} description={row.skill.description} />
                                        )
                                    }
                                    a={
                                        isCompany ? (
                                            <StatusBadge name={name} status={companyStatus(row.skill)} submission={row.skill.submission} reviewNoun={ui.review_noun} />
                                        ) : (
                                            <StatusBadge name={name} status={personalStatus(row.skill, null)} submission={row.submission} reviewNoun={ui.review_noun} />
                                        )
                                    }
                                    b={isCompany ? syncOf(name) : <SyncSlot name={name} firstPublish={row.submission} />}
                                    button={legacySubmit ? legacyButton : <OpenButton namespace={isCompany ? 'company' : 'personal'} name={name} onOpen={manager(isCompany ? 'company' : 'personal', name)} />}
                                />
                            )
                        })}
                    </Rows>
                )}
            </>
        )
    }

    const submitDialogs = (
        <>
            {picking && company && (
                <PickDialog
                    shell={surfaces}
                    skills={personal}
                    company={company}
                    check={onCheckPublish}
                    onPick={(name) => {
                        setPicking(false)
                        setSubmitting({ name, fromPick: true })
                    }}
                    onRename={
                        onEdit &&
                        ((name) => {
                            const skill = personal.find((entry) => entry.name === name)
                            if (!skill) return
                            setPicking(false)
                            onEdit({ kind: 'edit', skill, focus: 'name' })
                        })
                    }
                    onClose={() => setPicking(false)}
                />
            )}
            {submitting && (
                <SubmitDialog
                    shell={surfaces}
                    target={submitTarget(submitting.name)}
                    ui={ui}
                    busy={busy}
                    onSubmit={(notes) => submit(submitTarget(submitting.name), notes)}
                    onBack={
                        submitting.fromPick
                            ? () => {
                                  setSubmitting(null)
                                  setPicking(true)
                              }
                            : undefined
                    }
                    onClose={() => setSubmitting(null)}
                />
            )}
        </>
    )
    const openSubmit = onPublish && ((name: string) => setSubmitting({ name, fromPick: false }))
    const switchSide = (target: SkillPageTarget) => (side: VersionSide) =>
        side === 'submission'
            ? openPage({ namespace: target.namespace === 'shipped' ? 'company' : target.namespace, name: target.name, from: target.from, view: 'manage' })
            : openPage({ namespace: side, name: target.name, from: target.from })
    const backLink = (target: SkillPageTarget) =>
        shownPage === undefined && (
            <button type="button" onClick={() => openPage(null)} aria-label={`Back to ${tabLabel(target.from)}`} className={`text-sm font-medium text-accent hover:underline ${FOCUS_RING}`} data-testid="skill-page-back">
                <span aria-hidden="true">←</span> {tabLabel(target.from)}
            </button>
        )

    if (page?.view === 'manage') {
        return (
            <div ref={rootRef} className="space-y-4 text-sm">
                {backLink(page)}
                {alert}
                <ManagePage
                    key={`manage/${page.name}`}
                    name={page.name}
                    company={ownCompany(page.name)}
                    copy={personal.find((entry) => entry.name === page.name) ?? null}
                    ui={ui}
                    busy={busy}
                    publishing={publishing}
                    shell={shell}
                    checkPublish={onCheckPublish}
                    onEdit={onEdit}
                    onEditCompany={onEditCompany && ((target) => void act(() => onEditCompany(target)))}
                    onPull={onPull && ((name) => act(() => onPull(name)))}
                    onSubmit={openSubmit}
                    onSwitch={switchSide(page)}
                />
                {submitDialogs}
            </div>
        )
    }

    if (page && onLoadSkill) {
        const back = () => openPage(null)
        return (
            <div ref={rootRef} className="space-y-4 text-sm">
                {backLink(page)}
                {alert}
                <SkillPage
                    key={pageKey(page)}
                    target={page}
                    company={page.namespace === 'company' ? (company?.find((entry) => entry.name === page.name) ?? null) : null}
                    summary={listing?.skills.find((entry) => entry.namespace === page.namespace && entry.name === page.name) ?? null}
                    personalNames={personal.map((entry) => entry.name)}
                    marketplace={page.namespace === 'personal' ? (company?.find((entry) => entry.name === page.name) ?? null) : null}
                    copy={page.namespace === 'company' ? (personal.find((entry) => entry.name === page.name) ?? null) : null}
                    shell={shell}
                    publishing={publishing}
                    newBlocked={atLimit ? limitReason : null}
                    onPull={onPull && ((name) => act(() => onPull(name)))}
                    onSubmit={openSubmit}
                    checkPublish={onCheckPublish}
                    onFork={
                        onFork &&
                        (async (namespace, name, newName) => {
                            await onFork(namespace, name, newName)
                            openPage({ namespace: 'personal', name: newName, from: 'personal' })
                        })
                    }
                    onEditCompany={onEditCompany && ((target) => void act(() => onEditCompany(target)))}
                    onSwitch={switchSide(page)}
                    ui={ui}
                    busy={busy}
                    load={onLoadSkill}
                    loadFile={onLoadFile}
                    onSetAdded={setAdded}
                    onEdit={onEdit}
                    onDelete={
                        onDelete &&
                        (async (target) => {
                            const gone = await act(() => onDelete(target))
                            if (gone) back()
                            return gone
                        })
                    }
                    onExport={onExportSkill && ((namespace, name) => void act(() => onExportSkill(namespace, name)))}
                />
                {submitDialogs}
            </div>
        )
    }

    return (
        <div ref={rootRef} className="space-y-4 text-sm">
            {header}
            {alert}
            <div id={`${tabsId}-panel`} role="tabpanel" aria-labelledby={`${tabsId}-${tab}`} className="space-y-3">
                {body}
            </div>
            {submitDialogs}
        </div>
    )
}
