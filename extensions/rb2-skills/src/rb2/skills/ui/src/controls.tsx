/**
 * The small controls the skills panel and the skill page share: a tooltip, a disabled button that
 * says why, the on/off switch, a copy's sync pill and the status badge of the caller's own skill.
 */
import { useId, type ReactNode } from 'react'
import { Icon } from '@ragbits/agui-react'
import { isWebUrl, type SkillsUiText, type Submission, type SyncState } from './api'
import { NEEDS_ACTION, STATUS_LABEL, syncTip, type SkillStatus } from './status'

export const COMING_SOON = 'Coming soon'
/** The owner of another person's skill while the server has no display name for them. */
export const SOMEONE_ELSE = 'Someone else'
/** The text with its first letter upper-cased, for a configured word that starts a sentence. */
export const capitalised = (text: string) => text.charAt(0).toUpperCase() + text.slice(1)
export const coreLocked = (ui: SkillsUiText) => `Core skills are always on, so you cannot switch them off. The ${ui.core_owner} updates them.`
export const shippedLocked = (ui: SkillsUiText) => `Shipped skills come with ${ui.app_name} and are always on, so you cannot switch them off.`

// The panel's inputs, selects and segmented groups need 3:1 contrast against the page
// (WCAG 1.4.11); the shared `line` token is lighter than that, `ink-faint` is not.
export const CONTROL_BORDER = 'border-ink-faint'
export const FOCUS_RING = 'focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent'

export const NARROW = 'w-24'
export const ROW_BUTTON = 'w-[102px] bg-paper'

/**
 * A button for something the panel cannot do here: shown, so the layout is final, and focusable,
 * so keyboard users reach the reason. `aria-disabled` instead of `disabled` keeps it in the tab order.
 */
export function Placeholder({
    label,
    reason = COMING_SOON,
    ariaLabel,
    width = NARROW,
    variant = 'light',
    size = 'sm',
    side,
    testId,
}: {
    label: ReactNode
    reason?: string
    ariaLabel?: string
    width?: string
    variant?: string
    size?: 'sm' | 'md'
    /** Where the reason opens; `below` for a button with something over it, such as a page header. */
    side?: 'above' | 'below'
    testId?: string
}) {
    return (
        <WithTip text={reason} side={side} testId={testId && `${testId}-reason`}>
            {(describedBy) => (
                <button
                    type="button"
                    aria-disabled="true"
                    aria-label={ariaLabel}
                    aria-describedby={describedBy}
                    onClick={(event) => event.preventDefault()}
                    className={`agui-button ${width} cursor-not-allowed opacity-50`}
                    data-variant={variant}
                    data-size={size === 'sm' ? 'sm' : undefined}
                    data-testid={testId}
                >
                    {label}
                </button>
            )}
        </WithTip>
    )
}

/**
 * Text shown beside its element on hover and on keyboard focus, and read as the element's
 * description. It stays in the DOM, hidden by CSS, so `aria-describedby` always resolves.
 */
export function WithTip({
    text,
    testId,
    align = 'right',
    side = 'above',
    block = false,
    children,
}: {
    text: string
    testId?: string
    align?: 'left' | 'right'
    side?: 'above' | 'below'
    /** Take the full width, for a card in a grid. */
    block?: boolean
    children: (describedBy: string) => ReactNode
}) {
    const id = useId()
    return (
        <span className={`group relative ${block ? 'flex' : 'inline-flex'}`}>
            {children(id)}
            <span
                id={id}
                role="tooltip"
                data-testid={testId}
                className={`pointer-events-none invisible absolute ${side === 'below' ? 'top-full mt-1.5' : 'bottom-full mb-1.5'} ${align === 'left' ? 'left-0' : 'right-0'} z-10 w-max max-w-60 whitespace-pre-line rounded-md bg-ink px-2.5 py-1.5 text-xs font-normal text-paper opacity-0 shadow-lg transition-opacity group-focus-within:visible group-focus-within:opacity-100 group-hover:visible group-hover:opacity-100`}
            >
                {text}
            </span>
        </span>
    )
}

/** The on/off switch of a row; `locked` keeps it where it is and says why in a tooltip. */
export function Switch({ name, on, busy, onChange, locked }: { name: string; on: boolean; busy?: boolean; onChange?: (on: boolean) => void; locked?: string }) {
    const track = (describedBy?: string) => (
        <button
            type="button"
            role="switch"
            aria-checked={on}
            aria-label={`Use ${name}`}
            aria-disabled={locked ? true : undefined}
            aria-describedby={describedBy}
            disabled={!locked && busy}
            onClick={locked ? undefined : () => onChange?.(!on)}
            className={`inline-flex h-5 w-9 shrink-0 items-center rounded-full transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent ${
                on ? 'bg-accent' : 'bg-ink-faint'
            } ${locked ? 'cursor-not-allowed opacity-50' : 'cursor-pointer disabled:opacity-50'}`}
            data-testid={`switch-${name}`}
        >
            <span aria-hidden="true" className={`size-4 rounded-full bg-paper shadow transition-transform ${on ? 'translate-x-4.5' : 'translate-x-0.5'}`} />
        </button>
    )
    if (!locked) return track()
    return (
        <WithTip text={locked} testId={`switch-tip-${name}`}>
            {(describedBy) => track(describedBy)}
        </WithTip>
    )
}

/** "In sync" or "Out of sync" for a copy of the caller's company skill; the hover says which side changed. */
export function SyncPill({ name, sync, version, align = 'right', side }: { name: string; sync: SyncState; version: number; align?: 'left' | 'right'; side?: 'above' | 'below' }) {
    const inSync = sync === 'in_sync'
    return (
        <WithTip text={syncTip(sync, version)} align={align} side={side} testId={`sync-tip-${name}`}>
            {(describedBy) => (
                <button
                    type="button"
                    aria-describedby={describedBy}
                    className={`inline-flex cursor-default items-center gap-1 whitespace-nowrap rounded-full border px-2 py-0.5 text-xs ${FOCUS_RING} ${
                        inSync ? 'border-line text-ink-muted' : 'border-accent/60 bg-accent-soft text-accent'
                    }`}
                    data-testid={`sync-${name}`}
                    data-sync={sync}
                >
                    {inSync ? <span aria-hidden="true">✓</span> : <Icon name="refresh" />}
                    {inSync ? 'In sync' : 'Out of sync'}
                </button>
            )}
        </WithTip>
    )
}

const DOT: Record<SkillStatus, string> = {
    public: 'bg-accent',
    private: 'border border-ink-muted',
    in_review: 'bg-warning',
    removal_in_review: 'bg-warning',
    changes_requested: 'bg-warning',
    checks_failed: 'bg-warning',
    declined: 'bg-ink-faint',
}

/**
 * One badge style for every status, told apart by its dot; links to the pull request when there is one.
 * A status in which the author must act is amber all over, not only its dot.
 */
export function StatusBadge({ name, status, submission, reviewNoun }: { name: string; status: SkillStatus; submission?: Submission | null; reviewNoun: string }) {
    const text = STATUS_LABEL[status]
    const tone = NEEDS_ACTION.includes(status) ? 'border-warning bg-warning/10 text-ink' : 'border-line text-ink-muted'
    const badge = (
        <span className={`inline-flex items-center gap-1.5 whitespace-nowrap rounded-full border px-2 py-0.5 text-xs ${tone}`}>
            <span aria-hidden="true" className={`size-2 shrink-0 rounded-full ${DOT[status]}`} />
            {text}
        </span>
    )
    const common = { 'data-testid': `status-${name}`, 'data-status': status }
    if (!submission || submission.state === 'merged' || !isWebUrl(submission.url)) return <span {...common}>{badge}</span>
    return (
        <a {...common} href={submission.url} target="_blank" rel="noreferrer" aria-label={`${text}, open ${reviewNoun} #${submission.number}`}>
            {badge}
        </a>
    )
}
