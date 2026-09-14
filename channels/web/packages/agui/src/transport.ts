/** HTTP mechanics shared by feature clients. Endpoint shapes and decoding stay with each feature. */
export interface ApiTransportOptions {
    apiUrl: string
    headers?: Record<string, string>
    onAuthError?: () => void
}

export class ApiResponseError extends Error {
    constructor(message: string, readonly status: number, readonly response: Response) {
        super(message)
        this.name = 'ApiResponseError'
    }
}

/**
 * Requests stay beneath the configured API base, including its reverse-proxy prefix. A feature
 * supplies a root-relative route, never an arbitrary destination for the user's credentials.
 */
export function apiRequestUrl(base: string, path: string): string {
    const prefix = base.replace(/\/$/, '')
    if (!path.startsWith('/') || path.startsWith('//') || /[\\\x00-\x20]/.test(path)) {
        throw new Error('API routes must be root-relative paths.')
    }
    const origin = 'http://ragbits.invalid'
    const root = new URL(`${prefix}/`, origin)
    const resolved = new URL(`${prefix}${path}`, origin)
    if (resolved.origin !== root.origin || !resolved.pathname.startsWith(root.pathname)) {
        throw new Error('API routes must stay beneath the configured base.')
    }
    return `${prefix}${path}`
}

/** Shared fetch mechanics. Streaming callers supply their complete endpoint URL. */
export async function fetchApiResponse(
    url: string,
    init: RequestInit = {},
    options: Omit<ApiTransportOptions, 'apiUrl'> & { fetchFn?: typeof fetch } = {},
): Promise<Response> {
    init.signal?.throwIfAborted()
    const merged = { ...options.headers }
    new Headers(init.headers).forEach((value, key) => {
        for (const existing of Object.keys(merged)) {
            if (existing.toLowerCase() === key) delete merged[existing]
        }
        merged[key] = value
    })
    const response = await (options.fetchFn ?? fetch)(url, {
        credentials: 'include', ...init, headers: merged,
    })
    init.signal?.throwIfAborted()
    if (response.status === 401) options.onAuthError?.()
    return response
}

/** Returns the unconsumed response, including errors; callers choose their error presentation. */
export function createApiTransport({ apiUrl, ...options }: ApiTransportOptions) {
    return async (path: string, init: RequestInit = {}): Promise<Response> =>
        fetchApiResponse(apiRequestUrl(apiUrl, path), init, options)
}

/** Decode an optional server reason without consuming the response retained on the error. */
export async function apiErrorDetail(response: Response): Promise<string | null> {
    return response.clone().json()
        .then((body: unknown) => typeof body === 'object' && body !== null &&
            'detail' in body && typeof body.detail === 'string' ? body.detail : null)
        .catch(() => null)
}

/** Default feature error wording; callers with a specialized UI can present the raw response. */
export async function requireApiSuccess(response: Response): Promise<Response> {
    if (response.ok) return response
    if (response.status === 401) {
        throw new ApiResponseError('Your session expired — sign in and try again.', 401, response)
    }
    const detail = await apiErrorDetail(response)
    throw new ApiResponseError(detail ?? `Request failed (${response.status}).`, response.status, response)
}
