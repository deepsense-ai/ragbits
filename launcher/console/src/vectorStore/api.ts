export interface IndexInfo {
  id: string
  dimensions: number
  metric: 'cosine' | 'dot' | 'euclidean'
  description: string
  count: number
}
export interface VectorRecord {
  id: string
  vector: number[]
  text: string
  metadata: Record<string, unknown>
}
export interface RecordPage { records: VectorRecord[]; next_cursor: string | null }
export interface SearchHit { record: VectorRecord; score: number }
export interface IndexListing { indexes: IndexInfo[]; index_count: number; record_count: number }

export function vectorApi(project: string) {
  const base = `/deepsense/api/agents/${encodeURIComponent(project)}/vector-store`
  return async function request<T>(path = '', method = 'GET', body?: unknown, signal?: AbortSignal): Promise<T> {
    const response = await fetch(base + path, {
      method, signal,
      headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
    })
    if (!response.ok) {
      const text = await response.text()
      let detail: unknown = text
      try { detail = (JSON.parse(text) as { detail?: unknown }).detail ?? text } catch { /* Plain launcher refusal. */ }
      if (response.status === 404 && (detail === 'Not Found' || !detail))
        throw new Error('Vector storage is unavailable. Configure the vector_store extension in this project.')
      if (Array.isArray(detail)) detail = detail.map((e: { loc?: string[]; msg?: string }) => `${e.loc?.join('.')}: ${e.msg}`).join('; ')
      throw new Error(typeof detail === 'string' ? detail : `Request failed (${response.status}).`)
    }
    return response.json()
  }
}
