/**
 * Workspace entries: the rows an extension adds to the widget's workspace list — the sidebar
 * rail's foot while the rail is up, the header's overflow menu otherwise — and the labelled
 * header action for a feature that belongs next to the conversation (report, export).
 *
 * One class (`agui-workspace-item`, in agui-react's base stylesheet) for both homes, so every
 * feature's entry looks the same wherever it lands.
 */
import type { ReactNode } from 'react'
import { createPortal } from 'react-dom'
import { Icon, type IconName } from '@ragbits/agui-react'
import type { ChatPluginUiContext } from '../plugins'

/**
 * Where a workspace entry lives right now: the sidebar rail while it is mounted, the header's
 * overflow menu otherwise. Null while neither is — a portal into null renders nothing, which
 * also keeps a feature's fetches scoped to "the user can reach this".
 */
export function workspaceSlot(ctx: Pick<ChatPluginUiContext, 'slots'>): HTMLElement | null {
    return ctx.slots.sidebar ?? ctx.slots.menu
}

/** Portal `children` into the workspace slot, or render nothing while it is unmounted. */
export function WorkspacePortal({
    ctx,
    children,
}: {
    ctx: Pick<ChatPluginUiContext, 'slots'>
    children: ReactNode
}) {
    const slot = workspaceSlot(ctx)
    return slot ? createPortal(children, slot) : null
}

export interface WorkspaceItemProps {
    icon: IconName
    label: string
    /** A trailing count or state, right-aligned in the row. */
    badge?: ReactNode
    disabled?: boolean
    /** Given `href` the row is a real link opening in a new tab (a documentation site), not a button. */
    href?: string
    testId?: string
    onPress?: () => void
}

/** One row in the workspace list: icon, label, optional trailing badge. */
export function WorkspaceItem({ icon, label, badge, disabled, href, testId, onPress }: WorkspaceItemProps) {
    const content = (
        <>
            <Icon name={icon} />
            <span className="min-w-0 flex-1 truncate">{label}</span>
            {badge !== undefined && <span className="agui-workspace-badge">{badge}</span>}
        </>
    )
    if (href)
        return (
            <a
                className="agui-workspace-item"
                href={href}
                target="_blank"
                rel="noopener noreferrer"
                data-testid={testId}
            >
                {content}
            </a>
        )
    return (
        <button type="button" className="agui-workspace-item" data-testid={testId} disabled={disabled} onClick={onPress}>
            {content}
        </button>
    )
}

export interface HeaderActionProps {
    icon: IconName
    label: string
    disabled?: boolean
    /** A danger-toned action (report a problem) — the button's tone, not its behaviour. */
    tone?: 'danger'
    testId?: string
    onPress: () => void
}

/** A labelled action in the header's button row: the widget's own button style, light variant. */
export function HeaderAction({ icon, label, disabled, tone, testId, onPress }: HeaderActionProps) {
    return (
        <button
            type="button"
            className="agui-button"
            data-variant="light"
            data-tone={tone}
            data-testid={testId}
            disabled={disabled}
            onClick={onPress}
            title={label}
        >
            <Icon name={icon} />
            <span className="hidden text-sm sm:inline">{label}</span>
        </button>
    )
}

/** Portal a header action into the header's button row, or render nothing while it is unmounted. */
export function HeaderActionPortal({
    ctx,
    children,
}: {
    ctx: Pick<ChatPluginUiContext, 'slots'>
    children: ReactNode
}) {
    const slot = ctx.slots.headerActions
    return slot ? createPortal(children, slot) : null
}
