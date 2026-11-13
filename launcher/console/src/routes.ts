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

/** The route a path names, legacy `/projects/{name}/...` paths included. */
export const parsePath = (pathname: string): { route: Route } => {
    const segments = pathname.slice(BASE.length).split('/').filter(Boolean).map(decodeURIComponent)
    if (segments[0] === 'projects') {
        const tail = segments[2] ?? ''
        const route: Route = tail === 'annotations' ? tail : tail === 'access' ? 'access-users' : tail === 'scopes' ? 'access-roles' : 'overview'
        return { route }
    }
    const head = segments[0] ?? ''
    const path = `/${segments.join('/')}`
    const route = (Object.keys(ROUTE_PATHS) as Route[]).find((r) => ROUTE_PATHS[r] === path) ?? LEGACY[head] ?? (Object.keys(ROUTE_PATHS) as Route[]).find((r) => ROUTE_PATHS[r] === `/${head}`) ?? 'overview'
    return { route }
}

/** Where an old Access address lives now, or `null` when `pathname` needs no moving. */
export function canonicalPath(pathname: string): string | null {
    const { route } = parsePath(pathname)
    if (!route.startsWith('access-')) return null
    const canonical = `${BASE}${ROUTE_PATHS[route]}`
    return pathname.replace(/\/$/, '') === canonical ? null : canonical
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
