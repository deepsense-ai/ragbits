import {
  assertCurrentAnalyticsPayload,
  parseSavedLayout,
  type AnalyticsPayload,
  type DashboardLayouts,
  type SavedDashboardLayout,
} from '../dashboardState'

export function analyticsApi(project: string) {
  const BASE = `/ragbits/api/agents/${encodeURIComponent(project)}/business-analytics`

  /**
   * Fetch the whole fact-table payload.
   *
   * One request, one snapshot: the pivot slices the dataset in the browser, so
   * paginating this would just move the aggregation back to the server where the UI
   * can no longer ask it new questions.
   */
  async function fetchFacts(signal?: AbortSignal): Promise<AnalyticsPayload> {
    const response = await fetch(`${BASE}/facts`, {
      credentials: 'include',
      signal,
    })
    if (!response.ok) {
      throw new Error(`Analytics request failed: ${response.status}`)
    }
    const payload: unknown = await response.json()
    assertCurrentAnalyticsPayload(payload)
    return payload
  }

  function parseRemoteLayout(value: unknown): SavedDashboardLayout | null {
    if (value === null) return null
    const serialized = JSON.stringify(value)
    if (serialized === undefined) {
      throw new Error('Incompatible analytics layout')
    }
    const parsed = parseSavedLayout(serialized)
    if (!parsed) throw new Error('Incompatible analytics layout')
    return parsed
  }

  async function fetchLayouts(signal?: AbortSignal): Promise<DashboardLayouts> {
    const response = await fetch(`${BASE}/layouts`, {
      credentials: 'include',
      signal,
    })
    if (!response.ok) {
      throw new Error(`Analytics layout request failed: ${response.status}`)
    }
    const payload: unknown = await response.json()
    if (typeof payload !== 'object' || payload === null) {
      throw new Error('Incompatible analytics layout response')
    }
    const mainUpdatedBy = Reflect.get(payload, 'main_updated_by')
    const mainUpdatedAt = Reflect.get(payload, 'main_updated_at')
    return {
      personal: parseRemoteLayout(Reflect.get(payload, 'personal')),
      main: parseRemoteLayout(Reflect.get(payload, 'main')),
      mainUpdatedBy: typeof mainUpdatedBy === 'string' ? mainUpdatedBy : null,
      mainUpdatedAt: typeof mainUpdatedAt === 'string' ? mainUpdatedAt : null,
    }
  }

  async function updateLayout(
    path: 'personal' | 'main',
    layout: SavedDashboardLayout,
  ): Promise<void> {
    const response = await fetch(`${BASE}/layouts/${path}`, {
      method: 'PUT',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(layout),
    })
    if (!response.ok) {
      throw new Error(`Analytics layout save failed: ${response.status}`)
    }
  }

  async function savePersonalLayout(
    layout: SavedDashboardLayout,
  ): Promise<void> {
    await updateLayout('personal', layout)
  }

  async function saveMainLayout(layout: SavedDashboardLayout): Promise<void> {
    await updateLayout('main', layout)
  }

  async function deletePersonalLayout(): Promise<void> {
    const response = await fetch(`${BASE}/layouts/personal`, {
      method: 'DELETE',
      credentials: 'include',
    })
    if (!response.ok) {
      throw new Error(`Analytics layout delete failed: ${response.status}`)
    }
  }

  async function deleteMainLayout(): Promise<void> {
    const response = await fetch(`${BASE}/layouts/main`, {
      method: 'DELETE',
      credentials: 'include',
    })
    if (!response.ok) {
      throw new Error(`Analytics layout delete failed: ${response.status}`)
    }
  }

  return {
    fetchFacts,
    fetchLayouts,
    savePersonalLayout,
    saveMainLayout,
    deletePersonalLayout,
    deleteMainLayout,
  }
}
