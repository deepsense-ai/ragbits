import { ensureEngine } from "../analytics/engine";
/**
 * The analytics dashboard: a grid of Perspective viewers over the project fact tables.
 *
 * A page of the operator console (`AnalyticsPage.tsx` renders its markup and mounts this module), not
 * a standalone app. It is an operator surface — you open it beside the console's project list, not
 * from inside a conversation — and both halves of what it shows come from the launcher: the numbers
 * through its own analytics route (`launcherAnalytics.ts`), and saved layouts, which are console
 * state keyed to the operator and so could be held nowhere else (ADR 0035).
 *
 * **The unit is a project, not an agent**, and the distinction matters because this repo overloads the
 * word. A launcher entry is one directory, one port, one process, one database file — a *project*. A
 * project registers one or more named agents inside itself (`app.agents()`, stored as
 * `conversations.sdk`), and those are the fact tables' `agent` column. So the picker switches projects,
 * while `agent` is a dimension you group by *within* one. The launcher's own API still says "agents"
 * for the former; this page does not follow it.
 *
 * How it finds data: the launcher surfaces each running project's live feature config under
 * `/api/agents/{name}` (`live.features`, served whether or not the project has a web channel,
 * ADR 0173). A project with `rb2-analytics` installed announces
 * `features.analytics.panel`, naming the route to read. So the dashboard discovers what it can chart
 * rather than being configured with it — install the extension in a project and the project appears
 * here.
 *
 * **What it reads is not written here.** The engine is handed sources (`sources.ts`): the native
 * fact tables and whatever datasets the project declared through `analytics(datasets=[...])`,
 * discovered through the launcher's authenticated route. Each contributes tables keyed by the name
 * saved layouts store, default panels and a status clause; the engine builds "Add panel", the shipped
 * layout and the status line from those alone, so an application with new datasets needs no change
 * to this file. A saved panel whose table did not load is kept aside and written back on save rather
 * than drawn empty or dropped; one naming a key its application retired reads the dataset that
 * declared it, under the key it was saved with.
 *
 * **Why a grid of viewers and not `perspective-workspace`.** The workspace element — a dock of linked
 * panels with a global-filter sidebar — was tried first, at its only published version (4.5.2) against
 * a 5.1.0 engine. The layout built and tables bound, but panels never painted and both `flush()` and
 * `resize()` never resolved. Independent `<perspective-viewer>` elements are what this composes
 * instead, with GridStack owning only their placement and size. It costs the workspace's master
 * filter panel; it keeps movable, resizable panels and everything the viewers are for, since each
 * carries its own group-by, split-by, filters, sort, aggregates and plugin list.
 */
import '@perspective-dev/viewer-datagrid'
import '@perspective-dev/viewer-charts'
import type * as psp from '@perspective-dev/client'
import { GridStack } from 'gridstack'
import type { GridItemHTMLElement, GridStackWidget } from 'gridstack'

import '@perspective-dev/viewer/dist/css/themes.css'
import 'gridstack/dist/gridstack.min.css'
import './analytics.css'
import {
    availableLayoutSources,
    describeProvenance,
    effectiveLayoutSource,
    LoadCoordinator,
    layoutBadge,
    layoutForSource,
    parseLayoutSource,
    parseLayoutValue,
    parseSavedLayout,
    partitionPanels,
    resettable,
    withDormant,
    type HeldLayouts,
    type LayoutBadge,
    type LayoutProvenance,
    type LayoutSource,
    type ParsedSavedLayout,
    type SavedDashboardLayout,
    type SavedPanelLayout,
    type StoredLayouts,
    type LoadAttempt,
} from './dashboardState'
import { type ConversationTarget, openableConversation } from '../conversation/conversationState'
import type { AnalyticsLink } from '../insights/contract'
import { describePlan, planDrillIn } from './drillIn'
import { insightsSummary, type InsightsSummary } from './insightsSummary'
import { parseSince, SINCE_LABELS, type PageScope, type Since } from './scope'
import {
    columnsOf,
    combineLoads,
    datetimeColumns,
    defaultsById,
    loadSources,
    messageOf,
    resolveTableKey,
    withRealDates,
    type AnalyticsSource,
    type LoadedTable,
    type PanelSpec,
    type ProjectCapabilities,
    type ShippedPreset,
    type SourceLoad,
    type SourceOutcome,
} from './sources'


/** What the page hands the dashboard: where a clicked conversation should open, and which project the console is about. */
export interface AnalyticsOptions {
    openConversation?: (target: ConversationTarget) => void
    /** Read at load time, so the console's current project wins over the first source listed. */
    preferredProject?: () => string | undefined
    /**
     * What the page reads, in the order their tables and default panels appear. The engine knows
     * none of them by name — see `sources.ts` and the page's composition in `defaultSources.ts`.
     */
    sources?: AnalyticsSource[]
    /** Called with every load's Insights summary — quality signals, readiness, missing and failed. */
    onInsights?: (summary: InsightsSummary | null) => void
    /** The drill-in the address asks for (`parseAnalyticsLink`), read at every load; `null` for none. */
    drillIn?: () => AnalyticsLink | null
    /** The operator closed the drill-in panel: the address should stop asking for it. */
    closeDrillIn?: () => void
}

/** Set by `mountAnalytics`; `null` when the host wired no reader, which keeps every row inert. */
let openConversation: ((target: ConversationTarget) => void) | null = null
let preferredProject: (() => string | undefined) | null = null
let sources: AnalyticsSource[] = []
let onInsights: ((summary: InsightsSummary | null) => void) | null = null
let drillIn: (() => AnalyticsLink | null) | null = null
let closeDrillIn: (() => void) | null = null

/** Only what this file calls on a viewer element. */
interface ViewerElement extends HTMLElement {
    load(table: psp.Table | Promise<psp.Table>): Promise<void>
    restore(config: Record<string, unknown>): Promise<void>
    /** The inverse of `restore` — the viewer's whole config, which is what a saved layout stores. */
    save(): Promise<unknown>
    delete(): Promise<void>
}

/** A project the launcher knows about that announced analytics, and what it announced. */
type Source = ProjectCapabilities

type TableName = string

/** One panel of the dashboard. */
type Panel = PanelSpec

// Bound at mount time: the page's markup belongs to `AnalyticsPage.tsx`, and only one analytics
// page exists at a time, so module-level bindings assigned by `mountAnalytics` are enough.
let toolbar: {
    project: HTMLSelectElement
    /** Which layout to show; a value, so a `<select>` like the project picker. */
    layoutSource: HTMLSelectElement
    reload: HTMLButtonElement
    /** Puts the baseline layout back; enabled only while `live.dirty`. */
    discard: HTMLButtonElement
    /** The "Add panel" popover: one button per loaded table, rebuilt by every load. */
    addPanelMenu: HTMLElement
    /** Brings in panels an older page saved; shown only when a loaded source can. */
    importLegacy: HTMLButtonElement
    /** The `<details>` dropdowns — the layout menu today, queried as a set so a second one would
        inherit the same open/close behaviour. */
    menus: HTMLDetailsElement[]
    savePersonal: HTMLButtonElement
    saveMain: HTMLButtonElement
    resetPersonal: HTMLButtonElement
    resetMain: HTMLButtonElement
    layoutStatus: HTMLSpanElement
    status: HTMLSpanElement
    /** The page scope: one agent, one time window — applied to every table, or said where not. */
    scopeAgent: HTMLSelectElement
    scopeSince: HTMLSelectElement
}
let grid: HTMLDivElement
/** Detaches this module's `document` listeners — see the note in the teardown. */
let detachDocument: (() => void) | null = null
/** Detaches the address listeners a drill-in followed in place reloads on. */
let detachAddress: (() => void) | null = null

function setStatus(text: string, warn = false): void {
    toolbar.status.textContent = text
    toolbar.status.classList.toggle('warn', warn)
}

/** Which layout the panels on screen came from — a standing fact, unlike the per-load summary. */
function setLayoutStatus(text: string): void {
    toolbar.layoutStatus.textContent = text
}

/** The badge for what is on screen; the shipped layout carries the application's preset name. */
function badgeText(badge: LayoutBadge): string {
    return badge === 'shipped' && live.preset ? `shipped layout: ${live.preset.title}` : BADGE_LABELS[badge]
}

/** The scope the toolbar asks for. */
function currentScope(): PageScope {
    return { agent: toolbar.scopeAgent.value || null, since: parseSince(toolbar.scopeSince.value) }
}

/** Offer every agent this load saw, keeping the chosen one even when the window holds none of it. */
function renderAgentOptions(agents: readonly string[]): void {
    const chosen = toolbar.scopeAgent.value
    const all = document.createElement('option')
    all.value = ''
    all.textContent = 'all agents'
    const names = chosen && !agents.includes(chosen) ? [chosen, ...agents] : [...agents]
    toolbar.scopeAgent.replaceChildren(
        all,
        ...names.map((name) => {
            const option = document.createElement('option')
            option.value = name
            option.textContent = name
            return option
        })
    )
    toolbar.scopeAgent.value = chosen
}

const BADGE_LABELS: Record<LayoutBadge, string> = {
    personal: 'your layout',
    browser: 'this browser',
    main: 'project layout',
    shipped: 'shipped layout',
    unavailable: 'layouts unavailable',
    unreadable: 'saved layout unreadable',
}

/** The layout picker's option text — lowercase like the neighbouring controls. */
const SOURCE_LABELS: Record<LayoutSource, string> = {
    personal: 'mine',
    browser: 'this browser',
    main: 'project',
    shipped: 'shipped',
}

/** Where the picker's last choice is remembered, per project, in this browser. */
const sourceKey = (project: string) => `ragbits.analytics.layoutSource.${project}`

/**
 * Everything that acts on the dashboard, off in one call.
 *
 * Used from the mount and from the top of every load, because a load is exactly when these are
 * dangerous: `clear()` empties the grid while `live.project` still names the project that was on
 * screen, so a save armed across that window would write an empty layout over that project's
 * stored one. Only ever off — `syncLayoutControls` is what decides which come back.
 */
function disableLayoutActions(): void {
    for (const button of addPanelButtons()) button.disabled = true
    toolbar.importLegacy.disabled = true
    toolbar.savePersonal.disabled = true
    toolbar.saveMain.disabled = true
    toolbar.resetPersonal.disabled = true
    toolbar.resetMain.disabled = true
    toolbar.discard.disabled = true
    toolbar.layoutSource.disabled = true
    toolbar.scopeAgent.disabled = true
    toolbar.scopeSince.disabled = true
}

/**
 * What the toolbar can do, given what has loaded and what is stored. The single source of truth for
 * these controls once a load has landed.
 *
 * Nothing acts on a dashboard that is not on screen: until `live.ready`, there is no payload to
 * build a panel from and no layout worth saving, so the controls say so by being unavailable rather
 * than by silently doing nothing when clicked.
 *
 * The two reset controls then say what exists to *forget*, not whether the grid has been touched:
 * "reset" deletes a stored layout, so enabling it when nothing is stored offers an action that
 * cannot do anything, and discarding an unsaved rearrangement is what reload does. `resettable`
 * decides which of them have anything to act on.
 */
function syncLayoutControls(project: string | null): void {
    const ready = live.ready && project !== null
    for (const button of addPanelButtons()) button.disabled = !ready
    toolbar.importLegacy.hidden = live.importers.length === 0
    toolbar.importLegacy.disabled = !ready || live.importers.length === 0
    toolbar.savePersonal.disabled = !ready
    toolbar.saveMain.disabled = !ready
    const browserCopy = project !== null ? savedLayout(project) : null
    const forgettable = resettable(live.held, browserCopy !== null)
    toolbar.resetPersonal.disabled = !ready || !forgettable.personal
    toolbar.resetMain.disabled = !ready || !forgettable.main
    // Discarding puts the baseline back, so it has nothing to do until the grid has moved off it.
    toolbar.discard.disabled = !ready || !live.dirty
    toolbar.layoutSource.disabled = !ready
    toolbar.scopeAgent.disabled = !ready
    toolbar.scopeSince.disabled = !ready
    syncLayoutSourceOptions(browserCopy)
}

/**
 * Keep the layout picker describing what can actually be shown.
 *
 * An option whose layout is not stored is disabled and says so, rather than hidden: the operator
 * should be able to see that a project layout *could* exist. The legacy browser copy is the one
 * option that appears only when there is one — it is a migration leftover, not a scope anyone
 * chooses to save into.
 */
function syncLayoutSourceOptions(browserCopy: ParsedSavedLayout | null): void {
    const select = toolbar.layoutSource
    const available = availableLayoutSources(live.layouts, browserCopy)
    let browserOption = select.querySelector<HTMLOptionElement>('option[value="browser"]')
    if (available.browser && browserOption === null) {
        browserOption = document.createElement('option')
        browserOption.value = 'browser'
        select.querySelector('option[value="personal"]')?.after(browserOption)
    } else if (!available.browser && browserOption !== null) {
        browserOption.remove()
    }
    for (const option of Array.from(select.options)) {
        const source = parseLayoutSource(option.value)
        if (source === null) continue
        option.disabled = !available[source]
        option.textContent = available[source] ? SOURCE_LABELS[source] : `${SOURCE_LABELS[source]} (none saved)`
    }
    select.value = live.source
}

function addPanelButtons(): HTMLButtonElement[] {
    return Array.from(toolbar.addPanelMenu.querySelectorAll<HTMLButtonElement>('button[data-panel-table]'))
}

/** "Add panel" offers exactly the tables this load has — whatever sources and datasets those are. */
function renderAddPanelMenu(tables: LoadedTable[]): void {
    toolbar.addPanelMenu.replaceChildren(
        ...tables.map((table) => {
            const button = document.createElement('button')
            button.type = 'button'
            button.dataset.panelTable = table.key
            button.textContent = table.title
            button.addEventListener('click', () => {
                closeMenu(button)
                addCustomPanel(table.key)
            })
            return button
        })
    )
}

/** Collapse the dropdown a control lives in, so acting on a menu item also dismisses the menu. */
function closeMenu(control: HTMLElement): void {
    control.closest('details')?.removeAttribute('open')
}

function closeMenus(): void {
    for (const menu of toolbar.menus) menu.removeAttribute('open')
}

/**
 * Saved layouts.
 *
 * Everything a viewer's config holds — plugin, group-by, split-by, filters, sort, aggregates,
 * expressions — round-trips through `save()` / `restore()`, so remembering a layout is a matter of
 * storing what `save()` returns and handing it back next time.
 *
 * **This key is now the legacy path.** Layouts live on the launcher, per operator and per project,
 * with one shared fallback (ADR 0035) — the browser copy is what an operator saved before there
 * was anywhere else to put one, so resolution still honours it, and saving a personal layout
 * deletes it.
 *
 * **Keyed per project.** The annotation dimensions are whatever a project's developer declared, so a
 * layout saved against one project may name columns another does not have. Keying by project keeps them
 * from leaking into each other.
 */
const layoutKey = (project: string) => `ragbits.analytics.layout.${project}`

/** `localStorage` throws when storage is disabled or full; a preference is never worth an exception. */
const storage = {
    get(key: string): string | null {
        try {
            return localStorage.getItem(key)
        } catch {
            return null
        }
    },
    set(key: string, value: string): boolean {
        try {
            localStorage.setItem(key, value)
            return true
        } catch {
            return false
        }
    },
    remove(key: string): void {
        try {
            localStorage.removeItem(key)
        } catch {
            /* nothing to forget */
        }
    },
}

/** A saved layout as `{panel title: viewer config}`, or `null` when there is none (or it is corrupt). */
function savedLayout(project: string): ParsedSavedLayout | null {
    const raw = storage.get(layoutKey(project))
    if (raw === null) return null
    const parsed = parseSavedLayout(raw)
    if (parsed === null) {
        // Written by an older build, hand-edited, or structurally incomplete. Drop it rather than
        // letting it break every load before the viewer can fall back to its shipped config.
        storage.remove(layoutKey(project))
    }
    return parsed
}

/**
 * The launcher's saved layouts for one project: this operator's, and the project's shared one.
 *
 * Kept by the launcher rather than the project (see `launcher/ragbits/src/analytics_layout.rs`): the
 * console is the launcher's surface, and the operator's identity is only known there.
 */
const layoutsUrl = (project: string) => `/api/analytics/layouts/${encodeURIComponent(project)}`

async function fetchStoredLayouts(
    project: string,
    signal?: AbortSignal
): Promise<{ layouts: StoredLayouts; held: HeldLayouts; provenance: LayoutProvenance }> {
    const response = await fetch(layoutsUrl(project), { signal })
    if (!response.ok) {
        throw new Error(`the launcher did not return saved layouts (HTTP ${response.status})`)
    }
    const body = (await response.json()) as {
        personal?: unknown
        main?: unknown
        /** Who last wrote the project layout and when — optional; older launchers omit both. */
        main_updated_by?: unknown
        main_updated_at?: unknown
    }
    // Validated, not trusted: the file behind this is editable, and one bad half should not cost the
    // other. An unreadable layout reads as absent, which falls through to the next candidate — but
    // `held` still records that the launcher has something there, so it stays deletable.
    return {
        layouts: {
            personal: parseLayoutValue(body.personal ?? null),
            main: parseLayoutValue(body.main ?? null),
        },
        held: {
            personal: (body.personal ?? null) !== null,
            main: (body.main ?? null) !== null,
        },
        provenance: {
            by: typeof body.main_updated_by === 'string' && body.main_updated_by ? body.main_updated_by : undefined,
            at: typeof body.main_updated_at === 'string' && body.main_updated_at ? body.main_updated_at : undefined,
        },
    }
}

async function writeStoredLayout(
    project: string,
    scope: 'personal' | 'main',
    layout: SavedDashboardLayout
): Promise<void> {
    const response = await fetch(`${layoutsUrl(project)}/${scope}`, {
        method: 'PUT',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify(layout),
    })
    if (!response.ok) throw new Error(`HTTP ${response.status}`)
}

async function deleteStoredLayout(project: string, scope: 'personal' | 'main'): Promise<void> {
    const response = await fetch(`${layoutsUrl(project)}/${scope}`, { method: 'DELETE' })
    if (!response.ok) throw new Error(`HTTP ${response.status}`)
}

/**
 * Whether the project can answer.
 *
 * The launcher's list carries no `features` — only its per-entry details route does — so this costs one
 * more request for the running project. Fine on a page an operator opens deliberately; it would not be fine on a
 * poll loop.
 */
async function discover(): Promise<Source[]> {
    const response = await fetch('/api/agents')
    if (!response.ok) {
        throw new Error(`the launcher did not list its agents (HTTP ${response.status})`)
    }
    // The launcher wraps its list: `{ agents: [...] }`, not a bare array.
    const { agents } = (await response.json()) as { agents: { name: string; state: string }[] }
    const found: Source[] = []
    for (const project of agents) {
        // A stopped project cannot answer, and asking only logs a failed proxy attempt.
        if (project.state !== 'healthy') continue
        try {
            const detail = await fetch(`/api/agents/${encodeURIComponent(project.name)}`)
            if (!detail.ok) continue
            const body = (await detail.json()) as {
                live?: {
                    features?: {
                        analytics?: { panel?: { endpoint?: string; native?: boolean }; datasets?: { endpoint?: string } }
                    }
                }
            }
            // The announcement is only evidence that the plugin is installed — the launcher's route is
            // where the data is read from, so the announced path is never dialled and never trusted.
            // It says *which* reads exist, never what a dataset contains: that needs the operator.
            const announced = body.live?.features?.analytics
            if (typeof announced?.panel?.endpoint === 'string') {
                found.push({
                    name: project.name,
                    native: announced.panel.native !== false,
                    datasets: typeof announced.datasets?.endpoint === 'string',
                })
            }
        } catch {
            // Unreachable mid-list: skip it rather than failing the whole page.
        }
    }
    return found
}

/**
 * A table's Perspective input. Declared tables are created from their schema and filled, so an
 * empty answer still has real columns; the native tables keep inferring from their rows, because
 * their label columns are per project.
 */
function tableInput(table: LoadedTable): Parameters<psp.Client['table']>[0] {
    if (table.inferFromRows && table.rows.length > 0) return withRealDates(table.rows, datetimeColumns(table.schema))
    // Perspective documents schema objects as valid input, but its 3.8 declaration only describes
    // row/column data. Keep the cast at that missing overload boundary.
    return { ...table.schema } as unknown as Parameters<psp.Client['table']>[0]
}

/**
 * A labelled `<select>` over the table's columns, wired to one field of the viewer's config.
 *
 * Perspective's own Group By / Split By / Order By slots are drop targets: you drag a column in from
 * the "All Columns" list, and clicking the empty slot gives a text input that filters as you type —
 * there is no "show me the options" affordance. That is fine once you know it and opaque until you do,
 * so each panel gets this as well. The sidebar still works; this is a second way in.
 */
function columnSelect(
    label: string,
    columns: string[],
    current: string | undefined,
    apply: (column: string | null) => void
): HTMLLabelElement {
    const wrapper = document.createElement('label')
    wrapper.className = 'panel-control'
    wrapper.append(document.createTextNode(label))

    const select = document.createElement('select')
    const none = document.createElement('option')
    none.value = ''
    none.textContent = '—'
    select.append(none)
    for (const column of columns) {
        const option = document.createElement('option')
        option.value = column
        option.textContent = column
        select.append(option)
    }
    select.value = current ?? ''
    select.addEventListener('change', () => apply(select.value || null))
    wrapper.append(select)
    return wrapper
}

let worker!: psp.Client
const loads = new LoadCoordinator()
type TableSet = Record<TableName, psp.Table>

interface LivePanel {
    id: string
    title: string
    table: TableName
    config: Record<string, unknown>
    fallbackConfig: Record<string, unknown>
    viewer: ViewerElement
    item: GridItemHTMLElement
    /** A drill-in panel: opened by the address, never saved, closed without touching the layout. */
    transient?: boolean
    /** The table this panel reads when it is not the loaded one by its key — a drill-in's narrowed read. */
    source?: psp.Table
}

/**
 * The current render. `tables` and `viewers` are torn down before the next load replaces them;
 * `panels` is what the save button reads back together with GridStack's geometry.
 */
const live: {
    tables: psp.Table[]
    tableSet: TableSet | null
    viewers: ViewerElement[]
    panels: LivePanel[]
    /** The tables this load has, by key — what panels and "Add panel" may name. */
    loaded: Map<string, LoadedTable>
    /** Retired table keys saved panels may still hold, to the loaded table that answers each. */
    aliases: ReadonlyMap<string, string>
    grid: GridStack | null
    ready: boolean
    dirty: boolean
    revision: number
    project: string | null
    /** The usable layouts the launcher holds, as of the last load — what resolution picks from. */
    layouts: StoredLayouts
    /** Which scopes the launcher has an entry under, parseable or not — what `reset` acts on. */
    held: HeldLayouts
    /** Who last saved the project layout, when the launcher says. */
    provenance: LayoutProvenance
    /** Whether the last load could read the store at all — what the badge reports when not. */
    storeReadable: boolean
    /** Which layout the panels came from: the picker's value and the badge's source. */
    source: LayoutSource
    /** The layout last loaded or saved for `source`, as `discard` puts it back; `null` is the shipped panels. */
    baseline: ParsedSavedLayout | null
    /** The shipped panels for this payload, built once per load — what a `null` layout means. */
    defaults: Panel[]
    /** Saved panels whose table this load does not have: hidden, and stored back on save. */
    dormant: SavedPanelLayout[]
    /** `"host"` when some source says its answering side holds transcripts rows can open. */
    conversationReader: string | undefined
    /** The loaded sources that can import panels an older page saved. */
    importers: NonNullable<SourceLoad['importPanels']>[]
    /** Every table's read this load, loaded or failed — what a drill-in explains a missing table by. */
    outcomes: SourceOutcome[]
    /** The application's shipped Insights layout, when it configured one. */
    preset: ShippedPreset | undefined
} = {
    tables: [],
    tableSet: null,
    viewers: [],
    panels: [],
    loaded: new Map(),
    aliases: new Map(),
    grid: null,
    ready: false,
    dirty: false,
    revision: 0,
    project: null,
    layouts: { personal: null, main: null },
    held: { personal: false, main: false },
    provenance: {},
    storeReadable: true,
    source: 'shipped',
    baseline: null,
    defaults: [],
    dormant: [],
    conversationReader: undefined,
    importers: [],
    outcomes: [],
    preset: undefined,
}

/**
 * Tear down the previous render. Tables and viewers both hold WASM heap the JS collector cannot reach,
 * so both are deleted rather than dropped.
 *
 * **Nothing here is awaited**, and that is the point. `delete()` on a chart viewer does not always
 * settle — the same as `restore()` and `resize()` on this line of Perspective — and awaiting it left
 * the grid half torn down with the page stuck on "loading…" forever, reachable from every path that
 * re-renders: the reload button, switching agent, and reset. Removing the element from the DOM is what
 * the reader sees; the heap is freed whenever the promise gets round to it.
 */
function markDirty(): void {
    if (!live.ready) return
    live.dirty = true
    live.revision += 1
    setLayoutStatus('unsaved changes')
    // `discard` wakes up with the first change; this is the one place that decides.
    syncLayoutControls(live.project)
}

function clear(): void {
    live.dirty = false
    live.ready = false
    for (const viewer of live.viewers) {
        void viewer.delete().catch(() => undefined)
    }
    for (const table of live.tables) {
        void table.delete().catch(() => undefined)
    }
    live.grid?.destroy(false)
    live.viewers = []
    live.tables = []
    live.tableSet = null
    live.panels = []
    live.loaded = new Map()
    live.aliases = new Map()
    live.grid = null
    live.defaults = []
    live.dormant = []
    live.importers = []
    live.outcomes = []
    live.preset = undefined
    live.conversationReader = undefined
    grid.replaceChildren()
}

/**
 * Empty the grid of panels while keeping the grid, the tables and the payload: what a layout switch
 * and a discard need, where a reload would tear everything down and fetch it back.
 */
function removeAllPanels(): void {
    for (const viewer of live.viewers) {
        void viewer.delete().catch(() => undefined)
    }
    live.grid?.removeAll(true)
    live.viewers = []
    live.panels = []
}

function removeLivePanel(panel: LivePanel): void {
    // Closing a drill-in is not a layout change: it was never part of one.
    if (panel.transient) closeDrillIn?.()
    else markDirty()
    void panel.viewer.delete().catch(() => undefined)
    live.grid?.removeWidget(panel.item)
    live.viewers = live.viewers.filter((viewer) => viewer !== panel.viewer)
    live.panels = live.panels.filter((candidate) => candidate !== panel)
}

function createLivePanel(
    panel: Panel,
    table: LoadedTable,
    config: Record<string, unknown>,
    fallbackConfig: Record<string, unknown>,
    drill?: { source?: psp.Table; note: string; warn: boolean }
): LivePanel {
    const item = live.grid!.addWidget({
        id: panel.id,
        x: panel.x,
        y: panel.y,
        w: panel.w ?? 6,
        h: panel.h ?? 6,
        minW: 3,
        minH: 3,
    })!
    const card = item.querySelector<HTMLElement>('.grid-stack-item-content')!
    card.classList.add('panel')

    const heading = document.createElement('div')
    heading.className = 'panel-heading'
    const title = document.createElement('h2')
    title.textContent = panel.title
    const rename = document.createElement('button')
    rename.type = 'button'
    rename.className = 'panel-rename'
    rename.textContent = 'rename'
    rename.setAttribute('aria-label', `rename ${panel.title}`)
    const remove = document.createElement('button')
    remove.type = 'button'
    remove.className = 'panel-remove'
    remove.textContent = drill ? 'close' : 'remove'
    remove.setAttribute('aria-label', `${drill ? 'close' : 'remove'} ${panel.title}`)
    heading.append(title, ...(drill ? [] : [rename]), remove)
    card.append(heading)
    if (drill) {
        card.classList.add('panel-drill-in')
        const note = document.createElement('p')
        note.className = drill.warn ? 'panel-note warn' : 'panel-note'
        note.textContent = `${drill.note} — not part of the saved layout`
        card.append(note)
    }
    // `addWidget()` initialises drag before this dynamic heading exists. Re-scan now; otherwise
    // GridStack falls back to the whole card and steals Perspective's column drags.
    live.grid!.refreshDragHandles(item)

    const viewer = document.createElement('perspective-viewer') as ViewerElement
    // A row that names one conversation is a way into it. A listener rather than a custom cell
    // renderer: the datagrid already reports what was clicked, and #274 may take this viewer away.
    viewer.addEventListener('perspective-config-update', () => {
        if (viewer.dataset.hydrated && !drill) markDirty()
    })
    viewer.addEventListener('perspective-click', (event) => {
        const row = (event as CustomEvent<{ row?: Record<string, unknown> }>).detail?.row
        const link = table.conversationLink
        const target =
            row && live.project && link
                ? openableConversation(
                      live.project,
                      { tenant_id: row[link.tenantColumn], conversation_id: row[link.idColumn] },
                      live.conversationReader
                  )
                : null
        if (target) openConversation?.(target)
    })
    const columns = columnsOf(table)
    const asOne = (value: unknown) => (Array.isArray(value) ? (value[0] as string | undefined) : undefined)
    const offered = (current: string | undefined) =>
        current && !columns.includes(current) ? [current, ...columns] : columns
    const controls = document.createElement('div')
    controls.className = 'panel-controls'
    controls.append(
        columnSelect('group by', offered(asOne(config.group_by)), asOne(config.group_by), (column) => {
            void viewer.restore({ group_by: column ? [column] : [] }).catch(() => undefined)
        }),
        columnSelect('split by', offered(asOne(config.split_by)), asOne(config.split_by), (column) => {
            void viewer.restore({ split_by: column ? [column] : [] }).catch(() => undefined)
        })
    )
    card.append(controls, viewer)

    const result = {
        id: panel.id,
        title: panel.title,
        table: panel.table,
        config,
        fallbackConfig,
        viewer,
        item,
        transient: drill !== undefined,
        source: drill?.source,
    }
    rename.addEventListener('click', () => {
        const input = document.createElement('input')
        input.className = 'panel-title-input'
        input.value = result.title
        input.setAttribute('aria-label', `new name for ${result.title}`)
        let editing = true
        const finish = (save: boolean) => {
            if (!editing) return
            editing = false
            const next = input.value.trim()
            if (save && next) {
                markDirty()
                result.title = next
                title.textContent = next
                rename.setAttribute('aria-label', `rename ${next}`)
                remove.setAttribute('aria-label', `remove ${next}`)
            }
            input.replaceWith(title)
        }
        input.addEventListener('keydown', (event) => {
            if (event.key === 'Enter') finish(true)
            if (event.key === 'Escape') finish(false)
        })
        input.addEventListener('blur', () => finish(true), { once: true })
        title.replaceWith(input)
        input.focus()
        input.select()
    })
    remove.addEventListener('click', () => removeLivePanel(result))
    live.viewers.push(viewer)
    live.panels.push(result)
    return result
}

async function hydrateLivePanel(panel: LivePanel, tables: TableSet, attempt?: LoadAttempt): Promise<void> {
    const card = panel.item.querySelector<HTMLElement>('.panel')!
    const fail = (cause: unknown) => {
        const note = document.createElement('p')
        note.className = 'panel-error'
        note.textContent = `could not render — ${cause instanceof Error ? cause.message : String(cause)}`
        card.append(note)
    }
    try {
        if (attempt && !loads.isCurrent(attempt)) return
        await panel.viewer.load(panel.source ?? tables[resolveTableKey(live.aliases, panel.table)])
    } catch (cause: unknown) {
        if (attempt && !loads.isCurrent(attempt)) return
        fail(cause)
        return
    }
    if (attempt && !loads.isCurrent(attempt)) return
    void panel.viewer.restore(panel.config).then(() => { panel.viewer.dataset.hydrated = 'true' }).catch((cause: unknown) => {
        if (panel.config === panel.fallbackConfig) {
            fail(cause)
            return
        }
        void panel.viewer.restore(panel.fallbackConfig).catch(fail)
    })
}

/**
 * A new panel lands at the top of the dashboard, not after the last one.
 *
 * Appending put it below nine screenfuls of shipped panels — off-screen, so the click looked like
 * it had done nothing. `x`/`y` of 0 pushes the existing rows down instead (GridStack's own collision
 * handling does the shifting), and the panel is scrolled into view for the same reason. It also goes
 * to the front of `live.panels`, so the order a `save` records is the order on screen.
 */
function addCustomPanel(table: TableName, generated?: { title: string; config: Record<string, unknown> }): void {
    const loaded = live.loaded.get(table)
    if (loaded === undefined || live.tableSet === null || live.grid === null) return
    const number = live.panels.filter((panel) => panel.table === table && panel.id.startsWith('custom-')).length + 1
    const config = generated?.config ?? { plugin: 'Datagrid', settings: true }
    const panel = createLivePanel(
        {
            id: `custom-${crypto.randomUUID()}`,
            title: generated?.title ?? `${loaded.title} panel ${number}`,
            table,
            config,
            x: 0,
            y: 0,
        },
        loaded,
        config,
        config
    )
    markDirty()
    live.panels = [panel, ...live.panels.filter((candidate) => candidate !== panel)]
    panel.item.scrollIntoView({ behavior: 'smooth', block: 'start' })
    void hydrateLivePanel(panel, live.tableSet)
}

/** One Perspective table, filled. */
async function createTable(table: LoadedTable): Promise<psp.Table> {
    const created = await worker.table(tableInput(table))
    if (!table.inferFromRows && table.rows.length > 0) {
        await created.update(withRealDates(table.rows, datetimeColumns(table.schema)))
    }
    return created
}

async function load(source: Source): Promise<void> {
    const attempt = loads.begin()
    try {
        await loadCurrent(source, attempt)
    } catch (cause: unknown) {
        if (!loads.isCurrent(attempt)) return
        throw cause
    }
}

async function loadCurrent(source: Source, attempt: LoadAttempt): Promise<void> {
    live.ready = false
    document.dispatchEvent(new CustomEvent('ragbits-analytics-project', { detail: source.name }))
    setStatus('loading…')
    // The dashboard these act on is about to be torn down and rebuilt; `syncLayoutControls` turns
    // back on whatever is warranted at the end, once there is a payload, a grid and a project.
    disableLayoutActions()
    setLayoutStatus('loading layout…')
    const combined = combineLoads(await loadSources(sources, source, attempt.signal, currentScope()))
    if (!loads.isCurrent(attempt)) return
    // The summary speaks for every source, including the ones that failed: it is how a failed
    // provider is told apart from a dataset that is not there, so it goes up before anything can fail.
    onInsights?.(insightsSummary(combined))
    renderAgentOptions(combined.agents)
    const loadedTables = combined.tables
    if (loadedTables.length === 0) {
        // Nothing to draw at all: the one case that is still the page's failure rather than a clause.
        throw new Error(combined.status || 'no analytics source answered')
    }

    // Replace rather than update: each response is a fresh snapshot of a full scan, not a delta, so
    // keeping the old rows would double every count.
    const tables = {} as TableSet
    try {
        for (const table of loadedTables) {
            tables[table.key] = await createTable(table)
            if (!loads.isCurrent(attempt)) {
                for (const made of Object.values(tables)) void made.delete().catch(() => undefined)
                return
            }
        }
    } catch (cause) {
        for (const made of Object.values(tables)) void made.delete().catch(() => undefined)
        throw cause
    }

    clear()
    live.tables = Object.values(tables)
    live.tableSet = tables
    live.loaded = new Map(loadedTables.map((table) => [table.key, table]))
    live.aliases = combined.aliases
    live.conversationReader = combined.conversationReader
    live.importers = combined.importers
    live.outcomes = combined.outcomes
    live.preset = combined.preset
    renderAddPanelMenu(loadedTables)
    live.grid = GridStack.init(
        {
            column: 12,
            cellHeight: 72,
            margin: 12,
            handle: '.panel-heading',
            animate: true,
            columnOpts: { breakpoints: [{ w: 800, c: 1 }], layout: 'moveScale' },
        },
        grid
    )
    live.grid!.on('change', markDirty)
    live.grid!.on('resizestop', () => window.dispatchEvent(new Event('resize')))

    // Reading the store is best-effort: refusing to draw the dashboard because a *preference* could
    // not be fetched would be the worse failure. But it is not silent either — the badge says the
    // layouts are unavailable, because otherwise a reachable store holding a personal layout and an
    // unreachable one both look like "shipped layout".
    let storeReadable = true
    try {
        const stored = await fetchStoredLayouts(source.name, attempt.signal)
        live.layouts = stored.layouts
        live.held = stored.held
        live.provenance = stored.provenance
    } catch {
        if (!loads.isCurrent(attempt)) return
        live.layouts = { personal: null, main: null }
        live.held = { personal: false, main: false }
        live.provenance = {}
        storeReadable = false
    }
    if (!loads.isCurrent(attempt)) return
    live.storeReadable = storeReadable
    const browserCopy = savedLayout(source.name)
    // The picker's last choice wins when that layout still exists; otherwise the ordinary
    // precedence (`resolveLayout`) decides, exactly as if nothing had been chosen.
    live.source = effectiveLayoutSource(parseLayoutSource(storage.get(sourceKey(source.name))), live.layouts, browserCopy)
    live.baseline = layoutForSource(live.source, live.layouts, browserCopy)
    live.project = source.name
    live.defaults = combined.defaults

    await buildPanels(live.baseline, attempt)
    if (!loads.isCurrent(attempt)) return
    const drilled = await openDrillIn(attempt)
    if (!loads.isCurrent(attempt)) return
    // A load that is in says nothing: the panels are the summary. The line speaks only for what
    // the reader must not miss — a truncated source, a failed one, panels hidden for want of data,
    // and where a drill-in's filters went.
    const notices = [...(drilled ? [drilled.text] : []), ...combined.warnings, ...(live.dormant.length ? [dormantNote()] : [])]
    setStatus(notices.join(' · '), combined.warnings.length > 0 || live.dormant.length > 0 || !!drilled?.warn)
    // Which layout is on screen is its own standing fact, not a clause on the scan summary: it
    // answers "why do my panels differ from the shipped ones", and it must survive the next load
    // rewriting the summary. `layoutBadge` is what decides between the four sources and the two
    // ways there can be no usable layout at all.
    setLayoutStatus(badgeText(layoutBadge(live.source, live.layouts, live.held, storeReadable)))
    live.ready = true
    syncLayoutControls(source.name)
}

/**
 * Open the drill-in the address asks for, as one transient panel at the top: never saved, closed
 * without touching the layout, and saying where each filter went (`drillIn.ts`). A dataset this load
 * does not have is said too — failed, or not offered — never shown as an empty panel.
 */
async function openDrillIn(attempt: LoadAttempt): Promise<{ text: string; warn: boolean } | null> {
    const link = drillIn?.() ?? null
    if (link === null || live.grid === null || live.tableSet === null) return null
    const key = resolveTableKey(live.aliases, link.dataset)
    const table = live.loaded.get(key)
    if (table === undefined) {
        const failed = live.outcomes.find((outcome) => outcome.key === key && outcome.state === 'failed')
        const why = failed ? `its provider failed — ${failed.error ?? 'no reason given'}` : 'this project does not offer it (its extension is off or not installed)'
        return { text: `Drill-in on ${link.dataset} not shown: ${why}`, warn: true }
    }
    const plan = planDrillIn(link.filters, table)
    let source: psp.Table | undefined
    let rows = table
    if (plan.server.length && table.requery) {
        const narrowed = await table.requery(plan.server, attempt.signal)
        if (!loads.isCurrent(attempt)) return null
        if (narrowed.outcome.state === 'failed') {
            return { text: `Drill-in on ${link.dataset} not shown: its provider failed — ${narrowed.outcome.error ?? 'no reason given'}`, warn: true }
        }
        rows = narrowed.table
        source = await createTable(narrowed.table)
        if (!loads.isCurrent(attempt)) {
            void source.delete().catch(() => undefined)
            return null
        }
        live.tables.push(source)
    }
    const text = describePlan(table.title, plan)
    const warn = plan.unsupported.length > 0
    const config: Record<string, unknown> = { plugin: 'Datagrid', settings: true }
    if (plan.pivot.length) config.filter = plan.pivot.map((item) => item.config)
    const panel = createLivePanel(
        { id: `drill-in-${crypto.randomUUID()}`, title: `Drill-in · ${table.title}`, table: table.key, config, x: 0, y: 0, w: 12, h: 6 },
        rows,
        config,
        config,
        { source, note: text, warn }
    )
    live.panels = [panel, ...live.panels.filter((candidate) => candidate !== panel)]
    await hydrateLivePanel(panel, live.tableSet, attempt)
    return { text, warn }
}

/** Says, when it is so, that saved panels are hidden because their data did not load. */
function dormantNote(): string {
    const count = live.dormant.length
    if (count === 0) return ''
    const tables = [...new Set(live.dormant.map((panel) => panel.table))].join(', ')
    return `${count} saved panel${count === 1 ? '' : 's'} hidden — no data loaded for ${tables}; saving keeps ${count === 1 ? 'it' : 'them'}`
}

/**
 * Build the panels a layout describes into the grid — the shipped ones for `null` — and hydrate
 * them against the current tables. Shared by the load and by every in-memory re-apply (switching
 * the picker, discarding changes), which is why it reads the payload and tables from `live` rather
 * than fetching anything.
 *
 * Stops quietly whenever `attempt` is no longer current: a reload or a page change mid-hydration
 * must not race panels into a grid that has moved on.
 */
async function buildPanels(saved: ParsedSavedLayout | null, attempt: LoadAttempt): Promise<void> {
    const tables = live.tableSet
    if (tables === null || live.grid === null) return
    const shipped = defaultsById(live.defaults)
    // A saved panel whose table this load lacks stays out of the grid but in the layout: see
    // `partitionPanels`. The shipped panels are already only the loaded tables'. A retired key
    // counts as loaded when a dataset declared it; the panel keeps that key for the next save.
    const readable = new Set([...live.loaded.keys(), ...live.aliases.keys()])
    const { live: selectedPanels, dormant } =
        saved?.version === 2
            ? partitionPanels(saved.panels.map((panel): Panel => ({ ...panel })), readable)
            : { live: live.defaults.map((panel) => ({ ...panel })), dormant: [] }
    live.dormant = dormant

    // Cards first, so the grid's final layout exists before any viewer measures itself.
    live.grid.batchUpdate()
    const pending = selectedPanels.map((panel) => {
        const fallback = shipped.get(panel.id)?.config ?? { plugin: 'Datagrid', settings: true }
        const config = saved?.version === 1 ? (saved.configs[panel.title] ?? panel.config) : panel.config
        return createLivePanel(panel, live.loaded.get(resolveTableKey(live.aliases, panel.table))!, config, fallback)
    })
    live.grid.batchUpdate(false)

    for (const panel of pending) {
        await hydrateLivePanel(panel, tables, attempt)
        if (!loads.isCurrent(attempt)) return
    }
}

/**
 * Replace the panels on screen with a layout already in memory — no fetch, the tables stay.
 *
 * Runs as its own load attempt so a reload or project switch that lands mid-way stops it the same
 * way it would stop a load; the controls are off while it runs for the same reason they are off
 * during one. Resolves to whether it finished as the current attempt.
 */
async function applyLayout(saved: ParsedSavedLayout | null): Promise<boolean> {
    if (!live.ready || live.project === null) return false
    const attempt = loads.begin()
    live.ready = false
    live.dirty = false
    disableLayoutActions()
    removeAllPanels()
    await buildPanels(saved, attempt)
    if (!loads.isCurrent(attempt)) return false
    // The address still asks for the drill-in: a layout switch must not quietly drop it.
    await openDrillIn(attempt)
    if (!loads.isCurrent(attempt)) return false
    live.ready = true
    syncLayoutControls(live.project)
    return true
}

/**
 * The Perspective engine, initialised at most once. `init_server` / `init_client` throw on a second
 * call, and the page can be mounted, left, and mounted again without a reload — so the WASM boot is
 * a module-level singleton the mounts share.
 */


/** Bumped by every mount and unmount, so an async boot from a page already left goes quiet. */
let mountGeneration = 0

async function main(): Promise<void> {
    const generation = mountGeneration
    worker = await ensureEngine()

    const projects = await discover()
    if (generation !== mountGeneration) return
    if (projects.length === 0) {
        setStatus('no running project offers analytics — start one, or install rb2-analytics in it', true)
        return
    }

    toolbar.project.replaceChildren(
        ...projects.map((source) => {
            const option = document.createElement('option')
            option.value = source.name
            option.textContent = source.name
            return option
        })
    )
    // The console is one project's console: start on it, and with a single source there is
    // nothing to pick — the field would only restate the sidebar.
    const wanted = preferredProject?.()
    if (wanted && projects.some((source) => source.name === wanted)) toolbar.project.value = wanted
    toolbar.project.closest<HTMLElement>('.analytics-field')?.toggleAttribute('hidden', projects.length === 1)
    const selected = () => projects.find((source) => source.name === toolbar.project.value) ?? projects[0]
    const reload = () => {
        if (live.dirty && !confirm('Discard unsaved layout changes?')) {
            if (live.project) toolbar.project.value = live.project
            return
        }
        load(selected()).catch((cause: unknown) => {
            setStatus(`analytics unavailable — ${cause instanceof Error ? cause.message : String(cause)}`, true)
        })
    }
    toolbar.project.addEventListener('change', reload)
    toolbar.reload.addEventListener('click', reload)
    // The scope is applied by each source at read time, so a change is a reload: a provider that
    // can filter must narrow its population, not just the rows on screen.
    toolbar.scopeAgent.addEventListener('change', reload)
    toolbar.scopeSince.addEventListener('change', reload)
    // A drill-in link followed while the page is already open (the summary's links, the back
    // button) is a fresh read of the address.
    const onAddress = () => {
        if (/\/analytics\/?$/.test(location.pathname)) reload()
    }
    window.addEventListener('popstate', onAddress)
    document.addEventListener('rb2-analytics-drill-in', onAddress)
    detachAddress = () => {
        window.removeEventListener('popstate', onAddress)
        document.removeEventListener('rb2-analytics-drill-in', onAddress)
    }

    // Two jobs on one event. `toggle` fires on a programmatic `removeAttribute('open')` as well as
    // a user click, so mirroring the state into `aria-expanded` here covers every path that closes
    // a menu without each of them having to remember. And a `<details>` does not know about its
    // siblings, so two of them can sit open at once with the second one's popover on top of the
    // first — there is one menu today; closing the others on open is what keeps that from becoming
    // a bug the moment a second one is added.
    for (const menu of toolbar.menus) {
        menu.addEventListener('toggle', () => {
            menu.querySelector('summary')?.setAttribute('aria-expanded', String(menu.open))
            if (!menu.open) return
            for (const other of toolbar.menus) {
                if (other !== menu) other.removeAttribute('open')
            }
        })
    }
    // Clicking anywhere else dismisses the open menu — the behaviour every other dropdown on the
    // page has, and without it the popover stays over the panels until clicked again.
    const onDocumentClick = (event: MouseEvent) => {
        if (!(event.target instanceof Node)) return
        if (toolbar.menus.some((menu) => menu.contains(event.target as Node))) return
        closeMenus()
    }
    // Escape is the other half of that: a disclosure opened by keyboard has to be closable by one,
    // and focus goes back to the trigger rather than being dropped on a popover that just left.
    // Ctrl/Cmd-S is what anyone with unsaved work reaches for, and the browser's own save dialog
    // is never the intent on this page. Detached with the click listener when the page unmounts.
    const onDocumentKeyDown = (event: KeyboardEvent) => {
        if ((event.metaKey || event.ctrlKey) && !event.altKey && event.key.toLowerCase() === 's') {
            event.preventDefault()
            if (live.ready) save('personal')
            return
        }
        if (event.key !== 'Escape') return
        const open = toolbar.menus.find((menu) => menu.open)
        if (open === undefined) return
        closeMenus()
        open.querySelector('summary')?.focus()
    }
    document.addEventListener('click', onDocumentClick)
    document.addEventListener('keydown', onDocumentKeyDown)
    detachDocument = () => {
        document.removeEventListener('click', onDocumentClick)
        document.removeEventListener('keydown', onDocumentKeyDown)
    }

    /**
     * The layout on screen, as the launcher stores it.
     *
     * `viewer.save()` returns a viewer's whole config — plugin, group-by, split-by, filters, sort,
     * aggregates, expressions — while GridStack supplies position and size. Read in `live.panels`
     * order, which `addCustomPanel` keeps matching what the operator sees.
     */
    const currentLayout = async (): Promise<SavedDashboardLayout> => {
        const widgets = (live.grid?.save(false) ?? []) as GridStackWidget[]
        const geometry = new Map(widgets.map((widget) => [String(widget.id), widget]))
        const savedPanels: SavedPanelLayout[] = []
        for (const panel of live.panels) {
            if (panel.transient) continue
            let config = panel.config
            try {
                config = (await panel.viewer.save()) as Record<string, unknown>
            } catch {
                // Keep the last known-good config; losing the whole panel would be worse.
            }
            panel.config = config
            const widget = geometry.get(panel.id)
            savedPanels.push({
                id: panel.id,
                title: panel.title,
                table: panel.table,
                config,
                x: widget?.x,
                y: widget?.y,
                w: widget?.w,
                h: widget?.h,
            })
        }
        // Panels hidden because their data did not load go back in unchanged: a failed provider
        // today must not delete the panels someone arranged for it.
        return { version: 2, panels: withDormant(savedPanels, live.dormant) }
    }

    const save = (scope: 'personal' | 'main') => {
        void (async () => {
            const project = live.project
            // `live.ready` is the real guard, and the reason the buttons are disabled without it:
            // between `clear()` and the next load landing, `live.project` still names the project
            // that *was* on screen while the grid is empty, so saving would store no panels at all
            // over that project's layout.
            if (project === null || !live.ready) return
            // Publishing is the one save that changes what other people see, so it asks — and says
            // who last did it, when the launcher knows.
            if (scope === 'main') {
                const question = live.held.main
                    ? `Overwrite the project layout? Operators without their own layout will see it.${describeProvenance(live.provenance)}`
                    : 'Save this as the project layout? Operators without their own layout will see it.'
                if (!confirm(question)) return
                if (live.project !== project || !live.ready) return
            }
            const revision = live.revision
            const layout = await currentLayout()
            try {
                await writeStoredLayout(project, scope, layout)
            } catch (cause: unknown) {
                setStatus(
                    `could not save the layout — ${cause instanceof Error ? cause.message : String(cause)}`,
                    true
                )
                return
            }
            // The picker may have moved while that was in flight. The write landed on the right
            // project, but none of what follows describes the one now on screen.
            if (live.project !== project) return
            live.layouts = { ...live.layouts, [scope]: layout }
            live.held = { ...live.held, [scope]: true }
            if (scope === 'personal') {
                // The browser copy has been superseded by a real personal layout, so it stops being
                // a candidate: leaving it would make "reset personal" fall back to a stale
                // arrangement instead of revealing the project layout.
                storage.remove(layoutKey(project))
                // Saving is what makes a layout yours, whichever one you were looking at: the view
                // just kept is now your own copy, so the picker follows it there.
                const forked = live.source !== 'personal'
                live.source = 'personal'
                storage.set(sourceKey(project), 'personal')
                setStatus(
                    forked
                        ? `saved this layout as yours for ${project} — you are now viewing your own copy`
                        : `saved this layout as yours for ${project}`
                )
            } else {
                setStatus(
                    `saved this layout as the ${project} project layout — it is what operators` +
                        ' without one of their own now see' +
                        (live.source === 'personal' ? '; your own layout is unchanged' : '')
                )
                // Only the shared copy was written. Viewed from your own layout, nothing unsaved
                // became saved, so the baseline — and the dirty state — deliberately stay put.
                if (live.source !== 'main') {
                    syncLayoutControls(project)
                    return
                }
            }
            live.baseline = layout
            if (live.revision === revision) {
                live.dirty = false
                setLayoutStatus(badgeText(live.source))
            } else setLayoutStatus('unsaved changes')
            syncLayoutControls(project)
        })()
    }

    /** Put the baseline back — the layout last loaded or saved for the selected source — from memory. */
    const discard = () => {
        void (async () => {
            if (!live.ready || !live.dirty) return
            if (await applyLayout(live.baseline)) {
                setLayoutStatus(badgeText(layoutBadge(live.source, live.layouts, live.held, live.storeReadable)))
                setStatus('changes discarded')
            }
        })()
    }

    /**
     * Show a different layout. A view change, not a write: nothing is saved, deleted or copied, so
     * unsaved edits are the only thing at stake and the only thing worth asking about.
     */
    const switchSource = () => {
        void (async () => {
            const project = live.project
            const next = parseLayoutSource(toolbar.layoutSource.value)
            if (project === null || !live.ready || next === null || next === live.source) return
            if (live.dirty && !confirm('Switch layouts? Unsaved changes will be lost.')) {
                toolbar.layoutSource.value = live.source
                return
            }
            const browserCopy = savedLayout(project)
            live.source = next
            live.baseline = layoutForSource(next, live.layouts, browserCopy)
            storage.set(sourceKey(project), next)
            if (await applyLayout(live.baseline)) {
                setLayoutStatus(badgeText(layoutBadge(next, live.layouts, live.held, live.storeReadable)))
            }
        })()
    }

    const reset = (scope: 'personal' | 'main') => {
        void (async () => {
            const project = live.project
            if (project === null || !live.ready) return
            if (
                !confirm(
                    scope === 'personal'
                        ? 'Reset your saved layout?'
                        : `Reset the shared project layout for everyone?${describeProvenance(live.provenance)}`
                )
            ) return
            if (live.project !== project || !live.ready) return
            live.dirty = false
            // Only ask the launcher to forget what it is actually holding. When the browser copy is
            // all that is left — including when the store could not be read at all, so `held` is
            // false for both scopes — "reset mine" is a purely local operation, and a request that
            // had nothing to delete should not be what blocks it.
            if (live.held[scope]) {
                try {
                    await deleteStoredLayout(project, scope)
                } catch (cause: unknown) {
                    setStatus(
                        `could not reset the layout — ${cause instanceof Error ? cause.message : String(cause)}`,
                        true
                    )
                    return
                }
                if (live.project !== project) return
            }
            live.layouts = { ...live.layouts, [scope]: null }
            live.held = { ...live.held, [scope]: false }
            // Resetting yours also drops this browser's copy — see `syncLayoutControls`.
            if (scope === 'personal') storage.remove(layoutKey(project))
            reload()
        })()
    }

    toolbar.savePersonal.addEventListener('click', () => {
        closeMenu(toolbar.savePersonal)
        save('personal')
    })
    toolbar.saveMain.addEventListener('click', () => {
        closeMenu(toolbar.saveMain)
        save('main')
    })
    toolbar.resetPersonal.addEventListener('click', () => {
        closeMenu(toolbar.resetPersonal)
        reset('personal')
    })
    toolbar.resetMain.addEventListener('click', () => {
        closeMenu(toolbar.resetMain)
        reset('main')
    })
    toolbar.discard.addEventListener('click', discard)
    toolbar.layoutSource.addEventListener('change', switchSource)

    reload()
}

/**
 * Bind the dashboard to the page's markup and start it. Returns the teardown for the React effect
 * that called it: it aborts whatever load is in flight (`loads.begin()` cancels the previous
 * attempt) and releases the WASM-held tables and viewers, so navigating away does not leak a grid.
 */
export function mountAnalytics(root: HTMLElement, options: AnalyticsOptions = {}): () => void {
    openConversation = options.openConversation ?? null
    preferredProject = options.preferredProject ?? null
    sources = options.sources ?? []
    onInsights = options.onInsights ?? null
    drillIn = options.drillIn ?? null
    closeDrillIn = options.closeDrillIn ?? null
    mountGeneration += 1
    toolbar = {
        project: root.querySelector<HTMLSelectElement>('#project')!,
        layoutSource: root.querySelector<HTMLSelectElement>('#layout-source')!,
        reload: root.querySelector<HTMLButtonElement>('#reload')!,
        discard: root.querySelector<HTMLButtonElement>('#discard')!,
        addPanelMenu: root.querySelector<HTMLElement>('#add-panel-menu')!,
        importLegacy: root.querySelector<HTMLButtonElement>('#import-legacy')!,
        menus: Array.from(root.querySelectorAll<HTMLDetailsElement>('.analytics-menu')),
        savePersonal: root.querySelector<HTMLButtonElement>('#save-personal')!,
        saveMain: root.querySelector<HTMLButtonElement>('#save-main')!,
        resetPersonal: root.querySelector<HTMLButtonElement>('#reset-personal')!,
        resetMain: root.querySelector<HTMLButtonElement>('#reset-main')!,
        layoutStatus: root.querySelector<HTMLSpanElement>('#layout-status')!,
        status: root.querySelector<HTMLSpanElement>('#status')!,
        scopeAgent: root.querySelector<HTMLSelectElement>('#scope-agent')!,
        scopeSince: root.querySelector<HTMLSelectElement>('#scope-since')!,
    }
    if (toolbar.scopeSince.options.length === 0) {
        toolbar.scopeSince.replaceChildren(
            ...(Object.keys(SINCE_LABELS) as Since[]).map((since) => {
                const option = document.createElement('option')
                option.value = since
                option.textContent = SINCE_LABELS[since]
                return option
            })
        )
    }
    toolbar.importLegacy.addEventListener('click', () => {
        closeMenu(toolbar.importLegacy)
        const tableSet = live.tableSet
        if (!live.project || !live.ready || live.importers.length === 0) return
        void (async () => {
            let imported = 0
            for (const importer of live.importers) {
                const found = await importer()
                if (live.tableSet !== tableSet) return
                for (const panel of [...(found ?? [])].reverse()) {
                    const table = resolveTableKey(live.aliases, panel.table)
                    if (!live.loaded.has(table)) continue
                    addCustomPanel(table, panel)
                    imported += 1
                }
            }
            if (imported === 0) {
                setStatus('No saved panels to import exist for this project.')
                return
            }
            setLayoutStatus('unsaved imported panels')
            setStatus('Imported your saved panels. Save as mine to keep them in this layout.')
        })().catch((cause: unknown) => setStatus(`Could not import layout: ${messageOf(cause)}`, true))
    })
    const beforeUnload = (event: BeforeUnloadEvent) => {
        if (live.dirty) { event.preventDefault(); event.returnValue = '' }
    }
    window.addEventListener('beforeunload', beforeUnload)
    const queryForm = root.querySelector<HTMLFormElement>('#analytics-query')!
    const question = root.querySelector<HTMLInputElement>('#analytics-question')!
    const queryStatus = root.querySelector<HTMLSpanElement>('#query-status')!
    const submit = queryForm.querySelector<HTMLButtonElement>('button')!
    let queryController: AbortController | null = null
    queryForm.addEventListener('submit', event => {
        event.preventDefault()
        if (!live.ready || !live.tableSet || !live.project) {
            queryStatus.textContent = 'Load a project before asking a question.'
            return
        }
        queryController?.abort()
        const controller = new AbortController()
        queryController = controller
        const project = live.project
        const tableSet = live.tableSet
        submit.disabled = true
        queryStatus.textContent = 'Defining your query…'
        void (async () => {
            try {
                const schemas: Record<string, unknown> = {}
                for (const [name, table] of Object.entries(tableSet)) schemas[name] = await table.schema()
                const response = await fetch(`/api/agents/${encodeURIComponent(project)}/analytics/query`, {
                    method: 'POST', signal: controller.signal,
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ question: question.value.trim(), schemas }),
                })
                if (!response.ok) {
                    const body = await response.json().catch(() => null)
                    throw new Error(body?.detail ?? `Query request failed (HTTP ${response.status})`)
                }
                const plan = await response.json()
                if (controller.signal.aborted || live.tableSet !== tableSet) return
                if (!(plan.table in schemas) || typeof plan.title !== 'string' || !plan.config || typeof plan.config !== 'object') {
                    throw new Error('The agent returned an invalid panel')
                }
                addCustomPanel(plan.table as TableName, plan)
                queryStatus.textContent = `${plan.explanation} Save your layout to keep this panel.`
            } catch (cause) {
                if (!controller.signal.aborted && live.tableSet === tableSet) queryStatus.textContent = cause instanceof Error ? cause.message : String(cause)
            } finally {
                if (!controller.signal.aborted) submit.disabled = false
            }
        })()
    })
    grid = root.querySelector<HTMLDivElement>('#grid')!
    // No dashboard to add to, save or forget until the first load says otherwise.
    disableLayoutActions()
    main().catch((cause: unknown) => {
        setStatus(`could not start — ${cause instanceof Error ? cause.message : String(cause)}`, true)
    })
    return () => {
        mountGeneration += 1
        queryController?.abort()
        window.removeEventListener('beforeunload', beforeUnload)
        loads.begin()
        // Every other listener sits on a node React is about to discard; these are on `document`
        // and would outlive the page, acting on a toolbar that no longer exists.
        detachDocument?.()
        detachDocument = null
        detachAddress?.()
        detachAddress = null
        onInsights?.(null)
        clear()
    }
}
