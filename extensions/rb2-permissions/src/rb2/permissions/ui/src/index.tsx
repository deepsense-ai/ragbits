/**
 * The permissions extension's frontend plugin: the header "permissions" button and the admin
 * panel behind it. Lives with the extension that owns the `/api/permissions` routes;
 * `ragbits-ui build` compiles it into the app bundle, and the server enables it by listing
 * `permissions` in `ui.plugins`.
 *
 * The button is offered only to a caller the server says holds the admin scope — read from
 * `/api/permissions/me` once the feature is known to be on. Everyone else sees nothing: an
 * affordance whose routes would 403 is worse than no affordance. The catalog itself is never in
 * `/api/config` (it is unauthenticated), so nothing here renders before that read.
 */
import { useEffect, useMemo, useState } from 'react'
import { createPortal } from 'react-dom'
import type { ChatPlugin, ChatPluginUiContext } from '@ragbits/chat'
import { PermissionsClient } from './client'
import { PermissionsAdmin } from './PermissionsAdmin'

/** `features.permissions` — on, and which scope the panel is for. */
export function parsePermissionsConfig(featureConfig: unknown): { enabled: boolean; adminScope: string } | null {
    const raw = (featureConfig ?? {}) as { enabled?: unknown; admin_scope?: unknown }
    if (raw.enabled !== true || typeof raw.admin_scope !== 'string') return null
    return { enabled: true, adminScope: raw.admin_scope }
}

function PermissionsUi({ ctx }: { ctx: ChatPluginUiContext }) {
    const config = useMemo(() => parsePermissionsConfig(ctx.featureConfig), [ctx.featureConfig])
    const client = useMemo(
        () => new PermissionsClient({ baseUrl: ctx.apiUrl, headers: ctx.authHeaders, onAuthError: ctx.onAuthError }),
        [ctx.apiUrl, ctx.authHeaders, ctx.onAuthError]
    )
    const [admin, setAdmin] = useState(false)
    const [open, setOpen] = useState(false)

    useEffect(() => {
        if (!config) return
        let cancelled = false
        client
            .me()
            .then((me) => {
                if (!cancelled) setAdmin(me.admin)
            })
            .catch(() => {
                /* not an administrator as far as this widget can tell — offer nothing */
            })
        return () => {
            cancelled = true
        }
    }, [config, client])

    if (!config || !admin) return null
    return (
        <>
            {ctx.slots.headerActions &&
                createPortal(
                    <button
                        type="button"
                        onClick={() => setOpen(true)}
                        title="Permissions"
                        aria-label="Permissions"
                        className="rounded-md border border-line bg-surface px-2.5 py-1 font-mono text-[11px] text-ink-muted hover:border-accent hover:text-accent focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
                    >
                        permissions
                    </button>,
                    ctx.slots.headerActions
                )}
            {open && <PermissionsAdmin client={client} onClose={() => setOpen(false)} />}
        </>
    )
}

const plugin: ChatPlugin = { name: 'permissions', Ui: PermissionsUi }
export default plugin

export { PermissionsAdmin, PermissionsPanel, RolesTab, ScopePicker, ScopesTab, UsersTab } from './PermissionsAdmin'
export { PermissionsApiError, PermissionsClient } from './client'
export type { MyPermissions, PermissionsClientOptions, RoleMapping, Scope, UserAssignment } from './client'
