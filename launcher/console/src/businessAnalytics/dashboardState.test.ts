import { describe, expect, it } from 'vitest'

import {
  LoadCoordinator,
  assertCurrentAnalyticsPayload,
  dateColumns,
  parseSavedLayout,
  defaultLayoutSource,
  effectiveLayoutSource,
  layoutForSource,
  parseLayoutSource,
  serializeLayout,
  type SavedPanelLayout,
} from './dashboardState'

const panel: SavedPanelLayout = {
  id: 'spend-by-label',
  title: 'Spend by label',
  table: 'conversations',
  config: { plugin: 'Y Bar' },
  x: 0,
  y: 0,
  w: 6,
  h: 5,
}

describe('parseSavedLayout', () => {
  it('round-trips a layout it serialized', () => {
    expect(parseSavedLayout(serializeLayout([panel]))).toEqual({
      version: 1,
      panels: [panel],
    })
  })

  it('accepts a panel with no stored geometry', () => {
    const withoutGeometry: SavedPanelLayout = {
      id: panel.id,
      title: panel.title,
      table: panel.table,
      config: panel.config,
    }
    expect(parseSavedLayout(serializeLayout([withoutGeometry]))).not.toBeNull()
  })

  it('rejects nothing stored', () => {
    expect(parseSavedLayout(null)).toBeNull()
    expect(parseSavedLayout('')).toBeNull()
  })

  it('rejects malformed JSON rather than throwing', () => {
    expect(parseSavedLayout('{not json')).toBeNull()
  })

  it('rejects an unknown version', () => {
    expect(
      parseSavedLayout(JSON.stringify({ version: 99, panels: [] })),
    ).toBeNull()
  })

  it('rejects a table name outside the closed set', () => {
    const raw = JSON.stringify({
      version: 1,
      panels: [{ ...panel, table: 'secrets' }],
    })
    expect(parseSavedLayout(raw)).toBeNull()
  })

  it('rejects duplicate panel ids', () => {
    expect(parseSavedLayout(serializeLayout([panel, panel]))).toBeNull()
  })

  it('rejects a negative or fractional coordinate', () => {
    expect(parseSavedLayout(serializeLayout([{ ...panel, x: -1 }]))).toBeNull()
    expect(parseSavedLayout(serializeLayout([{ ...panel, h: 2.5 }]))).toBeNull()
  })

  it('rejects a panel whose config is not an object', () => {
    const raw = JSON.stringify({
      version: 1,
      panels: [{ ...panel, config: 'Y Bar' }],
    })
    expect(parseSavedLayout(raw)).toBeNull()
  })
})

describe('layout sources', () => {
  const layout = (id: string) => ({
    version: 1 as const,
    panels: [{ ...panel, id }],
  })
  const personal = layout('personal')
  const main = layout('main')

  it('defaults to the most specific layout that exists', () => {
    expect(defaultLayoutSource({ personal, main })).toBe('personal')
    expect(defaultLayoutSource({ personal: null, main })).toBe('main')
    expect(defaultLayoutSource({ personal: null, main: null })).toBe('default')
  })

  it('honours a preference that still resolves', () => {
    expect(effectiveLayoutSource({ personal, main }, 'main')).toBe('main')
    expect(effectiveLayoutSource({ personal, main }, 'default')).toBe('default')
    expect(effectiveLayoutSource({ personal, main }, 'personal')).toBe(
      'personal',
    )
  })

  it('falls back when the preferred layout is gone', () => {
    expect(effectiveLayoutSource({ personal: null, main }, 'personal')).toBe(
      'main',
    )
    expect(
      effectiveLayoutSource({ personal: null, main: null }, 'personal'),
    ).toBe('default')
    expect(effectiveLayoutSource({ personal, main: null }, 'main')).toBe(
      'personal',
    )
  })

  it('maps a source to its document, with default meaning no document', () => {
    expect(layoutForSource({ personal, main }, 'personal')).toBe(personal)
    expect(layoutForSource({ personal, main }, 'main')).toBe(main)
    expect(layoutForSource({ personal, main }, 'default')).toBeNull()
  })

  it('rejects a stored preference it does not recognise', () => {
    expect(parseLayoutSource('main')).toBe('main')
    expect(parseLayoutSource('shared')).toBeNull()
    expect(parseLayoutSource(null)).toBeNull()
  })
})

describe('dateColumns', () => {
  it('picks out only the datetime columns', () => {
    expect(
      dateColumns({
        conversation_id: 'string',
        created_at: 'datetime',
        last_interaction_at: 'datetime',
        turns: 'integer',
      }),
    ).toEqual(['created_at', 'last_interaction_at'])
  })

  it('returns nothing when a table has no timestamps', () => {
    expect(dateColumns({ tool: 'string', calls: 'integer' })).toEqual([])
  })
})

describe('assertCurrentAnalyticsPayload', () => {
  const valid = {
    scope: { limit: 10 },
    dimensions: [],
    label_columns: [],
    schemas: {},
    stats: {},
    summary: {},
    turns: [],
    llm_calls: [],
    tools: [],
    annotations: [],
  }

  const without = (key: keyof typeof valid): Record<string, unknown> => {
    const copy: Record<string, unknown> = { ...valid }
    delete copy[key]
    return copy
  }

  it('accepts a complete payload', () => {
    expect(() => assertCurrentAnalyticsPayload(valid)).not.toThrow()
  })

  it('rejects a payload missing a fact table', () => {
    expect(() => assertCurrentAnalyticsPayload(without('tools'))).toThrow(
      /incompatible analytics payload/,
    )
  })

  it('rejects a payload missing its schemas', () => {
    expect(() => assertCurrentAnalyticsPayload(without('schemas'))).toThrow()
  })

  it('rejects a non-object', () => {
    expect(() => assertCurrentAnalyticsPayload(null)).toThrow()
    expect(() => assertCurrentAnalyticsPayload([])).toThrow()
  })
})

describe('LoadCoordinator', () => {
  it('treats the newest attempt as current', () => {
    const coordinator = new LoadCoordinator()
    const first = coordinator.begin()

    expect(coordinator.isCurrent(first)).toBe(true)
  })

  it('supersedes and aborts an earlier attempt', () => {
    const coordinator = new LoadCoordinator()
    const first = coordinator.begin()
    const second = coordinator.begin()

    expect(coordinator.isCurrent(first)).toBe(false)
    expect(first.signal.aborted).toBe(true)
    expect(coordinator.isCurrent(second)).toBe(true)
  })

  it('stops treating an attempt as current once aborted', () => {
    const coordinator = new LoadCoordinator()
    const attempt = coordinator.begin()

    coordinator.abort()

    expect(coordinator.isCurrent(attempt)).toBe(false)
  })
})
