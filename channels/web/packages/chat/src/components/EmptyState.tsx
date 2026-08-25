import { SCENARIOS } from '@ragbits/agui/fixtures'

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
}: {
    welcome?: { title: string | null; message: string | null }
    starters?: string[]
    /** Smaller type for embedded panels and popups. */
    compact?: boolean
    onPick: (text: string) => void
}) {
    const title = welcome?.title ?? FALLBACK_TITLE
    const message = welcome?.message ?? FALLBACK_MESSAGE
    const prompts = starters?.length
        ? starters
        : TRIGGERABLE.map((scenario) => scenario.prompt)

    // Centred rather than flush-left: with nothing else on screen, a left-aligned block reads as
    // the top of a document. The starters stay centred with it so the whole thing is one target.
    return (
        <div className="flex flex-1 flex-col items-center justify-center py-6 text-center">
            <h1
                className={`max-w-md font-serif leading-snug font-semibold text-balance ${
                    compact ? 'text-[22px]' : 'text-[30px]'
                }`}
            >
                {title}
            </h1>
            <p
                className={`mt-3 max-w-md text-ink-muted ${
                    compact ? 'text-sm leading-6' : 'leading-7'
                }`}
            >
                {message}
            </p>
            {/* The same chips the follow-up suggestions use — one shape for "a prompt you can
                click", whether it opens the conversation or continues it. */}
            <div className="agui-chips mt-6 max-w-lg justify-center">
                {prompts.map((prompt) => (
                    <button
                        key={prompt}
                        type="button"
                        onClick={() => onPick(prompt)}
                        className="agui-chip"
                    >
                        {prompt}
                    </button>
                ))}
            </div>
        </div>
    )
}
