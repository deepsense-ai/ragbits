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
 * How it finds data: the launcher surfaces each running project's live `/api/config` under
 * `/ragbits/api/agents/{name}`. A project with `rb2-analytics` installed announces
 * `features.analytics.panel`, naming the route to read. So the dashboard discovers what it can chart
 * rather than being configured with it — install the extension in a project and the project appears
 * here.
 *
 * **Why the `@finos` packages and not `@perspective-dev`.** Perspective moved scope: `@finos/*` is
 * frozen at 3.8.0 and marked deprecated, development continues as `@perspective-dev/*` at 5.x under the
 * same maintainers. This app was built on 5.1.0 first, and on that line the **chart plugins do not
 * render** — the datagrid works, but a chart's WebGL canvases stay at their default 300×150 and never
 * resize (a window resize, a container resize and `viewer.resize()` all fail to move them; `resize()`
 * itself never resolves). 3.8.0 renders the same charts through SVG and works. So this pins the last
 * release that draws a chart, and the upgrade is blocked on that regression rather than on us.
 *
 * **Why a grid of viewers and not `perspective-workspace`.** The workspace element — a dock of linked
 * panels with a global-filter sidebar — was tried first, at its only published version (4.5.2) against
 * a 5.1.0 engine. The layout built and tables bound, but panels never painted and both `flush()` and
 * `resize()` never resolved. Independent `<perspective-viewer>` elements are what this composes
 * instead, with GridStack owning only their placement and size. It costs the workspace's master
 * filter panel; it keeps movable, resizable panels and everything the viewers are for, since each
 * carries its own group-by, split-by, filters, sort, aggregates and plugin list.
 */
import '@finos/perspective-viewer-datagrid'
import '@finos/perspective-viewer-d3fc'
import type * as psp from '@finos/perspective'
import { GridStack } from 'gridstack'
import type { GridItemHTMLElement, GridStackWidget } from 'gridstack'

import '@finos/perspective-viewer/dist/css/themes.css'
import 'gridstack/dist/gridstack.min.css'
import './analytics.css'
import { analyticsApi } from '../businessAnalytics/api/analytics'
import { TABLE_NAMES as BUSINESS_TABLES, type AnalyticsPayload as BusinessPayload } from '../businessAnalytics/dashboardState'
import { DEFAULT_PANELS as businessPanels } from '../businessAnalytics/panels'
import { analyticsPath } from '../launcherAnalytics'
import {
    assertCurrentAnalyticsPayload,
    availableLayoutSources,
    describeBusiness,
    describeProvenance,
    effectiveLayoutSource,
    LoadCoordinator,
    layoutBadge,
    layoutForSource,
    parseLayoutSource,
    parseLayoutValue,
    parseSavedLayout,
    resettable,
    type HeldLayouts,
    type LayoutBadge,
    type LayoutProvenance,
    type LayoutSource,
    type ParsedSavedLayout,
    type SavedDashboardLayout,
    type SavedPanelLayout,
    type SavedTableName,
    type StoredLayouts,
    type LoadAttempt,
} from './dashboardState'
import { type ConversationTarget, openableConversation } from '../conversation/conversationState'


/** What the page hands the dashboard: where a clicked conversation should open, and which project the console is about. */
export interface AnalyticsOptions {
    openConversation?: (target: ConversationTarget) => void
    /** Read at load time, so the console's current project wins over the first source listed. */
    preferredProject?: () => string | undefined
}

/** Set by `mountAnalytics`; `null` when the host wired no reader, which keeps every row inert. */
let openConversation: ((target: ConversationTarget) => void) | null = null
let preferredProject: (() => string | undefined) | null = null

/** Only what this file calls on a viewer element. */
interface ViewerElement extends HTMLElement {
    load(table: psp.Table | Promise<psp.Table>): Promise<void>
    restore(config: Record<string, unknown>): Promise<void>
    /** The inverse of `restore` — the viewer's whole config, which is what a saved layout stores. */
    save(): Promise<unknown>
    delete(): Promise<void>
}

interface FactsPayload {
    /** `source` is `"aggregate"` only when the launcher answered from its own copy; a relayed
     *  answer omits it, and the launcher then holds no transcript to open. */
    scope: { all_tenants: true; agents: string[]; limit: number; source?: string }
    stats: {
        total_conversations: number | null
        scanned_conversations: number
        returned_conversations: number
        returned_rows: number
        annotated_conversations: number
        annotation_facts: number
        returned_annotation_facts: number
        inexact_time_facts: number
        truncated: boolean
        summary_complete: boolean
        stop_reason: string | null
    }
    dimensions: string[]
    label_columns: string[]
    totals: {
        conversations: number
        turns: number
        messages: number
        total_tokens: number
        cost_usd: number | null
    }
    conversations: Record<string, unknown>[]
    turns: Record<string, unknown>[]
    annotations: Record<string, unknown>[]
    subagents: Record<string, unknown>[]
    business_turns: Record<string, unknown>[]
    business_llm_calls: Record<string, unknown>[]
    business_tools: Record<string, unknown>[]
    business_annotations: Record<string, unknown>[]
    business?: BusinessPayload
    businessError?: string
}

/** A project the launcher knows about that announced an analytics panel. */
interface Source {
    /** The launcher's registry name for the project — the only thing needed to address it. */
    name: string
}

type TableName = SavedTableName

/** One panel of the dashboard. */
interface Panel {
    id: string
    title: string
    /** Which fact table it reads — the grain decides which questions are answerable. */
    table: TableName
    config: Record<string, unknown>
    x?: number
    y?: number
    w?: number
    h?: number
}

/** Columns holding an RFC 3339 timestamp, which must reach Perspective as a real datetime. */
const TIME_COLUMNS = ['created_at', 'last_activity_at', 'at', 'conv_created_at']

type PerspectiveType = 'string' | 'integer' | 'float' | 'datetime'

const EMPTY_SCHEMAS: Record<TableName, Record<string, PerspectiveType>> = {
    business_turns: { at: 'datetime' },
    business_llm_calls: { at: 'datetime' },
    business_tools: { at: 'datetime' },
    business_annotations: { at: 'datetime' },
    conversations: {
        tenant_id: 'string',
        conversation_id: 'string',
        agent: 'string',
        user_id: 'string',
        status: 'string',
        provider: 'string',
        model: 'string',
        created_at: 'datetime',
        last_activity_at: 'datetime',
        duration_seconds: 'integer',
        turns: 'integer',
        failed_turns: 'integer',
        unharvested_turns: 'integer',
        user_messages: 'integer',
        assistant_messages: 'integer',
        messages: 'integer',
        tool_calls: 'integer',
        input_tokens: 'integer',
        output_tokens: 'integer',
        cached_tokens: 'integer',
        total_tokens: 'integer',
        llm_calls: 'integer',
        billed_input_tokens: 'integer',
        billed_output_tokens: 'integer',
        billed_cached_tokens: 'integer',
        billed_cache_write_tokens: 'integer',
        priced_calls: 'integer',
        unpriced_calls: 'integer',
        cost_usd: 'float',
        latency_ms_total: 'integer',
        latency_samples: 'integer',
        max_latency_ms: 'integer',
        providers: 'integer',
        models: 'integer',
        dimensions: 'integer',
        labels: 'integer',
        dropped_labels: 'integer',
        annotated: 'integer',
    },
    turns: {
        tenant_id: 'string',
        conversation_id: 'string',
        turn_index: 'integer',
        agent: 'string',
        provider: 'string',
        model: 'string',
        status: 'string',
        created_at: 'datetime',
        duration_ms: 'integer',
        source_rows: 'integer',
        failed: 'integer',
        unharvested: 'integer',
        user_messages: 'integer',
        assistant_messages: 'integer',
        messages: 'integer',
        tool_calls: 'integer',
        input_tokens: 'integer',
        output_tokens: 'integer',
        cached_tokens: 'integer',
        total_tokens: 'integer',
        billed_calls: 'integer',
        billed_input_tokens: 'integer',
        billed_output_tokens: 'integer',
        billed_cached_tokens: 'integer',
        billed_cache_write_tokens: 'integer',
        priced_calls: 'integer',
        unpriced_calls: 'integer',
        cost_usd: 'float',
        latency_ms_total: 'integer',
        latency_samples: 'integer',
    },
    annotations: {
        tenant_id: 'string',
        conversation_id: 'string',
        dimension: 'string',
        label: 'string',
        role: 'string',
        version: 'string',
        turn_index: 'integer',
        at: 'datetime',
        time_exact: 'integer',
        agent: 'string',
        user_id: 'string',
        conv_created_at: 'datetime',
        conv_turns: 'integer',
        dim_label_count: 'integer',
        dim_seen_count: 'integer',
        is_current: 'integer',
    },
    subagents: {
        tenant_id: 'string',
        conversation_id: 'string',
        turn_index: 'integer',
        agent: 'string',
        subagent: 'string',
        at: 'datetime',
    },
}

// Bound at mount time: the page's markup belongs to `AnalyticsPage.tsx`, and only one analytics
// page exists at a time, so module-level bindings assigned by `mountAnalytics` are enough.
let toolbar: {
    project: HTMLSelectElement
    /** Which layout to show; a value, so a `<select>` like the project picker. */
    layoutSource: HTMLSelectElement
    reload: HTMLButtonElement
    /** Puts the baseline layout back; enabled only while `live.dirty`. */
    discard: HTMLButtonElement
    /** Whatever can add a panel, each carrying its fact table in `data-panel-table`. */
    addPanel: HTMLButtonElement[]
    /** The `<details>` dropdowns — the layout menu today, queried as a set so a second one would
        inherit the same open/close behaviour. */
    menus: HTMLDetailsElement[]
    savePersonal: HTMLButtonElement
    saveMain: HTMLButtonElement
    resetPersonal: HTMLButtonElement
    resetMain: HTMLButtonElement
    layoutStatus: HTMLSpanElement
    status: HTMLSpanElement
}
let grid: HTMLDivElement
/** Detaches this module's `document` listeners — see the note in the teardown. */
let detachDocument: (() => void) | null = null

function setStatus(text: string, warn = false): void {
    toolbar.status.textContent = text
    toolbar.status.classList.toggle('warn', warn)
}

/** Which layout the panels on screen came from — a standing fact, unlike the per-load summary. */
function setLayoutStatus(text: string): void {
    toolbar.layoutStatus.textContent = text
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
    for (const button of toolbar.addPanel) button.disabled = true
    toolbar.savePersonal.disabled = true
    toolbar.saveMain.disabled = true
    toolbar.resetPersonal.disabled = true
    toolbar.resetMain.disabled = true
    toolbar.discard.disabled = true
    toolbar.layoutSource.disabled = true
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
    for (const button of toolbar.addPanel) button.disabled = !ready || (button.dataset.panelTable?.startsWith('business_') === true && !live.payload?.business)
    toolbar.savePersonal.disabled = !ready
    toolbar.saveMain.disabled = !ready
    const browserCopy = project !== null ? savedLayout(project) : null
    const forgettable = resettable(live.held, browserCopy !== null)
    toolbar.resetPersonal.disabled = !ready || !forgettable.personal
    toolbar.resetMain.disabled = !ready || !forgettable.main
    // Discarding puts the baseline back, so it has nothing to do until the grid has moved off it.
    toolbar.discard.disabled = !ready || !live.dirty
    toolbar.layoutSource.disabled = !ready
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
const layoutsUrl = (project: string) => `/ragbits/api/analytics/layouts/${encodeURIComponent(project)}`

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
 * Which projects can answer.
 *
 * The launcher's list carries no `features` — only its per-entry details route does — so this costs one
 * request per running project. Fine on a page an operator opens deliberately; it would not be fine on a
 * poll loop.
 */
async function discover(): Promise<Source[]> {
    const response = await fetch('/ragbits/api/agents')
    if (!response.ok) {
        throw new Error(`the launcher did not list its agents (HTTP ${response.status})`)
    }
    // The launcher wraps its list: `{ agents: [...] }`, not a bare array.
    const { agents } = (await response.json()) as { agents: { name: string; state: string }[] }
    const sources: Source[] = []
    for (const project of agents) {
        // A stopped project cannot answer, and asking only logs a failed proxy attempt.
        if (project.state !== 'healthy') continue
        try {
            const detail = await fetch(`/ragbits/api/agents/${encodeURIComponent(project.name)}`)
            if (!detail.ok) continue
            const body = (await detail.json()) as {
                live?: { features?: { analytics?: { panel?: { endpoint?: string } } } }
            }
            // The announcement is only evidence that the plugin is installed — the launcher's route is
            // where the data is read from, so the announced path is never dialled and never trusted.
            if (typeof body.live?.features?.analytics?.panel?.endpoint === 'string') {
                sources.push({ name: project.name })
            }
        } catch {
            // Unreachable mid-list: skip it rather than failing the whole page.
        }
    }
    return sources
}

/**
 * Timestamps arrive as RFC 3339 strings. Perspective infers a column's type from its values, and a
 * string stays a string — which silently costs every time axis, every date bucket and every range
 * filter. Handing it real `Date` objects is what makes those columns datetimes.
 */
function withRealDates(rows: Record<string, unknown>[]): Record<string, unknown>[] {
    return rows.map((row) => {
        const copy: Record<string, unknown> = { ...row }
        for (const column of TIME_COLUMNS) {
            const value = copy[column]
            if (typeof value === 'string') copy[column] = new Date(value)
        }
        return copy
    })
}

function tableInput(payload: FactsPayload, name: TableName): Parameters<psp.Client['table']>[0] {
    const rows = payload[name]
    if (rows.length > 0 && !name.startsWith('business_')) return withRealDates(rows)

    const schema = { ...(name.startsWith('business_') ? payload.business?.schemas[name.slice(9) as typeof BUSINESS_TABLES[number]] : undefined) ?? EMPTY_SCHEMAS[name] }
    if (name === 'conversations') {
        for (const column of payload.label_columns) schema[column] = 'string'
    }
    // Perspective documents schema objects as valid input, but its 3.8 declaration only describes
    // row/column data. Keep the cast at that missing overload boundary.
    return schema as unknown as Parameters<psp.Client['table']>[0]
}

/**
 * The panels.
 *
 * Built from the payload rather than written out, because the annotation dimensions are whatever the
 * agent's developer declared — `ann_topic` here, something else in another project. A hardcoded column
 * name would produce an empty chart on any project but ours.
 *
 * `settings: true` on the first panel is deliberate: the point of a pivot UI is the config sidebar, and
 * a panel that opens with it collapsed looks like a static table. The rest open clean, one click from
 * the same thing.
 */
function panels(payload: FactsPayload): Panel[] {
    const [first, second] = payload.label_columns
    const dimension = first ?? 'agent'
    const cross = second ?? 'agent'
    const label = (column: string) => column.replace(/^ann_/, '')

    return [
        {
            id: 'conversation-pivot',
            title: 'conversations — drag a column into Group By, or filter under Where',
            table: 'conversations',
            w: 12,
            config: {
                group_by: [dimension],
                columns: [
                    'conversation_id',
                    'cost_usd',
                    'total_tokens',
                    'turns',
                    'tool_calls',
                    'latency_ms_total',
                    'latency_samples',
                ],
                // This table already has exactly one row per (tenant, conversation). Counting rows
                // preserves that composite identity; a distinct id would merge equal ids from two
                // tenants.
                aggregates: { conversation_id: 'count' },
                plugin: 'Datagrid',
                settings: true,
            },
        },
        {
            id: 'spend-by-label',
            title: `spend by ${label(dimension)}`,
            table: 'conversations',
            config: { group_by: [dimension], columns: ['cost_usd'], plugin: 'Y Bar' },
        },
        {
            id: 'spend-per-day',
            title: 'spend per day',
            table: 'conversations',
            config: {
                // A raw timestamp groups to one row per conversation; the bucket is what makes this a
                // time series.
                expressions: { day: `bucket("created_at", 'D')` },
                group_by: ['day'],
                columns: ['cost_usd'],
                plugin: 'Y Line',
            },
        },
        {
            id: 'tokens-label-cross',
            // A crosstab, as a grid. `Heatmap` is the obvious plugin for this and is deliberately not
            // used: its `restore()` never resolves, which used to hang every panel after it. Switching
            // plugin from the config sidebar works, so the chart is one click away for anyone who
            // wants to find out whether that reproduces for them.
            title: `tokens: ${label(dimension)} × ${label(cross)}`,
            table: 'conversations',
            config: {
                group_by: [dimension],
                split_by: [cross],
                columns: ['total_tokens'],
                plugin: 'Datagrid',
            },
        },
        {
            id: 'turn-duration-by-agent',
            title: 'turn duration by agent',
            table: 'turns',
            config: {
                group_by: ['agent'],
                columns: ['duration_ms'],
                aggregates: { duration_ms: 'avg' },
                plugin: 'Y Bar',
            },
        },
        {
            id: 'tokens-by-agent',
            title: 'reported and billed tokens by agent',
            table: 'turns',
            config: {
                group_by: ['agent'],
                columns: ['input_tokens', 'output_tokens', 'billed_input_tokens', 'billed_output_tokens'],
                plugin: 'Datagrid',
            },
        },
        {
            id: 'labels-current-vs-ever',
            title: 'labels — carried now vs ever',
            table: 'annotations',
            config: {
                group_by: ['dimension', 'label'],
                split_by: ['role'],
                columns: ['conversation_id'],
                // Within one dimension/label/role bucket there is at most one annotation row per
                // conversation, so row count is the cross-tenant conversation count.
                aggregates: { conversation_id: 'count' },
                plugin: 'Datagrid',
            },
        },
        {
            id: 'subagent-activity',
            title: 'sub-agent activity',
            table: 'subagents',
            config: {
                group_by: ['agent', 'subagent'],
                columns: ['turn_index'],
                // Sub-agent facts are already unique per (tenant, conversation, turn, sub-agent).
                aggregates: { turn_index: 'count' },
                plugin: 'Datagrid',
            },
        },
        {
            id: 'busiest-conversations',
            title: 'busiest conversations',
            table: 'conversations',
            config: {
                columns: ['tenant_id', 'conversation_id', 'agent', 'turns', 'total_tokens', 'cost_usd', 'created_at'],
                sort: [['total_tokens', 'desc']],
                plugin: 'Datagrid',
            },
        },
    ]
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

/**
 * Which columns a panel offers, in the order that makes them findable: the annotation label columns
 * first — they are what someone came here to slice by — then everything else alphabetically.
 */
function columnsOf(rows: Record<string, unknown>[], labelColumns: string[]): string[] {
    const all = [...new Set(rows.flatMap((row) => Object.keys(row)))]
    const labels = labelColumns.filter((column) => all.includes(column))
    const rest = all.filter((column) => !labels.includes(column)).sort()
    return [...labels, ...rest]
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
    payload: FactsPayload | null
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
} = {
    tables: [],
    tableSet: null,
    viewers: [],
    panels: [],
    payload: null,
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
    live.payload = null
    live.grid = null
    live.defaults = []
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
    markDirty()
    void panel.viewer.delete().catch(() => undefined)
    live.grid?.removeWidget(panel.item)
    live.viewers = live.viewers.filter((viewer) => viewer !== panel.viewer)
    live.panels = live.panels.filter((candidate) => candidate !== panel)
}

function createLivePanel(
    panel: Panel,
    payload: FactsPayload,
    config: Record<string, unknown>,
    fallbackConfig: Record<string, unknown>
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
    remove.textContent = 'remove'
    remove.setAttribute('aria-label', `remove ${panel.title}`)
    heading.append(title, rename, remove)
    card.append(heading)
    // `addWidget()` initialises drag before this dynamic heading exists. Re-scan now; otherwise
    // GridStack falls back to the whole card and steals Perspective's column drags.
    live.grid!.refreshDragHandles(item)

    const viewer = document.createElement('perspective-viewer') as ViewerElement
    // A row that names one conversation is a way into it. A listener rather than a custom cell
    // renderer: the datagrid already reports what was clicked, and #274 may take this viewer away.
    viewer.addEventListener('perspective-config-update', () => {
        if (viewer.dataset.hydrated) markDirty()
    })
    viewer.addEventListener('perspective-click', (event) => {
        const row = (event as CustomEvent<{ row?: Record<string, unknown> }>).detail?.row
        const target =
            row && live.project && !panel.table.startsWith('business_')
                ? openableConversation(live.project, row, live.payload?.scope.source)
                : null
        if (target) openConversation?.(target)
    })
    const columns = columnsOf(payload[panel.table], payload.label_columns)
    if (!columns.length) columns.push(...Object.keys(EMPTY_SCHEMAS[panel.table]))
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
        await panel.viewer.load(tables[panel.table])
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
    if (live.payload === null || live.tableSet === null || live.grid === null) return
    const number = live.panels.filter((panel) => panel.table === table && panel.id.startsWith('custom-')).length + 1
    const config = generated?.config ?? { plugin: 'Datagrid', settings: true }
    const panel = createLivePanel(
        {
            id: `custom-${crypto.randomUUID()}`,
            title: generated?.title ?? `${table} panel ${number}`,
            table,
            config,
            x: 0,
            y: 0,
        },
        live.payload,
        config,
        config
    )
    markDirty()
    live.panels = [panel, ...live.panels.filter((candidate) => candidate !== panel)]
    panel.item.scrollIntoView({ behavior: 'smooth', block: 'start' })
    void hydrateLivePanel(panel, live.tableSet)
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
    const response = await fetch(analyticsPath(source.name, 'facts'), { signal: attempt.signal })
    if (!response.ok) {
        throw new Error((await response.text()).trim() || `HTTP ${response.status}`)
    }
    const body: unknown = await response.json()
    assertCurrentAnalyticsPayload(body)
    const payload = body as FactsPayload
    for (const table of BUSINESS_TABLES) payload[`business_${table}`] = []
    try {
        payload.business = await analyticsApi(source.name).fetchFacts(attempt.signal)
        for (const table of BUSINESS_TABLES) payload[`business_${table}`] = payload.business[table]
    } catch (cause) {
        payload.businessError = cause instanceof Error ? cause.message : String(cause)
    }
    if (!loads.isCurrent(attempt)) return

    // Replace rather than update: each response is a fresh snapshot of a full scan, not a delta, so
    // keeping the old rows would double every count.
    const tables = {} as TableSet
    try {
        for (const name of Object.keys(EMPTY_SCHEMAS) as TableName[]) {
            tables[name] = await worker.table(tableInput(payload, name))
            if (name.startsWith('business_') && payload[name].length) await tables[name].update(withRealDates(payload[name]))
            if (!loads.isCurrent(attempt)) {
                for (const table of Object.values(tables)) void table.delete().catch(() => undefined)
                return
            }
        }
    } catch (cause) {
        for (const table of Object.values(tables)) void table.delete().catch(() => undefined)
        throw cause
    }

    clear()
    live.tables = Object.values(tables)
    live.tableSet = tables
    live.payload = payload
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
    live.defaults = panels(payload)
    if (payload.business) live.defaults.push(...businessPanels(payload.business).map(panel => ({
        ...panel, id: `business-${panel.id}`, table: `business_${panel.table}` as TableName,
    })))

    await buildPanels(live.baseline, attempt)
    if (!loads.isCurrent(attempt)) return
    const { stats, totals } = payload
    const summary =
        `${stats.returned_conversations} conversations · ${stats.returned_rows} rows · ` +
        `${totals.turns} turns · ${totals.messages} messages · ` +
        `${totals.total_tokens.toLocaleString()} tokens · ` +
        `${stats.annotated_conversations} annotated · ` +
        `${stats.annotation_facts} labels` +
        (stats.inexact_time_facts > 0 ? ` · ${stats.inexact_time_facts} undated` : '') +
        (payload.business ? ` · historical/channel: ${describeBusiness(payload.business)}` : ' · historical/channel data unavailable')
    // A capped scan that stays quiet reads as the whole population.
    setStatus(
        stats.truncated
            ? `${summary} — TRUNCATED: ${stats.stop_reason ?? `row limit ${payload.scope.limit}`}`
            : summary,
        stats.truncated || !!payload.business?.stats.truncated
    )
    // Which layout is on screen is its own standing fact, not a clause on the scan summary: it
    // answers "why do my panels differ from the shipped ones", and it must survive the next load
    // rewriting the summary. `layoutBadge` is what decides between the four sources and the two
    // ways there can be no usable layout at all.
    setLayoutStatus(BADGE_LABELS[layoutBadge(live.source, live.layouts, live.held, storeReadable)])
    live.ready = true
    syncLayoutControls(source.name)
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
    const payload = live.payload
    const tables = live.tableSet
    if (payload === null || tables === null || live.grid === null) return
    const defaultsById = new Map(live.defaults.map((panel) => [panel.id, panel]))
    const selectedPanels: Panel[] =
        saved?.version === 2
            ? saved.panels.map((panel) => ({ ...panel }))
            : live.defaults.map((panel) => ({ ...panel }))

    // Cards first, so the grid's final layout exists before any viewer measures itself.
    live.grid.batchUpdate()
    const pending = selectedPanels.map((panel) => {
        const fallback = defaultsById.get(panel.id)?.config ?? { plugin: 'Datagrid', settings: true }
        const config = saved?.version === 1 ? (saved.configs[panel.title] ?? panel.config) : panel.config
        return createLivePanel(panel, payload, config, fallback)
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

    const sources = await discover()
    if (generation !== mountGeneration) return
    if (sources.length === 0) {
        setStatus('no running project offers analytics — start one, or install rb2-analytics in it', true)
        return
    }

    toolbar.project.replaceChildren(
        ...sources.map((source) => {
            const option = document.createElement('option')
            option.value = source.name
            option.textContent = source.name
            return option
        })
    )
    // The console is one project's console: start on it, and with a single source there is
    // nothing to pick — the field would only restate the sidebar.
    const wanted = preferredProject?.()
    if (wanted && sources.some((source) => source.name === wanted)) toolbar.project.value = wanted
    toolbar.project.closest<HTMLElement>('.analytics-field')?.toggleAttribute('hidden', sources.length === 1)
    const selected = () => sources.find((source) => source.name === toolbar.project.value) ?? sources[0]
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
    for (const button of toolbar.addPanel) {
        button.addEventListener('click', () => {
            closeMenu(button)
            addCustomPanel(button.dataset.panelTable as TableName)
        })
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
        return { version: 2, panels: savedPanels }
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
                setLayoutStatus(BADGE_LABELS[live.source])
            } else setLayoutStatus('unsaved changes')
            syncLayoutControls(project)
        })()
    }

    /** Put the baseline back — the layout last loaded or saved for the selected source — from memory. */
    const discard = () => {
        void (async () => {
            if (!live.ready || !live.dirty) return
            if (await applyLayout(live.baseline)) {
                setLayoutStatus(BADGE_LABELS[layoutBadge(live.source, live.layouts, live.held, live.storeReadable)])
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
                setLayoutStatus(BADGE_LABELS[layoutBadge(next, live.layouts, live.held, live.storeReadable)])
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
    mountGeneration += 1
    toolbar = {
        project: root.querySelector<HTMLSelectElement>('#project')!,
        layoutSource: root.querySelector<HTMLSelectElement>('#layout-source')!,
        reload: root.querySelector<HTMLButtonElement>('#reload')!,
        discard: root.querySelector<HTMLButtonElement>('#discard')!,
        addPanel: Array.from(root.querySelectorAll<HTMLButtonElement>('[data-panel-table]')),
        menus: Array.from(root.querySelectorAll<HTMLDetailsElement>('.analytics-menu')),
        savePersonal: root.querySelector<HTMLButtonElement>('#save-personal')!,
        saveMain: root.querySelector<HTMLButtonElement>('#save-main')!,
        resetPersonal: root.querySelector<HTMLButtonElement>('#reset-personal')!,
        resetMain: root.querySelector<HTMLButtonElement>('#reset-main')!,
        layoutStatus: root.querySelector<HTMLSpanElement>('#layout-status')!,
        status: root.querySelector<HTMLSpanElement>('#status')!,
    }
    root.querySelector<HTMLButtonElement>('#import-business')!.addEventListener('click', () => {
        const project = live.project
        const tableSet = live.tableSet
        if (!project || !live.ready || !live.payload?.business) return
        void analyticsApi(project).fetchLayouts().then(layouts => {
            if (live.tableSet !== tableSet) return
            const layout = layouts.personal ?? layouts.main
            if (!layout) { setStatus('No saved business layout exists for this project.'); return }
            for (const panel of [...layout.panels].reverse()) {
                if (!BUSINESS_TABLES.includes(panel.table as typeof BUSINESS_TABLES[number])) continue
                addCustomPanel(`business_${panel.table}` as TableName, panel)
            }
            setLayoutStatus('unsaved imported panels')
            setStatus('Imported your business panels. Save as mine to keep them in this layout.')
        }).catch(cause => setStatus(`Could not import layout: ${cause instanceof Error ? cause.message : String(cause)}`, true))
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
                for (const [name, table] of Object.entries(tableSet)) {
                    if (name.startsWith('business_') && !live.payload?.business) continue
                    schemas[name] = await table.schema()
                }
                const response = await fetch(`/ragbits/api/agents/${encodeURIComponent(project)}/analytics/query`, {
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
        clear()
    }
}
