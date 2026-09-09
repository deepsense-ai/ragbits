import { ensureEngine } from '../analytics/engine'
/**
 * The analytics dashboard: a GridStack of independent `<perspective-viewer>` panels.
 *
 * Imperative on purpose. GridStack owns every node below `#grid` and mutates it as
 * panels are dragged and resized, and `<perspective-viewer>` is a custom element
 * holding its own WASM-backed state — so React renders the shell once and never
 * re-renders, and all state lives in this module.
 *
 * Several things here look odd and are load-bearing. They are commented where they
 * appear; the short list, because each one presents as "the data is broken":
 *
 * - The engine boots exactly once per page load, not once per mount.
 * - `restore()` and `delete()` are started and never awaited.
 * - Timestamps must be `Date` objects before they reach a table.
 * - Every panel needs a real height or its viewer renders nothing at all.
 * - GridStack must be told about the drag handle after the handle exists.
 */

import '@finos/perspective-viewer-datagrid'
import '@finos/perspective-viewer-d3fc'
import type * as psp from '@finos/perspective'
import type { HTMLPerspectiveViewerElement } from '@finos/perspective-viewer'
import { GridStack } from 'gridstack'
import type { GridItemHTMLElement, GridStackWidget } from 'gridstack'

// Order matters: the bundled themes first, GridStack's own rules next, and this
// page's stylesheet last so its overrides win.
import '@finos/perspective-viewer/dist/css/themes.css'
import 'gridstack/dist/gridstack.min.css'
import './analytics.css'

import { analyticsApi } from './api/analytics'
import {
  DEFAULT_PANELS,
  createPanelSpec,
  restorePanels,
  type PanelSpec,
} from './panels'
import {
  LoadCoordinator,
  TABLE_NAMES,
  createLayout,
  dateColumns,
  effectiveLayoutSource,
  layoutForSource,
  parseLayoutSource,
  type AnalyticsPayload,
  type DashboardLayouts,
  type LayoutSource,
  type LoadAttempt,
  type SavedDashboardLayout,
  type SavedPanelLayout,
  type TableName,
} from './dashboardState'

/**
 * Which layout this browser was last showing.
 *
 * A preference, not a layout: the documents themselves live in the database, and
 * this only remembers which of them to open so a reload does not silently move you
 * back onto someone else's shared layout.
 */
const SOURCE_KEY = 'hostapp.analytics.layoutSource'

const sourcePreference = {
  read(project: string): LayoutSource | null {
    try {
      return parseLayoutSource(
        window.localStorage.getItem(`${SOURCE_KEY}.${project}`),
      )
    } catch {
      return null
    }
  },
  write(project: string, source: LayoutSource): void {
    try {
      window.localStorage.setItem(`${SOURCE_KEY}.${project}`, source)
    } catch {
      /* nothing to do — the choice simply does not survive this reload */
    }
  },
}

const SOURCE_LABELS: Record<LayoutSource, string> = {
  personal: 'My layout',
  main: 'Main layout',
  default: 'Default panels',
}

const GRID_COLUMNS = 12
const CELL_HEIGHT = 72
/**
 * How long to wait before re-deciding whether the dashboard is dirty.
 *
 * Dragging a panel or re-pivoting a viewer emits a burst of events, and each check
 * costs one `viewer.save()` per panel — so the burst collapses into one comparison.
 */
const DIRTY_DEBOUNCE_MS = 250
/**
 * How long after a load a config change is still treated as the dashboard settling.
 *
 * `restore()` is fire-and-forget here and on a chart panel does not always settle
 * before the load reports done, so a config update landing just afterwards is the
 * page assembling itself rather than an edit. Within this window it re-baselines
 * instead of claiming unsaved changes; nobody can drag a panel before it has drawn.
 */
const SETTLE_MS = 1500

/**
 * The Perspective engine, booted at most once.
 *
 * `init_server` and `init_client` throw if called twice, and this page can be
 * opened, navigated away from, and opened again without a reload — so the boot is a
 * module-level promise the mounts share rather than per-mount setup.
 */

interface LivePanel {
  id: string
  title: string
  table: TableName
  config: Record<string, unknown>
  fallbackConfig: Record<string, unknown>
  item: GridItemHTMLElement
  viewer: HTMLPerspectiveViewerElement
}

interface Live {
  grid: GridStack | null
  panels: LivePanel[]
  tables: Partial<Record<TableName, psp.Table>>
  layouts: DashboardLayouts
  payload: AnalyticsPayload | null
  attempt: LoadAttempt | null
  ready: boolean
  /**
   * The layout the dashboard was last loaded or saved with, and its serialization.
   *
   * Dirtiness is decided by capturing the current layout and comparing it with this
   * string rather than by trusting an event to mean "the user changed something".
   * Panels emit config updates while they restore, so the event on its own would
   * report a freshly-loaded dashboard as unsaved; a comparison against what the
   * restore actually produced cannot.
   */
  baseline: SavedDashboardLayout | null
  baselineJson: string | null
  dirty: boolean
  /** Timestamp until which a difference from the baseline is assumed to be settling. */
  settleUntil: number
  source: LayoutSource
}

export interface DashboardHandles {
  project: string
  canWrite: boolean
  root: HTMLElement
  grid: HTMLElement
  status: HTMLElement
  layoutStatus: HTMLElement
  layoutMessage: HTMLElement
  source: HTMLSelectElement
  reload: HTMLButtonElement
  save: HTMLButtonElement
  discard: HTMLButtonElement
  saveMain: HTMLButtonElement
  resetPersonal: HTMLButtonElement
  resetMain: HTMLButtonElement
  theme: 'light' | 'dark'
}

/**
 * Mount the dashboard into an already-rendered shell.
 *
 * @returns a teardown function; call it from the React effect's cleanup.
 */
export function mountAnalytics(handles: DashboardHandles): () => void {
  const {
    fetchFacts,
    fetchLayouts,
    savePersonalLayout,
    saveMainLayout,
    deletePersonalLayout,
    deleteMainLayout,
  } = analyticsApi(handles.project)
  const live: Live = {
    grid: null,
    panels: [],
    tables: {},
    layouts: { personal: null, main: null },
    payload: null,
    attempt: null,
    ready: false,
    baseline: null,
    baselineJson: null,
    dirty: false,
    settleUntil: 0,
    source: 'default',
  }
  const coordinator = new LoadCoordinator()
  const addPanelButtons = Array.from(
    handles.root.querySelectorAll<HTMLButtonElement>('[data-panel-table]'),
  )
  const menus = Array.from(
    handles.root.querySelectorAll<HTMLDetailsElement>('.analytics-menu'),
  )
  // Bumped on mount *and* unmount, so an async boot belonging to a page the user has
  // already left goes quiet instead of writing into a torn-down grid.
  let mountGeneration = 0
  let dirtyTimer: number | undefined

  const viewerTheme = () => (handles.theme === 'dark' ? 'Pro Dark' : 'Pro')

  function setStatus(message: string, warn = false): void {
    handles.status.textContent = message
    handles.status.classList.toggle('warn', warn)
  }

  /**
   * Report the outcome of a layout action.
   *
   * Deliberately not the same element as `setStatus`: the data description is written
   * on every load, so a "layout saved" message sharing that line would be wiped by
   * the next reload — and would wipe the row counts in the meantime.
   */
  function setLayoutMessage(message: string, warn = false): void {
    handles.layoutMessage.textContent = message
    handles.layoutMessage.classList.toggle('warn', warn)
  }

  function setAddPanelDisabled(disabled: boolean): void {
    for (const button of addPanelButtons) button.disabled = disabled
  }

  /** The single writer of every layout control's label and enabled state. */
  function renderLayoutState(): void {
    handles.layoutStatus.textContent = live.dirty ? 'Unsaved changes' : ''
    handles.layoutStatus.hidden = !live.dirty
    handles.save.disabled = !live.ready || !live.dirty
    handles.discard.disabled = !live.ready || !live.dirty
    handles.resetPersonal.disabled = live.layouts.personal === null
    handles.resetMain.disabled = live.layouts.main === null

    handles.source.value = live.source
    for (const option of handles.source.options) {
      const source = parseLayoutSource(option.value)
      const missing =
        (source === 'personal' && !live.layouts.personal) ||
        (source === 'main' && !live.layouts.main)
      // Kept visible rather than removed: "Main layout (none saved)" answers the
      // question "where is the shared one?", where an absent option just raises it.
      option.disabled = missing
      option.textContent = missing
        ? `${SOURCE_LABELS[source!]} (none saved)`
        : SOURCE_LABELS[source!]
    }
  }

  /**
   * Ask before an action that cannot be undone.
   *
   * A native `<dialog>` rather than `window.confirm`: this module is imperative and
   * outside React, so HeroUI's modal is not available to it, and the shared layout is
   * too easy to overwrite for a plain browser prompt to be the last word on it.
   */
  function confirmAction(
    message: string,
    confirmLabel: string,
    destructive = true,
  ): Promise<boolean> {
    const dialog = document.createElement('dialog')
    dialog.className = 'analytics-dialog'
    const text = document.createElement('p')
    text.textContent = message
    const actions = document.createElement('div')
    actions.className = 'analytics-dialog-actions'
    const cancel = document.createElement('button')
    cancel.type = 'button'
    cancel.className = 'analytics-button'
    cancel.textContent = 'Cancel'
    const confirm = document.createElement('button')
    confirm.type = 'button'
    confirm.className = destructive
      ? 'analytics-button analytics-button-danger'
      : 'analytics-button analytics-button-primary'
    confirm.textContent = confirmLabel
    actions.append(cancel, confirm)
    dialog.append(text, actions)
    handles.root.append(dialog)

    return new Promise<boolean>((resolve) => {
      const close = (confirmed: boolean) => {
        dialog.close()
        dialog.remove()
        resolve(confirmed)
      }
      cancel.addEventListener('click', () => close(false))
      confirm.addEventListener('click', () => close(true))
      // Escape and the backdrop both mean no; `cancel` fires for either.
      dialog.addEventListener('cancel', (event) => {
        event.preventDefault()
        close(false)
      })
      dialog.showModal()
      cancel.focus()
    })
  }

  /** Describe the shared layout's provenance, for a dialog about overwriting it. */
  function mainProvenance(): string {
    const { mainUpdatedBy, mainUpdatedAt } = live.layouts
    if (!mainUpdatedBy) return ''
    const when = mainUpdatedAt ? new Date(mainUpdatedAt).toLocaleString() : null
    return when
      ? ` Last saved by ${mainUpdatedBy} on ${when}.`
      : ` Last saved by ${mainUpdatedBy}.`
  }

  /** Accept the current layout as the state everything is compared against. */
  function setBaseline(layout: SavedDashboardLayout): void {
    live.baseline = layout
    live.baselineJson = JSON.stringify(layout)
    live.dirty = false
    renderLayoutState()
  }

  async function refreshDirty(): Promise<void> {
    const generation = mountGeneration
    if (!live.ready || live.baselineJson === null) return
    const layout = await captureLayout()
    const captured = JSON.stringify(layout)
    if (generation !== mountGeneration || !live.ready) return
    const dirty = captured !== live.baselineJson
    if (dirty && Date.now() < live.settleUntil) {
      setBaseline(layout)
      return
    }
    if (dirty === live.dirty) return
    live.dirty = dirty
    renderLayoutState()
  }

  /** Note that something *may* have changed; the comparison decides whether it did. */
  // Automatic viewer normalization may settle the baseline; deliberate edits may not.
  function beginUserEdit(): void {
    live.settleUntil = 0
  }

  function scheduleDirtyCheck(): void {
    if (!live.ready) return
    window.clearTimeout(dirtyTimer)
    dirtyTimer = window.setTimeout(() => void refreshDirty(), DIRTY_DEBOUNCE_MS)
  }

  function closeMenu(control: HTMLElement): void {
    control.closest('details')?.removeAttribute('open')
  }

  function closeMenus(): void {
    for (const menu of menus) menu.removeAttribute('open')
  }

  function clearGrid(): void {
    for (const panel of live.panels) {
      // Not awaited, and that is the point — see `hydrate`.
      void panel.viewer.delete().catch(() => undefined)
    }
    live.panels = []
    live.grid?.removeAll()
  }

  /**
   * Swap a panel's heading for an input until the rename is committed or abandoned.
   *
   * GridStack owns the whole heading as its drag handle, so dragging inside the input
   * would move the panel instead of selecting text. Movement is switched off for this
   * widget while the input is live and restored afterwards.
   */
  function startRename(panel: LivePanel, title: HTMLElement): void {
    const input = document.createElement('input')
    input.type = 'text'
    input.className = 'panel-title-input'
    input.value = panel.title
    input.maxLength = 120
    input.setAttribute('aria-label', `Rename ${panel.title}`)
    live.grid?.movable(panel.item, false)
    title.replaceWith(input)
    input.focus()
    input.select()

    let settled = false
    const finish = (commit: boolean): void => {
      if (settled) return
      settled = true
      const next = input.value.trim()
      if (commit && next && next !== panel.title) {
        beginUserEdit()
        panel.title = next
        title.textContent = next
        scheduleDirtyCheck()
      }
      input.replaceWith(title)
      live.grid?.movable(panel.item, true)
      applyPanelLabels(panel, title.parentElement)
    }

    input.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') finish(true)
      if (event.key === 'Escape') finish(false)
    })
    input.addEventListener('blur', () => finish(true))
  }

  /** Keep the heading buttons' accessible names in step with the panel's title. */
  function applyPanelLabels(
    panel: LivePanel,
    heading: HTMLElement | null,
  ): void {
    heading
      ?.querySelector('.panel-remove')
      ?.setAttribute('aria-label', `Remove ${panel.title}`)
  }

  function buildPanelChrome(
    panel: LivePanel,
    item: GridItemHTMLElement,
  ): HTMLElement {
    const card = item.querySelector<HTMLElement>('.grid-stack-item-content')!
    card.classList.add('panel')

    const heading = document.createElement('div')
    heading.className = 'panel-heading'
    const title = document.createElement('h2')
    title.textContent = panel.title
    title.title = 'Double-click to rename'
    heading.append(title)

    const remove = document.createElement('button')
    remove.type = 'button'
    remove.className = 'panel-remove'
    remove.textContent = '×'
    remove.title = 'Remove panel'
    heading.append(remove)

    card.append(heading)
    applyPanelLabels(panel, heading)
    // `addWidget` wires up dragging before this heading exists, so GridStack falls
    // back to the whole card and swallows Perspective's own column drag-and-drop.
    // Re-scanning now is what keeps both gestures working.
    live.grid!.refreshDragHandles(item)

    title.addEventListener('dblclick', () => startRename(panel, title))

    remove.addEventListener('click', () => {
      beginUserEdit()
      const index = live.panels.findIndex(
        (candidate) => candidate.id === panel.id,
      )
      if (index < 0) return
      const [removed] = live.panels.splice(index, 1)
      void removed.viewer.delete().catch(() => undefined)
      live.grid?.removeWidget(removed.item)
      scheduleDirtyCheck()
    })

    return card
  }

  function createPanel(panel: PanelSpec): LivePanel {
    const item = live.grid!.addWidget({
      id: panel.id,
      x: panel.x,
      y: panel.y,
      w: panel.w ?? 6,
      h: panel.h ?? 6,
      minW: 3,
      minH: 3,
    })!
    // No cast needed: `@finos/perspective-viewer` augments `createElement` for its own
    // tag name, so this is typed as the viewer element.
    const viewer = document.createElement('perspective-viewer')
    viewer.setAttribute('theme', viewerTheme())
    // The live panel exists before its chrome, so the rename handler can write the new
    // title straight onto the object that `saveLayout` will later read.
    const live_panel: LivePanel = {
      id: panel.id,
      title: panel.title,
      table: panel.table,
      config: panel.config,
      fallbackConfig: panel.fallbackConfig ?? panel.config,
      item,
      viewer,
    }
    buildPanelChrome(live_panel, item).append(viewer)
    // Re-pivoting, filtering or re-plotting a viewer is an unsaved change just as much
    // as moving a panel is. The listener dies with the node, so nothing to detach.
    viewer.addEventListener('pointerdown', beginUserEdit)
    viewer.addEventListener('keydown', beginUserEdit)
    viewer.addEventListener('perspective-config-update', scheduleDirtyCheck)
    return live_panel
  }

  async function hydrate(
    panel: LivePanel,
    attempt: LoadAttempt,
  ): Promise<void> {
    const table = live.tables[panel.table]
    if (!table) return
    await panel.viewer.load(table)
    if (!coordinator.isCurrent(attempt)) return

    const fail = (cause: unknown) => {
      const error = document.createElement('p')
      error.className = 'panel-error'
      // Rendered in place rather than left blank: an empty panel reads as "no data",
      // which is a different and wrong conclusion.
      error.textContent = `Panel failed: ${String(cause)}`
      panel.item.querySelector('.panel')?.append(error)
    }

    // Started, never awaited. On a chart viewer `restore()` does not always settle,
    // and awaiting it stalls every panel created after this one — the page then sits
    // on "loading…" forever with visibly-correct charts behind it. A restore naming a
    // column this deployment no longer has falls back to the shipped config once.
    void panel.viewer.restore(panel.config).catch((cause: unknown) => {
      if (panel.config === panel.fallbackConfig) {
        fail(cause)
        return
      }
      void panel.viewer.restore(panel.fallbackConfig).catch(fail)
    })
  }

  /**
   * Convert a table's declared datetime columns to real `Date` objects.
   *
   * Perspective infers a column's type from the values it is handed, so an RFC 3339
   * string stays a string — silently costing every time axis, date bucket and range
   * filter on that column. The column list comes from the payload's schema, so this
   * never drifts from what the backend actually sends.
   */
  function withRealDates(
    rows: Record<string, unknown>[],
    columns: string[],
  ): Record<string, unknown>[] {
    if (columns.length === 0) return rows
    return rows.map((row) => {
      const copy = { ...row }
      for (const column of columns) {
        const value = copy[column]
        if (typeof value === 'string') copy[column] = new Date(value)
      }
      return copy
    })
  }

  async function buildTables(
    payload: AnalyticsPayload,
    worker: psp.Client,
    attempt: LoadAttempt,
  ): Promise<Partial<Record<TableName, psp.Table>> | null> {
    const built: Partial<Record<TableName, psp.Table>> = {}
    for (const name of TABLE_NAMES) {
      const schema = payload.schemas[name]
      const rows = payload[name]
      // An empty table is created from its schema, not from zero rows: a table with
      // no rows and no schema has no columns, and a saved layout referring to one
      // would fail to restore rather than come back empty.
      const input =
        rows.length > 0
          ? withRealDates(rows, dateColumns(schema))
          : (schema as unknown as Parameters<psp.Client['table']>[0])
      built[name] = await worker.table(input)
      if (!coordinator.isCurrent(attempt)) {
        // Superseded mid-build: drop what this attempt created rather than letting it
        // race the newer load into the grid.
        for (const table of Object.values(built)) {
          void table?.delete().catch(() => undefined)
        }
        return null
      }
    }
    return built
  }

  function describe(payload: AnalyticsPayload): string {
    const { summary, stats } = payload
    const cost =
      summary.total_cost === null
        ? 'no priced turns'
        : `$${summary.total_cost.toFixed(2)}`
    const parts = [
      `${summary.measured_conversations} conversations`,
      `${summary.turns_with_stats} measured turns`,
      `${cost}${summary.unpriced_calls > 0 ? ` (+${summary.unpriced_calls} unpriced)` : ''}`,
      `${summary.total_tokens.toLocaleString()} tokens`,
    ]
    if (summary.non_chat_sessions > 0) {
      parts.push(`${summary.non_chat_sessions} Slack/task sessions`)
    }
    // Conversations older than statistics collection are left out of every table
    // rather than shown as free and instant. Say so, so the count reads as a
    // deliberate scope and not as data gone missing.
    const unmeasured =
      summary.total_conversations - summary.measured_conversations
    if (unmeasured > 0) {
      parts.push(`${unmeasured} unmeasured conversations excluded`)
    }
    // Measurement started when collection was switched on, so the gap before that is
    // expected rather than missing data. Say which it is.
    //
    // Chat on both sides of the ratio, and only stated when it is actually defined —
    // the backend sends null when the two counts stopped describing one population,
    // and `null * 100` would have rendered that as a confident "0%".
    if (
      summary.stats_coverage !== null &&
      summary.chat_turns > summary.chat_turns_with_stats
    ) {
      const coverage = Math.round(summary.stats_coverage * 100)
      parts.push(
        `measures cover ${coverage}% of ${summary.chat_turns} chat turns`,
      )
    }
    // Labels are written per turn from the moment that started, so an empty label
    // panel on a busy deployment means "collection just began", not "broken". Say
    // which, the same way stats coverage does for the measurements.
    if (
      summary.annotation_coverage !== null &&
      summary.annotated_turns < summary.turns_with_stats
    ) {
      const labelled = Math.round(summary.annotation_coverage * 100)
      parts.push(`labels cover ${labelled}% of measured turns`)
    }
    if (stats.orphaned_annotations > 0) {
      parts.push(
        `${stats.orphaned_annotations} labels outlived their conversation`,
      )
    }
    if (stats.truncated) {
      parts.push(
        `TRUNCATED at ${stats.limit} rows per table — showing the most recent`,
      )
    }
    return parts.join(' · ')
  }

  function plannedPanels(
    payload: AnalyticsPayload,
    saved: SavedDashboardLayout | null,
  ): PanelSpec[] {
    const defaults = DEFAULT_PANELS(payload)
    if (!saved) return defaults
    return restorePanels(saved, defaults)
  }

  async function load(): Promise<void> {
    const attempt = coordinator.begin()
    const generation = mountGeneration
    live.ready = false
    setAddPanelDisabled(true)
    setStatus('Loading…')
    handles.reload.disabled = true
    try {
      const [worker, payload, layouts] = await Promise.all([
        ensureEngine(),
        fetchFacts(attempt.signal),
        fetchLayouts(attempt.signal),
      ])
      if (!coordinator.isCurrent(attempt) || generation !== mountGeneration)
        return

      const tables = await buildTables(payload, worker, attempt)
      if (tables === null || generation !== mountGeneration) return

      clearGrid()
      for (const table of Object.values(live.tables)) {
        void table?.delete().catch(() => undefined)
      }
      live.tables = tables
      live.layouts = layouts
      live.payload = payload
      live.attempt = attempt
      live.dirty = false
      live.source = effectiveLayoutSource(
        layouts,
        sourcePreference.read(handles.project),
      )
      renderLayoutState()

      // Panels are created inside a batch so their final geometry exists before any
      // viewer measures itself against it.
      live.grid!.batchUpdate()
      const created = plannedPanels(
        payload,
        layoutForSource(layouts, live.source),
      ).map(createPanel)
      live.grid!.batchUpdate(false)
      live.panels = created
      for (const panel of created) {
        await hydrate(panel, attempt)
        if (!coordinator.isCurrent(attempt) || generation !== mountGeneration)
          return
      }

      live.ready = true
      setAddPanelDisabled(false)
      // Baselined from the restored panels rather than from the stored document:
      // Perspective normalises a config as it restores it, so the two differ in ways
      // that are not user edits and would otherwise read as unsaved changes.
      setBaseline(await captureLayout())
      live.settleUntil = Date.now() + SETTLE_MS
      setStatus(describe(payload), payload.stats.truncated)
    } catch (cause) {
      if ((cause as Error)?.name === 'AbortError') return
      setStatus(`Failed to load analytics: ${String(cause)}`, true)
    } finally {
      handles.reload.disabled = false
    }
  }

  async function captureLayout(): Promise<SavedDashboardLayout> {
    const widgets = (live.grid?.save(false) ?? []) as GridStackWidget[]
    const geometry = new Map(
      widgets.map((widget) => [String(widget.id), widget]),
    )
    const panels: SavedPanelLayout[] = []
    for (const panel of live.panels) {
      let config = panel.config
      try {
        config = (await panel.viewer.save()) as Record<string, unknown>
      } catch {
        // Keep the last known-good config: losing one panel's tweaks is a far better
        // outcome than dropping the panel from the saved layout entirely.
      }
      panel.config = config
      const widget = geometry.get(panel.id)
      panels.push({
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
    return createLayout(panels)
  }

  async function savePersonal(): Promise<void> {
    if (!handles.canWrite) return
    if (!live.ready) return
    try {
      const layout = await captureLayout()
      await savePersonalLayout(layout)
      const forked = live.source !== 'personal'
      live.layouts.personal = layout
      // Saving is what makes a layout yours, whichever one you were looking at: the
      // view you just kept is now your own copy, so the selector follows it there.
      live.source = 'personal'
      sourcePreference.write(handles.project, 'personal')
      setBaseline(layout)
      setLayoutMessage(
        forked
          ? 'Saved as your layout. You are now viewing your own copy.'
          : 'Your layout saved.',
      )
    } catch (cause) {
      setLayoutMessage(`Could not save personal layout: ${String(cause)}`, true)
    }
  }

  async function saveMain(): Promise<void> {
    if (!handles.canWrite) return
    if (!live.ready) return
    const overwriting = live.layouts.main !== null
    const confirmed = await confirmAction(
      overwriting
        ? `Overwrite the main layout? Every administrator without their own layout sees it.${mainProvenance()}`
        : 'Save this as the main layout? Every administrator without their own layout will see it.',
      overwriting ? 'Overwrite main layout' : 'Save as main layout',
    )
    if (!confirmed) return
    try {
      const layout = await captureLayout()
      await saveMainLayout(layout)
      live.layouts.main = layout
      // Only the shared copy was written, so anything unsaved is still unsaved as far
      // as this user's own layout goes — the baseline deliberately stays put.
      renderLayoutState()
      setLayoutMessage(
        live.source === 'personal'
          ? 'Main layout saved. You are still viewing your own layout.'
          : 'Main layout saved.',
      )
    } catch (cause) {
      setLayoutMessage(`Could not save main layout: ${String(cause)}`, true)
    }
  }

  async function resetPersonal(): Promise<void> {
    if (!handles.canWrite) return
    const confirmed = await confirmAction(
      live.layouts.main
        ? 'Reset your layout? Your saved arrangement is discarded and you go back to the main layout.'
        : 'Reset your layout? Your saved arrangement is discarded and you go back to the default panels.',
      'Reset my layout',
      false,
    )
    if (!confirmed) return
    try {
      await deletePersonalLayout()
      live.layouts.personal = null
      // The preference names a layout that no longer exists, so it has to move before
      // the reload resolves it — otherwise the fallback is recomputed on every load.
      const next = effectiveLayoutSource(live.layouts, null)
      sourcePreference.write(handles.project, next)
      await load()
      setLayoutMessage('Your layout was reset.')
    } catch (cause) {
      setLayoutMessage(`Could not reset your layout: ${String(cause)}`, true)
    }
  }

  async function resetMain(): Promise<void> {
    if (!handles.canWrite) return
    const confirmed = await confirmAction(
      `Reset the main layout? Every administrator without their own layout goes back to the default panels.${mainProvenance()}`,
      'Reset main layout',
    )
    if (!confirmed) return
    try {
      await deleteMainLayout()
      live.layouts.main = null
      if (live.source === 'main')
        sourcePreference.write(handles.project, 'default')
      await load()
      setLayoutMessage('Main layout reset.')
    } catch (cause) {
      setLayoutMessage(`Could not reset main layout: ${String(cause)}`, true)
    }
  }

  /**
   * Rebuild the grid from a layout document.
   *
   * Note what this does *not* do: refetch. The tables are already in the browser, so
   * both abandoning edits and switching layouts cost nothing beyond re-restoring the
   * panels — which is why neither of them is the reload button.
   */
  async function applyLayout(
    layout: SavedDashboardLayout | null,
  ): Promise<boolean> {
    if (!live.payload || !live.attempt || !live.ready) return false
    const attempt = live.attempt
    const generation = mountGeneration
    window.clearTimeout(dirtyTimer)
    live.ready = false
    setAddPanelDisabled(true)
    renderLayoutState()

    clearGrid()
    live.grid!.batchUpdate()
    const created = plannedPanels(live.payload, layout).map(createPanel)
    live.grid!.batchUpdate(false)
    live.panels = created
    for (const panel of created) {
      await hydrate(panel, attempt)
      if (!coordinator.isCurrent(attempt) || generation !== mountGeneration)
        return false
    }

    live.ready = true
    setAddPanelDisabled(false)
    setBaseline(await captureLayout())
    live.settleUntil = Date.now() + SETTLE_MS
    return true
  }

  async function discardChanges(): Promise<void> {
    if (!live.baseline) return
    if (await applyLayout(live.baseline)) {
      setLayoutMessage('Changes discarded.')
    }
  }

  /**
   * Show a different layout.
   *
   * Switching is a view change, not a write: nothing is saved, deleted or copied, so
   * unsaved edits are the only thing at stake and the only thing worth asking about.
   */
  async function switchSource(next: LayoutSource): Promise<void> {
    if (next === live.source) return
    if (
      live.dirty &&
      !(await confirmAction(
        `Switch to ${SOURCE_LABELS[next]}? Your unsaved changes will be lost.`,
        'Discard and switch',
      ))
    ) {
      renderLayoutState()
      return
    }
    live.source = next
    sourcePreference.write(handles.project, next)
    if (await applyLayout(layoutForSource(live.layouts, next))) {
      setLayoutMessage(`Showing ${SOURCE_LABELS[next].toLowerCase()}.`)
    }
  }

  async function addPanel(table: TableName): Promise<void> {
    if (!live.payload || !live.attempt || !live.grid) return
    beginUserEdit()
    const spec = createPanelSpec(
      live.payload,
      table,
      `${table}-${crypto.randomUUID()}`,
    )
    spec.x = 0
    spec.y = 0
    const panel = createPanel(spec)
    live.panels.unshift(panel)
    panel.item.scrollIntoView({ behavior: 'smooth', block: 'start' })
    await hydrate(panel, live.attempt)
    scheduleDirtyCheck()
  }

  const grid = GridStack.init(
    {
      column: GRID_COLUMNS,
      cellHeight: CELL_HEIGHT,
      margin: 12,
      // Drag by the title bar only, so dragging a column inside a viewer does not
      // move the panel instead.
      handle: '.panel-heading',
      animate: true,
      columnOpts: { breakpoints: [{ w: 800, c: 1 }], layout: 'moveScale' },
    },
    handles.grid,
  )
  // `init` returns null when it cannot find its element. That cannot happen here — the
  // node comes from a ref on already-rendered markup — but there is nothing to mount
  // into if it ever does, so bail with a message instead of a cascade of null errors.
  if (!grid) {
    setStatus('Could not initialise the dashboard grid.', true)
    return () => undefined
  }
  live.grid = grid
  grid.on('dragstart resizestart', beginUserEdit)
  grid.on('change', scheduleDirtyCheck)
  // Perspective 3.8 viewers observe their own container, so no ResizeObserver and no
  // `viewer.resize()` here (its promise does not settle). Re-broadcasting a window
  // resize once the drag ends is the only nudge they need.
  grid.on('resizestop', () => window.dispatchEvent(new Event('resize')))

  const onReload = () => void load()
  const onSave = () => void savePersonal()
  const onDiscard = () => void discardChanges()
  // Ctrl/Cmd-S is what anyone with unsaved work reaches for, and the browser's own
  // save dialog is never the intent on this page.
  const onKeyDown = (event: KeyboardEvent) => {
    if (event.key !== 's' || !(event.metaKey || event.ctrlKey)) return
    event.preventDefault()
    void savePersonal()
  }
  const onBeforeUnload = (event: BeforeUnloadEvent) => {
    if (live.dirty) event.preventDefault()
  }
  const onSaveMain = () => {
    closeMenu(handles.saveMain)
    void saveMain()
  }
  const onResetPersonal = () => {
    closeMenu(handles.resetPersonal)
    void resetPersonal()
  }
  const onResetMain = () => {
    closeMenu(handles.resetMain)
    void resetMain()
  }
  const onSourceChange = () => {
    const next = parseLayoutSource(handles.source.value)
    if (next) void switchSource(next)
  }
  const addPanelHandlers = addPanelButtons.map((button) => {
    const handler = () => {
      closeMenu(button)
      void addPanel(button.dataset.panelTable as TableName)
    }
    button.addEventListener('click', handler)
    return handler
  })
  const onMenuToggle = (event: Event) => {
    const opened = event.currentTarget as HTMLDetailsElement
    if (!opened.open) return
    for (const menu of menus) {
      if (menu !== opened) menu.removeAttribute('open')
    }
  }
  const onDocumentClick = (event: MouseEvent) => {
    if (!(event.target instanceof Node)) return
    if (menus.some((menu) => menu.contains(event.target as Node))) return
    closeMenus()
  }
  for (const menu of menus) menu.addEventListener('toggle', onMenuToggle)
  document.addEventListener('click', onDocumentClick)
  handles.reload.addEventListener('click', onReload)
  handles.save.addEventListener('click', onSave)
  handles.discard.addEventListener('click', onDiscard)
  document.addEventListener('keydown', onKeyDown)
  window.addEventListener('beforeunload', onBeforeUnload)
  handles.saveMain.addEventListener('click', onSaveMain)
  handles.resetPersonal.addEventListener('click', onResetPersonal)
  handles.resetMain.addEventListener('click', onResetMain)
  handles.source.addEventListener('change', onSourceChange)
  setAddPanelDisabled(true)
  renderLayoutState()

  mountGeneration += 1
  void load()

  return () => {
    mountGeneration += 1
    coordinator.abort()
    window.clearTimeout(dirtyTimer)
    handles.reload.removeEventListener('click', onReload)
    addPanelButtons.forEach((button, index) =>
      button.removeEventListener('click', addPanelHandlers[index]),
    )
    for (const menu of menus) menu.removeEventListener('toggle', onMenuToggle)
    document.removeEventListener('click', onDocumentClick)
    handles.save.removeEventListener('click', onSave)
    handles.discard.removeEventListener('click', onDiscard)
    document.removeEventListener('keydown', onKeyDown)
    window.removeEventListener('beforeunload', onBeforeUnload)
    handles.saveMain.removeEventListener('click', onSaveMain)
    handles.resetPersonal.removeEventListener('click', onResetPersonal)
    handles.resetMain.removeEventListener('click', onResetMain)
    handles.source.removeEventListener('change', onSourceChange)
    clearGrid()
    for (const table of Object.values(live.tables)) {
      void table?.delete().catch(() => undefined)
    }
    live.tables = {}
    live.grid?.destroy(false)
    live.grid = null
    handles.grid.replaceChildren()
  }
}
