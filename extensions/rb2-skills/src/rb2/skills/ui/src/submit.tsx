/**
 * Submitting a personal skill for review: why a Submit would be refused, the pick of a skill to
 * submit, and the Submit dialog with its steps and the note for reviewers. The reasons come from
 * the server's dry run (`GET /api/skills/personal/publish/check`), so the panel refuses what the
 * server refuses, in the panel's own words where it has them.
 */
import { useCallback, useEffect, useId, useRef, useState, type FormEvent } from 'react'
import { ShellSurface, type ShellSurfaces } from '@ragbits/chat'
import { DEFAULT_UI_TEXT, type CompanySkill, type PublishCheck, type PublishRule, type SkillSummary, type SkillsUiText, type Submission } from './api'
import { capitalised, COMING_SOON, CONTROL_BORDER, FOCUS_RING } from './controls'

/** How many publish checks the pick runs at once: each one reads the skill's files on the server. */
const MAX_CHECKS = 4

export const CHECKING = 'Checking whether it can be submitted…'

export const SCRIPTS_REFUSED = 'Not allowed: skills that run scripts cannot be submitted yet.'

/** Why a personal skill named like someone else's company skill cannot be submitted. */
export function nameTaken(marketplace: CompanySkill): string {
    const owner = marketplace.tier === 'core' ? 'A core skill' : 'A marketplace skill'
    return `${owner} has this name, so you cannot submit yours. Rename it to submit it.`
}

const sentence = (text: string) => (/[.!?]$/.test(text) ? text : `${text}.`)

export const MERGED = 'Nothing to submit: it is merged and reaches the marketplace soon.'

/** The company repos' rules, in the panel's words (`submissions.refuse_unpublishable`). */
const RULE_TEXT: Record<Exclude<PublishRule, 'description_too_long'>, string> = {
    underscore: 'Not allowed: the marketplace takes no _ in a name. Rename it with - instead to submit it.',
    double_hyphen: 'Not allowed: the marketplace takes no -- in a name. Rename it to submit it.',
    reserved_word: 'Not allowed: the marketplace takes no name with “claude” or “anthropic” in it. Rename it to submit it.',
}

/** The limit an older server does not send (`submissions.MAX_PUBLISHED_DESCRIPTION_CHARS`). */
const DEFAULT_MAX_DESCRIPTION_CHARS = 1024

function ruleText(rule: PublishRule, maxDescription: number | null | undefined): string {
    if (rule !== 'description_too_long') return RULE_TEXT[rule]
    return `Not allowed: the description is longer than the marketplace takes (${maxDescription ?? DEFAULT_MAX_DESCRIPTION_CHARS} characters). Shorten it to submit it.`
}

/** The name rules of the company repos, in the order the server checks them. */
const NAME_RULES: [Exclude<PublishRule, 'description_too_long'>, (name: string) => boolean][] = [
    ['underscore', (name) => name.includes('_')],
    ['double_hyphen', (name) => name.includes('--')],
    ['reserved_word', (name) => /claude|anthropic/.test(name)],
]

/** Why the marketplace refuses `name`, in the panel's words, or `null`: for when the server's dry run is not there. */
export function nameRuleText(name: string): string | null {
    const broken = NAME_RULES.find(([, breaks]) => breaks(name))
    return broken ? RULE_TEXT[broken[0]] : null
}

/** Whether the refusal's words tell the person to rename the skill: a taken name, or a name rule. */
export function asksToRename(check: PublishCheck): boolean {
    if (check.refusal === 'name_taken') return true
    return check.refusal === 'not_publishable' && NAME_RULES.some(([rule]) => rule === check.rule)
}

/**
 * The reason a Submit is refused, from the server's dry run; `null` when it would go through.
 * `marketplace` is the company skill of the same name, for the words of a taken name and an unchanged copy.
 * The server's own sentence shows only for a refusal the panel has no words for.
 */
export function refusalText(check: PublishCheck, marketplace: CompanySkill | null): string | null {
    switch (check.refusal) {
        case null:
            return null
        case 'publishing_off':
            return COMING_SOON
        case 'not_found':
            return 'Nothing to submit: you have no personal copy. Pull makes one.'
        case 'runs_code':
            return SCRIPTS_REFUSED
        case 'nothing_to_submit':
            return marketplace
                ? `Nothing to submit: your copy is the same as version ${marketplace.version}.`
                : 'Nothing to submit: your copy is the same as the marketplace version.'
        case 'in_review':
            return 'Not allowed: it is in review already.'
        case 'merged':
            return MERGED
        case 'name_taken':
            if (marketplace && !marketplace.mine) return nameTaken(marketplace)
            return "Not allowed: someone else's skill of this name is in review. Rename yours to submit it."
        case 'not_publishable':
            if (check.rule) return ruleText(check.rule, check.max_description_chars)
            break
    }
    return check.reason ? `Not allowed: ${sentence(check.reason)}` : 'Not allowed.'
}

/**
 * The server's dry run for one skill, asked again when what it depends on changes (`key`: the
 * revision and the review state). `undefined` while it loads; `null` without a `check` or when it
 * failed: the Submit dialog then shows the server's answer to the Submit itself.
 */
export function usePublishCheck(name: string, key: string, check?: (name: string) => Promise<PublishCheck>): PublishCheck | null | undefined {
    const [result, setResult] = useState<PublishCheck | null | undefined>(check ? undefined : null)
    useEffect(() => {
        if (!check) {
            setResult(null)
            return
        }
        let cancelled = false
        setResult(undefined)
        check(name).then(
            (answer) => {
                if (!cancelled) setResult(answer)
            },
            () => {
                if (!cancelled) setResult(null)
            }
        )
        return () => {
            cancelled = true
        }
    }, [check, name, key])
    return result
}

/** What the Submit dialog needs to say about one skill. */
export interface SubmitTarget {
    name: string
    /** A new version of the caller's own company skill, or its first submission. */
    kind: 'publish' | 'version'
    /** The marketplace version a new version replaces. */
    version: number | null
    /** The caller's pull request of it that is still open: the Submit updates it. */
    openPull: Submission | null
}

function Step({ index, children }: { index: number; children: string }) {
    return (
        <li className="flex gap-3">
            <span aria-hidden="true" className="flex size-6 shrink-0 items-center justify-center rounded-full border border-accent text-xs font-medium text-accent">
                {String(index).padStart(2, '0')}
            </span>
            <span className="pt-0.5">{children}</span>
        </li>
    )
}

/** The steps a Submit sets off, in the app's own words. */
export function submitSteps(target: SubmitTarget, ui: SkillsUiText): string[] {
    const first = target.openPull
        ? `Updates ${ui.review_noun} #${target.openPull.number}.`
        : `${capitalised(ui.app_name)} opens a ${ui.review_noun} for you. Your name is in its description.`
    if (target.kind === 'version') {
        const kept = target.version !== null ? `the marketplace keeps version ${target.version} until then` : 'the marketplace version stays until then'
        const next = target.version !== null ? `version ${target.version + 1}` : 'the new version'
        return [first, `A reviewer checks it. Submissions shows In review; ${kept}.`, `After the merge, everyone who has it on gets ${next}. Your personal copy is In sync again.`]
    }
    return [first, 'A reviewer checks it. Submissions shows In review until then.', 'After the merge, the skill is in the marketplace and anyone can switch it on.']
}

/**
 * Submit one skill: what happens next, a Preview to come, and an optional note for the reviewers.
 * The server's refusal shows in the dialog, which stays open with the note kept.
 */
export function SubmitDialog({
    shell,
    target,
    ui = DEFAULT_UI_TEXT,
    busy = false,
    onSubmit,
    onBack,
    onClose,
}: {
    shell: ShellSurfaces
    target: SubmitTarget
    ui?: SkillsUiText
    busy?: boolean
    /** Resolves once the pull request is open or updated; rejects with the reason it was refused. */
    onSubmit: (notes: string) => Promise<void>
    /** Back to the pick of a skill, when the dialog was opened from it. */
    onBack?: () => void
    onClose: () => void
}) {
    const [notes, setNotes] = useState('')
    const [error, setError] = useState<string | null>(null)
    // The dialog's own Submit, so Back and Cancel stay off until it settles whatever `busy` says.
    const [running, setRunning] = useState(false)
    const formId = useId()
    const notesId = useId()
    const held = busy || running

    const submit = (event: FormEvent) => {
        event.preventDefault()
        if (held) return
        setError(null)
        setRunning(true)
        onSubmit(notes.trim())
            .catch((caught: unknown) => setError(caught instanceof Error ? caught.message : String(caught)))
            .finally(() => setRunning(false))
    }
    const title = target.kind === 'version' ? `Submit a new version of ${target.name}` : `Submit ${target.name}`

    return (
        <ShellSurface
            shell={shell}
            kind="modal"
            id="skills.submit"
            open
            onClose={onClose}
            title={title}
            subtitle={target.kind === 'version' ? 'A reviewer checks your changes before they reach the marketplace.' : 'A reviewer checks your personal skill before it reaches the marketplace.'}
            dismissable={!held}
            testId="skill-submit"
            footer={
                <div className="flex items-center justify-end gap-2">
                    <button type="button" onClick={onBack ?? onClose} disabled={held} className="agui-button" data-variant="bordered" data-testid={onBack ? 'skill-submit-back' : 'skill-submit-cancel'}>
                        {onBack ? 'Back' : 'Cancel'}
                    </button>
                    <button type="submit" form={formId} disabled={held} className="agui-button" data-variant="solid" data-testid="skill-submit-confirm">
                        Submit
                    </button>
                </div>
            }
        >
            <form id={formId} onSubmit={submit} className="space-y-4 text-sm">
                <section aria-labelledby={`${formId}-next`} className="space-y-2">
                    <h4 id={`${formId}-next`} className="font-semibold">
                        What happens next
                    </h4>
                    <ol className="space-y-2" data-testid="skill-submit-steps">
                        {submitSteps(target, ui).map((step, index) => (
                            <Step key={step} index={index + 1}>
                                {step}
                            </Step>
                        ))}
                    </ol>
                </section>
                <div className="rounded-md border border-dashed border-line bg-surface-sunken px-3 py-2" data-testid="skill-submit-preview">
                    <p className="font-medium">Preview</p>
                    <p className="text-xs text-ink-muted">
                        {COMING_SOON}. You will see what goes into the {ui.review_noun} before you submit.
                    </p>
                </div>
                <div className="space-y-1.5">
                    <label htmlFor={notesId} className="block">
                        <span className="font-medium">Note for reviewers</span> <span className="text-ink-muted">(optional, added to the {ui.review_noun})</span>
                    </label>
                    <textarea
                        id={notesId}
                        value={notes}
                        onChange={(event) => setNotes(event.target.value)}
                        maxLength={4000}
                        rows={4}
                        placeholder="What changed and why"
                        className={`w-full rounded-md border ${CONTROL_BORDER} bg-surface px-2.5 py-1.5 text-sm ${FOCUS_RING}`}
                        data-testid="skill-submit-notes"
                    />
                </div>
                {error && (
                    <p role="alert" className="rounded-md border border-alert bg-alert-soft px-2.5 py-1.5 text-xs text-alert" data-testid="skill-submit-error">
                        {error}
                    </p>
                )}
            </form>
        </ShellSurface>
    )
}

/**
 * Pick the personal skill to submit. Each row asks the server's dry run; one that would be
 * refused is shown, disabled, with its reason under its name.
 */
export function PickDialog({
    shell,
    skills,
    company,
    check,
    onPick,
    onRename,
    onClose,
}: {
    shell: ShellSurfaces
    skills: readonly SkillSummary[]
    company: readonly CompanySkill[]
    check?: (name: string) => Promise<PublishCheck>
    onPick: (name: string) => void
    /** Open the editor on the skill's Name, for a row whose name is taken. */
    onRename?: (name: string) => void
    onClose: () => void
}) {
    const [checks, setChecks] = useState<Record<string, PublishCheck | 'failed'>>({})
    const reasonId = useId()
    // Each name is asked once per opening, at most MAX_CHECKS at a time; a name the list gains
    // while the pick is open joins the queue.
    const asked = useRef(new Set<string>())
    const queue = useRef<string[]>([])
    const running = useRef(0)
    const mounted = useRef(true)
    useEffect(() => {
        mounted.current = true
        return () => {
            mounted.current = false
        }
    }, [])
    const pump = useCallback(() => {
        if (!check) return
        while (running.current < MAX_CHECKS && queue.current.length > 0) {
            const name = queue.current.shift()!
            running.current += 1
            check(name)
                .then(
                    (answer) => {
                        if (mounted.current) setChecks((was) => ({ ...was, [name]: answer }))
                    },
                    () => {
                        if (mounted.current) setChecks((was) => ({ ...was, [name]: 'failed' }))
                    }
                )
                .finally(() => {
                    running.current -= 1
                    if (mounted.current) pump()
                })
        }
    }, [check])
    useEffect(() => {
        if (!check) return
        for (const skill of skills) {
            if (asked.current.has(skill.name)) continue
            asked.current.add(skill.name)
            queue.current.push(skill.name)
        }
        pump()
    }, [check, skills, pump])

    const reasonOf = (skill: SkillSummary): string | null | undefined => {
        const answer = check ? checks[skill.name] : { kind: null, refusal: null, reason: null }
        if (answer === undefined) return undefined
        if (answer === 'failed') return null
        return refusalText(answer, company.find((entry) => entry.name === skill.name) ?? null)
    }

    return (
        <ShellSurface
            shell={shell}
            kind="modal"
            id="skills.pick"
            open
            onClose={onClose}
            title="Submit a personal skill"
            subtitle="Pick the skill to send for review."
            testId="skill-pick"
            footer={
                <div className="flex justify-end">
                    <button type="button" onClick={onClose} className="agui-button" data-variant="bordered" data-testid="skill-pick-cancel">
                        Cancel
                    </button>
                </div>
            }
        >
            {skills.length === 0 ? (
                <p className="text-sm text-ink-muted" data-testid="skill-pick-none">
                    Nothing to submit: you have no personal skills. Make one in Personal first.
                </p>
            ) : (
                <ul aria-label="Personal skills" className="divide-y divide-line rounded-md border border-line text-sm">
                    {skills.map((skill) => {
                        const reason = reasonOf(skill)
                        const blocked = reason !== null
                        const answer = checks[skill.name]
                        const taken = onRename !== undefined && answer !== undefined && answer !== 'failed' && asksToRename(answer)
                        return (
                            <li key={skill.name} className="flex items-center gap-2">
                                <button
                                    type="button"
                                    aria-disabled={blocked || undefined}
                                    aria-describedby={blocked ? `${reasonId}-${skill.name}` : undefined}
                                    onClick={() => {
                                        if (!blocked) onPick(skill.name)
                                    }}
                                    className={`block min-w-0 flex-1 px-3 py-2 text-left ${FOCUS_RING} ${blocked ? 'cursor-not-allowed' : 'hover:bg-surface-sunken'}`}
                                    data-testid={`pick-${skill.name}`}
                                >
                                    <span className={`block font-semibold ${blocked ? 'text-ink-muted' : ''}`}>/{skill.menu_name}</span>
                                    <span className="block truncate text-xs text-ink-muted">{skill.description}</span>
                                    {reason !== null && (
                                        <span id={`${reasonId}-${skill.name}`} className="mt-0.5 block text-xs text-ink-muted" data-testid={`pick-reason-${skill.name}`}>
                                            {reason === undefined ? CHECKING : reason}
                                        </span>
                                    )}
                                </button>
                                {taken && (
                                    <button
                                        type="button"
                                        onClick={() => onRename(skill.name)}
                                        aria-label={`Rename ${skill.name}`}
                                        className={`agui-button mr-3 shrink-0 ${FOCUS_RING}`}
                                        data-variant="bordered"
                                        data-size="sm"
                                        data-testid={`pick-rename-${skill.name}`}
                                    >
                                        Rename
                                    </button>
                                )}
                            </li>
                        )
                    })}
                </ul>
            )}
        </ShellSurface>
    )
}
