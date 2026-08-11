import type { ConversationStatus } from '@ragbits/agui'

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
                        <span className="ml-1.5 font-mono text-xs font-normal text-ink-faint">
                            {subtitle}
                        </span>
                    )}
                </p>
                <div className="ml-auto flex shrink-0 items-center gap-3">
                    {!compact && threadId && (
                        <code
                            className="hidden max-w-40 truncate font-mono text-[11px] text-ink-faint sm:block"
                            title={`thread ${threadId}`}
                        >
                            {threadId}
                        </code>
                    )}
                    <span className="flex items-center gap-1.5 text-xs text-ink-muted">
                        <span
                            aria-hidden
                            className={`size-1.5 rounded-full ${state.dot}`}
                        />
                        {state.label}
                    </span>
                    {onToggleHistory && (
                        <button
                            type="button"
                            onClick={onToggleHistory}
                            aria-pressed={historyOpen}
                            title="Toggle conversation history"
                            className={`rounded-md border px-2.5 py-1 font-mono text-[11px] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent ${
                                // The full variant's history is an aside that only fits large
                                // screens; the compact panel replaces the conversation, so its
                                // toggle is always reachable.
                                compact ? '' : 'hidden lg:block'
                            } ${
                                historyOpen
                                    ? 'border-accent/60 bg-surface text-accent'
                                    : 'border-line bg-surface text-ink-muted hover:border-ink-faint hover:text-ink'
                            }`}
                        >
                            history
                        </button>
                    )}
                    {onCycleTheme && (
                        <button
                            type="button"
                            onClick={onCycleTheme}
                            title="Cycle theme"
                            className="rounded-md border border-line bg-surface px-2.5 py-1 font-mono text-[11px] text-ink-muted hover:border-ink-faint hover:text-ink focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
                        >
                            theme: {theme}
                        </button>
                    )}
                    {/* Plugin header actions land here (portals) — connections toggle,
                        report button, whatever the enabled extensions bring. */}
                    <span ref={actionsSlotRef} className="contents" />
                    <button
                        type="button"
                        onClick={onNewConversation}
                        className="rounded-md border border-line bg-surface px-2.5 py-1 text-xs font-medium text-ink-muted hover:border-ink-faint hover:text-ink focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
                    >
                        New chat
                    </button>
                    {onSignOut && (
                        <button
                            type="button"
                            onClick={onSignOut}
                            title="Sign out"
                            className="rounded-md border border-line bg-surface px-2.5 py-1 font-mono text-[11px] text-ink-muted hover:border-ink-faint hover:text-ink focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
                        >
                            sign out
                        </button>
                    )}
                    {onClose && (
                        <button
                            type="button"
                            onClick={onClose}
                            aria-label="Close chat"
                            className="rounded-md px-1.5 py-1 text-sm leading-none text-ink-muted hover:text-ink focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
                        >
                            ✕
                        </button>
                    )}
                </div>
            </div>
        </header>
    )
}
