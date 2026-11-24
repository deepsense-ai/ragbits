/**
 * The console's addresses, and the old ones that still resolve. Pure, so a retired URL is a test
 * rather than a hope: Users, User access, Roles and the scopes pages all landed under Access
 * (ADR 0222), and a bookmark to any of them keeps working.
 */
export const BASE = '/admin'

/**
 * The console is the launcher's one project's console (ADR 0240), so no route carries a project.
 * `/projects/{name}/...` paths from when it fronted several still resolve to the same page, so an
 * old bookmark keeps working; the name in it selects nothing.
 */
export type Route = 'overview' | 'analytics' | 'conversations' | 'conversation' | 'reports' | 'vector-store' | 'workflows' | 'evaluations' | 'experiments' | 'simulations' | 'pets' | 'tools' | 'subagents' | 'channels' | 'access-users' | 'access-service' | 'access-roles' | 'annotations' | 'plugins' | 'app-config'
export const ROUTE_PATHS: Record<Route, string> = { overview: '/', analytics: '/analytics', conversations: '/conversations', conversation: '/conversation', reports: '/reports', 'vector-store': '/vector-store', workflows: '/workflows', evaluations: '/evaluations', experiments: '/experiments', simulations: '/simulations', pets: '/pets', tools: '/tools', subagents: '/subagents', channels: '/channels', 'access-users': '/access/users', 'access-service': '/access/service-accounts', 'access-roles': '/access/roles', annotations: '/annotations', plugins: '/plugins', 'app-config': '/app-config' }
const LEGACY: Record<string, Route> = { 'business-analytics': 'analytics', admins: 'access-users', users: 'access-users', access: 'access-users', roles: 'access-roles', scopes: 'access-roles' }

/**
 * How a path named its route: by the route's own address, by an address it used to live at (a
 * retired alias, or a `/projects/{name}/...` path), by a deeper path under a route's address, or by
 * nothing (the overview, as the console always fell back).
 */
export type PathMatch = 'exact' | 'legacy' | 'prefix' | 'fallback'

const ROUTES = Object.keys(ROUTE_PATHS) as Route[]
const exactRoute = (path: string): Route | undefined => ROUTES.find((r) => ROUTE_PATHS[r] === path)

/** The route a path names, legacy `/projects/{name}/...` paths included. */
export const parsePath = (pathname: string): { route: Route; match: PathMatch } => {
    const segments = pathname.slice(BASE.length).split('/').filter(Boolean).map(decodeURIComponent)
    if (segments[0] === 'projects') {
        // `/projects/{name}` was the project's home; `/projects/{name}/{page}` that page.
        const tail = segments.slice(2)
        if (tail.length === 0) return { route: 'overview', match: 'legacy' }
        const route = exactRoute(`/${tail.join('/')}`) ?? LEGACY[tail[0]]
        return route ? { route, match: 'legacy' } : { route: 'overview', match: 'fallback' }
    }
    const head = segments[0] ?? ''
    const exact = exactRoute(`/${segments.join('/')}`)
    if (exact) return { route: exact, match: 'exact' }
    if (LEGACY[head]) return { route: LEGACY[head], match: 'legacy' }
    const prefix = exactRoute(`/${head}`)
    return prefix ? { route: prefix, match: 'prefix' } : { route: 'overview', match: 'fallback' }
}

/**
 * Where an old address lives now, or `null` when `pathname` needs no moving: a retired alias
 * (`/business-analytics`, the pre-Access pages) or a `/projects/{name}/...` path moves to its
 * route's own address. Anything else — the route's address, a deeper path under it, an unknown
 * path — is left as it was typed.
 */
export function canonicalPath(pathname: string): string | null {
    const { route, match } = parsePath(pathname)
    if (match !== 'legacy') return null
    const canonical = `${BASE}${ROUTE_PATHS[route]}`
    return pathname.replace(/\/$/, '') === canonical.replace(/\/$/, '') ? null : canonical
}

/**
 * The extensions a page reads from, any one of which makes it worth offering. A page not named here
 * is core's (conversations, tools, sub-agents, channels, plugins, access) and is always there.
 * Reports merges two extensions' records (`rb2-bugreports`, `rb2-feedback`), so either serves it.
 */
export const ROUTE_EXTENSIONS: Partial<Record<Route, readonly string[]>> = {
    analytics: ['analytics'],
    reports: ['bugreports', 'feedback'],
    'vector-store': ['vector_store'],
    workflows: ['workflows'],
    evaluations: ['evaluations'],
    experiments: ['experiments'],
    simulations: ['simulations'],
    pets: ['pets'],
    annotations: ['annotations'],
    // Served by the extension `app.set_app_config(...)` adds (ADR 0279).
    'app-config': ['app_config'],
}

/**
 * Whether `route`'s extension is on in the project. `enabled` is the set the project announced, or
 * `null` when it did not answer (stopped, starting, unreachable): an unknown is not an absence, so
 * nothing is hidden on one.
 */
export const routeAvailable = (route: Route, enabled: ReadonlySet<string> | null): boolean => {
    const needs = ROUTE_EXTENSIONS[route]
    return !needs || enabled === null || needs.some((id) => enabled.has(id))
}
