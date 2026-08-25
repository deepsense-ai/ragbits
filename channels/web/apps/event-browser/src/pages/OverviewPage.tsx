import {
    AGUI_EVENT_TYPES,
    CATEGORY_LABELS,
    EVENT_CATEGORIES,
    RAGBITS_CUSTOM_NAMES,
    categoryOfType,
} from '@ragbits/agui'
import { CATEGORY_BG } from '@ragbits/agui-react'
import { SCENARIOS } from '@ragbits/agui/fixtures'
import { RETIRED_CUSTOM_DOCS } from '../docs'

export function OverviewPage() {
    return (
        <article className="max-w-2xl">
            <p className="font-mono text-xs tracking-[0.08em] text-ink-faint uppercase">
                ag-ui-protocol 0.1.x · {AGUI_EVENT_TYPES.length} event types ·{' '}
                {RAGBITS_CUSTOM_NAMES.length} ragbits.* names
            </p>
            <h1 className="mt-3 font-serif text-3xl leading-tight font-semibold text-balance">
                A conversation is a fold over an event log.
            </h1>
            <p className="mt-4 leading-7 text-ink-muted">
                Everything the ragbits chat UI renders arrives as AG-UI events
                over SSE. This catalog shows every event type the protocol
                defines: what it means, the exact payload the demo server
                emits, and the component that renders it. The scenario pages go
                further — each one is a full recorded log, folded into a
                conversation by the same pure function the live chat uses, with
                a replay button to watch it stream.
            </p>

            <h2 className="mt-10 font-serif text-xl font-semibold">
                Categories
            </h2>
            <ul className="mt-3 space-y-2">
                {EVENT_CATEGORIES.map((category) => {
                    const count = AGUI_EVENT_TYPES.filter(
                        (type) => categoryOfType(type) === category
                    ).length
                    return (
                        <li
                            key={category}
                            className="flex items-baseline gap-2.5 text-sm"
                        >
                            <span
                                aria-hidden
                                className={`size-2 shrink-0 self-center rounded-[2px] ${CATEGORY_BG[category]}`}
                            />
                            <span className="font-medium">
                                {CATEGORY_LABELS[category]}
                            </span>
                            <span className="text-ink-faint">
                                {category === 'custom'
                                    ? `${count} type + ${RAGBITS_CUSTOM_NAMES.length} reserved names`
                                    : `${count} types`}
                            </span>
                        </li>
                    )
                })}
            </ul>
            <p className="mt-4 text-sm leading-6 text-ink-muted">
                The same hue follows a category everywhere: in this sidebar, on
                each card, and as the tick on the chat's event spine.
            </p>

            <h2 className="mt-10 font-serif text-xl font-semibold">
                Retired custom events
            </h2>
            <p className="mt-3 text-sm leading-6 text-ink-muted">
                A <code className="font-mono text-[13px]">ragbits.*</code> name
                is reserved only when the base protocol has no event for the
                concern. These used to be custom events and are AG-UI-native
                now:
            </p>
            <ul className="mt-3 space-y-2">
                {Object.entries(RETIRED_CUSTOM_DOCS).map(([name, doc]) => (
                    <li key={name} className="text-sm leading-6">
                        <code className="font-mono text-[13px] text-ink-faint line-through">
                            {name}
                        </code>{' '}
                        <span className="text-ink-muted">{doc}</span>
                    </li>
                ))}
            </ul>

            <h2 className="mt-10 font-serif text-xl font-semibold">
                Scenarios
            </h2>
            <ul className="mt-3 space-y-1.5">
                {SCENARIOS.map((scenario) => (
                    <li key={scenario.key} className="text-sm leading-6">
                        <a
                            href={`#/scenarios/${scenario.key}`}
                            className="font-medium underline decoration-line underline-offset-2 hover:text-accent"
                        >
                            {scenario.title}
                        </a>{' '}
                        <span className="text-ink-faint">
                            · {scenario.log.length} events
                        </span>
                    </li>
                ))}
            </ul>
        </article>
    )
}
