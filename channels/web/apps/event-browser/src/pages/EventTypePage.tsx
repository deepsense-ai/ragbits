import { CATEGORY_LABELS, categoryOfType } from '@ragbits/agui'
import { CATEGORY_BG, EventCard, JsonView } from '@ragbits/agui-react'
import { EVENT_EXAMPLES } from '@ragbits/agui/fixtures'
import { EVENT_DOCS } from '../docs'

export function EventTypePage({ type }: { type: string }) {
    const examples = EVENT_EXAMPLES[type]
    const category = categoryOfType(type)

    if (!examples) {
        return (
            <p className="text-ink-muted">
                No such event type: <code className="font-mono">{type}</code>.
                Pick one from the catalog on the left.
            </p>
        )
    }

    return (
        <article>
            <p className="flex items-center gap-2 font-mono text-xs tracking-[0.08em] text-ink-faint uppercase">
                <span
                    aria-hidden
                    className={`size-1.5 rounded-[1.5px] ${CATEGORY_BG[category]}`}
                />
                {CATEGORY_LABELS[category]}
            </p>
            <h1 className="mt-2 font-mono text-2xl font-medium tracking-tight break-words">
                {type}
            </h1>
            <p className="mt-3 max-w-2xl leading-7 text-ink-muted">
                {EVENT_DOCS[type] ?? 'No description yet.'}
            </p>

            {examples.map((example, index) => (
                <section key={index} className="mt-8">
                    <h2 className="font-mono text-[11px] tracking-[0.08em] text-ink-faint uppercase">
                        example {examples.length > 1 ? index + 1 : ''}
                    </h2>
                    <div className="mt-2 grid items-start gap-4 xl:grid-cols-2">
                        <div>
                            <p className="mb-1.5 text-xs text-ink-faint">
                                on the wire
                            </p>
                            <JsonView value={example} />
                        </div>
                        <div>
                            <p className="mb-1.5 text-xs text-ink-faint">
                                rendered
                            </p>
                            <EventCard event={example} />
                        </div>
                    </div>
                </section>
            ))}
        </article>
    )
}
