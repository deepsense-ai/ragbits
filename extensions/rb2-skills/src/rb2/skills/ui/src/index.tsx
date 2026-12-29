/**
 * The skills extension's frontend plugin: the "Skills" workspace entry with its panel, and the
 * composer's slash pick — above the composer, inside its bar beside the text box, or (`picker:
 * "off"`) only through the `/` menu, as `features.skills.picker` says.
 *
 * Lives with the extension that owns the `/api/skills` routes; `ragbits-ui build` compiles it into
 * the app bundle, and the server enables it by listing `skills` in `ui.plugins`. Renders nothing
 * until `features.skills` announces personal skills — the extension always ships UI, so the
 * payload is the switch.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { useChatSelector } from '@ragbits/agui-react'
import { ShellSurface, WorkspaceItem, WorkspacePortal, type ChatPlugin, type ChatPluginUiContext } from '@ragbits/chat'
import { parseSkillsConfig, renameRefusal, SkillsClient, type CompanySkill, type SkillSummary, type SkillsListing } from './api'
import { WithTip } from './controls'
import { SkillEditor, type EditorTarget, type SkillEditorState } from './SkillEditor'
import { SkillPicker, slashCommandsOf } from './SkillPicker'
import { type SkillNamespace, type SkillPageTarget } from './SkillPage'
import { SkillsPanel, tabLabel, tabSubtitle, type SkillsTab } from './SkillsPanel'

const NO_DRAFT: SkillEditorState = { name: '', text: '', files: {}, saveable: false, problem: null, dirty: false, discard: () => {} }

function SkillsUi({ ctx }: { ctx: ChatPluginUiContext }) {
    const config = useMemo(() => parseSkillsConfig(ctx.featureConfig), [ctx.featureConfig])
    const client = useMemo(() => new SkillsClient(ctx.apiUrl, ctx.authHeaders, ctx.onAuthError), [ctx.apiUrl, ctx.authHeaders, ctx.onAuthError])
    const [listing, setListing] = useState<SkillsListing | null>(null)
    const [error, setError] = useState<string | null>(null)
    const [company, setCompany] = useState<CompanySkill[] | null>(null)
    const [companyFailed, setCompanyFailed] = useState(false)
    const companyShown = useRef(false)
    const [busy, setBusy] = useState(false)
    const [open, setOpen] = useState(false)
    const [tab, setTab] = useState<SkillsTab>('marketplace')
    const [page, setPage] = useState<SkillPageTarget | null>(null)
    const [editing, setEditing] = useState<EditorTarget | null>(null)
    const [draft, setDraft] = useState<SkillEditorState>(NO_DRAFT)
    const [leaving, setLeaving] = useState(false)
    const [saveError, setSaveError] = useState<string | null>(null)
    const streaming = useChatSelector(ctx.store, (state) => state.connection === 'streaming')

    const reload = useCallback(async () => {
        try {
            setListing(await client.list())
            if (companyShown.current) setCompany(await client.listCompany())
            setError(null)
        } catch (caught) {
            setError(caught instanceof Error ? caught.message : String(caught))
        }
    }, [client])

    // The panel asks for the company list when it opens and on each tab; later reloads keep it fresh.
    const showCompany = useCallback(() => {
        companyShown.current = true
        setCompanyFailed(false)
        client.listCompany().then(setCompany, (caught: unknown) => {
            setCompanyFailed(true)
            setError(caught instanceof Error ? caught.message : String(caught))
        })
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

    // The composer's slash menu: typing `/` offers the same skills the picker lists.
    const { setSlashCommands } = ctx
    useEffect(() => {
        if (!listing) return
        setSlashCommands(slashCommandsOf(listing.skills))
        return () => setSlashCommands(undefined)
    }, [listing, setSlashCommands])

    const guarded = useCallback(
        async <T,>(work: () => Promise<T>): Promise<T> => {
            setBusy(true)
            try {
                return await work()
            } finally {
                await reload()
                setBusy(false)
            }
        },
        [reload]
    )

    const download = useCallback(
        async (namespace: SkillNamespace, name: string) => {
            const blob = await client.exportZip(namespace === 'company' ? `company/${name}` : name)
            const url = URL.createObjectURL(blob)
            const anchor = document.createElement('a')
            anchor.href = url
            anchor.download = `${name}.zip`
            anchor.click()
            URL.revokeObjectURL(url)
        },
        [client]
    )

    const editCompany = useCallback(
        async (skill: CompanySkill) => {
            const copy = await guarded(() => client.editCompany(skill.name))
            setSaveError(null)
            setDraft(NO_DRAFT)
            setEditing({ kind: 'edit', skill: copy })
        },
        [client, guarded]
    )

    const openEditor = useCallback(
        (target: EditorTarget) => {
            setSaveError(null)
            setDraft(NO_DRAFT)
            setEditing(target)
            if (target.kind === 'edit' && !companyShown.current) showCompany()
        },
        [showCompany]
    )
    const closeEditor = useCallback(() => {
        setLeaving(false)
        setDraft(NO_DRAFT)
        setEditing(null)
    }, [])
    // Closing with unsaved changes asks first, in a small modal over the drawer.
    const askToClose = useCallback(() => {
        if (draft.dirty) setLeaving(true)
        else closeEditor()
    }, [draft.dirty, closeEditor])
    const checkPublish = useCallback((name: string) => client.checkPublish(name), [client])
    const loadSkill = useCallback((skill: SkillSummary) => client.get(skill.name, skill.namespace), [client])
    const loadPage = useCallback((namespace: SkillNamespace, name: string) => client.get(name, namespace), [client])
    const loadFile = useCallback((namespace: SkillNamespace, name: string, path: string) => client.getFile(namespace, name, path), [client])
    const saveDraft = useCallback(async () => {
        setSaveError(null)
        const newName = draft.name.trim()
        const name = editing?.kind === 'edit' ? editing.skill.name : newName
        try {
            const saved = await guarded(() =>
                client.save(name, draft.text, {
                    files: draft.files,
                    newName,
                    baseRevision: editing?.kind === 'edit' ? draft.revision : null,
                    create: editing?.kind === 'new',
                })
            )
            // A renamed skill's page follows it to its new name.
            if (saved.name !== name) setPage((shown) => (shown?.namespace === 'personal' && shown.name === name ? { ...shown, name: saved.name } : shown))
            closeEditor()
        } catch (caught) {
            setSaveError(caught instanceof Error ? caught.message : String(caught))
        }
    }, [client, draft, editing, guarded, closeEditor])
    const editorFile = useMemo(() => {
        if (editing === null || editing.kind === 'new') return undefined
        const { namespace, name } = editing.skill
        return (path: string) => client.getFile(namespace, name, path)
    }, [client, editing])

    if (!config) return null
    // In the composer's bar when asked for and the host has one; above it otherwise.
    const pickerHome =
        config.picker === 'off' ? null : config.picker === 'composer' ? (ctx.slots.composerBar ?? ctx.slots.composerAbove) : ctx.slots.composerAbove
    const inBar = pickerHome !== null && pickerHome === ctx.slots.composerBar
    const editorTitle = editing === null ? '' : editing.kind === 'new' ? 'New skill' : editing.kind === 'edit' ? `Edit ${editing.skill.name}` : editing.skill.name
    const blockedSave = !draft.saveable && draft.problem != null && !busy
    // Until the company list arrives the editor cannot tell a copy, which keeps its name, from any other skill.
    const nameLocked = editing?.kind !== 'edit' ? null : company === null && !companyFailed ? 'Checking…' : renameRefusal(editing.skill, company)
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
                    onPress={() => {
                        setTab('marketplace')
                        setPage(null)
                        setOpen(true)
                    }}
                />
            </WorkspacePortal>
            {pickerHome &&
                !ctx.readOnly &&
                listing &&
                createPortal(
                    <SkillPicker
                        skills={listing.skills}
                        disabled={streaming}
                        placement={inBar ? 'composer' : 'above'}
                        onSend={(text) => ctx.store.sendMessage(text)}
                    />,
                    pickerHome
                )}
            <ShellSurface
                shell={ctx.shell}
                kind="panel"
                id="skills.panel"
                size="wide"
                open={open}
                onClose={() => setOpen(false)}
                title={
                    page ? (
                        <button
                            type="button"
                            onClick={() => setPage(null)}
                            aria-label={`Back to ${tabLabel(page.from)}`}
                            className="text-sm font-medium text-accent hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
                            data-testid="skill-page-back"
                        >
                            <span aria-hidden="true">←</span> {tabLabel(page.from)}
                        </button>
                    ) : (
                        'Skills'
                    )
                }
                subtitle={page ? undefined : tabSubtitle(tab, config.publishing, config.ui)}
                dismissable={!busy}
                testId="skills-panel"
            >
                <SkillsPanel
                    listing={listing}
                    error={error}
                    busy={busy}
                    onImportZip={(zip, name) => guarded(() => client.importZip(zip, name))}
                    onImportFiles={(name, entries) => guarded(() => client.importFiles(name, entries))}
                    onEdit={openEditor}
                    publishing={config.publishing}
                    company={company}
                    companyFailed={companyFailed}
                    onShowCompany={showCompany}
                    onPublish={(name, notes) => guarded(() => client.publish(name, notes))}
                    onCheckPublish={checkPublish}
                    onEditCompany={editCompany}
                    onSetAdded={(skill, added) => guarded(() => client.setAdded(skill.name, added))}
                    tab={tab}
                    onTabChange={setTab}
                    ui={config.ui}
                    page={page}
                    onPageChange={setPage}
                    onLoadSkill={loadPage}
                    onLoadFile={loadFile}
                    onExportSkill={download}
                    onDelete={(skill) => guarded(() => client.remove(skill.name))}
                    onPull={(name) => guarded(() => client.pull(name)).then(() => undefined)}
                    onFork={(namespace, name, newName) => guarded(() => client.fork(namespace, name, newName)).then(() => undefined)}
                    shell={ctx.shell}
                />
            </ShellSurface>
            {/* The editor is a drawer over the panel: the list stays in view, Esc closes the drawer alone. */}
            <ShellSurface
                shell={ctx.shell}
                kind="drawer"
                id="skills.editor"
                size="wide"
                open={editing !== null}
                onClose={askToClose}
                title={editorTitle}
                subtitle={editing?.kind === 'view' ? 'Shipped with this agent; make a copy to change it.' : undefined}
                dismissable={!busy}
                testId="skills-editor"
                footer={
                    editing?.kind === 'view' ? undefined : (
                        <div className="flex items-center gap-3">
                            {draft.dirty && (
                                <>
                                    <span className="flex items-center gap-2 text-sm text-ink-muted" data-testid="skill-unsaved">
                                        <span aria-hidden="true" className="size-2 rounded-full bg-accent" />
                                        Unsaved changes
                                    </span>
                                    <button type="button" className="agui-button" data-variant="bordered" onClick={draft.discard} disabled={busy} data-testid="skill-discard">
                                        Discard
                                    </button>
                                </>
                            )}
                            <span className="ml-auto">
                                {blockedSave ? (
                                    <WithTip text={`Nothing to save yet: ${draft.problem}`} testId="skill-save-reason">
                                        {(describedBy) => (
                                            <button
                                                type="button"
                                                className="agui-button cursor-not-allowed opacity-50"
                                                data-variant="solid"
                                                aria-disabled="true"
                                                aria-describedby={describedBy}
                                                onClick={(event) => event.preventDefault()}
                                                data-testid="skill-save"
                                            >
                                                {editing?.kind === 'new' ? 'Create skill' : 'Save'}
                                            </button>
                                        )}
                                    </WithTip>
                                ) : (
                                    <button type="button" className="agui-button" data-variant="solid" onClick={() => void saveDraft()} disabled={busy || !draft.saveable} data-testid="skill-save">
                                        {editing?.kind === 'new' ? 'Create skill' : 'Save'}
                                    </button>
                                )}
                            </span>
                        </div>
                    )
                }
            >
                {editing && (
                    <SkillEditor
                        key={editing.kind === 'new' ? `new:${editing.seed ?? ''}` : `${editing.kind}:${editing.skill.namespace}/${editing.skill.name}`}
                        target={editing}
                        load={loadSkill}
                        error={saveError}
                        onStateChange={setDraft}
                        loadFile={editorFile}
                        nameLocked={nameLocked}
                        onCopy={(seed) => openEditor({ kind: 'new', seed })}
                        ui={config.ui}
                    />
                )}
            </ShellSurface>
            <ShellSurface
                shell={ctx.shell}
                kind="modal"
                id="skills.editor.leave"
                open={leaving}
                onClose={() => setLeaving(false)}
                title="Leave without saving?"
                testId="skills-leave"
                footer={
                    <div className="flex items-center justify-end gap-2">
                        <button type="button" className="agui-button" data-variant="bordered" onClick={closeEditor} data-testid="skill-leave-discard">
                            Discard changes
                        </button>
                        <button type="button" className="agui-button" data-variant="solid" onClick={() => setLeaving(false)} data-testid="skill-keep-editing">
                            Keep editing
                        </button>
                    </div>
                }
            >
                <p className="text-sm text-ink-muted">Your changes to {draft.name || 'this skill'} are not saved.</p>
            </ShellSurface>
        </>
    )
}

const plugin: ChatPlugin = { name: 'skills', Ui: SkillsUi }
export default plugin

export { SkillPicker, invocationText, slashCommandsOf } from './SkillPicker'
export type { SkillPickerProps } from './SkillPicker'
export { SkillsPanel, tabLabel, tabSubtitle } from './SkillsPanel'
export { SkillPage } from './SkillPage'
export type { SkillNamespace, SkillPageProps, SkillPageTarget } from './SkillPage'
export type { SkillsPanelProps, SkillsTab } from './SkillsPanel'
export { SkillEditor } from './SkillEditor'
export type { EditorTarget, SkillEditorProps, SkillEditorState } from './SkillEditor'
export { readSkillMd, writeSkillMd } from './frontmatter'
export type { InvocationMode, SkillDocument, SkillFields } from './frontmatter'
export { bundleFromPicked, clientCommand, composeSkillMd, DEFAULT_UI_TEXT, parseSkillsConfig, skillTemplate, SkillsClient, suggestName } from './api'
export type { CompanySkill, PickerPlacement, SkillClientRow, SkillFile, SkillsUiText, SkillDetail, SkillSummary, SkillsListing, UnavailableBehaviour } from './api'
