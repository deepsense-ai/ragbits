/**
 * The skills extension's frontend plugin: the header "skills" button with its panel, and the
 * composer's slash pick.
 *
 * Lives with the extension that owns the `/api/skills` routes; `ragbits-ui build` compiles it into
 * the app bundle, and the server enables it by listing `skills` in `ui.plugins`. Renders nothing
 * until `features.skills` announces personal skills — the extension always ships UI, so the
 * payload is the switch.
 */
import { useCallback, useEffect, useMemo, useState } from 'react'
import { createPortal } from 'react-dom'
import { useChatSelector } from '@ragbits/agui-react'
import type { ChatPlugin, ChatPluginUiContext } from '@ragbits/chat'
import { parseSkillsConfig, SkillsClient, type SkillSummary, type SkillsListing } from './api'
import { SkillPicker } from './SkillPicker'
import { SkillsModal } from './SkillsModal'

function SkillsUi({ ctx }: { ctx: ChatPluginUiContext }) {
    const config = useMemo(() => parseSkillsConfig(ctx.featureConfig), [ctx.featureConfig])
    const client = useMemo(() => new SkillsClient(ctx.apiUrl, ctx.authHeaders, ctx.onAuthError), [ctx.apiUrl, ctx.authHeaders, ctx.onAuthError])
    const [listing, setListing] = useState<SkillsListing | null>(null)
    const [error, setError] = useState<string | null>(null)
    const [busy, setBusy] = useState(false)
    const [open, setOpen] = useState(false)
    const streaming = useChatSelector(ctx.store, (state) => state.connection === 'streaming')

    const reload = useCallback(async () => {
        try {
            setListing(await client.list())
            setError(null)
        } catch (caught) {
            setError(caught instanceof Error ? caught.message : String(caught))
        }
    }, [client])

    useEffect(() => {
        if (!config) return
        let cancelled = false
        client
            .list()
            .then((loaded) => {
                if (!cancelled) setListing(loaded)
            })
            .catch((caught: unknown) => {
                if (!cancelled) setError(caught instanceof Error ? caught.message : String(caught))
            })
        return () => {
            cancelled = true
        }
    }, [config, client])

    const guarded = useCallback(
        async (work: () => Promise<void>) => {
            setBusy(true)
            try {
                await work()
                await reload()
            } finally {
                setBusy(false)
            }
        },
        [reload]
    )

    const exportSkill = useCallback(
        async (skill: SkillSummary) => {
            const blob = await client.exportZip(skill.name)
            const url = URL.createObjectURL(blob)
            const anchor = document.createElement('a')
            anchor.href = url
            anchor.download = `${skill.name}.zip`
            anchor.click()
            URL.revokeObjectURL(url)
        },
        [client]
    )

    if (!config) return null
    return (
        <>
            {ctx.slots.headerActions &&
                createPortal(
                    <button
                        type="button"
                        onClick={() => setOpen(true)}
                        title="Skills"
                        aria-label="Skills"
                        className="rounded-md border border-line bg-surface px-2.5 py-1 font-mono text-[11px] text-ink-muted hover:border-accent hover:text-accent focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
                    >
                        skills
                    </button>,
                    ctx.slots.headerActions
                )}
            {ctx.slots.composerAbove &&
                !ctx.readOnly &&
                listing &&
                createPortal(
                    <SkillPicker skills={listing.skills} disabled={streaming} onSend={(text) => ctx.store.sendMessage(text)} />,
                    ctx.slots.composerAbove
                )}
            {open && (
                <SkillsModal
                    listing={listing}
                    error={error}
                    busy={busy}
                    onClose={() => setOpen(false)}
                    onImportZip={(zip, name) => guarded(async () => void (await client.importZip(zip, name)))}
                    onImportFiles={(name, entries) => guarded(async () => void (await client.importFiles(name, entries)))}
                    onExport={exportSkill}
                    onDelete={(skill) => guarded(() => client.remove(skill.name))}
                />
            )}
        </>
    )
}

const plugin: ChatPlugin = { name: 'skills', Ui: SkillsUi }
export default plugin

export { SkillPicker, invocationText } from './SkillPicker'
export { SkillsModal, SkillsPanel } from './SkillsModal'
export { bundleFromPicked, parseSkillsConfig, SkillsClient, suggestName } from './api'
export type { SkillSummary, SkillsListing, UnavailableBehaviour } from './api'
