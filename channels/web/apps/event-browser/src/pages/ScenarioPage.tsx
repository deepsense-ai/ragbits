import { useEffect, useState } from 'react'
import type { AguiEvent, LogEntry } from '@ragbits/agui'
import { foldLog } from '@ragbits/agui'
import { ConversationView, EventCard, JsonView } from '@ragbits/agui-react'
import { scenarioByKey } from '@ragbits/agui/fixtures'

const REPLAY_STEP_MS = 60

/** Step a cursor through the log to simulate the stream arriving. */
function useReplay(total: number) {
    const [cursor, setCursor] = useState(total)
    const [playing, setPlaying] = useState(false)

    useEffect(() => {
        if (!playing) return
        if (cursor >= total) {
            setPlaying(false)
            return
        }
        const timer = setTimeout(
            () => setCursor((value) => value + 1),
            REPLAY_STEP_MS
        )
        return () => clearTimeout(timer)
    }, [playing, cursor, total])

    return {
        cursor,
        playing,
        replay: () => {
            setCursor(0)
            setPlaying(true)
        },
        skip: () => {
            setPlaying(false)
            setCursor(total)
        },
    }
}

const LOCAL_ENTRY_TYPES = new Set([
    'USER_MESSAGE',
    'CONFIRMATION_RESPONSE',
    'RUN_CANCELLED',
])

function LogEntryCard({ entry }: { entry: LogEntry }) {
    if (LOCAL_ENTRY_TYPES.has(entry.type)) {
        return (
            <article className="overflow-hidden rounded-md border border-dashed border-line bg-surface">
                <header className="flex items-center gap-2 px-3 py-2">
                    <span
                        aria-hidden
                        className="size-2 shrink-0 rounded-[2px] bg-ink"
                    />
                    <code className="font-mono text-xs font-medium tracking-wide">
                        {entry.type}
                    </code>
                    <span className="ml-auto text-[10px] tracking-[0.08em] text-ink-faint uppercase">
                        local entry
                    </span>
                </header>
                <div className="border-t border-line/70 px-3 pt-1.5 pb-2.5">
                    <p className="mb-1.5 text-xs leading-5 text-ink-muted">
                        Appended by the client, not the wire — user actions are
                        part of the same replayable log.
                    </p>
                    <JsonView value={entry} />
                </div>
            </article>
        )
    }
    return <EventCard event={entry as AguiEvent} />
}

export function ScenarioPage({ scenarioKey }: { scenarioKey: string }) {
    const scenario = scenarioByKey(scenarioKey)
    const total = scenario?.log.length ?? 0
    const { cursor, playing, replay, skip } = useReplay(total)
    const [foldWork, setFoldWork] = useState(true)

    if (!scenario) {
        return (
            <p className="text-ink-muted">
                No such scenario: <code className="font-mono">{scenarioKey}</code>.
            </p>
        )
    }

    const conversation = foldLog(scenario.log.slice(0, cursor))

    return (
        <article>
            <p className="font-mono text-xs tracking-[0.08em] text-ink-faint uppercase">
                scenario · {total} events
            </p>
            <h1 className="mt-2 font-serif text-3xl leading-tight font-semibold">
                {scenario.title}
            </h1>
            <p className="mt-3 max-w-2xl leading-7 text-ink-muted">
                {scenario.description}
            </p>
            {!scenario.prompt.startsWith('(') && (
                <p className="mt-2 text-sm text-ink-muted">
                    Trigger it in the chat:{' '}
                    <code className="rounded bg-surface px-1.5 py-0.5 font-mono text-[13px] break-words">
                        ❯ {scenario.prompt}
                    </code>
                </p>
            )}

            <div className="mt-6 flex flex-wrap items-center gap-3">
                <button
                    type="button"
                    onClick={playing ? skip : replay}
                    className="rounded-md bg-ink px-3.5 py-1.5 text-sm font-medium text-surface hover:bg-ink/85 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
                >
                    {playing ? 'Skip to end' : '▶ Replay the stream'}
                </button>
                <p className="font-mono text-xs text-ink-faint" aria-live="polite">
                    {cursor}/{total} events folded
                </p>
                <label className="flex items-center gap-1.5 text-sm text-ink-muted">
                    <input
                        type="checkbox"
                        checked={foldWork}
                        onChange={(event) => setFoldWork(event.target.checked)}
                    />
                    Fold earlier steps
                </label>
            </div>

            <div className="mt-6 rounded-lg border border-line bg-surface/60 p-4 sm:p-6">
                {/* A replay is a turn in flight: its latest work stays open until the log ends, and it
                    shows the pending row and entry motion a live turn shows. */}
                <ConversationView
                    items={conversation.items}
                    foldWork={foldWork}
                    phase={playing ? 'responding' : undefined}
                />
                {conversation.items.length === 0 && (
                    <p className="text-sm text-ink-faint">
                        Nothing yet — the log is empty at this point.
                    </p>
                )}
            </div>

            <details className="mt-6">
                <summary className="cursor-pointer font-mono text-sm text-ink-muted select-none hover:text-ink">
                    Event log ({total} entries)
                </summary>
                <ol className="mt-3 space-y-2">
                    {scenario.log.map((entry, index) => (
                        <li key={index} className="flex items-start gap-3">
                            <span className="w-8 pt-2 text-right font-mono text-[11px] text-ink-faint">
                                {index + 1}
                            </span>
                            <div className="min-w-0 flex-1">
                                <LogEntryCard entry={entry} />
                            </div>
                        </li>
                    ))}
                </ol>
            </details>
        </article>
    )
}
