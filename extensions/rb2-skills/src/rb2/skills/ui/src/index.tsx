/**
 * The skills extension's frontend plugin: the "Skills" workspace entry with its panel, and the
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
import { ShellSurface, WorkspaceItem, WorkspacePortal, type ChatPlugin, type ChatPluginUiContext } from '@ragbits/chat'
import { parseSkillsConfig, SkillsClient, type SkillSummary, type SkillsListing } from './api'
import { SkillPicker } from './SkillPicker'
import { SkillsPanel } from './SkillsPanel'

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
    const personalCount = listing?.skills.filter((skill) => skill.namespace === 'personal').length
    return (
        <>
            {/* The rail while it is up, the header's overflow menu otherwise — reachable at every width. */}
            <WorkspacePortal ctx={ctx}>
                <WorkspaceItem
                    icon="bookmark"
                    label="Skills"
                    badge={personalCount || undefined}
                    testId="skills-workspace-item"
                    onPress={() => setOpen(true)}
                />
            </WorkspacePortal>
            {ctx.slots.composerAbove &&
                !ctx.readOnly &&
                listing &&
                createPortal(
                    <SkillPicker skills={listing.skills} disabled={streaming} onSend={(text) => ctx.store.sendMessage(text)} />,
                    ctx.slots.composerAbove
                )}
            <ShellSurface
                shell={ctx.shell}
                kind="panel"
                id="skills.panel"
                open={open}
                onClose={() => setOpen(false)}
                title="Skills"
                subtitle="Bundles the agent can follow: shipped with it, or imported by you."
                dismissable={!busy}
                testId="skills-panel"
            >
                <SkillsPanel
                    listing={listing}
                    error={error}
                    busy={busy}
                    onImportZip={(zip, name) => guarded(async () => void (await client.importZip(zip, name)))}
                    onImportFiles={(name, entries) => guarded(async () => void (await client.importFiles(name, entries)))}
                    onExport={exportSkill}
                    onDelete={(skill) => guarded(() => client.remove(skill.name))}
                />
            </ShellSurface>
        </>
    )
}

const plugin: ChatPlugin = { name: 'skills', Ui: SkillsUi }
export default plugin

export { SkillPicker, invocationText } from './SkillPicker'
export { SkillsPanel } from './SkillsPanel'
export type { SkillsPanelProps } from './SkillsPanel'
export { bundleFromPicked, parseSkillsConfig, SkillsClient, suggestName } from './api'
export type { SkillSummary, SkillsListing, UnavailableBehaviour } from './api'
