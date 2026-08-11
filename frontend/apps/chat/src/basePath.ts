/**
 * Directory containing the mounted chat application.
 *
 * The stock server mounts at `/`; the launcher mounts the same build at
 * `/{project}/`. Keeping this calculation independent from Vite's build-time
 * base lets one bundle work in both places.
 */
export function runtimeBasePath(pathname: string): string {
    const normalized = pathname.startsWith('/') ? pathname : `/${pathname}`
    const directory = normalized.endsWith('/')
        ? normalized.slice(0, -1)
        : normalized.replace(/\/[^/]*$/, '')
    return directory === '/' ? '' : directory
}

export function endpointAtBase(basePath: string, endpoint: string): string {
    const base = basePath === '/' ? '' : basePath.replace(/\/$/, '')
    const path = endpoint.startsWith('/') ? endpoint : `/${endpoint}`
    return `${base}${path}`
}
