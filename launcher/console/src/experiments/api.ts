export type Status = 'draft' | 'running' | 'stopped'
export type Scalar = string | number | boolean | null
export type Variant = {id: string; agent: string; weight: number}
export type Segment = {
  users: string[]
  members: Record<string, string>
  roles: string[]
  user_properties: Record<string, Scalar>
  traffic_percent: number
}
export type ExperimentInput = {name: string; description: string; agent: string; status: Status; variants: Variant[]; segment: Segment}
export type Experiment = ExperimentInput & {id: string; created_at: string; updated_at: string; started_at: string | null}
export type Listing = {contract: string; agents: string[]; experiments: Experiment[]}
export type Summary = {
  experiment: Experiment
  variants: {id: string; agent: string; users: number; conversations: number}[]
  unassigned_conversations: number
}

export const CONTRACT = 'ragbits.experiments.v1'
export const VARIANT_ID = /^[a-zA-Z0-9_.-]{1,64}$/

export const newExperiment = (agents: string[]): ExperimentInput => ({
  name: '', description: '', agent: agents[0] ?? '', status: 'draft',
  variants: [{id: 'control', agent: agents[0] ?? '', weight: 50}, {id: 'variant', agent: agents[1] ?? agents[0] ?? '', weight: 50}],
  segment: {users: [], members: {}, roles: [], user_properties: {}, traffic_percent: 100},
})

/** The writable part of an experiment: what the instance accepts back on a PUT. */
export const toInput = (experiment: ExperimentInput): ExperimentInput => ({
  name: experiment.name, description: experiment.description, agent: experiment.agent, status: experiment.status,
  variants: experiment.variants.map(({id, agent, weight}) => ({id, agent, weight})),
  segment: {users: [...experiment.segment.users], members: {...experiment.segment.members}, roles: [...experiment.segment.roles],
    user_properties: {...experiment.segment.user_properties}, traffic_percent: experiment.segment.traffic_percent},
})

export function experimentsApi(project: string) {
  const base = `/api/agents/${encodeURIComponent(project)}/experiments`
  async function request<T>(path: string, method = 'GET', body?: unknown, signal?: AbortSignal): Promise<T> {
    const response = await fetch(base + path, {method, signal, credentials: 'same-origin',
      headers: body === undefined ? undefined : {'Content-Type': 'application/json'},
      body: body === undefined ? undefined : JSON.stringify(body)})
    if (!response.ok) {
      let detail = response.status === 404 ? 'Experiments are not enabled on this project.' : `Experiment request failed (${response.status}).`
      try { const data = await response.json(); if (typeof data.detail === 'string') detail = data.detail.slice(0, 300) } catch { /* proxy refusal */ }
      throw new Error(detail)
    }
    return response.json()
  }
  const idPath = (id: string) => {
    if (!/^[a-f0-9]{32}$/.test(id)) throw new Error('Invalid experiment id')
    return id
  }
  return {
    list: (signal?: AbortSignal) => request<Listing>('', 'GET', undefined, signal),
    save: (experiment: ExperimentInput, id?: string) => request<Experiment>(id ? `/${idPath(id)}` : '', id ? 'PUT' : 'POST', toInput(experiment)),
    remove: (id: string) => request<{deleted: boolean}>(`/${idPath(id)}`, 'DELETE'),
    summary: (id: string, signal?: AbortSignal) => request<Summary>(`/${idPath(id)}/summary`, 'GET', undefined, signal),
  }
}
