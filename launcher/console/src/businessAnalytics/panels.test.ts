import { describe, expect, it } from 'vitest'

import { DEFAULT_PANELS, createPanelSpec, restorePanels } from './panels'
import type { AnalyticsPayload, SavedDashboardLayout } from './dashboardState'

// A real payload always carries a schema for every table, because the backend sends
// all of them so an empty table still arrives with real columns.
const payload = {
  label_columns: [],
  schemas: {
    tools: {
      tool: 'string',
      calls: 'integer',
    },
    turns: {
      message_id: 'string',
      at: 'datetime',
      estimated_cost: 'float',
      duration_ms: 'integer',
    },
  },
} as unknown as AnalyticsPayload

describe('DEFAULT_PANELS', () => {
  it('leads with every turn column, newest first, ungrouped', () => {
    const first = DEFAULT_PANELS(payload)[0]

    expect(first.table).toBe('turns')
    expect(first.config).toEqual({
      plugin: 'Datagrid',
      columns: ['message_id', 'at', 'estimated_cost', 'duration_ms'],
      sort: [['at', 'desc']],
    })
  })

  it('restores a saved grouping on the first panel', () => {
    const defaults = DEFAULT_PANELS(payload)
    const saved: SavedDashboardLayout = {
      version: 1,
      panels: [
        {
          ...defaults[0],
          config: { plugin: 'Datagrid', group_by: ['message_id'] },
        },
      ],
    }

    expect(restorePanels(saved, defaults)[0].config).toEqual(
      saved.panels[0].config,
    )
  })

  it('creates a new panel shaped like the lead one', () => {
    const created = createPanelSpec(payload, 'turns', 'panel-1')

    expect(created).toMatchObject({
      id: 'panel-1',
      title: 'New panel',
      table: 'turns',
      config: {
        plugin: 'Datagrid',
        columns: ['message_id', 'at', 'estimated_cost', 'duration_ms'],
        sort: [['at', 'desc']],
      },
    })
  })

  it("leaves a grain with no timestamp in the payload's own order", () => {
    // Asking Perspective to sort by a column the table does not have would fail at
    // restore, so the sort is only added where there is something to sort on.
    const created = createPanelSpec(payload, 'tools', 'panel-2')

    expect(created.config).not.toHaveProperty('sort')
  })

  it('drops a saved panel whose table this build no longer ships', () => {
    // A layout saved before the conversations grain was retired must not cost its
    // owner every other panel they arranged.
    const defaults = DEFAULT_PANELS(payload)
    const saved: SavedDashboardLayout = {
      version: 1,
      panels: [
        { ...defaults[0], id: 'kept' },
        {
          id: 'stale',
          title: 'Most expensive conversations',
          table: 'conversations',
          config: { plugin: 'Datagrid' },
        },
      ],
    }

    const restored = restorePanels(saved, defaults)

    expect(restored.map((panel) => panel.id)).toEqual(['kept'])
  })
})
