/**
 * SkillsModal — the header "skills" button's dialog: every skill this user can see, what parts
 * of each will not run here (decision 6), and — for their own — import, export and delete.
 *
 * Import takes a zip or a directory pick; there is no editor (decision 4). Nothing here executes
 * anything: the badges say what the server will *not* do with a bundle, which is the point.
 */
import { useEffect, useId, useRef, useState } from 'react'
import { Icon } from '@ragbits/agui-react'
import { bundleFromPicked, fileToBase64, suggestName, type SkillSummary, type SkillsListing } from './api'

const FOCUSABLE = 'button:not(:disabled), [href], input, select, textarea, [tabindex]:not([tabindex="-1"])'

export interface SkillsPanelProps {
    listing: SkillsListing | null
    error: string | null
    busy: boolean
    onImportZip: (zipBase64: string, name?: string) => Promise<void>
    onImportFiles: (name: string, entries: { path: string; content_base64: string }[]) => Promise<void>
    onExport: (skill: SkillSummary) => Promise<void>
    onDelete: (skill: SkillSummary) => Promise<void>
}

const MODE_LABEL: Record<SkillSummary['mode'], string> = {
    both: 'you and the agent',
    user: 'you only',
    agent: 'agent only',
    neither: 'nobody (disabled)',
}

function SkillRow({ skill, busy, onExport, onDelete }: { skill: SkillSummary; busy: boolean; onExport: SkillsPanelProps['onExport']; onDelete: SkillsPanelProps['onDelete'] }) {
    const [confirming, setConfirming] = useState(false)
    const executes = skill.unavailable.filter((item) => item.executes)
    const settings = skill.unavailable.filter((item) => !item.executes)
    return (
        <li className="rounded-md border border-line bg-surface p-3" data-testid={`skill-${skill.namespace}-${skill.name}`}>
            <div className="flex items-start justify-between gap-2">
                <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-1.5 font-mono text-sm">
                        <span>{skill.menu_name}</span>
                        <span className="rounded border border-line px-1 text-[10px] uppercase text-ink-muted">
                            {skill.namespace === 'personal' ? 'yours' : 'shipped'}
                        </span>
                        <span className="text-[11px] text-ink-faint">invoked by {MODE_LABEL[skill.mode]}</span>
                        {skill.argument_hint && <span className="text-[11px] text-ink-faint">{skill.argument_hint}</span>}
                    </div>
                    <p className="mt-1 text-xs text-ink-muted">{skill.description}</p>
                    {skill.files.length > 0 && (
                        <p className="mt-1 text-[11px] text-ink-faint">
                            {skill.files.length} bundled file{skill.files.length === 1 ? '' : 's'}: {skill.files.map((f) => f.path).join(', ')}
                        </p>
                    )}
                    {executes.length > 0 && (
                        <ul className="mt-1 space-y-0.5 text-[11px] text-alert" aria-label={`Not run for ${skill.name}`}>
                            {executes.map((item) => (
                                <li key={item.kind}>⚠ Not run here: {item.detail}</li>
                            ))}
                        </ul>
                    )}
                    {settings.length > 0 && (
                        <ul className="mt-1 space-y-0.5 text-[11px] text-ink-faint" aria-label={`Not applied for ${skill.name}`}>
                            {settings.map((item) => (
                                <li key={item.kind}>· Not applied: {item.detail}</li>
                            ))}
                        </ul>
                    )}
                    {skill.unknown_fields.length > 0 && (
                        <p className="mt-1 text-[11px] text-ink-faint">Unknown frontmatter fields kept as written: {skill.unknown_fields.join(', ')}</p>
                    )}
                </div>
                {skill.namespace === 'personal' && (
                    <div className="flex shrink-0 items-center gap-1">
                        <button type="button" onClick={() => onExport(skill)} disabled={busy} className="agui-button" data-variant="light" data-size="sm" title="Export as zip" aria-label={`Export ${skill.name}`}>
                            <Icon name="download" />
                        </button>
                        {confirming ? (
                            <>
                                <button type="button" onClick={() => onDelete(skill).finally(() => setConfirming(false))} disabled={busy} className="agui-button" data-tone="danger" data-size="sm" aria-label={`Confirm delete ${skill.name}`}>
                                    Delete
                                </button>
                                <button type="button" onClick={() => setConfirming(false)} className="agui-button" data-variant="light" data-size="sm">
                                    Keep
                                </button>
                            </>
                        ) : (
                            <button type="button" onClick={() => setConfirming(true)} disabled={busy} className="agui-button" data-variant="light" data-size="sm" title="Delete" aria-label={`Delete ${skill.name}`}>
                                <Icon name="trash" />
                            </button>
                        )}
                    </div>
                )}
            </div>
        </li>
    )
}

/** The panel alone — the list and the import controls — for hosts with their own shell. */
export function SkillsPanel({ listing, error, busy, onImportZip, onImportFiles, onExport, onDelete }: SkillsPanelProps) {
    const [name, setName] = useState('')
    const [localError, setLocalError] = useState<string | null>(null)
    const zipRef = useRef<HTMLInputElement>(null)
    const dirRef = useRef<HTMLInputElement>(null)
    const nameId = useId()

    const importZip = async (file: File) => {
        setLocalError(null)
        try {
            await onImportZip(await fileToBase64(file), name.trim() || suggestName(file.name) || undefined)
            setName('')
        } catch (caught) {
            setLocalError(caught instanceof Error ? caught.message : String(caught))
        }
    }
    const importDir = async (files: FileList) => {
        setLocalError(null)
        try {
            const picked = await Promise.all(
                Array.from(files).map(async (file) => ({
                    relativePath: (file as File & { webkitRelativePath?: string }).webkitRelativePath || file.name,
                    content_base64: await fileToBase64(file),
                }))
            )
            const bundle = bundleFromPicked(picked)
            const chosen = name.trim() || bundle.name
            if (!chosen) throw new Error('Name the skill before importing loose files.')
            await onImportFiles(chosen, bundle.entries)
            setName('')
        } catch (caught) {
            setLocalError(caught instanceof Error ? caught.message : String(caught))
        }
    }

    const shipped = listing?.skills.filter((skill) => skill.namespace === 'shipped') ?? []
    const personal = listing?.skills.filter((skill) => skill.namespace === 'personal') ?? []
    const atLimit = listing !== null && personal.length >= listing.limits.max_personal_skills
    return (
        <div className="space-y-4 text-sm">
            <section className="space-y-2">
                <h3 className="text-xs font-semibold uppercase text-ink-muted">Import a skill</h3>
                <p className="text-xs text-ink-muted">
                    A Claude Code skill bundle: a folder with <code>SKILL.md</code> and anything beside it, or a zip of one.
                    Skills run with this agent's own tools only — shell commands, hooks and scripts in a bundle are kept but never run.
                </p>
                <div className="flex flex-wrap items-center gap-2">
                    <label htmlFor={nameId} className="text-xs">
                        Name
                    </label>
                    <input
                        id={nameId}
                        type="text"
                        value={name}
                        onChange={(event) => setName(event.target.value)}
                        placeholder="optional — from the folder or zip"
                        className="w-48 rounded-md border border-line bg-surface px-2 py-1 text-xs"
                    />
                    <input ref={zipRef} type="file" accept=".zip,application/zip" className="hidden" data-testid="zip-input" onChange={(event) => event.target.files?.[0] && importZip(event.target.files[0])} />
                    <input
                        ref={dirRef}
                        type="file"
                        multiple
                        className="hidden"
                        data-testid="dir-input"
                        // @ts-expect-error — non-standard but the only directory pick browsers have
                        webkitdirectory=""
                        onChange={(event) => event.target.files && event.target.files.length > 0 && importDir(event.target.files)}
                    />
                    <button type="button" onClick={() => zipRef.current?.click()} disabled={busy || atLimit} className="agui-button" data-size="sm">
                        <Icon name="plus" /> Zip
                    </button>
                    <button type="button" onClick={() => dirRef.current?.click()} disabled={busy || atLimit} className="agui-button" data-variant="light" data-size="sm">
                        <Icon name="plus" /> Folder
                    </button>
                </div>
                {atLimit && <p className="text-xs text-alert">You keep the most skills allowed ({listing?.limits.max_personal_skills}); delete one first.</p>}
                {(localError ?? error) && (
                    <p role="alert" className="text-xs text-alert">
                        {localError ?? error}
                    </p>
                )}
            </section>
            <section className="space-y-2">
                <h3 className="text-xs font-semibold uppercase text-ink-muted">Your skills</h3>
                {personal.length === 0 && <p className="text-xs text-ink-muted">None yet.</p>}
                <ul className="space-y-2">
                    {personal.map((skill) => (
                        <SkillRow key={skill.name} skill={skill} busy={busy} onExport={onExport} onDelete={onDelete} />
                    ))}
                </ul>
            </section>
            {shipped.length > 0 && (
                <section className="space-y-2">
                    <h3 className="text-xs font-semibold uppercase text-ink-muted">Shipped with this agent</h3>
                    <ul className="space-y-2">
                        {shipped.map((skill) => (
                            <SkillRow key={skill.name} skill={skill} busy={busy} onExport={onExport} onDelete={onDelete} />
                        ))}
                    </ul>
                </section>
            )}
        </div>
    )
}

export function SkillsModal({ onClose, ...props }: SkillsPanelProps & { onClose: () => void }) {
    const dialogRef = useRef<HTMLDivElement>(null)
    const titleId = useId()

    useEffect(() => {
        const opener = document.activeElement as HTMLElement | null
        const dialog = dialogRef.current
        dialog?.querySelector<HTMLElement>(FOCUSABLE)?.focus()
        const onKey = (event: KeyboardEvent) => {
            if (event.key === 'Escape') onClose()
            if (event.key !== 'Tab' || !dialog) return
            const focusable = Array.from(dialog.querySelectorAll<HTMLElement>(FOCUSABLE))
            if (focusable.length === 0) return
            const first = focusable[0]
            const last = focusable[focusable.length - 1]
            if (event.shiftKey && document.activeElement === first) {
                event.preventDefault()
                last.focus()
            } else if (!event.shiftKey && document.activeElement === last) {
                event.preventDefault()
                first.focus()
            }
        }
        document.addEventListener('keydown', onKey)
        return () => {
            document.removeEventListener('keydown', onKey)
            opener?.focus?.()
        }
    }, [onClose])

    return (
        <div
            className="absolute inset-0 z-20 flex items-center justify-center bg-ink/30 p-4"
            onClick={(event) => {
                if (event.target === event.currentTarget) onClose()
            }}
        >
            <div ref={dialogRef} role="dialog" aria-modal="true" aria-labelledby={titleId} className="max-h-full w-full max-w-2xl overflow-y-auto rounded-lg border border-line bg-paper p-5 shadow-lg">
                <div className="mb-4 flex items-start justify-between gap-3">
                    <h2 id={titleId} className="text-sm font-semibold">
                        Skills
                    </h2>
                    <button type="button" onClick={onClose} aria-label="Close" className="agui-button" data-variant="light" data-size="sm" data-icon-only>
                        <Icon name="x" />
                    </button>
                </div>
                <SkillsPanel {...props} />
            </div>
        </div>
    )
}
