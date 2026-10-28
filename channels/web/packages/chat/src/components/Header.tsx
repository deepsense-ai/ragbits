import { useRef, type ReactNode } from 'react'
import type { ConversationStatus } from '@ragbits/agui'
import { Icon } from '@ragbits/agui-react'
import { HeaderPlaceholders, WorkspacePlaceholders } from './Placeholders'
import { useDismissableDetails } from './useDismissableDetails'
import { useInert } from './useInert'

const STATUS: Record<
    ConversationStatus | 'streaming',
    { label: string; dot: string }
> = {
    idle: { label: 'Ready', dot: 'bg-success' },
    running: { label: 'Streaming', dot: 'animate-tick bg-accent' },
    streaming: { label: 'Streaming', dot: 'animate-tick bg-accent' },
    'awaiting-confirmation': {
        label: 'Waiting for you',
        dot: 'bg-cat-tool',
    },
    error: { label: 'Error', dot: 'bg-alert' },
}

export function Header({
    title = 'ragbits',
    subtitle = '/ ag-ui console',
    compact = false,
    brandInRail = false,
    conversationTitle,
    viewOnly = false,
    threadId,
    status,
    streaming,
    onNewConversation,
    historyOpen,
    onToggleHistory,
    theme,
    onCycleTheme,
    onClose,
    onSignOut,
    actionsSlotRef,
    centerSlotRef,
    menuSlotRef,
    recede,
}: {
    title?: string
    subtitle?: string
    /** Tight paddings and no thread id — for embedded panels and popups. */
    compact?: boolean
    /** The sidebar rail is showing the brand, so the header names the conversation instead. */
    brandInRail?: boolean
    /** The open conversation's name, shown in place of "Conversation" while the rail has the brand. */
    conversationTitle?: ReactNode
    /** The open conversation can be read but not replied to — said beside its name. */
    viewOnly?: boolean
    threadId: string | null
    status: ConversationStatus
    streaming: boolean
    /** Withheld while the rail is open — its "New conversation" button is the one control then. */
    onNewConversation?: () => void
    historyOpen?: boolean
    onToggleHistory?: () => void
    theme?: string
    onCycleTheme?: () => void
    /** Renders an ✕ button — for hosts that can dismiss the widget (popup). */
    onClose?: () => void
    /** Renders a "Sign out" button — only passed when the full variant is auth-gated. */
    onSignOut?: () => void
    /** Target for plugin-contributed header actions (ChatPluginUiContext.slots.headerActions):
     *  active plugins portal their buttons here, inline between the status and the core toggles. */
    actionsSlotRef?: (el: HTMLElement | null) => void
    /** Target for the header's centre slot (ChatPluginUiContext.slots.headerCenter): one compact
     *  control between the title and the action cluster, centred in the header. Withheld
     *  (undefined) by the widget where the header has no room for it. */
    centerSlotRef?: (el: HTMLElement | null) => void
    /** Target for the overflow menu (ChatPluginUiContext.slots.menu). When given, a "More"
     *  button opens a popover the workspace plugins land in — the stand-in for the sidebar rail
     *  where the rail does not fit. Withheld (undefined) while the rail is up. */
    menuSlotRef?: (el: HTMLElement | null) => void
    /** Selecting turns: the header recedes and stops taking input (see `.agui-recede`). */
    recede?: boolean
}) {
    const inertRef = useInert<HTMLElement>(recede === true)
    const state = STATUS[streaming ? 'streaming' : status]
    return (
        <header
            ref={inertRef}
            className="agui-header agui-recede z-10 shrink-0 border-b border-line bg-paper/90 backdrop-blur"
        >
            <div
                className={
                    compact
                        ? 'flex w-full items-center gap-3 px-4 py-2.5'
                        : 'flex w-full items-center gap-3 px-4 py-3 sm:px-5'
                }
            >
                {/* Three regions: the title, an optional centred control, the action cluster.
                    The two outer regions grow equally from zero so a plugin's centre control
                    (the search trigger) sits at the header's midpoint, not at the midpoint of
                    whatever the title left over. With the slot empty they simply meet. */}
                <div className="agui-header-title flex min-w-0 flex-1 basis-0 items-center">
                    {brandInRail ? (
                        <>
                            <p className="min-w-0 truncate text-sm text-ink-muted">
                                {threadId ? (conversationTitle ?? 'Conversation') : 'New conversation'}
                            </p>
                            {threadId && viewOnly && (
                                <span className="ml-2 shrink-0 rounded-full bg-accent-soft px-2 py-0.5 text-xs text-accent">
                                    View only
                                </span>
                            )}
                        </>
                    ) : (
                        <p className="truncate text-sm font-semibold tracking-tight">
                            {title}
                            {subtitle && (
                                <span className="ml-1.5 hidden text-xs font-normal text-ink-faint sm:inline">
                                    {subtitle}
                                </span>
                            )}
                        </p>
                    )}
                </div>
                {centerSlotRef && (
                    <div
                        ref={centerSlotRef}
                        data-chat-slot="header-center"
                        className="agui-header-center"
                    />
                )}
                {/* Two clusters: the read-only state of the conversation, then the controls.
                    Plugin conversation actions (share, report, files) sit inline between them, so
                    the row reads as one toolbar; the widget's own session chrome — theme, sign-out —
                    closes the row (ADR 0142). */}
                <div className="agui-header-actions-cluster flex flex-1 basis-0 shrink-0 items-center justify-end gap-1">
                    <span className="agui-status mr-1 flex items-center gap-1.5 text-xs text-ink-muted">
                        <span
                            aria-hidden
                            className={`size-1.5 rounded-full ${state.dot}`}
                        />
                        {state.label}
                    </span>
                    <div
                        ref={actionsSlotRef}
                        className="agui-header-actions flex items-center gap-1"
                    />
                    <div className="agui-header-actions flex items-center gap-1">
                        <HeaderPlaceholders />
                    </div>
                    {/* No responsive hiding here any more: the widget decides whether this does
                        anything at a given width and simply withholds the callback, so the
                        breakpoint has one definition (ChatWidget's RAIL_MIN_WIDTH). */}
                    {onToggleHistory && (
                        <button
                            type="button"
                            onClick={onToggleHistory}
                            aria-pressed={historyOpen}
                            aria-label="Toggle sidebar"
                            title="Sidebar — conversations and workspace"
                            className="agui-button"
                            data-variant="light"
                            data-icon-only
                        >
                            <Icon name="panel-left" />
                        </button>
                    )}
                    {onCycleTheme && (
                        <button
                            type="button"
                            onClick={onCycleTheme}
                            aria-label={`Cycle theme (current: ${theme})`}
                            // The cycle runs through however many themes the server offers, so the
                            // glyph names the control rather than the next state — a sun/moon pair
                            // would promise a binary toggle this isn't.
                            title={`Theme: ${theme}`}
                            className="agui-button"
                            data-variant="light"
                            data-icon-only
                        >
                            <Icon name="contrast" />
                        </button>
                    )}
                    {menuSlotRef && <OverflowMenu slotRef={menuSlotRef} />}
                    {onNewConversation && (
                        <button
                            type="button"
                            onClick={onNewConversation}
                            aria-label="New chat"
                            title="New chat"
                            className="agui-button"
                            data-variant="bordered"
                            data-icon-only
                        >
                            <Icon name="compose" />
                        </button>
                    )}
                    {onSignOut && (
                        <button
                            type="button"
                            onClick={onSignOut}
                            aria-label="Sign out"
                            title="Sign out"
                            className="agui-button"
                            data-variant="light"
                            data-icon-only
                        >
                            <Icon name="log-out" />
                        </button>
                    )}
                    {onClose && (
                        <button
                            type="button"
                            onClick={onClose}
                            aria-label="Close chat"
                            title="Close"
                            className="agui-button"
                            data-variant="light"
                            data-icon-only
                        >
                            <Icon name="x" />
                        </button>
                    )}
                </div>
            </div>
        </header>
    )
}

/**
 * The workspace overflow menu. A native `<details>` so it needs no state of its own, plus the
 * two behaviours a disclosure lacks and a menu needs (`useDismissableDetails`). The
 * slot inside stays mounted while the menu is shut, so plugins keep their portals (and their
 * fetches) across open/close — only visibility changes. The panel is the rail foot's stand-in,
 * so it holds the same list: the plugins' workspace slot, then the widget's own entries.
 */
function OverflowMenu({ slotRef }: { slotRef: (el: HTMLElement | null) => void }) {
    const ref = useRef<HTMLDetailsElement>(null)
    useDismissableDetails(ref)
    return (
        <details ref={ref} className="agui-menu relative">
            <summary
                className="agui-button cursor-pointer list-none"
                data-variant="light"
                data-icon-only
                aria-label="Workspace menu"
                title="Workspace"
            >
                <Icon name="more" />
            </summary>
            <div className="agui-menu-panel absolute right-0 z-30 mt-2 flex max-h-[70dvh] w-64 flex-col items-stretch gap-0.5 overflow-y-auto rounded-agui-lg border border-line bg-paper p-1.5 shadow-lg">
                <div ref={slotRef} className="agui-menu-slot" />
                <WorkspacePlaceholders />
            </div>
        </details>
    )
}
