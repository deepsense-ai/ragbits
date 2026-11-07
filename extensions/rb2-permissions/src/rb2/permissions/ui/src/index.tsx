/**
 * The permissions extension's frontend plugin. The administration of scopes, role mappings and
 * user assignments lives in the launcher console (ADR 0107), reached through the launcher's
 * signed relay rather than from inside the chat surface — so the one thing the plugin draws is
 * the way there: an *Admin console* workspace entry (ADR 0142), a link out, offered when the
 * application published where the console is (`ui.console_url`) and this caller holds the admin
 * scope. The console signs its operators in on its own terms; the scope only decides who is shown
 * the door.
 *
 * What else lives here is what a scope-aware plugin needs: the parse of `features.permissions`
 * (on, and which scope administration is), and the `/api/permissions` client whose `me()` answers
 * what *this* caller holds — the read a plugin makes before offering an affordance the server
 * would refuse anyway. The catalog itself is never in `/api/config` (it is unauthenticated), so
 * nothing here knows it before that read.
 */
import { useMemo } from 'react'
import { WorkspaceItem, WorkspacePortal, type ChatPlugin, type ChatPluginUiContext } from '@ragbits/chat'

/** `features.permissions` — on, which scope administration is, and whether the *Admin console*
 *  entry is offered (on unless the application turned it off, ADR 0248). */
export function parsePermissionsConfig(
    featureConfig: unknown
): { enabled: boolean; adminScope: string; workspaceEntry: boolean } | null {
    const raw = (featureConfig ?? {}) as { enabled?: unknown; admin_scope?: unknown; workspace_entry?: unknown }
    if (raw.enabled !== true || typeof raw.admin_scope !== 'string') return null
    return { enabled: true, adminScope: raw.admin_scope, workspaceEntry: raw.workspace_entry !== false }
}

function PermissionsUi({ ctx }: { ctx: ChatPluginUiContext }) {
    const config = useMemo(() => parsePermissionsConfig(ctx.featureConfig), [ctx.featureConfig])
    const consoleUrl = ctx.uiConfig.consoleUrl
    // The widget read the caller's standing once for every plugin (`ctx.scopes`); unknown reads
    // as not held — the link is a convenience, not the only way in.
    const admin = config !== null && (ctx.scopes?.includes(config.adminScope) ?? false)

    if (!config || !config.workspaceEntry || !consoleUrl || !admin) return null
    // A relative `console_url` is relative to the launcher that serves the API, not to whatever
    // page embeds the widget. `apiUrl` itself may be relative — a same-origin host hands the
    // widget `''` — and a relative base is not a URL, so it is resolved against the page first.
    const href = new URL(consoleUrl, new URL(ctx.apiUrl || '/', window.location.href)).toString()
    return (
        <WorkspacePortal ctx={ctx}>
            <WorkspaceItem icon="compass" label="Admin console" href={href} testId="permissions-console-link" />
        </WorkspacePortal>
    )
}

/** No fold, no renderers — the plugin exists so the id is registered, the client and config
 *  parse ship with the extension that owns the routes, and the console link has a home. */
const plugin: ChatPlugin = { name: 'permissions', Ui: PermissionsUi }
export default plugin

export { PermissionsApiError, PermissionsClient } from './client'
export type { MyPermissions, PermissionsClientOptions, RoleMapping, Scope, UserAssignment } from './client'
