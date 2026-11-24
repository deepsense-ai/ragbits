/**
 * The Insights area's shared presentation, embedded by the shell above every Insights page:
 *
 * - **Tabs** — the Insights pages this operator may open, each with its state, so a feature is one
 *   step from any other (the sidebar collapses to icons on a narrow screen; these stay labelled).
 * - **Setup status** — on Analytics, the overview: one card per feature saying whether it is on,
 *   what it reports, how to configure what is missing, and where its quality signals open.
 * - **Page status** — on a module's page, that feature's state, next action and Analytics links.
 * - **Drill-in context** — on Analytics opened by a link, the dataset and filters it asks for and
 *   the page that owns that signal.
 *
 * Every decision about what to offer is `status.ts`'s; this file only lays it out.
 */
import type { MouseEvent } from 'react'
import type { Route } from '../routes'
import type { AnalyticsLink, InsightsFeatureId } from './contract'
import { STATE_LABEL, describeFilters, featureOfDataset, needsAttention, routeHref, tally, type DrillLink, type FeatureStatus, type InsightsNavItem } from './status'

export type Navigate = (event: MouseEvent | undefined, route: Route) => void
export type Drill = (href: string, event: MouseEvent) => void

/** The state badge. Its words are the accessible name; the colour only repeats them. */
export function StateBadge({ status, pending }: { status: FeatureStatus; pending?: boolean }) {
    if (pending) return <span className="featureState checking">Checking…</span>
    return <span className={`featureState ${status.state}`}>{STATE_LABEL[status.state]}</span>
}

function Signals({ links, onDrill }: { links: DrillLink[]; onDrill: Drill }) {
    if (!links.length) return null
    return (
        <ul className="featureSignals" aria-label="Open in Analytics">
            {links.map((signal) => (
                <li key={signal.href}>
                    <a href={signal.href} onClick={(event) => onDrill(signal.href, event)}>
                        {signal.label}
                    </a>
                </li>
            ))}
        </ul>
    )
}

function NextActionLink({ status, onNavigate }: { status: FeatureStatus; onNavigate: Navigate }) {
    const action = status.nextAction
    if (!action) return null
    return (
        <a className="btn primary featureAction" href={action.href} onClick={(event) => onNavigate(event, action.route)}>
            {action.label}
        </a>
    )
}

/** One feature on the overview. */
export function FeatureCard({ status, pending, onNavigate, onDrill }: { status: FeatureStatus; pending: boolean; onNavigate: Navigate; onDrill: Drill }) {
    const id = `insights-feature-${status.feature.id}`
    const failing = status.checks.filter((check) => !check.ok).length
    return (
        <article className={`featureCard ${status.state}`} aria-labelledby={id} data-state={status.state}>
            <header>
                <h3 id={id}>
                    {status.href ? (
                        <a href={status.href} onClick={(event) => onNavigate(event, status.feature.route)}>
                            {status.label}
                        </a>
                    ) : (
                        status.label
                    )}
                </h3>
                <StateBadge status={status} pending={pending} />
            </header>
            {status.summary && <p className="featureSummary">{status.summary}</p>}
            <p className="featureGuidance">{status.guidance}</p>
            {status.checks.length > 0 && (
                <details className="featureChecks">
                    <summary>
                        {status.checks.length - failing} of {status.checks.length} checks pass
                    </summary>
                    <ul>
                        {status.checks.map((check) => (
                            <li key={check.id} className={check.ok ? 'ok' : 'bad'}>
                                <span className="visuallyHidden">{check.ok ? 'Passes: ' : 'Fails: '}</span>
                                {check.label}
                                {check.detail && <small> — {check.detail}</small>}
                            </li>
                        ))}
                    </ul>
                </details>
            )}
            {(status.nextAction || status.signals.length > 0) && (
                <footer>
                    <NextActionLink status={status} onNavigate={onNavigate} />
                    <Signals links={status.signals} onDrill={onDrill} />
                </footer>
            )}
        </article>
    )
}

/** The Insights pages, as tabs. */
export function InsightsTabs({ items, statuses, current, onNavigate }: { items: InsightsNavItem[]; statuses: FeatureStatus[]; current: Route; onNavigate: Navigate }) {
    if (items.length < 2) return null
    return (
        <nav className="insightsTabs" aria-label="Insights pages">
            <ul>
                {items.map((item) => {
                    const status = statuses.find((s) => s.feature.id === item.feature.id)
                    return (
                        <li key={item.route}>
                            <a href={routeHref(item.route)} aria-current={item.route === current ? 'page' : undefined} onClick={(event) => onNavigate(event, item.route)}>
                                {status && <i className={`stateDot ${status.state}`} aria-hidden="true" />}
                                {item.label}
                                {status && <span className="visuallyHidden"> — {STATE_LABEL[status.state]}</span>}
                            </a>
                        </li>
                    )
                })}
            </ul>
        </nav>
    )
}

/** The overview's setup status: every feature, including the ones that are off or out of reach. */
export function InsightsSetup({
    statuses,
    pending,
    onRefresh,
    onNavigate,
    onDrill,
}: {
    statuses: FeatureStatus[]
    pending: ReadonlySet<InsightsFeatureId>
    onRefresh: () => void
    onNavigate: Navigate
    onDrill: Drill
}) {
    return (
        <details className="insightsSetup" open={needsAttention(statuses) || undefined}>
            <summary>
                <span className="insightsSetupTitle">Insights setup</span>
                <span className="insightsTally">{pending.size ? 'checking…' : tally(statuses)}</span>
            </summary>
            <div className="insightsSetupBody">
                <div className="insightsSetupHead">
                    <p>What each Insights feature reports about itself. Application settings are shown, never changed here.</p>
                    <button type="button" className="btn quiet" onClick={onRefresh} disabled={pending.size > 0}>
                        Refresh status
                    </button>
                </div>
                <div className="featureGrid">
                    {statuses.map((status) => (
                        <FeatureCard key={status.feature.id} status={status} pending={pending.has(status.feature.id)} onNavigate={onNavigate} onDrill={onDrill} />
                    ))}
                </div>
            </div>
        </details>
    )
}

/** A module page's own status line. */
export function PageStatus({ status, pending, onNavigate, onDrill }: { status: FeatureStatus; pending: boolean; onNavigate: Navigate; onDrill: Drill }) {
    // A page the operator cannot use says why in its body (`FeatureNotice`); saying it twice helps nobody.
    if (status.state === 'disabled' || status.state === 'unauthorized') return null
    return (
        <section className="pageStatus" aria-label={`${status.label} status`}>
            <StateBadge status={status} pending={pending} />
            <p>
                {status.summary && <b>{status.summary}. </b>}
                {status.guidance}
            </p>
            <NextActionLink status={status} onNavigate={onNavigate} />
            <Signals links={status.signals} onDrill={onDrill} />
        </section>
    )
}

/** What an Analytics drill-in is looking at, and the page that owns the signal. */
export function DrillContext({ link, statuses, onNavigate }: { link: AnalyticsLink; statuses: FeatureStatus[]; onNavigate: Navigate }) {
    const owner = featureOfDataset(link.dataset)
    const status = owner && statuses.find((s) => s.feature.id === owner.id)
    const filters = describeFilters(link)
    return (
        <section className="drillContext" aria-label="Analytics drill-in">
            <span className="cap">Drill-in</span>
            <code>{link.dataset}</code>
            {filters && <span className="drillFilters">{filters}</span>}
            {status?.href && (
                <a href={status.href} onClick={(event) => onNavigate(event, status.feature.route)}>
                    Open {status.label}
                </a>
            )}
        </section>
    )
}

/** The body of an Insights page this operator cannot use here: off, or out of their reach. */
export function FeatureNotice({ status }: { status: FeatureStatus }) {
    const title = status.state === 'disabled' ? `${status.label} is not enabled` : status.state === 'unauthorized' ? `No access to ${status.label}` : status.label
    return (
        <main>
            <div className="empty featureNotice" role="status">
                <b>{title}</b>
                <p>{status.guidance}</p>
                {status.state === 'disabled' && <code>{status.feature.extensions.join(' / ')}</code>}
            </div>
        </main>
    )
}
