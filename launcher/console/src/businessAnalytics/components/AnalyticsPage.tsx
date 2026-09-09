import { useEffect, useRef, useState } from 'react'

import { mountAnalytics } from '../dashboard'
import AnalyticsGuideModal from './AnalyticsGuideModal'

/**
 * The dashboard shell.
 *
 * React owns nothing below `#analytics-grid` — GridStack does, and it mutates that
 * subtree as panels are dragged, resized and removed. So this component renders its
 * static markup once and hands the nodes to the imperative dashboard module; all
 * state lives there.
 *
 * The theme is the one exception: it is read here and passed in, because it is the
 * only thing about the dashboard that React actually knows first.
 */
export default function AnalyticsPage({
  project,
  canWrite,
}: {
  project: string
  canWrite: boolean
}) {
  const [guideOpen, setGuideOpen] = useState(false)
  const grid = useRef<HTMLDivElement>(null)
  const status = useRef<HTMLParagraphElement>(null)
  const layoutStatus = useRef<HTMLSpanElement>(null)
  const layoutMessage = useRef<HTMLSpanElement>(null)
  const reload = useRef<HTMLButtonElement>(null)
  const save = useRef<HTMLButtonElement>(null)
  const discard = useRef<HTMLButtonElement>(null)
  const saveMain = useRef<HTMLButtonElement>(null)
  const resetPersonal = useRef<HTMLButtonElement>(null)
  const resetMain = useRef<HTMLButtonElement>(null)
  const source = useRef<HTMLSelectElement>(null)
  const root = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (
      !root.current ||
      !grid.current ||
      !status.current ||
      !layoutStatus.current ||
      !layoutMessage.current ||
      !reload.current ||
      !save.current ||
      !discard.current ||
      !saveMain.current ||
      !resetPersonal.current ||
      !resetMain.current ||
      !source.current
    ) {
      return
    }
    return mountAnalytics({
      project,
      canWrite,
      root: root.current,
      grid: grid.current,
      status: status.current,
      layoutStatus: layoutStatus.current,
      layoutMessage: layoutMessage.current,
      reload: reload.current,
      save: save.current,
      discard: discard.current,
      saveMain: saveMain.current,
      resetPersonal: resetPersonal.current,
      resetMain: resetMain.current,
      source: source.current,
      theme: 'light',
    })
  }, [project, canWrite])

  return (
    <div className="businessAnalytics" ref={root}>
      <div
        className="analytics-toolbar"
        role="toolbar"
        aria-label="Analytics dashboard controls"
      >
        <button
          type="button"
          className="analytics-button analytics-back"
          aria-label="About this data"
          title="About this data"
          onClick={() => setGuideOpen(true)}
        >
          ?
        </button>
        <label className="analytics-field">
          Layout
          <select className="analytics-select" ref={source}>
            <option value="personal">My layout</option>
            <option value="main">Main layout</option>
            <option value="default">Default panels</option>
          </select>
        </label>
        <details className="analytics-menu">
          <summary className="analytics-button" aria-label="Add a panel">
            + Add panel
          </summary>
          <div className="analytics-menu-popover" role="menu">
            <button type="button" role="menuitem" data-panel-table="turns">
              Turns — one row per question
            </button>
            <button type="button" role="menuitem" data-panel-table="llm_calls">
              LLM calls — split by model
            </button>
            <button type="button" role="menuitem" data-panel-table="tools">
              Tools — which tool ran
            </button>
            <button
              type="button"
              role="menuitem"
              data-panel-table="annotations"
            >
              Labels — one row per label
            </button>
          </div>
        </details>
        <button
          type="button"
          ref={save}
          hidden={!canWrite}
          className="analytics-button analytics-button-primary"
          title="Save your personal layout (Ctrl/Cmd-S)"
        >
          Save
        </button>
        <button type="button" ref={discard} className="analytics-button">
          Discard changes
        </button>
        <details className="analytics-menu">
          <summary
            className="analytics-button"
            aria-label="More layout actions"
          >
            ⋯
          </summary>
          <div className="analytics-menu-popover" role="menu">
            <button
              type="button"
              ref={saveMain}
              hidden={!canWrite}
              role="menuitem"
            >
              Save as main layout…
            </button>
            <button
              type="button"
              ref={resetPersonal}
              hidden={!canWrite}
              role="menuitem"
            >
              Reset my layout…
            </button>
            <button
              type="button"
              ref={resetMain}
              hidden={!canWrite}
              role="menuitem"
            >
              Reset main layout…
            </button>
          </div>
        </details>
        <button
          type="button"
          ref={reload}
          className="analytics-button analytics-reload"
          aria-label="Reload"
          title="Reload"
        >
          ↻
        </button>
        <span className="analytics-layout-badge" ref={layoutStatus}>
          Loading layout…
        </span>
        <span
          className="analytics-layout-message"
          ref={layoutMessage}
          role="status"
          aria-live="polite"
          aria-atomic="true"
        />
        <p
          className="analytics-status"
          ref={status}
          role="status"
          aria-live="polite"
          aria-atomic="true"
        >
          Loading…
        </p>
      </div>
      <div
        className="analytics-scroll"
        role="region"
        aria-label="Analytics panels"
        tabIndex={0}
      >
        <div className="grid-stack" ref={grid} id="analytics-grid" />
      </div>
      <AnalyticsGuideModal
        isOpen={guideOpen}
        onClose={() => setGuideOpen(false)}
      />
    </div>
  )
}
