/** A refused request, with the project's own sentence when it gave one. */
export class WorkflowApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message)
  }
}

/** FastAPI answers `{"detail": string | [{loc, msg}]}`; the launcher answers plain text. */
export function describeRefusal(
  status: number,
  text: string,
  unavailable = 'Workflows are unavailable on this project.',
): string {
  let detail: unknown = text.trim()
  try {
    detail = (JSON.parse(text) as { detail?: unknown }).detail ?? detail
  } catch {
    // not JSON: the launcher's own plain-text refusal
  }
  if (Array.isArray(detail)) {
    detail = detail
      .map((item) => {
        const { loc, msg } = (item ?? {}) as { loc?: unknown[]; msg?: string }
        const field = Array.isArray(loc) ? loc.filter((p) => p !== 'body').join('.') : ''
        return field ? `${field}: ${msg ?? 'invalid'}` : (msg ?? 'invalid')
      })
      .join('; ')
  } else if (detail && typeof detail === 'object') {
    const { message, errors } = detail as { message?: string; errors?: unknown }
    detail = [message, Array.isArray(errors) ? describeRefusal(status, JSON.stringify({ detail: errors }), unavailable) : '']
      .filter(Boolean)
      .join(': ')
  }
  const sentence = typeof detail === 'string' ? detail : ''
  if (status === 404 && (!sentence || sentence === 'Not Found')) return unavailable
  return sentence || `Request failed (${status}).`
}

export function workflowApi(project: string) {
  const base = `/api/agents/${encodeURIComponent(project)}/workflows`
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
      throw new WorkflowApiError(
        describeRefusal(response.status, text),
        response.status,
      )
    }
    return response.json()
  }
}
