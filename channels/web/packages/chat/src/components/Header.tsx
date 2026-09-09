import type { ConversationStatus } from '@ragbits/agui'
import { Icon } from '@ragbits/agui-react'

const STATUS: Record<
    ConversationStatus | 'streaming',
    { label: string; dot: string }
> = {
    idle: { label: 'ready', dot: 'bg-ink-faint' },
    running: { label: 'streaming', dot: 'animate-tick bg-accent' },
    streaming: { label: 'streaming', dot: 'animate-tick bg-accent' },
    'awaiting-confirmation': {
        label: 'waiting for you',
        dot: 'bg-cat-tool',
    },
    error: { label: 'error', dot: 'bg-alert' },
}

export function Header({
    title = 'ragbits',
    subtitle = '/ ag-ui console',
    compact = false,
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
}: {
    title?: string
    subtitle?: string
    /** Tight paddings and no thread id — for embedded panels and popups. */
    compact?: boolean
    threadId: string | null
    status: ConversationStatus
    streaming: boolean
    onNewConversation: () => void
    historyOpen?: boolean
    onToggleHistory?: () => void
    theme?: string
    onCycleTheme?: () => void
    /** Renders an ✕ button — for hosts that can dismiss the widget (popup). */
    onClose?: () => void
    /** Renders a "Sign out" button — only passed when the full variant is auth-gated. */
    onSignOut?: () => void
    /** Target for plugin-contributed header actions (ChatPluginUiContext.slots.headerActions):
     *  active plugins portal their buttons here, between the core toggles and "New chat". */
    actionsSlotRef?: (el: HTMLElement | null) => void
}) {
    const state = STATUS[streaming ? 'streaming' : status]
    return (
        <header className="z-10 shrink-0 border-b border-line bg-paper/90 backdrop-blur">
            <div
                className={
                    compact
                        ? 'flex w-full items-center gap-3 px-4 py-2.5'
                        : 'mx-auto flex w-full max-w-3xl items-center gap-3 px-4 py-3 sm:px-6'
                }
            >
                <p className="truncate text-sm font-semibold tracking-tight">
                    {title}
                    {subtitle && (
                        <span className="ml-1.5 hidden font-mono text-xs font-normal text-ink-faint sm:inline">
                            {subtitle}
                        </span>
                    )}
                </p>
                {/* Two clusters: the read-only state of the conversation, then the controls.
                    Icon buttons sit on a tight gap so they read as one toolbar rather than a
                    row of separate widgets; the mr-1 keeps them off the status text. */}
                <div className="ml-auto flex shrink-0 items-center gap-1">
                    {!compact && threadId && (
                        <code
                            className="mr-1 hidden max-w-40 truncate font-mono text-[11px] text-ink-faint sm:block"
                            title={`thread ${threadId}`}
                        >
                            {threadId}
                        </code>
                    )}
                    <span className="mr-1 flex items-center gap-1.5 text-xs text-ink-muted">
                        <span
                            aria-hidden
                            className={`size-1.5 rounded-full ${state.dot}`}
                        />
                        {state.label}
                    </span>
                    {/* No responsive hiding here any more: the widget decides whether this does
                        anything at a given width and simply withholds the callback, so the
                        breakpoint has one definition (ChatWidget's RAIL_MIN_WIDTH). */}
                    {onToggleHistory && (
                        <button
                            type="button"
                            onClick={onToggleHistory}
                            aria-pressed={historyOpen}
                            aria-label="Toggle sidebar"
                            title="Sidebar — conversations and connections"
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
                    {/* Plugin header actions land here (portals) — the bug-report button,
                        whatever else the enabled extensions bring. Connections is NOT one of
                        them any more: it lives in the sidebar rail, under the toggle above. */}
                    <details className="relative">
                        <summary className="agui-button cursor-pointer" aria-label="Chat tools">Tools</summary>
                        <div ref={actionsSlotRef} className="absolute right-0 z-30 mt-2 flex max-h-[70dvh] w-64 flex-col items-stretch gap-1 overflow-y-auto rounded-lg border border-line bg-paper p-2 shadow-lg" />
                    </details>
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
