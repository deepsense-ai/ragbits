/**
 * The console's analytics page: static markup for the header, the query card and the grid, handed
 * to `dashboard.ts` to run. React owns nothing below `#grid` — GridStack and Perspective build the
 * panels straight into the DOM — so the mount effect is keyed on nothing; the only React state here
 * is whether the history browser is unfolded and whether the guide dialog is open.
 *
 * Table selection and layout actions use disclosures; the history browser and query form
 * extend the same dashboard. `dashboard.ts` manages disclosure keyboard behavior and status.
 */
import { useEffect, useRef, useState, type MouseEvent } from 'react'
import { I } from '../console/Icons'
import type { ConversationTarget } from '../conversation/conversationState'
import { parseAnalyticsLink } from '../insights/contract'
import { AnalyticsGuide } from './AnalyticsGuide'
import { HistoryBrowser } from './HistoryBrowser'
import { InsightsSummary } from './InsightsSummary'
import { mountAnalytics } from './dashboard'
import { DEFAULT_SOURCES } from './defaultSources'
import type { InsightsSummary as Summary } from './insightsSummary'
import { SINCE_LABELS, type Since } from './scope'

/** The page event the dashboard reloads on when a drill-in link is followed in place. */
export const DRILL_IN_EVENT = 'rb2-analytics-drill-in'
/** Announced after the page itself changes the address (closing a drill-in), so the shell's
 * drill-in context follows at once. The dashboard does not reload on it. */
export const ADDRESS_EVENT = 'rb2-analytics-address'

/**
 * Follow a drill-in link without leaving the page: the address changes (so it can be shared and
 * the back button returns), and the dashboard reads it again. A modified click opens a new tab.
 */
export function followDrillIn(href: string, event?: Pick<MouseEvent, 'preventDefault' | 'metaKey' | 'ctrlKey' | 'shiftKey' | 'button'>): void {
    if (event && (event.metaKey || event.ctrlKey || event.shiftKey || event.button !== 0)) return
    event?.preventDefault()
    window.history.pushState(null, '', href)
    document.dispatchEvent(new Event(DRILL_IN_EVENT))
}

export function AnalyticsPage({
    project,
    openConversation,
    browseHistory = false,
}: {
    /** The console's current project; the toolbar's picker starts on it and hides when it is the only source. */
    project?: string
    /** Where a clicked row's conversation opens. The dashboard decides which rows name one. */
    openConversation?: (target: ConversationTarget) => void
    /** Whether the raw history records may be browsed: they are conversation content (ADR 0231). */
    browseHistory?: boolean
}) {
    const root = useRef<HTMLElement>(null)
    // Through a ref, so the mount stays keyed on nothing. The console re-renders on its five-second
    // poll and hands a fresh closure each time; depending on it would tear the whole dashboard —
    // GridStack, Perspective, every panel — down and back up twice a minute.
    const opener = useRef(openConversation)
    opener.current = openConversation
    const preferred = useRef(project)
    preferred.current = project
    const [history, setHistory] = useState(false)
    const [guide, setGuide] = useState(false)
    const [summary, setSummary] = useState<Summary | null>(null)
    useEffect(
        () =>
            mountAnalytics(root.current!, {
                openConversation: (target) => opener.current?.(target),
                preferredProject: () => preferred.current,
                sources: [...DEFAULT_SOURCES],
                onInsights: setSummary,
                // Read from the address at every load: a plain /admin/analytics opens the saved layout.
                drillIn: () => (/\/analytics\/?$/.test(location.pathname) ? parseAnalyticsLink(location.search) : null),
                closeDrillIn: () => {
                    window.history.replaceState(null, '', location.pathname)
                    document.dispatchEvent(new Event(ADDRESS_EVENT))
                },
            }),
        []
    )
    return (
        <main className="analyticsPage" ref={root}>
            <header className="analytics-head">
                <div>
                    <p className="eyebrow">Project · Analytics</p>
                    <h1>Analytics</h1>
                    {/* The load's one line: in progress, failed, or what must not be missed about
                        the data — a truncated or unreachable source. A load that is in says nothing. */}
                    <span id="status" className="analytics-status" role="status" aria-live="polite" aria-atomic="true">
                        loading…
                    </span>
                </div>
                <div id="toolbar" className="headActions analytics-actions" role="toolbar" aria-label="Analytics controls">
                    {/* The guide is the one control whose meaning survives being a glyph: "?" reads as
                        help everywhere. Its name is on the button, not the glyph. */}
                    <button
                        type="button"
                        className="analytics-button analytics-guide-button"
                        aria-label="About this data"
                        title="About this data"
                        onClick={() => setGuide(true)}
                    >
                        ?
                    </button>
                    {/* A *project*, not an agent: one launcher entry is one process with one database, and a
                        project may register several agents inside it. Those are the `agent` column in the data.

                        Kept a real `<select>` rather than restyled into a `<details>` menu like its
                        neighbours: this picks a value, not an action, so the native control is the correct
                        one — and it carries keyboard support, combobox semantics and the platform's own
                        picker on a phone for free. `dashboard.ts` hides the field when there is one source. */}
                    {/* The page scope: every table narrowed the same way, by its provider where it can
                        be and over the loaded rows where not; a table without the column says so. */}
                    <label className="analytics-field">
                        <span>agent</span>
                        <select id="scope-agent" className="analytics-select">
                            <option value="">all agents</option>
                        </select>
                    </label>
                    <label className="analytics-field">
                        <span>period</span>
                        <select id="scope-since" className="analytics-select">
                            {(Object.keys(SINCE_LABELS) as Since[]).map((since) => (
                                <option key={since} value={since}>
                                    {SINCE_LABELS[since]}
                                </option>
                            ))}
                        </select>
                    </label>
                    <label className="analytics-field">
                        <span>project</span>
                        <select id="project" className="analytics-select"></select>
                    </label>
                    {/* Which layout to show — yours, the project's, the shipped panels, or the legacy copy
                        this browser holds, which `dashboard.ts` adds only when one exists. A value, so a
                        native `<select>` like the project picker. Options whose layout is not stored are
                        disabled rather than hidden, so what *could* be there stays discoverable. */}
                    <label className="analytics-field">
                        <span>layout</span>
                        <select id="layout-source" className="analytics-select">
                            <option value="personal">mine</option>
                            <option value="main">project</option>
                            <option value="shipped">shipped</option>
                        </select>
                    </label>
                    {/* Which layout is on screen, as a standing fact rather than a clause appended to the
                        scan summary — the summary is rewritten by every load, this outlives them. */}
                    <span id="layout-status" className="pill analytics-layout-badge">
                        loading layout…
                    </span>
                    <details className="analytics-menu">
                        <summary className="analytics-button" aria-expanded="false">
                            Add panel
                            <I name="chevron" size={14} />
                        </summary>
                        {/* Filled by `dashboard.ts` from whatever the load brought: the native tables
                            and each dataset the project declares. */}
                        <div id="add-panel-menu" className="analytics-menu-popover"></div>
                    </details>
                    {/* Exploring is throwaway by default; these are how a layout becomes the one you get
                        next time. Two scopes: yours alone, or the project's starting point for every
                        operator without one of their own. The launcher stores both — see
                        `launcher/ragbits/src/analytics_layout.rs`. */}
                    {/* A disclosure, not a `role="menu"`. Those roles promise arrow-key navigation
                        between items and Escape to leave, and a screen reader announces that contract
                        whether or not it exists. A `<details>` holding plain buttons is already
                        announced correctly and already Tab-navigable, so it needs no roles — only
                        `aria-expanded`, which `dashboard.ts` keeps in step with the `open` attribute
                        (it is not React state: the dashboard opens and closes these itself).
                        Deliberately no `aria-haspopup`: its `true` value means `menu`, which would
                        re-assert exactly the contract being dropped. */}
                    <details className="analytics-menu">
                        <summary className="analytics-button" aria-expanded="false">
                            Layout
                            <I name="chevron" size={14} />
                        </summary>
                        <div className="analytics-menu-popover">
                            {/* Shown by `dashboard.ts` only when the project offers panels its earlier
                                dashboard saved (`analytics(layout_import=...)`), mapped onto its datasets. */}
                            <button id="import-legacy" type="button" hidden>
                                import earlier saved panels
                            </button>
                            <button
                                id="save-personal"
                                type="button"
                                title="Remember this layout for you, on this project (Ctrl/Cmd-S)"
                            >
                                save as mine
                            </button>
                            <button
                                id="save-main"
                                type="button"
                                title="Publish this layout as the project's starting point for every operator"
                            >
                                save for the project
                            </button>
                            <button
                                id="reset-personal"
                                type="button"
                                title="Forget your layout and fall back to the project's, or the shipped one"
                            >
                                reset mine
                            </button>
                            <button
                                id="reset-main"
                                type="button"
                                title="Delete the project layout, returning everyone without their own to the shipped one"
                            >
                                reset the project's
                            </button>
                        </div>
                    </details>
                    {/* Enabled only while there is something to discard; `syncLayoutControls` decides. */}
                    <button
                        id="discard"
                        type="button"
                        className="analytics-button"
                        title="Put back the layout you started from, without reloading the data"
                        disabled
                    >
                        discard changes
                    </button>
                    {/* Icon-only: it is the one control used often enough to be recognised by shape, and
                        dropping its label is what keeps the bar on a single line. */}
                    <button
                        id="reload"
                        type="button"
                        className="analytics-button analytics-reload"
                        aria-label="Reload data"
                        title="Reload data"
                    >
                        <I name="reload" size={16} />
                    </button>
                </div>
            </header>
            <form id="analytics-query" className="analytics-query">
                <label htmlFor="analytics-question">Ask analytics</label>
                <input id="analytics-question" required maxLength={4000} placeholder="Show total tokens by agent, highest first" />
                {/* First button in the form: `dashboard.ts` takes it as the submit control. */}
                <button type="submit" className="btn primary">Generate panel</button>
                <span id="query-status" aria-live="polite" />
                {browseHistory && (
                    <button
                        type="button"
                        className="analytics-link"
                        aria-expanded={history}
                        aria-controls="history-browser"
                        onClick={() => setHistory((open) => !open)}
                    >
                        {history ? 'Close history records' : 'Browse history records'}
                    </button>
                )}
            </form>
            <HistoryBrowser open={browseHistory && history} />
            <InsightsSummary summary={summary} onDrill={(href, event) => followDrillIn(href, event)} />
            <div id="grid-scroll" role="region" aria-label="Analytics panels" tabIndex={0}>
                <div id="grid" className="grid-stack"></div>
            </div>
            <AnalyticsGuide open={guide} onClose={() => setGuide(false)} />
        </main>
    )
}
