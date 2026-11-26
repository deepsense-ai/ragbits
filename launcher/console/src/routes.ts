export const BASE = '/admin'

export type Route = 'overview' | 'analytics' | 'conversations' | 'conversation' | 'reports' | 'vector-store' | 'workflows' | 'evaluations' | 'experiments' | 'simulations' | 'pets' | 'tools' | 'subagents' | 'channels' | 'access-users' | 'access-service' | 'access-roles' | 'annotations' | 'plugins' | 'app-config'
export const ROUTE_PATHS: Record<Route, string> = { overview: '/', analytics: '/analytics', conversations: '/conversations', conversation: '/conversation', reports: '/reports', 'vector-store': '/vector-store', workflows: '/workflows', evaluations: '/evaluations', experiments: '/experiments', simulations: '/simulations', pets: '/pets', tools: '/tools', subagents: '/subagents', channels: '/channels', 'access-users': '/access/users', 'access-service': '/access/service-accounts', 'access-roles': '/access/roles', annotations: '/annotations', plugins: '/plugins', 'app-config': '/app-config' }
const routes = Object.keys(ROUTE_PATHS) as Route[]

export function parsePath(pathname: string): Route {
    const segments = pathname.slice(BASE.length).split('/').filter(Boolean)
    return routes.find(route => ROUTE_PATHS[route] === '/' + segments.join('/'))
        ?? routes.find(route => ROUTE_PATHS[route] === '/' + segments[0])
        ?? 'overview'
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
