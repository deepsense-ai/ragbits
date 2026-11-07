/**
 * The two placed homes of ADR 0142 a plugin renders into. A *workspace entry* is a row in the widget's workspace list —
 * the sidebar rail's foot while the rail is up, the header's overflow menu otherwise — for what
 * acts on the person or the deployment rather than on one conversation (skills, memory,
 * settings, connections, the admin console). A *conversation action* is a labelled button in the
 * header's row for what acts on the open conversation from the outside (share, report, files).
 *
 * One class (`agui-workspace-item`, in agui-react's base stylesheet) for both workspace homes,
 * so every feature's entry looks the same wherever it lands.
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
    /** An onboarding tour's anchor, rendered as `data-tour` for its steps to select. */
    tour?: string
    testId?: string
    onPress?: () => void
}

/** One row in the workspace list: icon, label, optional trailing badge. */
export function WorkspaceItem({ icon, label, badge, disabled, href, tour, testId, onPress }: WorkspaceItemProps) {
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
                title={label}
                data-tour={tour}
                data-testid={testId}
            >
                {content}
            </a>
        )
    return (
        <button
            type="button"
            className="agui-workspace-item"
            // The rail's icon strip shows the icon alone; the label stays one hover away.
            title={label}
            data-tour={tour}
            data-testid={testId}
            disabled={disabled}
            onClick={onPress}
        >
            {content}
        </button>
    )
}

export interface HeaderActionProps {
    icon: IconName
    label: string
    /** A trailing count (generated files), shown after the label. */
    badge?: ReactNode
    disabled?: boolean
    /** A danger-toned action (report a problem) — the button's tone, not its behaviour. */
    tone?: 'danger'
    /** An onboarding tour's anchor, rendered as `data-tour` for its steps to select. */
    tour?: string
    testId?: string
    onPress: () => void
}

/** A conversation action in the header's button row: the widget's own button style, light variant. */
export function HeaderAction({ icon, label, badge, disabled, tone, tour, testId, onPress }: HeaderActionProps) {
    return (
        <button
            type="button"
            className="agui-button"
            data-variant="light"
            data-tone={tone}
            data-tour={tour}
            data-testid={testId}
            disabled={disabled}
            onClick={onPress}
            title={label}
        >
            <Icon name={icon} />
            <span className="hidden text-sm sm:inline">{label}</span>
            {badge !== undefined && <span className="agui-header-badge">{badge}</span>}
        </button>
    )
}

/** Portal a conversation action into the header's button row, or render nothing while it is unmounted. */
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
