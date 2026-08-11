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

    return (
        <div className="flex flex-1 flex-col justify-center py-6">
            {!compact && (
                <p className="font-mono text-xs tracking-[0.08em] text-ink-faint uppercase">
                    POST /agui · text/event-stream
                </p>
            )}
            <h1
                className={`mt-3 max-w-md font-serif leading-snug font-semibold text-balance ${
                    compact ? 'text-[21px]' : 'text-[28px]'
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
            <div className="mt-5 flex max-w-lg flex-wrap gap-2">
                {prompts.map((prompt) => (
                    <button
                        key={prompt}
                        type="button"
                        onClick={() => onPick(prompt)}
                        className="rounded-full border border-line bg-surface px-3.5 py-1.5 text-[13px] text-ink-muted hover:border-accent hover:text-accent focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
                    >
                        {prompt}
                    </button>
                ))}
            </div>
        </div>
    )
}
