/**
 * SkillEditor — the body of the drawer that writes one `SKILL.md`: a new skill from a template, or
 * the next revision of one of the user's own. A shipped skill opens read-only, with "Make a copy"
 * seeding a new personal skill from its text.
 *
 * The text is the skill; the form is a view of it. Name, description, who can run it, where it
 * works, the argument hint and the tags sit at the top; the steps are the SKILL.md card of the Files
 * section below. All of it is read from and written back into the same `SKILL.md` (`frontmatter.ts`):
 * "Edit as markdown" shows that text whole in the SKILL.md card, and either view edits the other's
 * result. A file the form cannot rewrite in place opens as text alone.
 *
 * Every other file of the skill has a card, collapsed until opened: a text file opens in a text box
 * (loaded the first time its card opens or Copy needs it), a binary file can only be deleted. Files
 * can be added and deleted; nothing is written until Save, which sends the files that changed with
 * `SKILL.md`. The surface around it — the drawer, Esc, focus — is the shell's `ShellSurface`; the
 * footer with Save and Discard is passed to it by the plugin, so this component exposes what the
 * footer needs through `onStateChange`.
 */
import { useCallback, useEffect, useId, useMemo, useRef, useState, type ReactNode } from 'react'
import { composeSkillMd, DEFAULT_UI_TEXT, isTextFile, newFileProblem, skillTemplate, worksInLabel, worksInOf, type SkillDetail, type SkillFile, type SkillSummary, type SkillsUiText } from './api'
import { CONTROL_BORDER, FOCUS_RING, WithTip } from './controls'
import { CopyButton, FileCard } from './FileCard'
import { frontmatterName, MAX_TAGS, readSkillMd, WORKS_IN, withFrontmatterName, writeSkillMd, type InvocationMode, type SkillDocument, type SkillFields, type WorksIn } from './frontmatter'

/** `focus: 'name'` opens an edit on its Name field, to rename the skill. */
export type EditorTarget = { kind: 'new'; seed?: string } | { kind: 'edit'; skill: SkillSummary; focus?: 'name' } | { kind: 'view'; skill: SkillSummary }

export interface SkillEditorState {
    name: string
    text: string
    /** The other files that changed: new text by path, `null` for a deleted one. */
    files?: Record<string, string | null>
    /** Nothing to save: read-only view, still loading, or a text the server would refuse. */
    saveable: boolean
    /** Why it cannot be saved, when the user can do something about it. */
    problem?: string | null
    /** The name, the text or a file differs from what was loaded (or, for a new skill, from the start). */
    dirty?: boolean
    /** Put back what was loaded. */
    discard?: () => void
    /** The revision the editor loaded, sent with the save so a change made elsewhere is refused. */
    revision?: string | null
}

export interface SkillEditorProps {
    target: EditorTarget
    load: (skill: SkillSummary) => Promise<SkillDetail>
    error: string | null
    /** The plugin's footer reads the name and text from here. */
    onStateChange: (state: SkillEditorState) => void
    /** The text of one stored file of the skill, for its tab. */
    loadFile?: (path: string) => Promise<SkillFile>
    /** Why the skill keeps its name; when absent, an existing skill may be renamed. */
    nameLocked?: string | null
    /** A shipped skill's text as the seed of a new personal one. */
    onCopy: (seed: string) => void
    /** The app's words and its tag list. */
    ui?: SkillsUiText
    /** Download one of the user's own skills as a zip; shows Export for an existing skill. */
    onExport?: (skill: SkillSummary) => Promise<void>
    /** Delete one of the user's own skills, after the user confirms; shows Delete for an existing skill. */
    onDelete?: (skill: SkillSummary) => Promise<void>
    /** Disables Export and Delete while the host works. */
    busy?: boolean
}

/** The format's caps, as the server applies them (`bundle.py`): the menu line, and the body. */
const MAX_LISTING_CHARS = 1536
const MAX_BODY_BYTES = 64 * 1024

/** The choices offered; the format's fourth state (`neither`) is shown as disabled, never picked here. */
const MODES: { mode: Exclude<InvocationMode, 'neither'>; label: string; detail: string }[] = [
    { mode: 'both', label: 'You and the agent', detail: 'You send it as a slash command; the agent opens it when the moment fits.' },
    { mode: 'user', label: 'Only you', detail: 'A slash command: a prompt you reuse, a step you run on purpose.' },
    { mode: 'agent', label: 'Only the agent', detail: 'Background knowledge it reads by itself; not in the slash menu.' },
]

const SKILL_MD = 'SKILL.md'

/** A stored text file once its card loaded it: the text as stored, and as edited. */
interface LoadedFile {
    stored: string
    text: string
}

function worksInTip(value: WorksIn, appName: string): string {
    if (value === 'everywhere') return `Here and in other tools.`
    if (value === 'app_only') return `It needs ${appName} tools.`
    return `It runs scripts, which ${appName} never runs.`
}

const FIELD = `w-full rounded-md border ${CONTROL_BORDER} bg-surface px-3 py-2 text-sm text-ink placeholder:text-ink-faint focus:outline-none focus-visible:ring-2 focus-visible:ring-accent`
const LABEL = 'text-sm font-medium text-ink'
const HINT = 'text-xs text-ink-faint'
const OPTIONAL = 'font-normal text-ink-faint'

/** What will not run or apply here, for a skill that already exists. */
function SkillNotes({ skill }: { skill: SkillSummary }) {
    const executes = skill.unavailable.filter((item) => item.executes)
    const settings = skill.unavailable.filter((item) => !item.executes)
    return (
        <div data-testid="skill-notes">
            {executes.length > 0 && (
                <ul className="space-y-0.5 text-xs text-alert" aria-label={`Not run for ${skill.name}`}>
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
    )
}

const NAME_LINE_PROBLEM = 'Change the name in the Name field above.'

/** The text names the skill, and not as the Name field does: the field is the only place to rename it. */
function nameLineDiffers(name: string, text: string, loaded: string | null): boolean {
    const written = frontmatterName(text)
    // A file that never had a `name:` line may stay without one; removing a line it had is a change.
    return written === null ? loaded !== null && frontmatterName(loaded) !== null : written !== name
}

/** The first reason the server would refuse this text, or `null` when it is fit to save. */
function problemWith(name: string, text: string, loaded: string | null, doc: SkillDocument | null, raw: boolean): string | null {
    if (name.trim() === '') return 'Give the skill a name.'
    if (raw && nameLineDiffers(name, text, loaded)) return NAME_LINE_PROBLEM
    if (raw || doc === null) return null
    const { description, body } = doc.fields
    if (description.trim() === '') return 'Describe what the skill is for — the agent chooses by that line.'
    if (description.length > MAX_LISTING_CHARS) return `The description is ${description.length} characters; the menu line holds ${MAX_LISTING_CHARS}.`
    if (new TextEncoder().encode(body).length > MAX_BODY_BYTES) return 'The steps are over 64 KiB; move the long parts to a bundled file.'
    return null
}

/** One choice of a radio group as a card; the old detail line is its tooltip, on hover and on keyboard focus. */
function RadioCard({
    group,
    checked,
    disabled,
    label,
    tip,
    onChange,
    testId,
}: {
    group: string
    checked: boolean
    disabled: boolean
    label: string
    tip: string
    onChange: () => void
    testId: string
}) {
    return (
        <WithTip text={tip} block align="left" testId={`${testId}-tip`}>
            {(describedBy) => (
                <label
                    className={`flex w-full items-center gap-2.5 rounded-md border px-3 py-2.5 text-sm font-medium has-[input:focus-visible]:outline-2 has-[input:focus-visible]:outline-offset-2 has-[input:focus-visible]:outline-accent ${
                        checked ? 'border-accent bg-accent/5' : CONTROL_BORDER
                    } ${disabled ? 'cursor-default' : 'cursor-pointer'}`}
                >
                    <input type="radio" name={group} checked={checked} disabled={disabled} onChange={onChange} aria-describedby={describedBy} className="accent-accent" data-testid={testId} />
                    {label}
                </label>
            )}
        </WithTip>
    )
}

/** A tag to switch on or off; past the limit, an unpressed one says why and ignores clicks. */
function TagChip({ tag, pressed, full, readOnly, onToggle }: { tag: string; pressed: boolean; full: boolean; readOnly: boolean; onToggle: () => void }) {
    const blocked = full && !pressed
    const chip = (describedBy?: string) => (
        <button
            type="button"
            aria-pressed={pressed}
            aria-disabled={blocked || readOnly ? true : undefined}
            aria-describedby={describedBy}
            onClick={blocked || readOnly ? undefined : onToggle}
            className={`rounded-full border px-3 py-1 text-sm ${FOCUS_RING} ${pressed ? 'border-accent bg-accent/10 text-accent' : `${CONTROL_BORDER} text-ink`} ${
                blocked || readOnly ? 'cursor-not-allowed' : 'cursor-pointer'
            } ${blocked ? 'opacity-50' : ''}`}
            data-testid={`skill-tag-${tag}`}
        >
            {tag}
        </button>
    )
    if (!blocked || readOnly) return chip()
    return (
        <WithTip text={`Not allowed: a skill takes up to ${MAX_TAGS} tags. Remove one first.`} align="left" testId={`skill-tag-${tag}-tip`}>
            {(describedBy) => chip(describedBy)}
        </WithTip>
    )
}

export function SkillEditor({ target, load, error, onStateChange, onCopy, loadFile, nameLocked, ui = DEFAULT_UI_TEXT, onExport, onDelete, busy = false }: SkillEditorProps) {
    const readOnly = target.kind === 'view'
    const startName = target.kind === 'new' ? '' : target.skill.name
    const [name, setName] = useState(startName)
    const [openCards, setOpenCards] = useState<readonly string[]>([SKILL_MD])
    const [loadedFiles, setLoadedFiles] = useState<Record<string, LoadedFile>>({})
    const [fileErrors, setFileErrors] = useState<Record<string, string>>({})
    const [added, setAdded] = useState<Record<string, string>>({})
    const [deleted, setDeleted] = useState<readonly string[]>([])
    const [start] = useState(() => (target.kind === 'new' ? (target.seed ?? skillTemplate('both')) : null))
    const [loaded, setLoaded] = useState<string | null>(start)
    const [revision, setRevision] = useState<string | null>(null)
    const [text, setText] = useState<string | null>(start)
    const [rawChosen, setRawChosen] = useState(false)
    const [confirmingSkillDelete, setConfirmingSkillDelete] = useState(false)
    // The card header, or + Add file, that takes focus once a file's delete confirm closes.
    const [focusAfter, setFocusAfter] = useState<{ path: string | null } | null>(null)
    const filesRef = useRef<HTMLElement>(null)
    const [loadError, setLoadError] = useState<string | null>(null)
    const ids = { name: useId(), description: useId(), hint: useId(), tags: useId(), mode: useId(), worksIn: useId() }
    // One request per file, however often its card opens or Copy asks for it.
    const pending = useRef<Record<string, Promise<string | null>>>({})
    const alive = useRef(true)
    useEffect(() => {
        alive.current = true
        return () => {
            alive.current = false
        }
    }, [])

    useEffect(() => {
        if (target.kind === 'new') return
        let cancelled = false
        load(target.skill)
            .then((detail) => {
                if (cancelled) return
                const stored = detail.skill_md ?? composeSkillMd(detail.frontmatter, detail.body)
                setLoaded(stored)
                setText(stored)
                setRevision(detail.revision)
            })
            .catch((caught: unknown) => {
                if (!cancelled) setLoadError(caught instanceof Error ? caught.message : String(caught))
            })
        return () => {
            cancelled = true
        }
    }, [target, load])

    const stored = target.kind === 'new' ? [] : [...target.skill.files].sort((a, b) => a.path.localeCompare(b.path))
    const storedFile = (path: string) => stored.find((file) => file.path === path) ?? null
    const shownFiles = [...stored.filter((file) => !deleted.includes(file.path)).map((file) => file.path), ...Object.keys(added)]
    const textOf = (path: string): string | null => (path in added ? added[path] : (loadedFiles[path]?.text ?? null))

    /** A stored text file's text, read the first time its card opens or Copy needs it. */
    const ensureLoaded = (path: string): Promise<string | null> => {
        const known = textOf(path)
        if (known !== null) return Promise.resolve(known)
        const file = storedFile(path)
        if (file === null || !isTextFile(file) || loadFile === undefined || path in fileErrors) return Promise.resolve(null)
        pending.current[path] ??= loadFile(path).then(
            (got) => {
                if (alive.current) setLoadedFiles((before) => (path in before ? before : { ...before, [path]: { stored: got.text, text: got.text } }))
                return got.text
            },
            (caught: unknown) => {
                if (alive.current) setFileErrors((before) => ({ ...before, [path]: caught instanceof Error ? caught.message : String(caught) }))
                return null
            }
        )
        return pending.current[path]
    }

    const changedFiles = useMemo(() => {
        const changes: Record<string, string | null> = {}
        for (const [path, file] of Object.entries(loadedFiles)) if (file.text !== file.stored && !deleted.includes(path)) changes[path] = file.text
        for (const path of deleted) changes[path] = null
        // A path deleted and then added again is written with its new text.
        for (const [path, fileText] of Object.entries(added)) changes[path] = fileText
        return changes
    }, [loadedFiles, added, deleted])

    const doc = text === null ? null : readSkillMd(text)
    const formable = text !== null && doc !== null
    const raw = rawChosen || !formable
    const problem = text === null ? 'Loading…' : problemWith(name, text, loaded, doc, raw)
    const dirty = !readOnly && text !== null && (text !== loaded || name !== startName || Object.keys(changedFiles).length > 0)

    const discard = useCallback(() => {
        setText(loaded)
        setName(startName)
        setLoadedFiles((before) => Object.fromEntries(Object.entries(before).map(([path, file]) => [path, { ...file, text: file.stored }])))
        setAdded({})
        setDeleted([])
        setOpenCards([SKILL_MD])
    }, [loaded, startName])

    useEffect(() => {
        onStateChange({ name, text: text ?? '', files: changedFiles, saveable: !readOnly && problem === null, problem: text === null ? null : problem, dirty, discard, revision })
    }, [name, text, changedFiles, readOnly, problem, dirty, discard, revision, onStateChange])

    const toggleCard = (path: string) => {
        const opening = !openCards.includes(path)
        setOpenCards((before) => (opening ? [...before, path] : before.filter((other) => other !== path)))
        if (opening && path !== SKILL_MD) void ensureLoaded(path)
    }
    const editFile = (path: string, fileText: string) => {
        if (path in added) setAdded((before) => ({ ...before, [path]: fileText }))
        else setLoadedFiles((before) => ({ ...before, [path]: { ...before[path], text: fileText } }))
    }
    const addFile = (path: string) => {
        setAdded((before) => ({ ...before, [path]: '' }))
        setOpenCards((before) => [...before, path])
    }
    const deleteFile = (path: string) => {
        if (path in added) setAdded(({ [path]: _gone, ...rest }) => rest)
        else setDeleted((before) => [...before, path])
        setOpenCards((before) => before.filter((other) => other !== path))
        const at = shownFiles.indexOf(path)
        const rest = shownFiles.filter((other) => other !== path)
        setFocusAfter({ path: rest[at] ?? null })
    }
    useEffect(() => {
        if (focusAfter === null) return
        const cards = Array.from(filesRef.current?.querySelectorAll<HTMLElement>('[data-testid^="skill-file-"]') ?? [])
        const header = cards.find((element) => element.dataset.testid === `skill-file-${focusAfter.path}`)?.querySelector<HTMLElement>('button[aria-expanded]')
        const next = focusAfter.path === null ? filesRef.current?.querySelector<HTMLElement>('[data-testid="skill-file-add"]') : header
        next?.focus()
        setFocusAfter(null)
    }, [focusAfter])
    /** A save error that names a file, as the server quotes it (`'notes.md' is not a text file`). */
    const saveErrorOf = (path: string): string | null => (error && error.includes(`'${path}'`) ? error : null)

    const update = (patch: Partial<SkillFields>) => {
        if (doc === null) return
        // A fresh skill's steps follow the audience until they are the user's own.
        const retemplate = target.kind === 'new' && patch.mode !== undefined && doc.fields.body === skillTemplate(doc.fields.mode)
        const body = retemplate && patch.mode !== undefined ? skillTemplate(patch.mode) : doc.fields.body
        setText(writeSkillMd(doc, { ...doc.fields, body, ...patch }))
    }
    const renameTo = (next: string) => {
        setName(next)
        if (text !== null) setText(withFrontmatterName(text, next))
    }
    const nameLineWrong = raw && text !== null && name.trim() !== '' && nameLineDiffers(name, text, loaded)
    const fields = raw ? undefined : doc?.fields
    const effectiveWorksIn = worksInOf({ works_in: null, unavailable: target.kind === 'new' ? [] : target.skill.unavailable })
    const nameEditable = target.kind === 'new' || (target.kind === 'edit' && !nameLocked)
    const nameHint = target.kind === 'edit' && nameLocked ? nameLocked : null
    // Tags already on the skill stay pressable even when the list no longer offers them, so they can be removed.
    const allowedTags = ui.tags ?? []
    const tagChoices = fields ? [...allowedTags, ...fields.tags.filter((tag) => !allowedTags.includes(tag))] : []
    const toggleTag = (tag: string) => {
        if (!fields) return
        update({ tags: fields.tags.includes(tag) ? fields.tags.filter((other) => other !== tag) : [...fields.tags, tag] })
    }
    const textArea = `${FIELD} resize-y font-mono text-xs leading-5 ${readOnly ? 'bg-surface-sunken' : ''}`
    return (
        <div className="flex flex-col gap-4">
            {target.kind === 'view' && (
                <div className="flex justify-end text-sm">
                    <button type="button" className="agui-button" data-variant="bordered" data-size="sm" onClick={() => text !== null && onCopy(text)} disabled={text === null}>
                        Make a copy
                    </button>
                </div>
            )}
            {target.kind === 'edit' && (onExport || onDelete) && (
                <div className="flex justify-end text-sm">
                    <span className="inline-flex items-center gap-1.5">
                        {confirmingSkillDelete && onDelete ? (
                            <>
                                <button
                                    type="button"
                                    onClick={() => void onDelete(target.skill).finally(() => setConfirmingSkillDelete(false))}
                                    disabled={busy}
                                    className="agui-button"
                                    data-variant="solid"
                                    data-tone="danger"
                                    data-size="sm"
                                    aria-label={`Confirm delete ${target.skill.name}`}
                                >
                                    Delete
                                </button>
                                <button type="button" autoFocus onClick={() => setConfirmingSkillDelete(false)} className="agui-button" data-variant="light" data-size="sm">
                                    Keep
                                </button>
                            </>
                        ) : (
                            <>
                                {onExport && (
                                    <button type="button" onClick={() => void onExport(target.skill)} disabled={busy} className="agui-button" data-variant="bordered" data-size="sm" data-testid="skill-export">
                                        Export
                                    </button>
                                )}
                                {onDelete && (
                                    <button type="button" onClick={() => setConfirmingSkillDelete(true)} disabled={busy} className="agui-button" data-variant="bordered" data-tone="danger" data-size="sm" data-testid="skill-delete">
                                        Delete
                                    </button>
                                )}
                            </>
                        )}
                    </span>
                </div>
            )}
            {target.kind !== 'new' && <SkillNotes skill={target.skill} />}
            <div className="grid grid-cols-[320px_minmax(0,1fr)] gap-x-6 gap-y-4">
                <div className="flex flex-col gap-1.5">
                    <label htmlFor={ids.name} className={LABEL}>
                        Name
                    </label>
                    {nameEditable ? (
                        <input
                            id={ids.name}
                            type="text"
                            autoFocus={target.kind === 'new' || (target.kind === 'edit' && target.focus === 'name')}
                            autoComplete="off"
                            spellCheck={false}
                            value={name}
                            onChange={(event) => renameTo(event.target.value.toLowerCase().replace(/[^a-z0-9_-]+/g, '-').slice(0, 64))}
                            placeholder="refund-policy"
                            className={`${FIELD} font-mono`}
                            data-testid="skill-name-input"
                        />
                    ) : (
                        <input
                            id={ids.name}
                            type="text"
                            value={name}
                            readOnly
                            aria-describedby={nameHint ? `${ids.name}-hint` : undefined}
                            className={`${FIELD} bg-surface-sunken font-mono text-ink-muted`}
                            data-testid="skill-name-input"
                        />
                    )}
                    {nameHint && (
                        <p id={`${ids.name}-hint`} className={HINT} data-testid="skill-name-hint">
                            {nameHint}
                        </p>
                    )}
                </div>
                {fields !== undefined && (
                    <div className="flex flex-col gap-1.5">
                        <label htmlFor={ids.description} className={LABEL}>
                            Description
                        </label>
                        <input
                            id={ids.description}
                            type="text"
                            autoFocus={target.kind === 'edit' && target.focus !== 'name'}
                            value={fields.description}
                            readOnly={readOnly}
                            onChange={(event) => update({ description: event.target.value })}
                            placeholder="When the user asks for a refund — the checks, the wording, and when to escalate."
                            className={`${FIELD} ${readOnly ? 'bg-surface-sunken' : ''}`}
                            data-testid="skill-description-input"
                        />
                    </div>
                )}
            </div>
            {fields !== undefined && (
                <>
                    <fieldset className="flex flex-col gap-1.5">
                        <legend className={`${LABEL} mb-1.5`}>Who can run it</legend>
                        {fields.mode === 'neither' && (
                            <p className={HINT} data-testid="skill-mode-disabled">
                                <Chip>disabled</Chip> Offered to nobody at the moment — pick who may use it, or keep it that way in the text.
                            </p>
                        )}
                        <div className="grid grid-cols-3 gap-2">
                            {MODES.map((option) => (
                                <RadioCard
                                    key={option.mode}
                                    group={ids.mode}
                                    checked={fields.mode === option.mode}
                                    disabled={readOnly}
                                    label={option.label}
                                    tip={option.detail}
                                    onChange={() => update({ mode: option.mode })}
                                    testId={`skill-mode-${option.mode}`}
                                />
                            ))}
                        </div>
                    </fieldset>
                    <fieldset className="flex flex-col gap-1.5">
                        <legend className={`${LABEL} mb-1.5`}>Where it works</legend>
                        <div className="grid grid-cols-3 gap-2">
                            {WORKS_IN.map((value) => (
                                <RadioCard
                                    key={value}
                                    group={ids.worksIn}
                                    checked={(fields.worksIn ?? effectiveWorksIn) === value}
                                    disabled={readOnly}
                                    label={worksInLabel(value, ui.app_name)}
                                    tip={worksInTip(value, ui.app_name)}
                                    onChange={() => update({ worksIn: value })}
                                    testId={`skill-works-in-${value}`}
                                />
                            ))}
                        </div>
                    </fieldset>
                    <div className="grid grid-cols-[320px_minmax(0,1fr)] gap-x-6">
                        <div className="flex flex-col gap-1.5">
                            <label htmlFor={ids.hint} className={LABEL}>
                                Argument hint <span className={OPTIONAL}>(optional)</span>
                            </label>
                            <input
                                id={ids.hint}
                                type="text"
                                value={fields.argumentHint}
                                readOnly={readOnly}
                                onChange={(event) => update({ argumentHint: event.target.value })}
                                placeholder="[order id]"
                                className={`${FIELD} font-mono ${readOnly ? 'bg-surface-sunken' : ''}`}
                                data-testid="skill-hint-input"
                            />
                        </div>
                        {tagChoices.length > 0 && (
                            <div className="flex flex-col gap-1.5" role="group" aria-labelledby={ids.tags}>
                                <span id={ids.tags} className={LABEL}>
                                    Tags <span className={OPTIONAL}>(up to {MAX_TAGS})</span>
                                </span>
                                <div className="flex flex-wrap items-center gap-2 py-1" data-testid="skill-tags">
                                    {tagChoices.map((tag) => (
                                        <TagChip key={tag} tag={tag} pressed={fields.tags.includes(tag)} full={fields.tags.length >= MAX_TAGS} readOnly={readOnly} onToggle={() => toggleTag(tag)} />
                                    ))}
                                </div>
                            </div>
                        )}
                    </div>
                </>
            )}
            <section ref={filesRef} aria-label="Files" className="flex flex-col gap-3">
                <h4 className="text-base font-semibold">Files</h4>
                <FileCard
                    path={SKILL_MD}
                    open={openCards.includes(SKILL_MD)}
                    onToggle={() => toggleCard(SKILL_MD)}
                    dirty={!readOnly && text !== null && text !== loaded}
                    testId={`skill-file-${SKILL_MD}`}
                    actions={
                        <>
                            {formable &&
                                (nameLineWrong ? (
                                    <WithTip text={NAME_LINE_PROBLEM} testId="skill-raw-toggle-reason">
                                        {(describedBy) => (
                                            <button
                                                type="button"
                                                aria-disabled="true"
                                                aria-describedby={describedBy}
                                                onClick={(event) => event.preventDefault()}
                                                className={`cursor-not-allowed px-1 text-xs text-accent underline opacity-50 ${FOCUS_RING}`}
                                                data-testid="skill-raw-toggle"
                                            >
                                                Back to the form
                                            </button>
                                        )}
                                    </WithTip>
                                ) : (
                                    <button type="button" className={`px-1 text-xs text-accent underline hover:no-underline ${FOCUS_RING}`} onClick={() => setRawChosen(!rawChosen)} data-testid="skill-raw-toggle">
                                        {raw ? 'Back to the form' : 'Edit as markdown'}
                                    </button>
                                ))}
                            {raw && text !== null && <CopyButton name={SKILL_MD} text={() => text} />}
                        </>
                    }
                >
                    <div className="flex flex-col gap-1.5 p-3">
                        {fields === undefined ? (
                            <textarea
                                aria-label={SKILL_MD}
                                value={text ?? ''}
                                readOnly={readOnly || text === null}
                                onChange={(event) => setText(event.target.value)}
                                spellCheck={false}
                                placeholder={text === null && !loadError ? 'Loading…' : undefined}
                                className={`${textArea} min-h-[20rem]`}
                                data-testid="skill-md-input"
                            />
                        ) : (
                            <textarea
                                aria-label={SKILL_MD}
                                value={fields.body}
                                readOnly={readOnly}
                                onChange={(event) => update({ body: event.target.value })}
                                spellCheck={false}
                                className={`${textArea} min-h-[16rem]`}
                                data-testid="skill-body-input"
                            />
                        )}
                        {nameLineWrong && (
                            <p className="text-xs text-alert" role="alert" data-testid="skill-name-line-error">
                                {NAME_LINE_PROBLEM}
                            </p>
                        )}
                        {text !== null && !formable && <p className={HINT}>The frontmatter has a field the form cannot rewrite on one line, so this skill is edited as text.</p>}
                    </div>
                </FileCard>
                {shownFiles.map((path) => {
                    const file = storedFile(path)
                    return (
                        <EditorFileCard
                            key={path}
                            path={path}
                            open={openCards.includes(path)}
                            onToggle={() => toggleCard(path)}
                            binary={file !== null && !isTextFile(file)}
                            text={textOf(path)}
                            error={fileErrors[path] ?? null}
                            saveError={saveErrorOf(path)}
                            dirty={path in changedFiles}
                            readOnly={readOnly}
                            copyText={raw ? () => ensureLoaded(path) : undefined}
                            onChange={(fileText) => editFile(path, fileText)}
                            onDelete={() => deleteFile(path)}
                            onKeep={() => setFocusAfter({ path })}
                        />
                    )
                })}
                {!readOnly && <AddFile taken={shownFiles} onAdd={addFile} />}
            </section>
            {!readOnly && text !== null && problem !== null && (
                <p className={HINT} data-testid="skill-form-problem">
                    {problem}
                </p>
            )}
            {(loadError ?? error) && (
                <p role="alert" className="rounded-md border border-alert/40 bg-alert/5 px-2.5 py-1.5 text-xs text-alert">
                    {loadError ?? error}
                </p>
            )}
        </div>
    )
}

/** "+ Add file", then a path to type, checked as the server would check it. */
function AddFile({ taken, onAdd }: { taken: readonly string[]; onAdd: (path: string) => void }) {
    const [adding, setAdding] = useState(false)
    const [path, setPath] = useState('')
    const inputId = useId()
    const problem = newFileProblem(path, taken)
    const close = () => {
        setAdding(false)
        setPath('')
    }
    const add = () => {
        if (problem !== null) return
        onAdd(path.trim())
        close()
    }
    if (!adding) {
        return (
            <div>
                <button type="button" onClick={() => setAdding(true)} className="agui-button" data-variant="bordered" data-size="sm" data-testid="skill-file-add">
                    + Add file
                </button>
            </div>
        )
    }
    return (
        <div className="flex flex-col gap-1.5 rounded-lg border border-line px-3 py-2" data-testid="skill-file-add-form">
            <label htmlFor={inputId} className={LABEL}>
                New file
            </label>
            <div className="flex items-center gap-2">
                <input
                    id={inputId}
                    type="text"
                    autoFocus
                    autoComplete="off"
                    spellCheck={false}
                    value={path}
                    onChange={(event) => setPath(event.target.value)}
                    onKeyDown={(event) => {
                        if (event.key === 'Enter') add()
                    }}
                    placeholder="references/notes.md"
                    aria-invalid={path !== '' && problem !== null ? true : undefined}
                    aria-describedby={`${inputId}-problem`}
                    className={`${FIELD} max-w-sm font-mono`}
                    data-testid="skill-file-path"
                />
                <button type="button" className="agui-button" data-variant="solid" data-size="sm" onClick={add} disabled={problem !== null} data-testid="skill-file-add-confirm">
                    Add
                </button>
                <button type="button" className="agui-button" data-variant="bordered" data-size="sm" onClick={close}>
                    Cancel
                </button>
            </div>
            <p id={`${inputId}-problem`} className={`text-xs ${path !== '' && problem !== null ? 'text-alert' : 'text-ink-faint'}`} data-testid="skill-file-path-problem">
                {problem ?? 'A text file beside SKILL.md; it is written when you save.'}
            </p>
        </div>
    )
}

/** A file other than SKILL.md: a text box for a text file, a note for a binary one; Copy, and Delete with a confirm. */
function EditorFileCard({
    path,
    open,
    onToggle,
    binary,
    text,
    error,
    dirty,
    readOnly,
    copyText,
    onChange,
    onDelete,
    onKeep,
    saveError = null,
}: {
    path: string
    open: boolean
    onToggle: () => void
    binary: boolean
    text: string | null
    error: string | null
    dirty: boolean
    readOnly: boolean
    /** Copies the card's text; absent in the form mode, where the cards offer no Copy. */
    copyText?: () => Promise<string | null>
    onChange: (text: string) => void
    onDelete: () => void
    /** The delete confirm closed without deleting. */
    onKeep?: () => void
    /** A save error that names this file. */
    saveError?: string | null
}) {
    const [confirming, setConfirming] = useState(false)
    const askToDelete = () => {
        if (!open) onToggle()
        setConfirming(true)
    }
    return (
        <FileCard
            path={path}
            open={open}
            onToggle={onToggle}
            dirty={dirty}
            error={error ?? saveError}
            testId={`skill-file-${path}`}
            actions={
                <>
                    {copyText && !binary && error === null && <CopyButton name={path} text={copyText} />}
                    {!readOnly && (
                        <button type="button" className="agui-button" data-variant="bordered" data-tone="danger" data-size="sm" aria-label={`Delete ${path}`} onClick={askToDelete} data-testid="skill-file-delete">
                            Delete
                        </button>
                    )}
                </>
            }
        >
            <div className="flex flex-col gap-2 p-3">
                {confirming && (
                    <div role="alertdialog" aria-label={`Delete ${path}?`} className="flex items-center justify-between gap-2 rounded-md border border-alert/40 bg-alert/5 px-3 py-2 text-sm" data-testid="skill-file-delete-confirm">
                        <span>Delete {path}? It goes when you save.</span>
                        <span className="flex gap-2">
                            <button type="button" className="agui-button" data-variant="solid" data-tone="danger" data-size="sm" onClick={onDelete} data-testid="skill-file-delete-yes">
                                Delete
                            </button>
                            <button type="button" autoFocus className="agui-button" data-variant="bordered" data-size="sm" onClick={() => {
                                    setConfirming(false)
                                    onKeep?.()
                                }}
                            >
                                Cancel
                            </button>
                        </span>
                    </div>
                )}
                {binary ? (
                    <p className="text-sm text-ink-muted" data-testid="skill-file-binary">
                        This file cannot be edited here.
                    </p>
                ) : error !== null ? null : (
                    <textarea
                        aria-label={path}
                        value={text ?? ''}
                        readOnly={readOnly || text === null}
                        placeholder={text === null ? 'Loading…' : undefined}
                        onChange={(event) => onChange(event.target.value)}
                        spellCheck={false}
                        className={`${FIELD} min-h-[12rem] resize-y font-mono text-xs leading-5 ${readOnly ? 'bg-surface-sunken' : ''}`}
                        data-testid="skill-file-input"
                    />
                )}
            </div>
        </FileCard>
    )
}

export function Chip({ children, tone, testId }: { children: ReactNode; tone?: 'alert'; testId?: string }) {
    return (
        <span
            data-testid={testId}
            className={`inline-flex items-center rounded-full border px-1.5 py-px text-[10px] font-medium uppercase tracking-wide ${
                tone === 'alert' ? 'border-alert/40 text-alert' : 'border-line text-ink-muted'
            }`}
        >
            {children}
        </span>
    )
}
