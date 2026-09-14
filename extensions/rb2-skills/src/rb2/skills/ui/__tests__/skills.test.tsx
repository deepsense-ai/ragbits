import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ChatStore } from '@ragbits/agui'
import { ShellSurfaces, type ChatPluginUiContext } from '@ragbits/chat'
import { bundleFromPicked, composeSkillMd, parseSkillsConfig, SKILL_TEMPLATE, suggestName, type SkillDetail, type SkillSummary } from '../src/api'
import plugin from '../src/index'
import { SkillEditor, type SkillEditorState } from '../src/SkillEditor'
import { invocationText, SkillPicker } from '../src/SkillPicker'
import { SkillsPanel } from '../src/SkillsPanel'

afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
})

const skill = (over: Partial<SkillSummary>): SkillSummary => ({
    namespace: 'personal',
    name: 'refund',
    menu_name: 'refund',
    description: 'When money is owed.',
    when_to_use: null,
    argument_hint: '[order]',
    arguments: [],
    mode: 'both',
    user_invocable: true,
    model_invocable: true,
    unavailable: [],
    files: [],
    unknown_fields: [],
    revision: 'r1',
    ...over,
})

describe('parseSkillsConfig', () => {
    it('mounts only when the server announces personal skills', () => {
        expect(parseSkillsConfig(undefined)).toBeNull()
        expect(parseSkillsConfig({})).toBeNull()
        expect(parseSkillsConfig({ personal: true, format: 'f', limits: { max_personal_skills: 3 } })?.limits?.max_personal_skills).toBe(3)
    })
})

describe('bundleFromPicked / suggestName', () => {
    it('names a bundle after its one wrapping directory and strips it from the paths', () => {
        const bundle = bundleFromPicked([
            { relativePath: 'my-skill/SKILL.md', content_base64: 'a' },
            { relativePath: 'my-skill/references/x.md', content_base64: 'b' },
        ])
        expect(bundle.name).toBe('my-skill')
        expect(bundle.entries.map((e) => e.path)).toEqual(['SKILL.md', 'references/x.md'])
        expect(bundleFromPicked([{ relativePath: 'SKILL.md', content_base64: 'a' }]).name).toBeNull()
    })
    it('suggests a name the format accepts', () => {
        expect(suggestName('My Skill (v2).zip')).toBe('my-skill-v2')
    })
    it('reassembles a shipped skill as text the parser reads back', () => {
        const text = composeSkillMd({ description: 'The house style.', 'user-invocable': false, arguments: ['a', 'b'], hooks: { x: 1 } }, 'Be brief.\n\n')
        expect(text).toBe('---\ndescription: "The house style."\nuser-invocable: false\narguments: ["a", "b"]\n---\n\nBe brief.\n')
        expect(composeSkillMd({}, 'Body')).toBe('Body\n')
    })
})

describe('SkillPicker', () => {
    it('lists user-invocable skills only and sends the slash invocation with arguments', () => {
        const onSend = vi.fn()
        render(
            <SkillPicker
                skills={[skill({}), skill({ name: 'hidden', menu_name: 'hidden', user_invocable: false, mode: 'agent' })]}
                onSend={onSend}
            />
        )
        fireEvent.click(screen.getByRole('button', { name: /skills/ }))
        expect(screen.queryByText('/hidden')).toBeNull()
        fireEvent.click(screen.getByRole('option', { name: /refund/ }))
        const input = screen.getByRole('textbox', { name: 'Arguments for refund' })
        expect(input).toHaveAttribute('placeholder', '[order]')
        fireEvent.change(input, { target: { value: '  A-42 ' } })
        fireEvent.keyDown(input, { key: 'Enter' })
        expect(onSend).toHaveBeenCalledWith('/refund A-42')
    })

    it('renders nothing when no skill is user-invocable, and qualifies a clashing name', () => {
        const { container } = render(<SkillPicker skills={[skill({ user_invocable: false })]} onSend={() => {}} />)
        expect(container).toBeEmptyDOMElement()
        expect(invocationText(skill({ menu_name: 'personal/refund' }), '')).toBe('/personal/refund')
    })
})

describe('SkillsPanel', () => {
    it('shows what will not run, and offers edit, export and delete on personal skills only', async () => {
        const onDelete = vi.fn().mockResolvedValue(undefined)
        const onEdit = vi.fn()
        render(
            <SkillsPanel
                listing={{
                    format: 'claude-code-skills-2026-09',
                    limits: { max_personal_skills: 10, max_bundle_bytes: 1, max_bundle_files: 1 },
                    skills: [
                        skill({
                            unavailable: [
                                { kind: 'hooks', detail: 'frontmatter hooks (PreToolUse) are not registered', executes: true },
                                { kind: 'model', detail: '`model: x` is not applied', executes: false },
                            ],
                            files: [{ path: 'scripts/run.sh', content_type: 'text/x-shellscript', size: 10 }],
                        }),
                        skill({ namespace: 'shipped', name: 'house', menu_name: 'house', mode: 'agent', user_invocable: false }),
                    ],
                }}
                error={null}
                busy={false}
                onImportZip={vi.fn()}
                onImportFiles={vi.fn()}
                onExport={vi.fn()}
                onDelete={onDelete}
                onEdit={onEdit}
            />
        )
        expect(screen.getByText(/Not run here: frontmatter hooks/)).toBeInTheDocument()
        expect(screen.getByText(/Not applied: `model: x`/)).toBeInTheDocument()
        expect(screen.getByText(/invoked by agent only/)).toBeInTheDocument()
        expect(screen.getByRole('button', { name: 'Export refund' })).toBeInTheDocument()
        expect(screen.queryByRole('button', { name: 'Export house' })).toBeNull()
        expect(screen.queryByRole('button', { name: 'Edit house' })).toBeNull()
        fireEvent.click(screen.getByRole('button', { name: 'View house' }))
        expect(onEdit).toHaveBeenLastCalledWith({ kind: 'view', skill: expect.objectContaining({ name: 'house' }) })
        fireEvent.click(screen.getByRole('button', { name: 'Edit refund' }))
        expect(onEdit).toHaveBeenLastCalledWith({ kind: 'edit', skill: expect.objectContaining({ name: 'refund' }) })
        fireEvent.click(screen.getByRole('button', { name: /New skill/ }))
        expect(onEdit).toHaveBeenLastCalledWith({ kind: 'new' })
        fireEvent.click(screen.getByRole('button', { name: 'Delete refund' }))
        fireEvent.click(screen.getByRole('button', { name: 'Confirm delete refund' }))
        await waitFor(() => expect(onDelete).toHaveBeenCalledWith(expect.objectContaining({ name: 'refund' })))
    })
})

describe('SkillsPanel empty state', () => {
    it('invites the first skill with the same actions the header shows later', () => {
        const onEdit = vi.fn()
        render(
            <SkillsPanel
                listing={{ format: 'f', limits: { max_personal_skills: 10, max_bundle_bytes: 1, max_bundle_files: 1 }, skills: [] }}
                error={null}
                busy={false}
                onImportZip={vi.fn()}
                onImportFiles={vi.fn()}
                onExport={vi.fn()}
                onDelete={vi.fn()}
                onEdit={onEdit}
            />
        )
        expect(screen.getByText('No skills of your own yet')).toBeInTheDocument()
        expect(screen.getByText('0 of 10')).toBeInTheDocument()
        fireEvent.click(screen.getByRole('button', { name: /New skill/ }))
        expect(onEdit).toHaveBeenCalledWith({ kind: 'new' })
    })
})

describe('SkillEditor', () => {
    const detail = (over: Partial<SkillDetail>): SkillDetail => ({ ...skill({}), body: 'Refund order $0.', skill_md: null, frontmatter: {}, ...over })

    it('starts a new skill from the template and is saveable once named', () => {
        const states: SkillEditorState[] = []
        render(<SkillEditor target={{ kind: 'new' }} load={vi.fn()} error={null} onStateChange={(state) => states.push(state)} onCopy={vi.fn()} />)
        expect(screen.getByTestId('skill-md-input')).toHaveValue(SKILL_TEMPLATE)
        expect(states.at(-1)?.saveable).toBe(false)
        fireEvent.change(screen.getByTestId('skill-name-input'), { target: { value: 'Refund Policy!' } })
        expect(screen.getByTestId('skill-name-input')).toHaveValue('refund-policy-')
        fireEvent.change(screen.getByTestId('skill-md-input'), { target: { value: '---\ndescription: x\n---\nBody\n' } })
        expect(states.at(-1)).toEqual({ name: 'refund-policy-', text: '---\ndescription: x\n---\nBody\n', saveable: true })
    })

    it('loads a personal skill as stored and a shipped one read-only with a copy action', async () => {
        const stored = '---\ndescription: When money is owed.\n---\n\nRefund order $0.\n'
        const load = vi.fn().mockResolvedValue(detail({ skill_md: stored, files: [{ path: 'references/a.md', content_type: 'text/markdown', size: 1 }] }))
        const states: SkillEditorState[] = []
        render(
            <SkillEditor
                target={{ kind: 'edit', skill: skill({ files: [{ path: 'references/a.md', content_type: 'text/markdown', size: 1 }] }) }}
                load={load}
                error={null}
                onStateChange={(state) => states.push(state)}
                onCopy={vi.fn()}
            />
        )
        await waitFor(() => expect(screen.getByTestId('skill-md-input')).toHaveValue(stored))
        expect(screen.getByText(/Kept as they are: references\/a.md/)).toBeInTheDocument()
        await waitFor(() => expect(states.at(-1)).toEqual({ name: 'refund', text: stored, saveable: true }))
        cleanup()

        const onCopy = vi.fn()
        const shipped = skill({ namespace: 'shipped', name: 'house', menu_name: 'house' })
        render(
            <SkillEditor
                target={{ kind: 'view', skill: shipped }}
                load={vi.fn().mockResolvedValue(detail({ ...shipped, body: 'Be brief.', frontmatter: { description: 'The house style.' } }))}
                error={null}
                onStateChange={(state) => states.push(state)}
                onCopy={onCopy}
            />
        )
        await waitFor(() => expect(screen.getByTestId('skill-md-input')).toHaveValue('---\ndescription: "The house style."\n---\n\nBe brief.\n'))
        expect(screen.getByTestId('skill-md-input')).toHaveAttribute('readonly')
        expect(states.at(-1)?.saveable).toBe(false)
        fireEvent.click(screen.getByRole('button', { name: 'Make a copy' }))
        expect(onCopy).toHaveBeenCalledWith('---\ndescription: "The house style."\n---\n\nBe brief.\n')
    })
})

describe('skills plugin', () => {
    const listing = (skills: SkillSummary[]) => ({
        format: 'claude-code-skills-2026-09',
        limits: { max_personal_skills: 10, max_bundle_bytes: 1, max_bundle_files: 1 },
        skills,
    })
    const json = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'content-type': 'application/json' } })

    /** A plugin context the way the widget hands it: the rail mounted, one shell registry. */
    const context = (over: Partial<ChatPluginUiContext> = {}): { ctx: ChatPluginUiContext; rail: HTMLElement } => {
        const rail = document.createElement('div')
        rail.dataset.testid = 'rail'
        document.body.appendChild(rail)
        const ctx: ChatPluginUiContext = {
            apiUrl: 'http://api.test',
            variant: 'full',
            store: new ChatStore({ url: 'http://api.test/agui' }),
            uiConfig: {} as ChatPluginUiContext['uiConfig'],
            featureConfig: { personal: true, format: 'claude-code-skills-2026-09', limits: { max_personal_skills: 10 } },
            readOnly: false,
            sharedWithMe: false,
            slots: { headerActions: null, sidebar: rail, menu: null, composerAbove: null },
            setFeedback: () => {},
            onAuthError: vi.fn(),
            shell: new ShellSurfaces(),
            openConversation: vi.fn(async () => false),
            ...over,
        }
        return { ctx, rail }
    }

    it('adds a Skills entry to the workspace list that opens the panel surface', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => json(listing([skill({}), skill({ namespace: 'shipped', name: 'house', menu_name: 'house' })]))))
        const { ctx, rail } = context()
        const Ui = plugin.Ui!
        render(<Ui ctx={ctx} />)
        const entry = await screen.findByTestId('skills-workspace-item')
        expect(rail.contains(entry)).toBe(true)
        expect(entry).toHaveTextContent('Skills')
        // Only the user's own count is the badge — shipped skills are not theirs to manage.
        await waitFor(() => expect(entry).toHaveTextContent('1'))
        expect(screen.queryByRole('dialog')).toBeNull()
        expect(ctx.slots.headerActions).toBeNull()

        fireEvent.click(entry)
        const panel = await screen.findByTestId('skills-panel')
        expect(panel).toHaveAttribute('role', 'dialog')
        expect(panel.parentElement).toHaveAttribute('data-surface', 'panel')
        expect(ctx.shell.current('panel')).toBe('skills.panel')
        expect(screen.getByRole('heading', { name: 'Skills' })).toBeInTheDocument()
        expect(screen.getByRole('button', { name: 'Export refund' })).toBeInTheDocument()

        fireEvent.keyDown(document, { key: 'Escape' })
        await waitFor(() => expect(screen.queryByTestId('skills-panel')).toBeNull())
        expect(ctx.shell.current('panel')).toBeNull()
    })

    it('opens the editor as a drawer over the panel and saves through PUT /api/skills/personal', async () => {
        const stored = '---\ndescription: When money is owed.\n---\n\nRefund order $0.\n'
        const calls: { url: string; init?: RequestInit }[] = []
        vi.stubGlobal(
            'fetch',
            vi.fn(async (url: string, init?: RequestInit) => {
                calls.push({ url, init })
                if (url.endsWith('/api/skills')) return json(listing([skill({})]))
                if (url.includes('/api/skills/skill?')) return json({ ...skill({}), body: 'Refund order $0.', skill_md: stored, frontmatter: {} })
                if (url.endsWith('/api/skills/personal')) return json({ ...skill({}), skill_md: 'edited' })
                throw new Error(`unexpected ${url}`)
            })
        )
        const { ctx } = context()
        const Ui = plugin.Ui!
        render(<Ui ctx={ctx} />)
        fireEvent.click(await screen.findByTestId('skills-workspace-item'))
        await screen.findByTestId('skills-panel')
        fireEvent.click(screen.getByRole('button', { name: 'Edit refund' }))
        const drawer = await screen.findByTestId('skills-editor')
        expect(drawer.parentElement).toHaveAttribute('data-surface', 'drawer')
        expect(screen.getByTestId('skills-panel')).toBeInTheDocument()
        await waitFor(() => expect(screen.getByTestId('skill-md-input')).toHaveValue(stored))
        fireEvent.change(screen.getByTestId('skill-md-input'), { target: { value: stored + 'Politely.\n' } })
        fireEvent.click(screen.getByTestId('skill-save'))
        await waitFor(() => expect(screen.queryByTestId('skills-editor')).toBeNull())
        const save = calls.find((call) => call.url.endsWith('/api/skills/personal'))
        expect(save?.init?.method).toBe('PUT')
        expect(JSON.parse(String(save?.init?.body))).toEqual({ name: 'refund', skill_md: stored + 'Politely.\n' })
        // The list is reloaded after the save; the panel stayed open beneath the drawer.
        expect(calls.filter((call) => call.url.endsWith('/api/skills')).length).toBeGreaterThanOrEqual(2)
        expect(screen.getByTestId('skills-panel')).toBeInTheDocument()
    })

    it('yields the panel kind to another feature and renders nothing without personal skills', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => json(listing([]))))
        const { ctx } = context()
        const Ui = plugin.Ui!
        render(<Ui ctx={ctx} />)
        fireEvent.click(await screen.findByTestId('skills-workspace-item'))
        await screen.findByTestId('skills-panel')
        ctx.shell.claim('panel', 'memory.panel', () => {})
        await waitFor(() => expect(screen.queryByTestId('skills-panel')).toBeNull())

        const off = context({ featureConfig: { personal: false } })
        const { container } = render(<Ui ctx={off.ctx} />)
        expect(container).toBeEmptyDOMElement()
        expect(off.rail).toBeEmptyDOMElement()
    })
})
