/**
 * ChatPopup — the messenger-style variant: a floating launcher button pinned
 * to a viewport corner that opens the embedded ChatWidget in a card above it.
 *
 * The panel stays mounted while closed (just hidden), so the conversation —
 * including a stream in flight — survives closing and reopening the popup.
 */
import { useState } from 'react'
import { ChatWidget, type ChatWidgetProps } from './ChatWidget'

export interface ChatPopupProps
    extends Omit<ChatWidgetProps, 'variant' | 'onClose' | 'className'> {
    /** Which viewport corner to pin to. */
    position?: 'bottom-right' | 'bottom-left'
    defaultOpen?: boolean
    /** Accessible label for the launcher button. */
    label?: string
}

const CORNER = {
    'bottom-right': { launcher: 'right-4', panel: 'right-4 sm:right-6' },
    'bottom-left': { launcher: 'left-4', panel: 'left-4 sm:left-6' },
}

export function ChatPopup({
    position = 'bottom-right',
    defaultOpen = false,
    label = 'Chat with the agent',
    ...widgetProps
}: ChatPopupProps) {
    const [open, setOpen] = useState(defaultOpen)
    const corner = CORNER[position]

    return (
        <>
            <div
                role="dialog"
                aria-label={label}
                className={`fixed bottom-20 z-50 h-[min(37.5rem,calc(100dvh-6.5rem))] w-[min(24rem,calc(100vw-2rem))] overflow-hidden rounded-xl border border-line shadow-2xl ${corner.panel} ${open ? '' : 'hidden'}`}
            >
                <ChatWidget
                    {...widgetProps}
                    variant="embedded"
                    onClose={() => setOpen(false)}
                    className="rounded-xl"
                />
            </div>
            <button
                type="button"
                aria-label={open ? 'Close chat' : label}
                aria-expanded={open}
                onClick={() => setOpen((o) => !o)}
                // `text-accent-contrast`, not `text-white`: a theme is free to pick a light accent
                // (ragbits's dark half does), and white on it fails contrast — the token is the half
                // of the pair that's guaranteed to read.
                className={`fixed bottom-4 z-50 flex size-13 items-center justify-center rounded-full bg-accent text-accent-contrast shadow-lg transition-transform hover:scale-105 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent ${corner.launcher}`}
            >
                {open ? (
                    <svg
                        aria-hidden
                        viewBox="0 0 24 24"
                        className="size-5"
                        fill="none"
                        stroke="currentColor"
                        strokeWidth="2.5"
                        strokeLinecap="round"
                    >
                        <path d="M6 6l12 12M18 6L6 18" />
                    </svg>
                ) : (
                    <svg
                        aria-hidden
                        viewBox="0 0 24 24"
                        className="size-6"
                        fill="currentColor"
                    >
                        <path d="M12 3C6.9 3 3 6.6 3 11c0 2.2 1 4.2 2.6 5.6-.2 1-.7 2.1-1.5 3 1.6-.1 3.1-.6 4.2-1.4 1.1.5 2.4.8 3.7.8 5.1 0 9-3.6 9-8s-3.9-8-9-8z" />
                    </svg>
                )}
            </button>
        </>
    )
}
