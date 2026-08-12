/**
 * The console's analytics page: static markup for the toolbar and grid, handed to `dashboard.ts`
 * to run. React owns nothing below `#grid` — GridStack and Perspective build the panels straight
 * into the DOM — so this component renders once and never re-renders; state lives in the module.
 */
import { useEffect, useRef } from 'react'
import { mountAnalytics } from './dashboard'

export function AnalyticsPage() {
    const root = useRef<HTMLElement>(null)
    useEffect(() => mountAnalytics(root.current!), [])
    return (
        <main className="analyticsPage" ref={root}>
            <header id="toolbar" role="toolbar" aria-label="Analytics controls">
                {/* A *project*, not an agent: one launcher entry is one process with one database, and a
                    project may register several agents inside it. Those are the `agent` column in the data. */}
                <label>
                    project
                    <select id="project"></select>
                </label>
                <button id="reload" type="button">
                    reload data
                </button>
                <label>
                    new panel
                    <select id="add-table" defaultValue="conversations">
                        <option value="conversations">conversations</option>
                        <option value="turns">turns</option>
                        <option value="annotations">annotations</option>
                        <option value="subagents">subagents</option>
                    </select>
                </label>
                <button id="add-panel" type="button">
                    add panel
                </button>
                {/* Exploring is throwaway by default; these are how a layout becomes the one you get
                    next time. Per browser, per project — see `layoutKey` in dashboard.ts. */}
                <button id="save" type="button" title="Remember this layout as the default for this project">
                    save as default
                </button>
                <button id="reset" type="button" title="Forget the saved layout and return to the shipped one">
                    reset
                </button>
                <span id="status" role="status" aria-live="polite" aria-atomic="true">
                    loading…
                </span>
            </header>
            <div id="grid-scroll" role="region" aria-label="Analytics panels" tabIndex={0}>
                <div id="grid" className="grid-stack"></div>
            </div>
        </main>
    )
}
