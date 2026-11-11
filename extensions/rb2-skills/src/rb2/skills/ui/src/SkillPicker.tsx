/**
 * The slash pick: the composer's way into a user-invocable skill. A `/` button — above the
 * composer, or inside its bar beside the text box (`placement="composer"`) — opens the list;
 * picking one shows its argument hint and a box for the arguments; `/name args` as the user's message — the server expands it into the turn
 * (ADR 0118), so the transcript shows what the user chose and the model gets the skill.
 */
import { useEffect, useId, useMemo, useRef, useState } from 'react'
import type { SlashCommand } from '@ragbits/chat'
import type { SkillSummary } from './api'

export interface SkillPickerProps {
    skills: SkillSummary[]
    disabled?: boolean
    /** `above`: a strip over the composer, the list unfolding below the button. `composer`: a
     *  control in the composer's bar, the list opening upward over the transcript. */
    placement?: 'above' | 'composer'
    onSend: (text: string) => void
}

/** The message a pick becomes. Exported for the test and for a host that renders its own menu. */
export function invocationText(skill: SkillSummary, args: string): string {
    const name = skill.menu_name.includes('/') ? skill.menu_name : skill.name
    const trimmed = args.trim()
    return trimmed ? `/${name} ${trimmed}` : `/${name}`
}

/** The composer's slash menu entries (ADR 0126): every user-invocable skill, under the name a pick sends. */
export function slashCommandsOf(skills: readonly SkillSummary[]): SlashCommand[] {
    return skills
        .filter((skill) => skill.user_invocable)
        .map((skill) => ({
            name: skill.menu_name.includes('/') ? skill.menu_name : skill.name,
            description: skill.description,
            ...(skill.argument_hint ? { hint: skill.argument_hint } : {}),
            skill: true,
        }))
}

export function SkillPicker({ skills, disabled = false, placement = 'above', onSend }: SkillPickerProps) {
    const inBar = placement === 'composer'
    const [open, setOpen] = useState(false)
    const [picked, setPicked] = useState<SkillSummary | null>(null)
    const [args, setArgs] = useState('')
    const [filter, setFilter] = useState('')
    const listId = useId()
    const inputRef = useRef<HTMLInputElement>(null)
    const invocable = useMemo(() => skills.filter((skill) => skill.user_invocable), [skills])
    const shown = useMemo(() => {
        const needle = filter.trim().toLowerCase()
        return needle ? invocable.filter((skill) => skill.name.includes(needle) || skill.description.toLowerCase().includes(needle)) : invocable
    }, [invocable, filter])

    useEffect(() => {
        if (picked) inputRef.current?.focus()
    }, [picked])

    if (invocable.length === 0) return null

    const close = () => {
        setOpen(false)
        setPicked(null)
        setArgs('')
        setFilter('')
    }
    const run = () => {
        if (!picked || disabled) return
        onSend(invocationText(picked, args))
        close()
    }

    return (
        <div
            className={inBar ? 'relative flex items-center gap-1.5 text-xs' : 'mb-1 flex flex-col gap-1 text-xs'}
            data-testid="skill-picker"
            data-placement={placement}
        >
            <div className="flex items-center gap-1.5">
                <button
                    type="button"
                    onClick={() => (open ? close() : setOpen(true))}
                    disabled={disabled}
                    aria-expanded={open}
                    aria-controls={listId}
                    title="Run a skill"
                    className="agui-button"
                    data-variant={inBar ? 'bordered' : 'light'}
                    data-size="sm"
                >
                    / skills
                </button>
                {picked && (
                    <>
                        <span className="font-mono text-ink-muted">/{picked.name}</span>
                        <input
                            ref={inputRef}
                            type="text"
                            value={args}
                            onChange={(event) => setArgs(event.target.value)}
                            onKeyDown={(event) => {
                                if (event.key === 'Enter') {
                                    event.preventDefault()
                                    run()
                                }
                                if (event.key === 'Escape') close()
                            }}
                            placeholder={picked.argument_hint ?? 'arguments (optional)'}
                            aria-label={`Arguments for ${picked.name}`}
                            className={`min-w-0 rounded-md border border-line bg-surface px-2 py-1 ${inBar ? 'w-44' : 'flex-1'}`}
                        />
                        <button type="button" onClick={run} disabled={disabled} className="agui-button" data-size="sm">
                            Run
                        </button>
                        <button type="button" onClick={close} className="agui-button" data-variant="light" data-size="sm">
                            Cancel
                        </button>
                    </>
                )}
            </div>
            {open && !picked && (
                <div
                    id={listId}
                    role="listbox"
                    aria-label="Skills you can run"
                    className={`max-h-56 overflow-y-auto rounded-md border border-line bg-paper p-1 shadow-md ${
                        inBar ? 'absolute bottom-full left-0 z-20 mb-1 w-72 max-w-[80vw]' : ''
                    }`}
                >
                    {invocable.length > 6 && (
                        <input
                            type="search"
                            value={filter}
                            onChange={(event) => setFilter(event.target.value)}
                            placeholder="Filter skills"
                            aria-label="Filter skills"
                            className="mb-1 w-full rounded-md border border-line bg-surface px-2 py-1"
                        />
                    )}
                    {shown.length === 0 && <p className="px-2 py-1 text-ink-muted">No skill matches.</p>}
                    {shown.map((skill) => (
                        <button
                            key={`${skill.namespace}/${skill.name}`}
                            type="button"
                            role="option"
                            aria-selected={false}
                            onClick={() => setPicked(skill)}
                            className="flex w-full flex-col items-start gap-0.5 rounded px-2 py-1 text-left hover:bg-surface"
                        >
                            <span className="font-mono">
                                /{skill.name}
                                {skill.argument_hint && <span className="ml-1 text-ink-faint">{skill.argument_hint}</span>}
                                {skill.namespace === 'personal' && <span className="ml-1 text-ink-faint">· yours</span>}
                                {skill.unavailable.some((item) => item.executes) && (
                                    <span className="ml-1 text-alert" title="Parts of this skill do not run here">
                                        · partly unavailable
                                    </span>
                                )}
                            </span>
                            <span className="text-ink-muted">{skill.description}</span>
                        </button>
                    ))}
                </div>
            )}
        </div>
    )
}
