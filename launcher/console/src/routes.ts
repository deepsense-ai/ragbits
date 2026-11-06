/**
 * The console's addresses, and the old ones that still resolve. Pure, so a retired URL is a test
 * rather than a hope: Users, User access, Roles and the scopes pages all landed under Access
 * (ADR 0222), and a bookmark to any of them keeps working.
 */
export const BASE = '/admin'

/**
 * The console is one project's console. Every route below is read against the current project —
 * the one the launcher was started for (`root_project`), or the only one registered, or the one
 * picked in the sidebar when several are. `/projects/{name}/...` paths still resolve, so an old
 * bookmark lands on the same page with that project selected; new links carry no project segment.
 */
export type Route = 'overview' | 'analytics' | 'conversations' | 'conversation' | 'reports' | 'vector-store' | 'workflows' | 'simulations' | 'pets' | 'tools' | 'channels' | 'access-users' | 'access-service' | 'access-roles' | 'annotations' | 'plugins'
export const ROUTE_PATHS: Record<Route, string> = { overview: '/', analytics: '/analytics', conversations: '/conversations', conversation: '/conversation', reports: '/reports', 'vector-store': '/vector-store', workflows: '/workflows', simulations: '/simulations', pets: '/pets', tools: '/tools', channels: '/channels', 'access-users': '/access/users', 'access-service': '/access/service-accounts', 'access-roles': '/access/roles', annotations: '/annotations', plugins: '/plugins' }
const LEGACY: Record<string, Route> = { 'business-analytics': 'analytics', admins: 'access-users', users: 'access-users', access: 'access-users', roles: 'access-roles', scopes: 'access-roles' }

/** The route and, for a legacy `/projects/{name}` path, the project it names. */
export const parsePath = (pathname: string): { route: Route; project: string } => {
    const segments = pathname.slice(BASE.length).split('/').filter(Boolean).map(decodeURIComponent)
    if (segments[0] === 'projects') {
        const project = segments[1] ?? ''
        const tail = segments[2] ?? ''
        const route: Route = tail === 'annotations' ? tail : tail === 'access' ? 'access-users' : tail === 'scopes' ? 'access-roles' : 'overview'
        return { route, project }
    }
    const head = segments[0] ?? ''
    const path = `/${segments.join('/')}`
    const route = (Object.keys(ROUTE_PATHS) as Route[]).find((r) => ROUTE_PATHS[r] === path) ?? LEGACY[head] ?? (Object.keys(ROUTE_PATHS) as Route[]).find((r) => ROUTE_PATHS[r] === `/${head}`) ?? 'overview'
    return { route, project: '' }
}

/** Where an old Access address lives now, or `null` when `pathname` needs no moving. */
export function canonicalPath(pathname: string): string | null {
    const { route } = parsePath(pathname)
    if (!route.startsWith('access-')) return null
    const canonical = `${BASE}${ROUTE_PATHS[route]}`
    return pathname.replace(/\/$/, '') === canonical ? null : canonical
}
