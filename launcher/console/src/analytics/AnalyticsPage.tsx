/**
 * The console's analytics page: static markup for the toolbar and grid, handed to `dashboard.ts`
 * to run. React owns nothing below `#grid` — GridStack and Perspective build the panels straight
 * into the DOM — so this component renders once and never re-renders; state lives in the module.
 *
 * Table selection and layout actions use disclosures; the history browser and query form
 * extend the same dashboard. `dashboard.ts` manages disclosure keyboard behavior and status.
 */
import { useEffect, useRef } from 'react'
import type { ConversationTarget } from '../conversation/conversationState'
import { HistoryBrowser } from './HistoryBrowser'
import { mountAnalytics } from './dashboard'

export function AnalyticsPage({
    openConversation,
}: {
    /** Where a clicked row's conversation opens. The dashboard decides which rows name one. */
    openConversation?: (target: ConversationTarget) => void
}) {
    const root = useRef<HTMLElement>(null)
    // Through a ref, so the mount stays keyed on nothing. The console re-renders on its five-second
    // poll and hands a fresh closure each time; depending on it would tear the whole dashboard —
    // GridStack, Perspective, every panel — down and back up twice a minute.
    const opener = useRef(openConversation)
    opener.current = openConversation
    useEffect(
        () => mountAnalytics(root.current!, { openConversation: (target) => opener.current?.(target) }),
        []
    )
    return (
        <main className="analyticsPage" ref={root}>
            <header id="toolbar" role="toolbar" aria-label="Analytics controls">
                {/* A *project*, not an agent: one launcher entry is one process with one database, and a
                    project may register several agents inside it. Those are the `agent` column in the data.

                    Kept a real `<select>` rather than restyled into a `<details>` menu like its
                    neighbours: this picks a value, not an action, so the native control is the correct
                    one — and it carries keyboard support, combobox semantics and the platform's own
                    picker on a phone for free. Only its chrome is borrowed from `.analytics-button`. */}
                <label className="analytics-field">
                    <span>project</span>
                    <select id="project" className="analytics-select"></select>
                </label>
                <details className="analytics-menu">
                    <summary className="analytics-button" aria-expanded="false">Browse tables</summary>
                    <div className="analytics-menu-popover">
                        {[
                            ['conversations', 'Conversations'], ['turns', 'Conversation turns'],
                            ['annotations', 'Annotations'], ['subagents', 'Subagent activity'],
                            ['business_turns', 'Historical and channel turns'],
                            ['business_llm_calls', 'Historical and channel model calls'],
                            ['business_tools', 'Historical and channel tool calls'],
                            ['business_annotations', 'Historical and channel annotations'],
                        ].map(([table, label]) => <button key={table} type="button" data-panel-table={table}>{label}</button>)}
                    </div>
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
                    (this component renders once and never again, so it cannot be React state).
                    Deliberately no `aria-haspopup`: its `true` value means `menu`, which would
                    re-assert exactly the contract being dropped. */}
                <details className="analytics-menu">
                    <summary className="analytics-button" aria-expanded="false">
                        layout
                    </summary>
                    <div className="analytics-menu-popover">
                        <button id="import-business" type="button">import saved Sensei panels</button>
                        <button
                            id="save-personal"
                            type="button"
                            title="Remember this layout for you, on this project"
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
                {/* Icon-only: it is the one control used often enough to be recognised by shape, and
                    dropping its label is what keeps the bar on a single line. */}
                <button
                    id="reload"
                    type="button"
                    className="analytics-button analytics-reload"
                    aria-label="Reload data"
                    title="Reload data"
                >
                    ↻
                </button>
                {/* Which layout is on screen, as a standing fact rather than a clause appended to the
                    scan summary — the summary is rewritten by every load, this outlives them. */}
                <span id="layout-status" className="analytics-layout-badge">
                    loading layout…
                </span>
                <span id="status" role="status" aria-live="polite" aria-atomic="true">
                    loading…
                </span>
            </header>
            <HistoryBrowser />
            <form id="analytics-query" className="analytics-query">
                <label htmlFor="analytics-question">Ask analytics</label>
                <input id="analytics-question" required maxLength={4000} placeholder="Show total tokens by agent, highest first" />
                <button type="submit" className="analytics-button">Generate panel</button>
                <span id="query-status" aria-live="polite" />
            </form>
            <div id="grid-scroll" role="region" aria-label="Analytics panels" tabIndex={0}>
                <div id="grid" className="grid-stack"></div>
            </div>
        </main>
    )
}
