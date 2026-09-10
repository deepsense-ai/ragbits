/**
 * The settings extension's frontend plugin: the header gear button and its dialog.
 *
 * Lives with the extension that owns the `/api/settings` routes; `ragbits-ui build` compiles it into
 * the app bundle, and the server enables it by listing `settings` in `ui.plugins`.
 *
 * The plugin is always *enabled* (the extension always ships UI) but renders nothing until the
 * server publishes a form — `features.settings` is `{}` for an app that declared none, which is the
 * signal that this server has no settings to offer.
 */
import { useCallback, useEffect, useMemo, useState } from 'react'
import { createPortal } from 'react-dom'
import type { ChatPlugin, ChatPluginUiContext } from '@ragbits/chat'
import { parseSettingsConfig } from './schema'
import { SettingsModal } from './SettingsModal'

async function readSettings(
    apiUrl: string,
    headers: Record<string, string> | undefined,
    onAuthError: () => void
): Promise<Record<string, unknown>> {
    const response = await fetch(`${apiUrl.replace(/\/$/, '')}/api/settings`, {
        credentials: 'include',
        headers,
    })
    if (response.status === 401) {
        onAuthError()
        return {}
    }
    if (!response.ok) return {}
    const payload = (await response.json()) as { values?: unknown }
    return typeof payload.values === 'object' && payload.values !== null
        ? (payload.values as Record<string, unknown>)
        : {}
}

function SettingsUi({ ctx }: { ctx: ChatPluginUiContext }) {
    const form = useMemo(() => parseSettingsConfig(ctx.featureConfig), [ctx.featureConfig])
    const [open, setOpen] = useState(false)
    const [saved, setSaved] = useState<Record<string, unknown>>({})
    // `SettingsModal` seeds its form state in a `useState` initializer, which runs once when the
    // dialog mounts. Opening the gear before this fetch resolved therefore snapshotted `{}` — the
    // schema defaults — and the later `saved` update could never reach it, so pressing Save wrote
    // those defaults over whatever the user actually had stored. Mounting only once the read has
    // settled is what makes that initializer see real data.
    const [loaded, setLoaded] = useState(false)

    // Load once the feature is known to be on, not on open: the dialog then renders the user's
    // real values immediately instead of flashing the schema defaults first.
    useEffect(() => {
        if (!form) return
        let cancelled = false
        readSettings(ctx.apiUrl, ctx.authHeaders, ctx.onAuthError)
            .then((values) => {
                if (!cancelled) setSaved(values)
            })
            .catch(() => {
                /* keep the schema defaults — the panel still works, it just starts empty */
            })
            .finally(() => {
                // Ready on failure too, or a server that cannot answer would leave the gear
                // permanently inert. Defaults are the documented fallback; being unable to open
                // the panel at all is not.
                if (!cancelled) setLoaded(true)
            })
        return () => {
            cancelled = true
        }
    }, [form, ctx.apiUrl, ctx.authHeaders, ctx.onAuthError])

    const save = useCallback(
        async (values: Record<string, unknown>) => {
            const response = await fetch(`${ctx.apiUrl.replace(/\/$/, '')}/api/settings`, {
                method: 'PUT',
                credentials: 'include',
                headers: { 'content-type': 'application/json', ...ctx.authHeaders },
                body: JSON.stringify({ values }),
            })
            if (response.status === 401) {
                ctx.onAuthError()
                throw new Error('Your session expired — sign in and try again.')
            }
            if (!response.ok) {
                // The server validates against the declared form; surfacing its reason is far more
                // useful than "something went wrong" when a field is the wrong shape.
                const detail = await response
                    .json()
                    .then((body: { detail?: unknown }) =>
                        typeof body.detail === 'string' ? body.detail : null
                    )
                    .catch(() => null)
                throw new Error(detail ?? `Save failed (${response.status}).`)
            }
            setSaved(values)
        },
        [ctx]
    )

    if (!form) return null
    return (
        <>
            {ctx.slots.headerActions &&
                createPortal(
                    <button
                        type="button"
                        onClick={() => setOpen(true)}
                        title="Settings"
                        aria-label="Settings"
                        className="rounded-md border border-line bg-surface px-2.5 py-1 font-mono text-[11px] text-ink-muted hover:border-accent hover:text-accent focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
                    >
                        settings
                    </button>,
                    ctx.slots.headerActions
                )}
            {open && !loaded && (
                <div
                    role="dialog"
                    aria-modal="true"
                    aria-busy="true"
                    aria-label="Settings"
                    className="fixed inset-0 z-50 flex items-center justify-center bg-black/40"
                    onClick={() => setOpen(false)}
                >
                    <p className="rounded-lg border border-line bg-paper px-6 py-5 text-sm text-ink-muted">
                        Loading your settings…
                    </p>
                </div>
            )}
            {open && loaded && (
                <SettingsModal
                    form={form}
                    saved={saved}
                    onSave={save}
                    onClose={() => setOpen(false)}
                />
            )}
        </>
    )
}

const plugin: ChatPlugin = { name: 'settings', Ui: SettingsUi }
export default plugin

export { SettingsForm, SettingsModal } from "./SettingsModal"
export { parseSettingsConfig } from "./schema"
export type { SettingsField } from "./schema"
