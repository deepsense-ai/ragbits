/**
 * The composer's pickers — a turn control (ADR 0142) that chooses one of a few values for the next
 * run: which model, how much reasoning. A native `<details>` popover, like the header's overflow
 * menu, so it needs no open state of its own; the panel opens upward, since the bar sits at the
 * foot of the widget.
 */
import { useRef, useState, type ReactNode } from 'react'
import { Icon, type IconName } from '@ragbits/agui-react'
import { useDismissableDetails } from './useDismissableDetails'

export interface PickerOption<T extends string> {
    value: T
    label: string
    /** A second line under the label — what the choice trades off. */
    hint?: string
}

export interface ComposerPickerProps<T extends string> {
    icon: IconName
    /** The picker's name, read to assistive tech; the pill shows the chosen option instead. */
    name: string
    value: T
    options: readonly PickerOption<T>[]
    onChange: (value: T) => void
    /** Which edge of the pill the menu hangs from — `end` for a picker near the bar's right side,
     *  so the menu opens inward instead of past the widget's edge. */
    align?: 'start' | 'end'
    testId?: string
}

export function ComposerPicker<T extends string>({ icon, name, value, options, onChange, align = 'start', testId }: ComposerPickerProps<T>) {
    const ref = useRef<HTMLDetailsElement>(null)
    const summaryRef = useRef<HTMLElement>(null)
    useDismissableDetails(ref)
    // Mirrors the disclosure's own state for assistive tech; `<details>` exposes nothing itself.
    const [expanded, setExpanded] = useState(false)
    const current = options.find((option) => option.value === value) ?? options[0]
    const pick = (next: T) => {
        onChange(next)
        if (ref.current) ref.current.open = false
        // The option just pressed is hidden now; without this, focus falls to the document.
        summaryRef.current?.focus()
    }
    return (
        <details ref={ref} className="agui-picker relative" onToggle={(event) => setExpanded(event.currentTarget.open)}>
            <summary
                ref={summaryRef}
                className="agui-button agui-composer-pill list-none"
                data-variant="bordered"
                data-size="sm"
                aria-label={`${name}: ${current.label}`}
                aria-haspopup="listbox"
                aria-expanded={expanded}
                title={name}
                data-testid={testId}
            >
                <Icon name={icon} />
                <span className="agui-composer-pill-label">{current.label}</span>
                <Icon name="chevron-down" />
            </summary>
            {/* Rendered only while open: a closed `<details>` still keeps its children in the
                tree, which would leave every option reachable to assistive tech. */}
            {expanded && (
            <div role="listbox" aria-label={name} className="agui-picker-panel" data-align={align}>
                {options.map((option) => (
                    <button
                        key={option.value}
                        type="button"
                        role="option"
                        aria-selected={option.value === value}
                        className="agui-picker-option"
                        onClick={() => pick(option.value)}
                    >
                        <span className="agui-picker-option-text">
                            <span>{option.label}</span>
                            {option.hint && <span className="agui-picker-option-hint">{option.hint}</span>}
                        </span>
                        {option.value === value && <Icon name="check" />}
                    </button>
                ))}
            </div>
            )}
        </details>
    )
}

/** A two-state turn control (deep thinking): a pill that reads pressed or not. */
export function ComposerToggle({
    icon,
    label,
    pressed,
    onToggle,
    testId,
}: {
    icon: IconName
    label: ReactNode
    pressed: boolean
    onToggle: () => void
    testId?: string
}) {
    return (
        <button
            type="button"
            className="agui-button agui-composer-pill"
            data-variant="bordered"
            data-size="sm"
            aria-pressed={pressed}
            data-testid={testId}
            onClick={onToggle}
        >
            <Icon name={icon} />
            <span className="agui-composer-pill-label">{label}</span>
        </button>
    )
}
