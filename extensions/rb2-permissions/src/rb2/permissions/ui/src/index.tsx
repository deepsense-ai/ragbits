/**
 * The permissions extension's frontend plugin. It renders nothing: the administration of scopes,
 * role mappings and user assignments lives in the launcher console (ADR 0107), reached through
 * the launcher's signed relay rather than from inside the chat surface.
 *
 * What stays here is what a scope-aware plugin needs: the parse of `features.permissions` (on,
 * and which scope administration is), and the `/api/permissions` client whose `me()` answers
 * what *this* caller holds — the read a plugin makes before offering an affordance the server
 * would refuse anyway. The catalog itself is never in `/api/config` (it is unauthenticated), so
 * nothing here knows it before that read.
 */
import type { ChatPlugin } from '@ragbits/chat'

/** `features.permissions` — on, and which scope administration is. */
export function parsePermissionsConfig(featureConfig: unknown): { enabled: boolean; adminScope: string } | null {
    const raw = (featureConfig ?? {}) as { enabled?: unknown; admin_scope?: unknown }
    if (raw.enabled !== true || typeof raw.admin_scope !== 'string') return null
    return { enabled: true, adminScope: raw.admin_scope }
}

/** No fold, no renderers, no shell UI — the plugin exists so the id is registered and the
 *  client and config parse ship with the extension that owns the routes. */
const plugin: ChatPlugin = { name: 'permissions' }
export default plugin

export { PermissionsApiError, PermissionsClient } from './client'
export type { MyPermissions, PermissionsClientOptions, RoleMapping, Scope, UserAssignment } from './client'
