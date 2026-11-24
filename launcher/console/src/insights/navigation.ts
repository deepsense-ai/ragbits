/**
 * Following an Analytics drill-in link from anywhere in the console (contract §5).
 *
 * The shell's own navigation keeps only the route's path, so a `?dataset=…&filter=…` link would lose
 * what it asks for. A drill-in instead pushes the whole address and tells an already-open Analytics
 * page to read it again with the page event it listens for; an Analytics page not yet mounted reads
 * the address when it mounts. A modified click (new tab, new window) is left to the browser.
 */

/** The page event the Analytics dashboard reloads on (`AnalyticsPage`'s `DRILL_IN_EVENT`). Spelled
 * here rather than imported so the shell does not pull the Analytics chunk in to follow a link. */
export const ANALYTICS_DRILL_IN_EVENT = 'rb2-analytics-drill-in'
/** What Analytics announces after closing a drill-in itself (`AnalyticsPage`'s `ADDRESS_EVENT`). */
export const ANALYTICS_ADDRESS_EVENT = 'rb2-analytics-address'

export type ClickLike = { preventDefault(): void; metaKey: boolean; ctrlKey: boolean; shiftKey: boolean; altKey?: boolean; button: number }

/** Whether a click asks the browser for a new tab or window rather than an in-place visit. */
export const modifiedClick = (event: ClickLike | undefined): boolean =>
    !!event && (event.metaKey || event.ctrlKey || event.shiftKey || !!event.altKey || event.button !== 0)

/**
 * Open `href` (an `analyticsHref`) in place: push it, let the shell show Analytics (`show`), and ask
 * a mounted Analytics page to reread the address. Returns `false` when the click was left alone.
 */
export function followAnalyticsLink(href: string, show: () => void, event?: ClickLike): boolean {
    if (modifiedClick(event)) return false
    event?.preventDefault()
    window.history.pushState(null, '', href)
    show()
    document.dispatchEvent(new Event(ANALYTICS_DRILL_IN_EVENT))
    return true
}
