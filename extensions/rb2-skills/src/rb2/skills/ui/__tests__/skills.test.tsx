import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ChatStore } from '@ragbits/agui'
import { ShellSurfaces, type ChatPluginUiContext } from '@ragbits/chat'
import { bundleFromPicked, parseSkillsConfig, suggestName, type SkillSummary } from '../src/api'
import plugin from '../src/index'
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
    it('shows what will not run, and offers export and delete on personal skills only', async () => {
        const onDelete = vi.fn().mockResolvedValue(undefined)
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
            />
        )
        expect(screen.getByText(/Not run here: frontmatter hooks/)).toBeInTheDocument()
        expect(screen.getByText(/Not applied: `model: x`/)).toBeInTheDocument()
        expect(screen.getByText(/invoked by agent only/)).toBeInTheDocument()
        expect(screen.getByRole('button', { name: 'Export refund' })).toBeInTheDocument()
        expect(screen.queryByRole('button', { name: 'Export house' })).toBeNull()
        fireEvent.click(screen.getByRole('button', { name: 'Delete refund' }))
        fireEvent.click(screen.getByRole('button', { name: 'Confirm delete refund' }))
        await waitFor(() => expect(onDelete).toHaveBeenCalledWith(expect.objectContaining({ name: 'refund' })))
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
