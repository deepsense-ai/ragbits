import { EventCard, JsonView } from '@ragbits/agui-react'
import { CUSTOM_EXAMPLES } from '@ragbits/agui/fixtures'
import { CUSTOM_DOCS } from '../docs'

export function CustomNamePage({ name }: { name: string }) {
    const examples = CUSTOM_EXAMPLES[name]

    if (!examples) {
        return (
            <p className="text-ink-muted">
                No such custom event: <code className="font-mono">{name}</code>
                . Pick one from the catalog on the left.
            </p>
        )
    }

    return (
        <article>
            <p className="flex items-center gap-2 font-mono text-xs tracking-[0.08em] text-ink-faint uppercase">
                <span
                    aria-hidden
                    className="size-1.5 rounded-[1.5px] bg-cat-custom"
                />
                CUSTOM · reserved name
            </p>
            <h1 className="mt-2 font-mono text-2xl font-medium tracking-tight break-words">
                {name}
            </h1>
            <p className="mt-3 max-w-2xl leading-7 text-ink-muted">
                {CUSTOM_DOCS[name] ?? 'No description yet.'}
            </p>

            {examples.map((example, index) => (
                <section key={index} className="mt-8">
                    <div className="grid items-start gap-4 xl:grid-cols-2">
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
