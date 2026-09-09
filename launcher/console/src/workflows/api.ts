export function workflowApi(project: string) {
  const base = `/deepsense/api/agents/${encodeURIComponent(project)}/workflows`
  return async function request<T>(
    path = '',
    method = 'GET',
    body?: unknown,
    signal?: AbortSignal,
  ): Promise<T> {
    const response = await fetch(base + path, {
      method,
      signal,
      headers:
        body === undefined ? undefined : { 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
    })
    if (!response.ok) {
      const text = await response.text()
      throw new Error(
        response.status === 404
          ? 'Workflows are unavailable on this project.'
          : `${method} failed (${response.status}): ${text}`,
      )
    }
    return response.json()
  }
}
