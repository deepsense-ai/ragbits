import type { PointerEvent, ReactNode } from 'react'
import { SCENARIOS } from '@ragbits/agui/fixtures'
import { Icon } from '@ragbits/agui-react'

/** Scenarios the demo server can actually be triggered into by a message —
 *  the fallback starters when the server config names none. */
const TRIGGERABLE = SCENARIOS.filter(
    (scenario) => !scenario.prompt.startsWith('(')
)

const FALLBACK_TITLE = 'Talk to the agent, watch the protocol.'
const FALLBACK_MESSAGE =
    'Every reply arrives as AG-UI events — text, reasoning, plans, tool ' +
    'calls — and this conversation is nothing but their fold. Try a flow:'

export function EmptyState({
    welcome,
    starters,
    compact = false,
    onPick,
    children,
}: {
    welcome?: { title: string | null; message: string | null }
    starters?: string[]
    /** Smaller type for embedded panels and popups. */
    compact?: boolean
    onPick: (text: string) => void
    /** The composer, when the host wants it between the greeting and the starters. */
    children?: ReactNode
}) {
    const title = welcome?.title ?? FALLBACK_TITLE
    const message = welcome?.message ?? FALLBACK_MESSAGE
    const prompts = starters?.length
        ? starters
        : TRIGGERABLE.map((scenario) => scenario.prompt)

    // Vertically centred in the column, flush-left inside it: with the composer sitting in the
    // middle of the block the whole thing reads as one prompt — greeting, box, ways to start —
    // rather than a document heading over an empty page.
    return (
        <div
            className={`agui-empty flex flex-1 flex-col justify-center ${
                compact ? 'gap-4 py-4' : 'gap-7 py-6'
            }`}
        >
            <div className={compact ? 'space-y-1.5' : 'space-y-2'}>
                <h1
                    className={`font-serif font-medium tracking-tight text-balance ${
                        compact ? 'text-[24px] leading-tight' : 'text-[40px] leading-[46px]'
                    }`}
                >
                    {title}
                </h1>
                <p
                    className={`max-w-xl text-ink-muted text-pretty ${
                        compact ? 'text-sm leading-6' : 'text-[17px] leading-7'
                    }`}
                >
                    {message}
                </p>
            </div>
            {children}
            {/* Starters are cards, not chips: a fresh page has the room, and a card carries a
                whole sentence at reading size. Follow-up suggestions stay chips (FollowupChips)
                because they sit in the footer's one line. */}
            <div
                // Where the pointer is over a card, for the theme's edge light (`--agui-pointer-x/y`).
                onPointerMove={followPointer}
                className={`agui-starters grid gap-3 ${
                    compact ? 'grid-cols-1' : 'grid-cols-1 sm:grid-cols-2 lg:grid-cols-3'
                }`}
            >
                {prompts.map((prompt) => (
                    <button
                        key={prompt}
                        type="button"
                        onClick={() => onPick(prompt)}
                        className="agui-starter"
                    >
                        <span className="agui-starter-text">{prompt}</span>
                        <Icon name="chevron-right" />
                    </button>
                ))}
            </div>
        </div>
    )
}

/** Hands the card under a mouse pointer its position, as custom properties a theme may light it by. */
function followPointer(event: PointerEvent<HTMLDivElement>) {
    if (event.pointerType !== 'mouse') return
    const card = (event.target as Element).closest<HTMLElement>('.agui-starter')
    if (!card) return
    const box = card.getBoundingClientRect()
    card.style.setProperty('--agui-pointer-x', `${event.clientX - box.left}px`)
    card.style.setProperty('--agui-pointer-y', `${event.clientY - box.top}px`)
}
