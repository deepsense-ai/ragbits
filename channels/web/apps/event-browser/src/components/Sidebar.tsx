import type { EventCategory } from '@ragbits/agui'
import {
    AGUI_EVENT_TYPES,
    CATEGORY_LABELS,
    EVENT_CATEGORIES,
    RAGBITS_CUSTOM_NAMES,
    categoryOfType,
} from '@ragbits/agui'
import { CATEGORY_BG } from '@ragbits/agui-react'
import { SCENARIOS } from '@ragbits/agui/fixtures'

function NavLink({
    href,
    active,
    children,
    mono = true,
}: {
    href: string
    active: boolean
    children: React.ReactNode
    mono?: boolean
}) {
    return (
        <a
            href={href}
            aria-current={active ? 'page' : undefined}
            className={`block truncate rounded px-2 py-1 text-[12.5px] leading-5 ${mono ? 'font-mono' : ''} ${
                active
                    ? 'bg-ink text-surface'
                    : 'text-ink-muted hover:bg-line/60 hover:text-ink'
            }`}
        >
            {children}
        </a>
    )
}

export function Sidebar({ route }: { route: string[] }) {
    const [section, rawId] = route
    const id = rawId ? decodeURIComponent(rawId) : undefined

    const byCategory = new Map<EventCategory, string[]>()
    for (const type of AGUI_EVENT_TYPES) {
        const category = categoryOfType(type)
        byCategory.set(category, [...(byCategory.get(category) ?? []), type])
    }

    return (
        <nav
            aria-label="Catalog"
            className="shrink-0 border-b border-line px-4 py-6 sm:px-8 lg:sticky lg:top-0 lg:max-h-dvh lg:w-64 lg:overflow-y-auto lg:border-r lg:border-b-0 lg:px-5 lg:py-10"
        >
            <a href="#/" className="block">
                <p className="font-serif text-lg leading-tight font-semibold">
                    AG-UI
                    <br />
                    event browser
                </p>
                <p className="mt-1 font-mono text-[11px] text-ink-faint">
                    the protocol, one card at a time
                </p>
            </a>

            {EVENT_CATEGORIES.map((category) => {
                const types = byCategory.get(category) ?? []
                if (types.length === 0) return null
                return (
                    <section key={category} className="mt-6">
                        <h2 className="mb-1.5 flex items-center gap-1.5 px-2 text-[11px] font-medium tracking-[0.08em] text-ink-faint uppercase">
                            <span
                                aria-hidden
                                className={`size-1.5 rounded-[1.5px] ${CATEGORY_BG[category]}`}
                            />
                            {CATEGORY_LABELS[category]}
                        </h2>
                        <ul>
                            {types.map((type) => (
                                <li key={type}>
                                    <NavLink
                                        href={`#/events/${type}`}
                                        active={
                                            section === 'events' && id === type
                                        }
                                    >
                                        {type}
                                    </NavLink>
                                </li>
                            ))}
                            {category === 'custom' &&
                                RAGBITS_CUSTOM_NAMES.map((name) => (
                                    <li key={name}>
                                        <NavLink
                                            href={`#/custom/${name}`}
                                            active={
                                                section === 'custom' &&
                                                id === name
                                            }
                                        >
                                            {name}
                                        </NavLink>
                                    </li>
                                ))}
                        </ul>
                    </section>
                )
            })}

            <section className="mt-6">
                <h2 className="mb-1.5 px-2 text-[11px] font-medium tracking-[0.08em] text-ink-faint uppercase">
                    Scenarios
                </h2>
                <ul>
                    {SCENARIOS.map((scenario) => (
                        <li key={scenario.key}>
                            <NavLink
                                href={`#/scenarios/${scenario.key}`}
                                active={
                                    section === 'scenarios' &&
                                    id === scenario.key
                                }
                                mono={false}
                            >
                                {scenario.title}
                            </NavLink>
                        </li>
                    ))}
                </ul>
            </section>

            <section className="mt-6">
                <h2 className="mb-1.5 px-2 text-[11px] font-medium tracking-[0.08em] text-ink-faint uppercase">
                    Seams
                </h2>
                <ul>
                    <li>
                        <NavLink href="#/selection" active={section === 'selection'} mono={false}>
                            Turn selection
                        </NavLink>
                    </li>
                </ul>
            </section>
        </nav>
    )
}
