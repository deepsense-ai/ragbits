import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ChatStore } from '@ragbits/agui'
import { ShellSurfaces, type ChatPluginUiContext } from '@ragbits/chat'
import { bundleFromPicked, composeSkillMd, parseSkillsConfig, skillTemplate, suggestName, type CompanySkill, type SkillDetail, type SkillSummary, type Submission } from '../src/api'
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
    it('reads the picker placement, keeping it above the composer when the server names none', () => {
        expect(parseSkillsConfig({ personal: true })?.picker).toBe('above')
        expect(parseSkillsConfig({ personal: true, picker: 'composer' })?.picker).toBe('composer')
        expect(parseSkillsConfig({ personal: true, picker: 'off' })?.picker).toBe('off')
        expect(parseSkillsConfig({ personal: true, picker: 'sideways' })?.picker).toBe('above')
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

describe('SkillsPanel import', () => {
    const picked = (relativePath: string, content: string): File => {
        const file = new File([content], relativePath.split('/').pop() ?? relativePath, { type: 'text/markdown' })
        Object.defineProperty(file, 'webkitRelativePath', { value: relativePath })
        Object.defineProperty(file, 'arrayBuffer', { value: async () => new TextEncoder().encode(content).buffer })
        return file
    }

    it('says what an import became and takes the same folder again', async () => {
        const onImportFiles = vi.fn().mockResolvedValue(skill({ name: 'weekly-status', menu_name: 'weekly-status', revision_number: 3 }))
        render(
            <SkillsPanel
                listing={{ format: 'f', limits: { max_personal_skills: 10, max_bundle_bytes: 1, max_bundle_files: 1 }, skills: [skill({ name: 'weekly-status', menu_name: 'weekly-status', revision_number: 2 })] }}
                error={null}
                busy={false}
                onImportZip={vi.fn()}
                onImportFiles={onImportFiles}
                onExport={vi.fn()}
                onDelete={vi.fn()}
                onEdit={vi.fn()}
            />
        )
        const input = screen.getByTestId('dir-input') as HTMLInputElement
        const files = [picked('weekly-status/SKILL.md', '---\ndescription: x\n---\nBody\n')]
        fireEvent.change(input, { target: { files } })
        await waitFor(() => expect(onImportFiles).toHaveBeenCalledWith('weekly-status', [{ path: 'SKILL.md', content_base64: expect.any(String) }]))
        const notice = await screen.findByTestId('skill-import-notice')
        expect(notice).toHaveTextContent('weekly-status')
        expect(notice).toHaveTextContent('3')
        expect(input.value).toBe('')
        fireEvent.change(input, { target: { files } })
        await waitFor(() => expect(onImportFiles).toHaveBeenCalledTimes(2))
    })
})

describe('SkillsPanel publishing', () => {
    const limits = { max_personal_skills: 10, max_bundle_bytes: 1, max_bundle_files: 1 }
    const submission = (over: Partial<Submission>): Submission => ({ state: 'open', url: 'https://github.test/pull/7', number: 7, kind: 'publish', notes: '', ...over })
    const company = (over: Partial<CompanySkill>): CompanySkill => ({
        name: 'refund', description: 'When money is owed.', tier: 'contrib', version: 3, added: false, mine: false, draft: false, submission: null,
        status: 'published', commit: 'c1', synced_at: null, author: { id: null, display_name: null }, tags: null, counts: null, ...over,
    })
    const panel = (props: Partial<React.ComponentProps<typeof SkillsPanel>>) =>
        render(
            <SkillsPanel
                listing={{ format: 'f', limits, skills: [] }}
                error={null}
                busy={false}
                onImportZip={vi.fn()}
                onImportFiles={vi.fn()}
                onExport={vi.fn()}
                onDelete={vi.fn()}
                onEdit={vi.fn()}
                publishing
                {...props}
            />
        )
    const openCompany = () => fireEvent.click(screen.getByRole('tab', { name: /company/i }))

    it('publish shows in review with the pull request link', async () => {
        const onPublish = vi.fn().mockResolvedValue(undefined)
        const { rerender } = panel({ listing: { format: 'f', limits, skills: [skill({})] }, onPublish })
        fireEvent.click(screen.getByTestId('publish-refund'))
        await waitFor(() => expect(onPublish).toHaveBeenCalledWith('refund', ''))
        rerender(
            <SkillsPanel
                listing={{ format: 'f', limits, skills: [skill({ submission: submission({}) })] }}
                error={null} busy={false} onImportZip={vi.fn()} onImportFiles={vi.fn()} onExport={vi.fn()} onDelete={vi.fn()} onEdit={vi.fn()} publishing onPublish={onPublish}
            />
        )
        const badge = screen.getByTestId('submission-refund')
        expect(badge).toHaveAttribute('data-state', 'open')
        expect(badge).toHaveAttribute('href', 'https://github.test/pull/7')
        expect(badge).toHaveAttribute('target', '_blank')
        expect(badge).toHaveAttribute('rel', 'noreferrer')
        expect(screen.queryByTestId('publish-refund')).toBeNull()
    })

    it('renders a non-http pull request url as text without a link', () => {
        panel({ listing: { format: 'f', limits, skills: [skill({ submission: submission({ url: 'javascript:alert(1)' }) })] } })
        expect(screen.getByTestId('submission-refund')).not.toHaveAttribute('href')
    })

    it('hides publish on the personal row of a draft working copy', () => {
        panel({ listing: { format: 'f', limits, skills: [skill({})] }, company: [company({ mine: true, draft: true })], onPublish: vi.fn() })
        expect(screen.queryByTestId('publish-refund')).toBeNull()
    })

    it('hides edit and publish new version when publishing is off', () => {
        panel({ publishing: false, company: [company({ mine: true }), company({ name: 'other', mine: true, draft: true })], onEditCompany: vi.fn(), onPublish: vi.fn() })
        openCompany()
        expect(screen.queryByTestId('edit-company-refund')).toBeNull()
        expect(screen.queryByTestId('publish-version-other')).toBeNull()
    })

    it('hides publish when publishing is off', () => {
        panel({ listing: { format: 'f', limits, skills: [skill({})] }, publishing: false, onPublish: vi.fn() })
        expect(screen.queryByTestId('publish-refund')).toBeNull()
    })

    it.each(['changes_requested', 'checks_failed', 'closed'] as const)('shows a %s badge linking to the pull request', (state) => {
        panel({ listing: { format: 'f', limits, skills: [skill({ submission: submission({ state }) })] }, onPublish: vi.fn() })
        expect(screen.getByTestId('submission-refund')).toHaveAttribute('data-state', state)
        expect(screen.getByTestId('submission-refund')).toHaveAttribute('href', 'https://github.test/pull/7')
    })

    it('changes requested, checks failed and not accepted badges differ in text', () => {
        const texts = (['changes_requested', 'checks_failed', 'closed'] as const).map((state) => {
            const { unmount } = panel({ listing: { format: 'f', limits, skills: [skill({ submission: submission({ state }) })] } })
            const text = screen.getByTestId('submission-refund').textContent
            unmount()
            return text
        })
        expect(new Set(texts).size).toBe(3)
        expect(texts[1]).toBe('Checks failed')
    })

    it('keeps publish on a personal skill whose checks failed', () => {
        panel({ listing: { format: 'f', limits, skills: [skill({ submission: submission({ state: 'checks_failed' }) })] }, onPublish: vi.fn() })
        expect(screen.getByTestId('publish-refund')).toBeInTheDocument()
    })

    it.each(['changes_requested', 'checks_failed'] as const)('keeps publish new version on a version whose %s', (state) => {
        panel({ company: [company({ mine: true, draft: true, submission: submission({ state, kind: 'version' }) })], onPublish: vi.fn() })
        openCompany()
        expect(screen.getByTestId('submission-refund')).toHaveAttribute('data-state', state)
        expect(screen.getByTestId('publish-version-refund')).toBeInTheDocument()
    })

    it('contrib add toggles to remove', async () => {
        const onSetAdded = vi.fn().mockResolvedValue(undefined)
        const { rerender } = panel({ company: [company({})], onSetAdded })
        openCompany()
        fireEvent.click(screen.getByTestId('added-toggle-refund'))
        await waitFor(() => expect(onSetAdded).toHaveBeenCalledWith(expect.objectContaining({ name: 'refund' }), true))
        rerender(
            <SkillsPanel
                listing={{ format: 'f', limits, skills: [] }} company={[company({ added: true })]}
                error={null} busy={false} onImportZip={vi.fn()} onImportFiles={vi.fn()} onExport={vi.fn()} onDelete={vi.fn()} onEdit={vi.fn()} onSetAdded={onSetAdded}
            />
        )
        expect(screen.getByTestId('added-toggle-refund')).toHaveAttribute('aria-pressed', 'true')
        fireEvent.click(screen.getByTestId('added-toggle-refund'))
        await waitFor(() => expect(onSetAdded).toHaveBeenLastCalledWith(expect.objectContaining({ name: 'refund' }), false))
        expect(screen.getByTestId('company-skill-refund')).toHaveTextContent('v3')
    })

    it('core skills have no remove', () => {
        panel({ company: [company({ name: 'house', tier: 'core', added: true })], onSetAdded: vi.fn() })
        openCompany()
        expect(screen.getByTestId('company-skill-house')).toHaveAttribute('data-tier', 'core')
        expect(screen.queryByTestId('added-toggle-house')).toBeNull()
    })

    it('author edits and publishes a new version with notes', async () => {
        const onEditCompany = vi.fn().mockResolvedValue(undefined)
        const onPublish = vi.fn().mockResolvedValue(undefined)
        const { rerender } = panel({ company: [company({ mine: true })], onEditCompany, onPublish })
        openCompany()
        expect(screen.queryByTestId('publish-version-refund')).toBeNull()
        fireEvent.click(screen.getByTestId('edit-company-refund'))
        await waitFor(() => expect(onEditCompany).toHaveBeenCalledWith(expect.objectContaining({ name: 'refund' })))
        rerender(
            <SkillsPanel
                listing={{ format: 'f', limits, skills: [] }} company={[company({ mine: true, draft: true })]}
                error={null} busy={false} onImportZip={vi.fn()} onImportFiles={vi.fn()} onExport={vi.fn()} onDelete={vi.fn()} onEdit={vi.fn()} publishing onPublish={onPublish} onEditCompany={onEditCompany}
            />
        )
        expect(screen.getByTestId('draft-refund')).toBeInTheDocument()
        expect(screen.queryByTestId('edit-company-refund')).toBeNull()
        fireEvent.change(screen.getByTestId('notes-refund'), { target: { value: 'Clearer steps' } })
        fireEvent.click(screen.getByTestId('publish-version-refund'))
        await waitFor(() => expect(onPublish).toHaveBeenCalledWith('refund', 'Clearer steps'))
    })

    it('shows the new version in review for the author', () => {
        panel({ company: [company({ mine: true, draft: true, submission: submission({ kind: 'update' }) })], onPublish: vi.fn() })
        openCompany()
        const badge = screen.getByTestId('submission-refund')
        expect(badge).toHaveAttribute('data-state', 'open')
        expect(badge).toHaveAttribute('href', 'https://github.test/pull/7')
        expect(screen.queryByTestId('publish-version-refund')).toBeNull()
    })

    it('shows conflict message on 409', async () => {
        const onPublish = vi.fn().mockRejectedValue(new Error('a company skill named refund already exists'))
        panel({ listing: { format: 'f', limits, skills: [skill({})] }, onPublish })
        fireEvent.click(screen.getByTestId('publish-refund'))
        expect(await screen.findByRole('alert')).toHaveTextContent('already exists')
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

    it('starts a new skill as a form and is saveable once named and described', () => {
        const states: SkillEditorState[] = []
        render(<SkillEditor target={{ kind: 'new' }} load={vi.fn()} error={null} onStateChange={(state) => states.push(state)} onCopy={vi.fn()} />)
        expect(screen.queryByTestId('skill-md-input')).toBeNull()
        expect(screen.getByTestId('skill-body-input')).toHaveValue(skillTemplate('both'))
        fireEvent.change(screen.getByTestId('skill-name-input'), { target: { value: 'Refund Policy!' } })
        expect(screen.getByTestId('skill-name-input')).toHaveValue('refund-policy-')
        expect(states.at(-1)?.saveable).toBe(false)
        fireEvent.change(screen.getByTestId('skill-description-input'), { target: { value: 'When money is owed.' } })
        fireEvent.click(screen.getByTestId('skill-mode-user'))
        fireEvent.change(screen.getByTestId('skill-hint-input'), { target: { value: '[order id]' } })
        fireEvent.change(screen.getByTestId('skill-body-input'), { target: { value: 'Refund order $0.\n' } })
        expect(states.at(-1)).toEqual({
            name: 'refund-policy-',
            text: '---\ndescription: When money is owed.\nargument-hint: "[order id]"\ndisable-model-invocation: true\n---\nRefund order $0.\n',
            saveable: true,
        })
    })

    it('swaps the template with the audience until the steps are edited', () => {
        render(<SkillEditor target={{ kind: 'new' }} load={vi.fn()} error={null} onStateChange={vi.fn()} onCopy={vi.fn()} />)
        fireEvent.click(screen.getByTestId('skill-mode-user'))
        expect(screen.getByTestId('skill-body-input')).toHaveValue(skillTemplate('user'))
        fireEvent.click(screen.getByTestId('skill-mode-agent'))
        expect(screen.getByTestId('skill-body-input')).toHaveValue(skillTemplate('agent'))
        expect(skillTemplate('agent')).not.toBe(skillTemplate('user'))
        fireEvent.change(screen.getByTestId('skill-body-input'), { target: { value: 'Mine.\n' } })
        fireEvent.click(screen.getByTestId('skill-mode-both'))
        expect(screen.getByTestId('skill-body-input')).toHaveValue('Mine.\n')
        expect(screen.getByTestId('skill-mode-both')).toBeChecked()
    })

    it('shows the same text in the form and as SKILL.md, whichever was edited last', () => {
        const states: SkillEditorState[] = []
        render(<SkillEditor target={{ kind: 'new' }} load={vi.fn()} error={null} onStateChange={(state) => states.push(state)} onCopy={vi.fn()} />)
        fireEvent.change(screen.getByTestId('skill-name-input'), { target: { value: 'refund' } })
        fireEvent.change(screen.getByTestId('skill-description-input'), { target: { value: 'From the form.' } })
        fireEvent.click(screen.getByTestId('skill-raw-toggle'))
        const raw = screen.getByTestId('skill-md-input')
        expect(raw).toHaveValue(states.at(-1)?.text)
        expect(String(states.at(-1)?.text)).toContain('description: From the form.')
        fireEvent.change(raw, { target: { value: '---\ndescription: From the text.\nuser-invocable: false\n---\nBody\n' } })
        fireEvent.click(screen.getByTestId('skill-raw-toggle'))
        expect(screen.getByTestId('skill-description-input')).toHaveValue('From the text.')
        expect(screen.getByTestId('skill-mode-agent')).toBeChecked()
        expect(screen.getByTestId('skill-body-input')).toHaveValue('Body\n')
        expect(states.at(-1)).toEqual({ name: 'refund', text: '---\ndescription: From the text.\nuser-invocable: false\n---\nBody\n', saveable: true })
    })

    it('blocks a save the server would refuse and says why', () => {
        const states: SkillEditorState[] = []
        render(<SkillEditor target={{ kind: 'new' }} load={vi.fn()} error={null} onStateChange={(state) => states.push(state)} onCopy={vi.fn()} />)
        fireEvent.change(screen.getByTestId('skill-name-input'), { target: { value: 'refund' } })
        fireEvent.change(screen.getByTestId('skill-description-input'), { target: { value: 'x'.repeat(1537) } })
        expect(states.at(-1)?.saveable).toBe(false)
        expect(screen.getByTestId('skill-form-problem')).toBeInTheDocument()
        fireEvent.change(screen.getByTestId('skill-description-input'), { target: { value: 'Short.' } })
        expect(states.at(-1)?.saveable).toBe(true)
        expect(screen.queryByTestId('skill-form-problem')).toBeNull()
    })

    it('shows a skill offered to nobody as disabled instead of a fourth choice', async () => {
        const stored = '---\ndescription: Parked.\nuser-invocable: false\ndisable-model-invocation: true\n---\nBody\n'
        render(<SkillEditor target={{ kind: 'edit', skill: skill({ mode: 'neither' }) }} load={vi.fn().mockResolvedValue(detail({ skill_md: stored }))} error={null} onStateChange={vi.fn()} onCopy={vi.fn()} />)
        await waitFor(() => expect(screen.getByTestId('skill-mode-disabled')).toBeInTheDocument())
        expect(screen.queryByTestId('skill-mode-neither')).toBeNull()
        expect(screen.getAllByRole('radio')).toHaveLength(3)
        fireEvent.click(screen.getByTestId('skill-mode-user'))
        await waitFor(() => expect(screen.queryByTestId('skill-mode-disabled')).toBeNull())
        expect(screen.getByTestId('skill-mode-user')).toBeChecked()
    })

    it('opens a skill the form cannot rewrite as SKILL.md only', async () => {
        const stored = '---\ndescription: |\n  two\n  lines\n---\nBody\n'
        render(<SkillEditor target={{ kind: 'edit', skill: skill({}) }} load={vi.fn().mockResolvedValue(detail({ skill_md: stored }))} error={null} onStateChange={vi.fn()} onCopy={vi.fn()} />)
        await waitFor(() => expect(screen.getByTestId('skill-md-input')).toHaveValue(stored))
        expect(screen.queryByTestId('skill-raw-toggle')).toBeNull()
        expect(screen.queryByTestId('skill-description-input')).toBeNull()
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
        await waitFor(() => expect(screen.getByTestId('skill-description-input')).toHaveValue('When money is owed.'))
        expect(screen.getByTestId('skill-body-input')).toHaveValue('\nRefund order $0.\n')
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
        await waitFor(() => expect(screen.getByTestId('skill-description-input')).toHaveValue('The house style.'))
        expect(screen.getByTestId('skill-description-input')).toHaveAttribute('readonly')
        expect(screen.getByTestId('skill-body-input')).toHaveAttribute('readonly')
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
            slots: { headerActions: null, sidebar: rail, menu: null, composerAbove: null, dock: null },
            setFeedback: () => {},
            setSlashCommands: vi.fn(),
            onAuthError: vi.fn(),
            shell: new ShellSurfaces(),
            openConversation: vi.fn(async () => false),
            ...over,
        }
        return { ctx, rail }
    }

    it('contributes the user-invocable skills as composer slash commands and withdraws them on unmount', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => json(listing([skill({}), skill({ name: 'hidden', menu_name: 'hidden', user_invocable: false, mode: 'agent' })]))))
        const { ctx } = context()
        const Ui = plugin.Ui!
        const view = render(<Ui ctx={ctx} />)
        await waitFor(() =>
            expect(ctx.setSlashCommands).toHaveBeenLastCalledWith([
                { name: 'refund', description: 'When money is owed.', hint: '[order]', skill: true },
            ])
        )
        view.unmount()
        expect(ctx.setSlashCommands).toHaveBeenLastCalledWith(undefined)
    })

    it('places the picker in the composer bar, above the composer, or nowhere, as the server says', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => json(listing([skill({})]))))
        const Ui = plugin.Ui!
        const slots = () => {
            const above = document.createElement('div')
            const bar = document.createElement('div')
            document.body.append(above, bar)
            return { above, bar }
        }
        const features = (picker?: string) => ({ personal: true, format: 'f', limits: { max_personal_skills: 10 }, ...(picker ? { picker } : {}) })

        const one = slots()
        const { ctx: inBar } = context({ featureConfig: features('composer'), slots: { headerActions: null, sidebar: null, menu: null, composerAbove: one.above, composerBar: one.bar, dock: null } })
        const first = render(<Ui ctx={inBar} />)
        await waitFor(() => expect(one.bar.querySelector('[data-testid="skill-picker"]')).not.toBeNull())
        expect(one.bar.querySelector('[data-testid="skill-picker"]')).toHaveAttribute('data-placement', 'composer')
        expect(one.above).toBeEmptyDOMElement()
        first.unmount()

        // A host without the bar slot keeps the picker reachable above the composer.
        const two = slots()
        const { ctx: noBar } = context({ featureConfig: features('composer'), slots: { headerActions: null, sidebar: null, menu: null, composerAbove: two.above, dock: null } })
        const second = render(<Ui ctx={noBar} />)
        await waitFor(() => expect(two.above.querySelector('[data-testid="skill-picker"]')).toHaveAttribute('data-placement', 'above'))
        second.unmount()

        const three = slots()
        const { ctx: off } = context({ featureConfig: features('off'), slots: { headerActions: null, sidebar: null, menu: null, composerAbove: three.above, composerBar: three.bar, dock: null } })
        render(<Ui ctx={off} />)
        await waitFor(() => expect(off.setSlashCommands).toHaveBeenCalledWith([expect.objectContaining({ name: 'refund' })]))
        expect(three.above).toBeEmptyDOMElement()
        expect(three.bar).toBeEmptyDOMElement()
    })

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
        await waitFor(() => expect(screen.getByTestId('skill-body-input')).toHaveValue('\nRefund order $0.\n'))
        fireEvent.change(screen.getByTestId('skill-body-input'), { target: { value: '\nRefund order $0.\nPolitely.\n' } })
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
