/**
 * The Insights summary above the panels: each quality signal's population figures, with what is
 * missing, what failed and what is partial said in words (`insightsSummaryState.ts` decides them).
 * Production and simulated traffic are separate groups, so a simulation run never reads as a
 * production conversation.
 */
import type { MouseEvent } from 'react'
import type { InsightsSummary as Summary, QualitySection } from './insightsSummaryState'

const STATE_LABELS: Record<QualitySection['state'], string> = {
    loaded: 'ready',
    empty: 'no data yet',
    failed: 'provider failed',
    absent: 'not enabled',
}

function Section({ section, onDrill }: { section: QualitySection; onDrill: (href: string, event: MouseEvent) => void }) {
    return (
        <section className={`insights-card insights-${section.state}`} aria-labelledby={`insights-${section.id}`} data-state={section.state}>
            <header className="insights-card-head">
                <h2 id={`insights-${section.id}`}>{section.title}</h2>
                <span className={`pill insights-state insights-state-${section.state}`}>{STATE_LABELS[section.state]}</span>
            </header>
            {section.message && <p className="insights-message">{section.message}</p>}
            {section.tiles.length > 0 && (
                <dl className="insights-tiles">
                    {section.tiles.map((tile) => (
                        <div key={tile.label} className={tile.tone ? `insights-tile ${tile.tone}` : 'insights-tile'}>
                            <dt>{tile.label}</dt>
                            <dd>{tile.value}</dd>
                            {tile.detail && <dd className="insights-detail">{tile.detail}</dd>}
                        </div>
                    ))}
                </dl>
            )}
            {section.breakdown && (
                <div className="insights-breakdown">
                    <h3>{section.breakdown.title}</h3>
                    <ul>
                        {section.breakdown.rows.map((row) => (
                            <li key={row.label}>
                                <span>{row.label}</span>
                                <strong>{row.value}</strong>
                                {row.detail && <small>{row.detail}</small>}
                            </li>
                        ))}
                    </ul>
                    {section.breakdown.caveat && <p className="insights-note">{section.breakdown.caveat}</p>}
                </div>
            )}
            {section.notes.map((note) => (
                <p key={note} className="insights-note warn">
                    {note}
                </p>
            ))}
            {section.links.length > 0 && (
                <p className="insights-links">
                    {section.links.map((link) => (
                        <a key={link.href} href={link.href} onClick={(event) => onDrill(link.href, event)}>
                            {link.label}
                        </a>
                    ))}
                </p>
            )}
        </section>
    )
}

export function InsightsSummary({ summary, onDrill }: { summary: Summary | null; onDrill: (href: string, event: MouseEvent) => void }) {
    if (summary === null) return null
    const production = summary.sections.filter((section) => section.population === 'production')
    const simulated = summary.sections.filter((section) => section.population === 'simulation')
    const failing = summary.readiness?.checks.filter((check) => !check.ok) ?? []
    return (
        <details className="insights-summary" open>
            <summary>
                <span className="insights-title">Insights</span>
                {summary.readiness ? (
                    <span className="insights-readiness">
                        <span className={`pill insights-state-${summary.readiness.state}`}>{summary.readiness.state.replace('_', ' ')}</span> {summary.readiness.summary}
                    </span>
                ) : (
                    summary.readiness === null && <span className="insights-readiness">this project reports no Insights readiness</span>
                )}
            </summary>
            {failing.length > 0 && (
                <ul className="insights-checks" aria-label="Readiness checks that failed">
                    {failing.map((check) => (
                        <li key={check.id}>
                            {check.label}
                            {check.detail ? ` — ${check.detail}` : ''}
                        </li>
                    ))}
                </ul>
            )}
            <div className="insights-group" role="group" aria-label="Production quality">
                {production.map((section) => (
                    <Section key={section.id} section={section} onDrill={onDrill} />
                ))}
            </div>
            <div className="insights-group insights-simulated" role="group" aria-label="Simulated traffic">
                <p className="insights-group-label">Simulated traffic — kept apart from production</p>
                {simulated.map((section) => (
                    <Section key={section.id} section={section} onDrill={onDrill} />
                ))}
            </div>
        </details>
    )
}
