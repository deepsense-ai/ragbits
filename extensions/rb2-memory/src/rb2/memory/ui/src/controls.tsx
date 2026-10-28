import type { ReactNode } from 'react'
import { Icon, type IconName } from '@ragbits/agui-react'

export function SectionHeading({ title, count }: { title: string; count: number | null }) {
    return (
        <div className="mb-2.5 flex items-baseline gap-2">
            <h3 className="text-[11.5px] font-semibold uppercase tracking-[0.09em] text-ink-muted">{title}</h3>
            {count !== null && <span className="text-xs text-ink-muted">{count}</span>}
        </div>
    )
}

export function Switch({
    checked,
    label,
    disabled,
    onChange,
}: {
    checked: boolean
    label: string
    disabled: boolean
    onChange: (checked: boolean) => void
}) {
    return (
        <button
            type="button"
            role="switch"
            aria-checked={checked}
            aria-label={label}
            disabled={disabled}
            onClick={() => onChange(!checked)}
            className={
                'inline-flex h-[22px] w-10 shrink-0 cursor-pointer items-center rounded-full p-0.5 transition-colors ' +
                'focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent ' +
                'disabled:cursor-default disabled:opacity-50 ' +
                (checked ? 'justify-end bg-accent' : 'justify-start bg-ink-faint/50')
            }
        >
            <span className={'size-[18px] rounded-full ' + (checked ? 'bg-accent-contrast' : 'bg-surface')} />
        </button>
    )
}

export interface ChoiceOption<T extends string> {
    value: T
    label: string
}

/** Options of one fixed width each, so picking one keeps every option in place. */
export function SegmentedChoice<T extends string>({
    name,
    labelledBy,
    options,
    current,
    onChange,
}: {
    name: string
    labelledBy: string
    options: ChoiceOption<T>[]
    current: T
    onChange: (value: T) => void
}) {
    return (
        <div
            role="radiogroup"
            aria-labelledby={labelledBy}
            className="flex shrink-0 gap-0.5 rounded-md border border-line bg-surface-sunken p-0.5"
        >
            {options.map((option) => (
                <label
                    key={option.value}
                    className={
                        'relative flex h-7 w-[132px] cursor-pointer items-center justify-center rounded-agui text-[13px] font-medium ' +
                        'transition-colors has-[:focus-visible]:outline-2 has-[:focus-visible]:outline-accent ' +
                        (option.value === current ? 'bg-accent-soft text-accent' : 'text-ink-muted hover:text-ink')
                    }
                >
                    <input
                        type="radio"
                        name={name}
                        value={option.value}
                        checked={option.value === current}
                        onChange={() => onChange(option.value)}
                        className="sr-only"
                    />
                    {option.label}
                </label>
            ))}
        </div>
    )
}

export function IconButton({
    icon,
    label,
    title,
    danger,
    disabled,
    onClick,
}: {
    icon: IconName
    label: string
    title: string
    danger: boolean
    disabled: boolean
    onClick: () => void
}) {
    return (
        <button
            type="button"
            className="agui-button"
            data-variant="light"
            data-size="sm"
            data-icon-only
            data-tone={danger ? 'danger' : undefined}
            aria-label={label}
            title={title}
            disabled={disabled}
            onClick={onClick}
        >
            <Icon name={icon} />
        </button>
    )
}

/** Red at rest, for Delete all and a confirmed delete, so the person sees what is about to go. */
export function DangerButton({
    filled,
    label,
    disabled,
    onClick,
    children,
}: {
    filled: boolean
    label: string | undefined
    disabled: boolean
    onClick: () => void
    children: ReactNode
}) {
    return (
        <button
            type="button"
            className={
                'agui-button ' + (filled ? 'bg-alert text-paper hover:opacity-85' : 'text-alert hover:bg-alert-soft')
            }
            data-size="sm"
            aria-label={label}
            disabled={disabled}
            onClick={onClick}
        >
            {children}
        </button>
    )
}
