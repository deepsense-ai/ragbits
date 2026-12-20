/** HTTP mechanics shared by feature clients. Endpoint shapes and decoding stay with each feature. */
export interface ApiTransportOptions {
    apiUrl: string
    headers?: Record<string, string>
    /** Called after any 401 response, before the caller sees it. */
    onAuthError?: () => void
    /** Replaces the global `fetch`, e.g. in tests, workers or a server-side runtime. */
    fetchFn?: typeof fetch
}

/** Common base for HTTP failures. A transport failure may have no response. */
export class ApiError extends Error {
    readonly retryAfterSeconds?: number

    constructor(
        message: string,
        readonly status?: number,
        readonly response?: Response,
        readonly detail: string | null = null,
        retryAfterSeconds?: number,
    ) {
        super(message)
        this.name = 'ApiError'
        const retry = response?.headers?.get('Retry-After')?.trim()
        if (retryAfterSeconds !== undefined) this.retryAfterSeconds = retryAfterSeconds
        else if (retry) {
            const seconds = /^\d+$/.test(retry)
                ? Number(retry)
                : Math.max(0, Math.ceil((Date.parse(retry) - Date.now()) / 1000))
            if (Number.isFinite(seconds)) this.retryAfterSeconds = seconds
        }
    }
}

export class ApiResponseError extends ApiError {
    declare readonly status: number
    declare readonly response: Response

    constructor(message: string, status: number, response: Response, detail: string | null = null) {
        super(message, status, response, detail)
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
    options: Omit<ApiTransportOptions, 'apiUrl'> = {},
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
    try {
        const body: unknown = await response.clone().json()
        if (typeof body !== 'object' || body === null || !('detail' in body)) return null
        return typeof body.detail === 'string' && body.detail.trim() ? body.detail : null
    } catch {
        return null
    }
}

/** Default feature error wording; callers with a specialized UI can present the raw response. */
export async function requireApiSuccess(response: Response, message?: string): Promise<Response> {
    if (response.ok) return response
    const detail = await apiErrorDetail(response)
    if (response.status === 401) {
        throw new ApiResponseError('Your session expired — sign in and try again.', 401, response, detail)
    }
    throw new ApiResponseError(message ?? detail ?? `Request failed (${response.status}).`, response.status, response, detail)
}
