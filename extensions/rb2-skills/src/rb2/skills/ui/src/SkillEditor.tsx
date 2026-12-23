/**
 * SkillEditor — the body of the drawer that writes one `SKILL.md`: a new skill from a template, or
 * the next revision of one of the user's own. A shipped skill opens read-only, with "Make a copy"
 * seeding a new personal skill from its text.
 *
 * The text is the skill; the form is a view of it. Name, description, who may invoke it, the
 * argument hint and the steps are the fields most skills need, read from and written back into
 * the same `SKILL.md` (`frontmatter.ts`) — "Edit as SKILL.md" shows that text, and either view
 * edits the other's result. A file the form cannot rewrite in place opens as text alone.
 *
 * Text only: files beside `SKILL.md` are kept as they are by the save route, and listed here so
 * nobody wonders where they went. The surface around it — the drawer, Esc, focus — is the shell's
 * `ShellSurface`; the footer with Save and Cancel is passed to it by the plugin, so this component
 * exposes what the footer needs through `onStateChange`.
 */
import { useEffect, useId, useState, type ReactNode } from 'react'
import { composeSkillMd, skillTemplate, type SkillDetail, type SkillSummary } from './api'
import { readSkillMd, writeSkillMd, type InvocationMode, type SkillDocument, type SkillFields } from './frontmatter'

export type EditorTarget = { kind: 'new'; seed?: string } | { kind: 'edit'; skill: SkillSummary } | { kind: 'view'; skill: SkillSummary }

export interface SkillEditorState {
    name: string
    text: string
    /** Nothing to save: read-only view, still loading, or a text the server would refuse. */
    saveable: boolean
}

export interface SkillEditorProps {
    target: EditorTarget
    load: (skill: SkillSummary) => Promise<SkillDetail>
    error: string | null
    /** The plugin's footer reads the name and text from here. */
    onStateChange: (state: SkillEditorState) => void
    /** A shipped skill's text as the seed of a new personal one. */
    onCopy: (seed: string) => void
    /** Download one of the user's own skills as a zip. */
    onExport?: (skill: SkillSummary) => Promise<void>
    /** Delete one of the user's own skills, after the user confirms. */
    onDelete?: (skill: SkillSummary) => Promise<void>
    busy?: boolean
}

/** The format's caps, as the server applies them (`bundle.py`): the menu line, and the body. */
const MAX_LISTING_CHARS = 1536
const MAX_BODY_BYTES = 64 * 1024

/** The choices offered; the format's fourth state (`neither`) is shown as disabled, never picked here. */
const MODES: { mode: Exclude<InvocationMode, 'neither'>; label: string; detail: string }[] = [
    { mode: 'both', label: 'You and the agent', detail: 'you send it as a slash command; the agent opens it when the moment fits' },
    { mode: 'user', label: 'Only you', detail: 'a slash command — a prompt you reuse, a step you run on purpose' },
    { mode: 'agent', label: 'Only the agent', detail: 'background knowledge it reads by itself; not in the slash menu' },
]

const FIELD = 'w-full rounded-md border border-line bg-surface px-2.5 py-1.5 text-sm text-ink placeholder:text-ink-faint focus:outline-none focus:ring-2 focus:ring-accent'
const LABEL = 'text-xs font-medium text-ink-muted'
const HINT = 'text-xs text-ink-faint'

const MODE_LABEL: Record<SkillSummary['mode'], string> = {
    both: 'you and the agent',
    user: 'you only',
    agent: 'agent only',
    neither: 'nobody (disabled)',
}

/** What will not run or apply here, and the bundle's facts, for a skill that already exists. */
function SkillNotes({ skill }: { skill: SkillSummary }) {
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
        <div data-testid="skill-notes">
            <div className="flex flex-wrap gap-x-3 gap-y-1 text-xs text-ink-faint">{facts}</div>
            {executes.length > 0 && (
                <ul className="mt-1.5 space-y-0.5 text-xs text-alert" aria-label={`Not run for ${skill.name}`}>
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

/** The first reason the server would refuse this text, or `null` when it is fit to save. */
function problemWith(name: string, doc: SkillDocument | null, raw: boolean): string | null {
    if (name.trim() === '') return 'Give the skill a name.'
    if (raw || doc === null) return null
    const { description, body } = doc.fields
    if (description.trim() === '') return 'Describe what the skill is for — the agent chooses by that line.'
    if (description.length > MAX_LISTING_CHARS) return `The description is ${description.length} characters; the menu line holds ${MAX_LISTING_CHARS}.`
    if (new TextEncoder().encode(body).length > MAX_BODY_BYTES) return 'The steps are over 64 KiB; move the long parts to a bundled file.'
    return null
}

export function SkillEditor({ target, load, error, onStateChange, onCopy, onExport, onDelete, busy = false }: SkillEditorProps) {
    const readOnly = target.kind === 'view'
    const [name, setName] = useState(target.kind === 'new' ? '' : target.skill.name)
    const [text, setText] = useState<string | null>(target.kind === 'new' ? (target.seed ?? skillTemplate('both')) : null)
    const [rawChosen, setRawChosen] = useState(false)
    const [loadError, setLoadError] = useState<string | null>(null)
    const [confirming, setConfirming] = useState(false)
    const ids = { name: useId(), description: useId(), hint: useId(), body: useId(), text: useId() }

    useEffect(() => {
        if (target.kind === 'new') return
        let cancelled = false
        load(target.skill)
            .then((detail) => {
                if (cancelled) return
                setText(detail.skill_md ?? composeSkillMd(detail.frontmatter, detail.body))
            })
            .catch((caught: unknown) => {
                if (!cancelled) setLoadError(caught instanceof Error ? caught.message : String(caught))
            })
        return () => {
            cancelled = true
        }
    }, [target, load])

    const doc = text === null ? null : readSkillMd(text)
    const formable = text !== null && doc !== null
    const raw = rawChosen || !formable
    const problem = text === null ? 'Loading…' : problemWith(name, doc, raw)

    useEffect(() => {
        onStateChange({ name, text: text ?? '', saveable: !readOnly && problem === null })
    }, [name, text, readOnly, problem, onStateChange])

    const update = (patch: Partial<SkillFields>) => {
        if (doc === null) return
        // A fresh skill's steps follow the audience until they are the user's own.
        const retemplate = target.kind === 'new' && patch.mode !== undefined && doc.fields.body === skillTemplate(doc.fields.mode)
        const body = retemplate && patch.mode !== undefined ? skillTemplate(patch.mode) : doc.fields.body
        setText(writeSkillMd(doc, { ...doc.fields, body, ...patch }))
    }
    const fields = doc?.fields
    const slashName = target.kind === 'new' ? name.trim() || 'name' : target.skill.menu_name
    const files = target.kind === 'new' ? [] : target.skill.files
    return (
        <div className="flex h-full min-h-[24rem] flex-col gap-3">
            {target.kind === 'new' ? (
                <div className="flex flex-col gap-1">
                    <label htmlFor={ids.name} className={LABEL}>
                        Name
                    </label>
                    <input
                        id={ids.name}
                        type="text"
                        autoComplete="off"
                        spellCheck={false}
                        value={name}
                        onChange={(event) => setName(event.target.value.toLowerCase().replace(/[^a-z0-9_-]+/g, '-').slice(0, 64))}
                        placeholder="refund-policy"
                        className={`${FIELD} max-w-xs font-mono`}
                        data-testid="skill-name-input"
                    />
                    <p className={HINT}>Lower-case letters, digits, hyphens and underscores.</p>
                </div>
            ) : (
                <div className="flex flex-wrap items-center gap-2 text-sm">
                    <span className="font-mono">/{target.skill.menu_name}</span>
                    <Chip>{target.kind === 'view' ? 'shipped · read-only' : 'yours'}</Chip>
                    {target.kind === 'view' && (
                        <button type="button" className="agui-button ml-auto" data-variant="bordered" data-size="sm" onClick={() => text !== null && onCopy(text)} disabled={text === null}>
                            Make a copy
                        </button>
                    )}
                    {target.kind === 'edit' && (onExport || onDelete) && (
                        <span className="ml-auto inline-flex items-center gap-1.5">
                            {confirming && onDelete ? (
                                <>
                                    <button
                                        type="button"
                                        onClick={() => void onDelete(target.skill).finally(() => setConfirming(false))}
                                        disabled={busy}
                                        className="agui-button"
                                        data-variant="solid"
                                        data-tone="danger"
                                        data-size="sm"
                                        aria-label={`Confirm delete ${target.skill.name}`}
                                    >
                                        Delete
                                    </button>
                                    <button type="button" autoFocus onClick={() => setConfirming(false)} className="agui-button" data-variant="light" data-size="sm">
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
                                        <button type="button" onClick={() => setConfirming(true)} disabled={busy} className="agui-button" data-variant="bordered" data-tone="danger" data-size="sm" data-testid="skill-delete">
                                            Delete
                                        </button>
                                    )}
                                </>
                            )}
                        </span>
                    )}
                </div>
            )}
            {target.kind !== 'new' && <SkillNotes skill={target.skill} />}
            {raw || fields === undefined ? (
                <div className="flex min-h-0 flex-1 flex-col gap-1">
                    <div className="flex items-center justify-between gap-2">
                        <label htmlFor={ids.text} className={LABEL}>
                            SKILL.md
                        </label>
                        {formable && (
                            <button type="button" className="agui-button" data-variant="light" data-size="sm" onClick={() => setRawChosen(false)} data-testid="skill-raw-toggle">
                                Back to the form
                            </button>
                        )}
                    </div>
                    <textarea
                        id={ids.text}
                        value={text ?? ''}
                        readOnly={readOnly || text === null}
                        onChange={(event) => setText(event.target.value)}
                        spellCheck={false}
                        placeholder={text === null && !loadError ? 'Loading…' : undefined}
                        className={`${FIELD} min-h-[20rem] flex-1 resize-none font-mono text-xs leading-5 ${readOnly ? 'bg-surface-sunken' : ''}`}
                        data-testid="skill-md-input"
                    />
                    <p className={HINT}>
                        {formable
                            ? 'YAML frontmatter between '
                            : 'The frontmatter has a field the form cannot rewrite on one line, so this skill is edited as text. YAML frontmatter between '}
                        <code>---</code> lines, then the procedure in Markdown. Shell commands, hooks and scripts are kept but never run here.
                    </p>
                </div>
            ) : (
                <>
                    <div className="flex flex-col gap-1">
                        <label htmlFor={ids.description} className={LABEL}>
                            What it is for
                        </label>
                        <input
                            id={ids.description}
                            type="text"
                            value={fields.description}
                            readOnly={readOnly}
                            onChange={(event) => update({ description: event.target.value })}
                            placeholder="When the user asks for a refund — the checks, the wording, and when to escalate."
                            className={`${FIELD} ${readOnly ? 'bg-surface-sunken' : ''}`}
                            data-testid="skill-description-input"
                        />
                        <p className={HINT}>One line. The agent reads it when choosing a skill; you see it in the slash menu.</p>
                    </div>
                    <fieldset className="flex flex-col gap-1">
                        <legend className={LABEL}>Who can use it</legend>
                        {fields.mode === 'neither' && (
                            <p className={HINT} data-testid="skill-mode-disabled">
                                <Chip>disabled</Chip> Offered to nobody at the moment — pick who may use it, or keep it that way in the text.
                            </p>
                        )}
                        <div className="grid gap-1 sm:grid-cols-2">
                            {MODES.map((option) => (
                                <label
                                    key={option.mode}
                                    className={`flex cursor-pointer items-start gap-2 rounded-md border px-2.5 py-1.5 text-sm ${
                                        fields.mode === option.mode ? 'border-accent bg-accent/5' : 'border-line'
                                    } ${readOnly ? 'cursor-default' : ''}`}
                                >
                                    <input
                                        type="radio"
                                        name={`${ids.name}-mode`}
                                        value={option.mode}
                                        checked={fields.mode === option.mode}
                                        disabled={readOnly}
                                        onChange={() => update({ mode: option.mode })}
                                        className="mt-1"
                                        data-testid={`skill-mode-${option.mode}`}
                                    />
                                    <span className="flex flex-col">
                                        <span className="font-medium">{option.label}</span>
                                        <span className={HINT}>{option.detail}</span>
                                    </span>
                                </label>
                            ))}
                        </div>
                    </fieldset>
                    <div className="flex flex-col gap-1">
                        <label htmlFor={ids.hint} className={LABEL}>
                            Argument hint <span className="font-normal text-ink-faint">(optional)</span>
                        </label>
                        <input
                            id={ids.hint}
                            type="text"
                            value={fields.argumentHint}
                            readOnly={readOnly}
                            onChange={(event) => update({ argumentHint: event.target.value })}
                            placeholder="[order id]"
                            className={`${FIELD} max-w-xs font-mono ${readOnly ? 'bg-surface-sunken' : ''}`}
                            data-testid="skill-hint-input"
                        />
                        <p className={HINT}>
                            Sent as <code>/{slashName}{fields.argumentHint ? ` ${fields.argumentHint}` : ''}</code>. In the steps, <code>$ARGUMENTS</code> is
                            everything typed after the name and <code>$0</code> the first word.
                        </p>
                    </div>
                    <div className="flex min-h-0 flex-1 flex-col gap-1">
                        <div className="flex items-center justify-between gap-2">
                            <label htmlFor={ids.body} className={LABEL}>
                                Instructions
                            </label>
                            <button type="button" className="agui-button" data-variant="light" data-size="sm" onClick={() => setRawChosen(true)} data-testid="skill-raw-toggle">
                                Edit as SKILL.md
                            </button>
                        </div>
                        <textarea
                            id={ids.body}
                            value={fields.body}
                            readOnly={readOnly}
                            onChange={(event) => update({ body: event.target.value })}
                            spellCheck={false}
                            className={`${FIELD} min-h-[12rem] flex-1 resize-none font-mono text-xs leading-5 ${readOnly ? 'bg-surface-sunken' : ''}`}
                            data-testid="skill-body-input"
                        />
                        <p className={HINT}>Markdown the agent follows. Shell commands, hooks and scripts are kept but never run here.</p>
                    </div>
                </>
            )}
            {files.length > 0 && <p className={HINT}>Kept as they are: {files.map((file) => file.path).join(', ')}</p>}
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
