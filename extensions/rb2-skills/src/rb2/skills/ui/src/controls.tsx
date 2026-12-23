/**
 * The small controls the skills panel and the skill page share: a tooltip, a disabled button that
 * says why, and the on/off switch.
 */
import { useId, type ReactNode } from 'react'
import type { SkillsUiText } from './api'

export const COMING_SOON = 'Coming soon'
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
