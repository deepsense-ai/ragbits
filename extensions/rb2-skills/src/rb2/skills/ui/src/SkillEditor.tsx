/**
 * SkillEditor — the body of the drawer that writes one `SKILL.md`: a new skill from a template, or
 * the next revision of one of the user's own. A shipped skill opens read-only, with "Make a copy"
 * seeding a new personal skill from its text.
 *
 * Text only: files beside `SKILL.md` are kept as they are by the save route, and listed here so
 * nobody wonders where they went. The surface around it — the drawer, Esc, focus — is the shell's
 * `ShellSurface`; the footer with Save and Cancel is passed to it by the plugin, so this component
 * exposes what the footer needs through `onStateChange`.
 */
import { useEffect, useId, useState, type ReactNode } from 'react'
import { composeSkillMd, SKILL_TEMPLATE, type SkillDetail, type SkillSummary } from './api'

export type EditorTarget = { kind: 'new'; seed?: string } | { kind: 'edit'; skill: SkillSummary } | { kind: 'view'; skill: SkillSummary }

export interface SkillEditorState {
    name: string
    text: string
    /** Nothing to save: read-only view, still loading, or an empty name for a new skill. */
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
}

const FIELD = 'w-full rounded-md border border-line bg-surface px-2.5 py-1.5 text-sm text-ink placeholder:text-ink-faint focus:outline-none focus:ring-2 focus:ring-accent'

export function SkillEditor({ target, load, error, onStateChange, onCopy }: SkillEditorProps) {
    const readOnly = target.kind === 'view'
    const [name, setName] = useState(target.kind === 'new' ? '' : target.skill.name)
    const [text, setText] = useState<string | null>(target.kind === 'new' ? (target.seed ?? SKILL_TEMPLATE) : null)
    const [loadError, setLoadError] = useState<string | null>(null)
    const nameId = useId()
    const textId = useId()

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

    useEffect(() => {
        onStateChange({ name, text: text ?? '', saveable: !readOnly && text !== null && name.trim().length > 0 })
    }, [name, text, readOnly, onStateChange])

    const files = target.kind === 'new' ? [] : target.skill.files
    return (
        <div className="flex h-full min-h-[24rem] flex-col gap-3">
            {target.kind === 'new' ? (
                <div className="flex flex-col gap-1">
                    <label htmlFor={nameId} className="text-xs font-medium text-ink-muted">
                        Name
                    </label>
                    <input
                        id={nameId}
                        type="text"
                        autoComplete="off"
                        spellCheck={false}
                        value={name}
                        onChange={(event) => setName(event.target.value.toLowerCase().replace(/[^a-z0-9_-]+/g, '-').slice(0, 64))}
                        placeholder="refund-policy"
                        className={`${FIELD} max-w-xs font-mono`}
                        data-testid="skill-name-input"
                    />
                    <p className="text-xs text-ink-faint">Lower-case letters, digits, hyphens and underscores. You will send it as /{name.trim() || 'name'}.</p>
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
                </div>
            )}
            <div className="flex min-h-0 flex-1 flex-col gap-1">
                <label htmlFor={textId} className="text-xs font-medium text-ink-muted">
                    SKILL.md
                </label>
                <textarea
                    id={textId}
                    value={text ?? ''}
                    readOnly={readOnly || text === null}
                    onChange={(event) => setText(event.target.value)}
                    spellCheck={false}
                    placeholder={text === null && !loadError ? 'Loading…' : undefined}
                    className={`${FIELD} min-h-[20rem] flex-1 resize-none font-mono text-xs leading-5 ${readOnly ? 'bg-surface-sunken' : ''}`}
                    data-testid="skill-md-input"
                />
                <p className="text-xs text-ink-faint">
                    YAML frontmatter between <code>---</code> lines, then the procedure in Markdown. Shell commands, hooks and
                    scripts are kept but never run here.
                </p>
            </div>
            {files.length > 0 && (
                <p className="text-xs text-ink-faint">
                    Kept as they are: {files.map((file) => file.path).join(', ')}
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

export function Chip({ children, tone }: { children: ReactNode; tone?: 'alert' }) {
    return (
        <span
            className={`inline-flex items-center rounded-full border px-1.5 py-px text-[10px] font-medium uppercase tracking-wide ${
                tone === 'alert' ? 'border-alert/40 text-alert' : 'border-line text-ink-muted'
            }`}
        >
            {children}
        </span>
    )
}
