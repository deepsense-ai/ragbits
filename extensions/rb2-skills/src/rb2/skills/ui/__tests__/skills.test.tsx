import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ChatStore } from '@ragbits/agui'
import { ShellSurfaces, ToastProvider, type ChatPluginUiContext } from '@ragbits/chat'
import { bundleFromPicked, clientCommand, composeSkillMd, DEFAULT_UI_TEXT, newFileProblem, parseSkillsConfig, parseUiText, renameRefusal, skillTemplate, SkillsClient, suggestName, type CompanySkill, type PublishCheck, type SkillDetail, type SkillSummary, type SkillsUiText, type Submission } from '../src/api'
import plugin from '../src/index'
import { SkillEditor, type SkillEditorState } from '../src/SkillEditor'
import { ConfirmDialog, ForkDialog } from '../src/SkillDialogs'
import { FileBlock } from '../src/FileCard'
import { invocationText, SkillPicker } from '../src/SkillPicker'
import { SkillsPanel, tabSubtitle } from '../src/SkillsPanel'
import { companyStatus, latestSync, personalStatus, relativeTime, syncTip } from '../src/status'
import { refusalText, submitSteps } from '../src/submit'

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
    it('reads the panel words, falling back to the neutral ones when missing or malformed', () => {
        expect(parseSkillsConfig({ personal: true })?.ui).toEqual(DEFAULT_UI_TEXT)
        expect(parseSkillsConfig({ personal: true, ui: 'Northwind' })?.ui).toEqual(DEFAULT_UI_TEXT)
        const ui = parseSkillsConfig({
            personal: true,
            ui: { app_name: 'Northwind', core_owner: 'dOS team', shipped_owner: 42, organization: '  ', review_noun: 'pull request', subtitles: { core: 'Ours.', personal: 7, other: 'x' } },
        })?.ui
        expect(ui).toEqual({ ...DEFAULT_UI_TEXT, app_name: 'Northwind', core_owner: 'dOS team', review_noun: 'pull request', subtitles: { core: 'Ours.' } })
    })

    it('returns the text fields trimmed, as it checks them', () => {
        const ui = parseUiText({
            app_name: '  Northwind ',
            core_owner: ' dOS team ',
            subtitles: { core: ' Ours. ' },
            on_off_note: ' Turn on to use it. ',
            tags: [' Dev ', 'Data '],
            clients: [{ label: ' Claude Code ', action: 'command', command: ' /plugin install {name} ', text: 'x' }],
        })
        expect(ui.app_name).toBe('Northwind')
        expect(ui.core_owner).toBe('dOS team')
        expect(ui.subtitles.core).toBe('Ours.')
        expect(ui.on_off_note).toBe('Turn on to use it.')
        expect(ui.tags).toEqual(['Dev', 'Data'])
        expect(ui.clients[0]).toMatchObject({ label: 'Claude Code', command: '/plugin install {name}' })
    })

    it('reads the tag list, leaving out anything but a plain non-empty string', () => {
        expect(parseSkillsConfig({ personal: true })?.ui.tags).toEqual([])
        expect(parseSkillsConfig({ personal: true, ui: { tags: ['Dev', 3, ' ', 'A, B', 'Data'] } })?.ui.tags).toEqual(['Dev', 'Data'])
        expect(parseSkillsConfig({ personal: true, ui: { tags: 'Dev' } })?.ui.tags).toEqual([])
    })
})

describe('declared client rows', () => {
    it('reads the source label and keeps only well-formed rows, every namespace when none is named', () => {
        const ui = parseSkillsConfig({
            personal: true,
            ui: {
                source_label: 'GitHub',
                clients: [
                    { label: 'Chat', text: 'Switch it on.', action: 'link', url: 'https://chat.test/settings' },
                    { label: 'Bad link', action: 'link', url: 'javascript:alert(1)' },
                    { label: 'Agent', text: 'Install it.', action: 'command', command: '/plugin install {name}@{marketplace}', marketplaces: { core: 'acme-core', x: 3 }, namespaces: ['company', 'nope'] },
                    { label: 'Agent', action: 'export', namespaces: ['personal'] },
                    { label: 'Other', action: 'soon' },
                    { label: '', action: 'soon' },
                    { label: 'Run', action: 'run' },
                    'Claude',
                ],
            },
        })?.ui
        expect(ui?.source_label).toBe('GitHub')
        expect(ui?.clients).toEqual([
            { label: 'Chat', text: 'Switch it on.', action: 'link', url: 'https://chat.test/settings', namespaces: ['company', 'shipped', 'personal'] },
            { label: 'Agent', text: 'Install it.', action: 'command', command: '/plugin install {name}@{marketplace}', marketplaces: { core: 'acme-core' }, namespaces: ['company'] },
            { label: 'Agent', text: '', action: 'export', namespaces: ['personal'] },
            { label: 'Other', text: '', action: 'soon', namespaces: ['company', 'shipped', 'personal'] },
        ])
        expect(parseSkillsConfig({ personal: true, ui: { clients: 'x' } })?.ui.clients).toEqual([])
    })
    it('fills a command template per tier and drops it for a tier without a marketplace', () => {
        const row = { label: 'Agent', text: '', namespaces: ['company' as const], action: 'command' as const, command: '/plugin install {name}@{marketplace} # {tier}', marketplaces: { core: 'acme-core' } }
        expect(clientCommand(row, 'review', 'core')).toBe('/plugin install review@acme-core # core')
        expect(clientCommand(row, 'review', 'contrib')).toBeNull()
        expect(clientCommand({ ...row, command: 'get {name}' }, 'review', 'contrib')).toBe('get review')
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

const limits = { max_personal_skills: 10, max_bundle_bytes: 1, max_bundle_files: 1 }
const submission = (over: Partial<Submission>): Submission => ({ state: 'open', url: 'https://github.test/pull/7', number: 7, kind: 'publish', notes: '', ...over })
const company = (over: Partial<CompanySkill>): CompanySkill => ({
    name: 'refund', description: 'When money is owed.', tier: 'contrib', version: 3, added: false, mine: false, draft: false, submission: null,
    status: 'published', commit: 'c1', synced_at: null, author: { id: null, display_name: null }, tags: null, counts: null,
    mode: 'both', argument_hint: null, unavailable: [], files: [], metadata: {}, source_url: null, ...over,
})
type PanelProps = React.ComponentProps<typeof SkillsPanel>
const baseProps = (): PanelProps => ({
    listing: { format: 'f', limits, skills: [] },
    error: null,
    busy: false,
    onImportZip: vi.fn(),
    onImportFiles: vi.fn(),
    onEdit: vi.fn(),
})
const panel = (props: Partial<PanelProps>) => {
    const view = render(<SkillsPanel {...baseProps()} {...props} />)
    return { ...view, rerender: (next: Partial<PanelProps>) => view.rerender(<SkillsPanel {...baseProps()} {...next} />) }
}
const openTab = (name: 'Marketplace' | 'Core' | 'Personal' | 'Submissions') => fireEvent.click(screen.getByRole('tab', { name: new RegExp(`^${name}`) }))
const menuItems = (name: string) => {
    fireEvent.click(screen.getByTestId(`manage-${name}`))
    return screen.getAllByRole('menuitem').map((item) => item.textContent)
}
const rowNames = (prefix: string) => screen.queryAllByTestId(new RegExp(`^${prefix}`)).map((row) => row.dataset.testid!.slice(prefix.length))
/** A disabled button that stays focusable and says why: `aria-disabled` and a tooltip as its description. */
const expectBlocked = (button: HTMLElement, reason: string) => {
    expect(button).not.toBeDisabled()
    expect(button).toHaveAttribute('aria-disabled', 'true')
    expect(button).toHaveAccessibleDescription(reason)
    expect(document.getElementById(button.getAttribute('aria-describedby')!)).toHaveAttribute('role', 'tooltip')
}
const expectComingSoon = (button: HTMLElement) => expectBlocked(button, 'Coming soon')
const tabActions = () =>
    within(screen.getByTestId('tab-actions'))
        .queryAllByRole('button')
        .map((button) => button.textContent?.trim())

describe('skill status', () => {
    it.each([
        [undefined, 'private'],
        [null, 'private'],
        ['open', 'in_review'],
        ['changes_requested', 'changes_requested'],
        ['checks_failed', 'checks_failed'],
        ['closed', 'declined'],
        ['merged', 'public'],
    ] as const)('a personal skill with a %s pull request is %s', (state, status) => {
        expect(personalStatus(skill({ submission: state ? submission({ state }) : state }), null)).toBe(status)
    })

    it('a personal skill the caller published is public unless a new version is in review, changed or declined', () => {
        const published = [company({ mine: true })]
        expect(personalStatus(skill({}), published)).toBe('public')
        expect(personalStatus(skill({ submission: submission({ state: 'open' }) }), published)).toBe('in_review')
        expect(personalStatus(skill({ submission: submission({ state: 'changes_requested' }) }), published)).toBe('changes_requested')
        expect(personalStatus(skill({ submission: submission({ state: 'checks_failed' }) }), published)).toBe('checks_failed')
        expect(personalStatus(skill({ submission: submission({ state: 'closed' }) }), published)).toBe('declined')
        expect(personalStatus(skill({}), [company({ mine: false })])).toBe('private')
    })

    it.each([
        ['published', 'public'],
        ['in_review', 'in_review'],
        ['changes_requested', 'changes_requested'],
        ['checks_failed', 'checks_failed'],
        ['not_accepted', 'declined'],
        ['removal_in_review', 'removal_in_review'],
    ] as const)('the author sees %s as %s; anyone else sees public', (status, shown) => {
        expect(companyStatus(company({ mine: true, status }))).toBe(shown)
        expect(companyStatus(company({ mine: false, status }))).toBe('public')
    })

    it('says how long ago the newest sync was', () => {
        const now = Date.parse('2026-12-15T12:00:00Z')
        expect(relativeTime('2026-12-15T11:59:30Z', now)).toBe('just now')
        expect(relativeTime('2026-12-15T11:55:00Z', now)).toBe('5 minutes ago')
        expect(relativeTime('2026-12-14T12:00:00Z', now)).toBe('yesterday')
        expect(relativeTime('not a time', now)).toBe('not a time')
        expect(latestSync([company({ synced_at: '2026-12-14T10:00:00Z' }), company({ synced_at: null }), company({ synced_at: '2026-12-15T10:00:00Z' })])).toBe('2026-12-15T10:00:00Z')
        expect(latestSync([company({})])).toBeNull()
        expect(latestSync([company({ synced_at: 'later' }), company({ synced_at: '2026-12-15T10:00:00Z' })])).toBe('2026-12-15T10:00:00Z')
        expect(relativeTime('2026-12-15T12:05:00Z', now)).toBe('just now')
    })
})

describe('SkillsPanel tabs', () => {
    it('opens on Marketplace and asks for the company list on opening and on each tab', () => {
        const onShowCompany = vi.fn()
        panel({ onShowCompany })
        expect(screen.getAllByRole('tab').map((tab) => tab.textContent?.replace(/\d+$/, ''))).toEqual(['Marketplace', 'Core', 'Personal', 'Submissions'])
        expect(screen.getByRole('tab', { name: /^Marketplace/ })).toHaveAttribute('aria-selected', 'true')
        expect(screen.getByText('Loading…')).toBeInTheDocument()
        expect(onShowCompany).toHaveBeenCalledTimes(1)
        openTab('Core')
        expect(onShowCompany).toHaveBeenCalledTimes(2)
        openTab('Personal')
        expect(onShowCompany).toHaveBeenCalledTimes(3)
        openTab('Submissions')
        expect(onShowCompany).toHaveBeenCalledTimes(4)
    })

    it('reports the open tab to a host that shows it, and follows the tab the host gives', () => {
        const onTabChange = vi.fn()
        const { rerender } = panel({ tab: 'core', onTabChange, company: [] })
        expect(screen.getByRole('tab', { name: /^Core/ })).toHaveAttribute('aria-selected', 'true')
        openTab('Personal')
        expect(onTabChange).toHaveBeenLastCalledWith('personal')
        rerender({ tab: 'submissions', onTabChange, company: [] })
        expect(screen.getByRole('tab', { name: /^Submissions/ })).toHaveAttribute('aria-selected', 'true')
    })

    it('splits the company skills by tier, sorts every tab by name and counts each', () => {
        panel({
            listing: { format: 'f', limits, skills: [skill({ name: 'zeta', menu_name: 'zeta' }), skill({ name: 'alpha', menu_name: 'alpha' })] },
            company: [company({ name: 'tone', tier: 'core' }), company({ name: 'brief' }), company({ name: 'house', tier: 'core' }), company({ name: 'audit' }), company({ name: 'cite', mine: true })],
            publishing: true,
        })
        expect(screen.getByTestId('tab-count-marketplace')).toHaveTextContent('3')
        expect(screen.getByTestId('tab-count-core')).toHaveTextContent('2')
        expect(screen.getByTestId('tab-count-personal')).toHaveTextContent('2')
        expect(screen.getByTestId('tab-count-submissions')).toHaveTextContent('1')
        expect(rowNames('company-skill-')).toEqual(['audit', 'brief', 'cite'])
        openTab('Core')
        expect(rowNames('company-skill-')).toEqual(['house', 'tone'])
        openTab('Personal')
        expect(rowNames('skill-personal-')).toEqual(['alpha', 'zeta'])
    })

    it('shows no company count until the list has loaded', () => {
        panel({ company: null, publishing: true })
        expect(screen.queryByTestId('tab-count-core')).toBeNull()
        expect(screen.queryByTestId('tab-count-marketplace')).toBeNull()
        expect(screen.queryByTestId('tab-count-submissions')).toBeNull()
        expect(screen.getByTestId('tab-count-personal')).toHaveTextContent('0')
    })

    it('says when the company skills were last synced, and Marketplace and Core can refresh them', () => {
        vi.useFakeTimers({ toFake: ['Date'] })
        vi.setSystemTime(Date.parse('2026-12-15T12:00:00Z'))
        try {
            const onShowCompany = vi.fn()
            panel({ company: [company({ synced_at: '2026-12-15T11:00:00Z' }), company({ name: 'house', tier: 'core', synced_at: '2026-12-15T11:50:00Z' })], onShowCompany })
            expect(screen.getByTestId('company-synced')).toHaveTextContent('Synced 10 minutes ago')
            onShowCompany.mockClear()
            fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
            expect(onShowCompany).toHaveBeenCalledTimes(1)
            openTab('Core')
            expect(screen.getByTestId('company-synced')).toHaveTextContent('Synced 10 minutes ago')
            onShowCompany.mockClear()
            fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
            expect(onShowCompany).toHaveBeenCalledTimes(1)
            openTab('Personal')
            expect(screen.queryByTestId('company-synced')).toBeNull()
            expect(screen.queryByRole('button', { name: 'Refresh' })).toBeNull()
        } finally {
            vi.useRealTimers()
        }
    })

    it('says so in one line when a company tab is empty', () => {
        panel({ company: [], publishing: true })
        expect(screen.getByText('No marketplace skills yet.')).toBeInTheDocument()
        openTab('Core')
        expect(screen.getByText('No core skills yet.')).toBeInTheDocument()
        openTab('Submissions')
        expect(screen.getByText('No submissions yet.')).toBeInTheDocument()
    })

    it('shows the error in every tab', () => {
        panel({ error: 'boom', listing: null, company: null })
        expect(screen.getByRole('alert')).toHaveTextContent('boom')
        expect(screen.queryByText('Loading…')).toBeNull()
        openTab('Personal')
        expect(screen.getByRole('alert')).toHaveTextContent('boom')
    })

    it('puts every row in the same four slots on a host with pages, with no visible column headers', () => {
        panel({ listing: { format: 'f', limits, skills: [skill({})] }, company: [company({ name: 'audit' }), company({ name: 'house', tier: 'core' })], onLoadSkill: vi.fn() })
        const slots = (testId: string) => {
            const row = screen.getByTestId(testId)
            expect(row.className).toContain('grid-cols-[minmax(0,1fr)_160px_172px_102px]')
            return row.children.length
        }
        expect(slots('company-skill-audit')).toBe(4)
        openTab('Core')
        expect(slots('company-skill-house')).toBe(4)
        openTab('Personal')
        expect(slots('skill-personal-refund')).toBe(4)
        expect(screen.queryByRole('switch')).toBeNull()
        expect(screen.queryByRole('columnheader')).toBeNull()
        expect(screen.queryByText(/never run/)).toBeNull()
    })
})

describe('tabSubtitle', () => {
    it('tells Personal how to share only when the server can publish', () => {
        expect(tabSubtitle('personal', true)).toBe('Only you can see and use personal skills. To share one with your organization, submit it.')
        expect(tabSubtitle('personal', false)).toBe('Only you can see and use personal skills.')
        expect(tabSubtitle('core', false)).toBe('Core skills come from the Core team or with this app itself, and are on for everyone.')
    })

    it('takes the app name, owners and organization from the config, and a subtitle given there as is', () => {
        const ui = { ...DEFAULT_UI_TEXT, app_name: 'Northwind', core_owner: 'dOS team', organization: 'the company' }
        expect(tabSubtitle('marketplace', true, ui)).toBe('Skills shared by people in the company. Switch on the ones you want to use.')
        expect(tabSubtitle('core', true, ui)).toBe('Core skills come from the dOS team or with Northwind itself, and are on for everyone.')
        expect(tabSubtitle('submissions', true, ui)).toBe(
            'Submit a personal skill to share it with the company. A reviewer checks it first; the marketplace version stays until a change is merged.'
        )
        const own = { ...ui, subtitles: { core: 'Ours.', personal: 'Yours alone.' } }
        expect(tabSubtitle('core', true, own)).toBe('Ours.')
        expect(tabSubtitle('personal', true, own)).toBe('Yours alone. To share one with the company, submit it.')
        expect(tabSubtitle('personal', false, own)).toBe('Yours alone.')
    })
})

describe('SkillsPanel words from the config', () => {
    const ui = { ...DEFAULT_UI_TEXT, app_name: 'Northwind', core_owner: 'dOS team', shipped_owner: 'Northwind team', organization: 'the company', review_noun: 'pull request' }

    it('names the owners and says who updates core skills', () => {
        panel({
            ui,
            listing: { format: 'f', limits, skills: [skill({ namespace: 'shipped', name: 'brief', menu_name: 'brief' })] },
            company: [company({ name: 'house', tier: 'core', added: true })],
        })
        openTab('Core')
        expect(screen.getByTestId('company-skill-house')).toHaveTextContent('dOS team')
        expect(screen.getByTestId('skill-shipped-brief')).toHaveTextContent('Northwind team')
    })

    it('uses the review noun for the review link and on Manage', () => {
        panel({ ui, company: [company({ mine: true, status: 'in_review', submission: submission({}) })], publishing: true, onCheckPublish: checksBy({}) })
        openTab('Submissions')
        expect(screen.getByRole('link', { name: 'In review, open pull request #7' })).toHaveAttribute('href', 'https://github.test/pull/7')
        fireEvent.click(screen.getByRole('button', { name: 'Open refund' }))
        expect(screen.getByRole('link', { name: 'View pull request #7' })).toHaveTextContent('View pull request')
        expect(screen.getByTestId('manage-review')).toHaveTextContent('What happens on pull request #7: reviewer comments, requested changes, approvals.')
    })

    it('names the organization where submitting is off', () => {
        panel({ ui, publishing: false })
        openTab('Submissions')
        expect(screen.getByTestId('submissions-unavailable')).toHaveTextContent('the marketplace shows the skills already shared in the company.')
    })

    it('uses neutral words without a config', () => {
        panel({ listing: { format: 'f', limits, skills: [skill({ namespace: 'shipped', name: 'brief', menu_name: 'brief' })] }, company: [company({ name: 'house', tier: 'core', added: true })] })
        openTab('Core')
        expect(screen.getByTestId('company-skill-house')).toHaveTextContent('Core team')
        expect(screen.getByTestId('skill-shipped-brief')).toHaveTextContent('App team')
        expect(document.body).not.toHaveTextContent(/Northwind|dOS/)
    })
})

describe('SkillsPanel marketplace', () => {
    const withPage = { onLoadSkill: vi.fn().mockResolvedValue({ ...skill({ namespace: 'company' }), body: 'Body.', skill_md: 'Body.', frontmatter: {} }) }
    it('switches a skill on and off on its page through onSetAdded, with no switch or status badge on the row', async () => {
        const onSetAdded = vi.fn().mockResolvedValue(undefined)
        const { rerender } = panel({ company: [company({})], onSetAdded, ...withPage })
        expect(within(screen.getByTestId('company-skill-refund')).queryByRole('switch')).toBeNull()
        expect(screen.queryByTestId('status-refund')).toBeNull()
        fireEvent.click(screen.getByRole('button', { name: 'Open refund' }))
        const off = screen.getByRole('switch', { name: 'Use refund' })
        expect(off).toHaveAttribute('aria-checked', 'false')
        expect(off).not.toHaveAttribute('aria-disabled')
        expect(off.className).toContain('bg-ink-faint')
        fireEvent.click(off)
        await waitFor(() => expect(onSetAdded).toHaveBeenCalledWith(expect.objectContaining({ name: 'refund' }), true))
        rerender({ company: [company({ added: true })], onSetAdded, ...withPage })
        const on = screen.getByRole('switch', { name: 'Use refund' })
        expect(on).toHaveAttribute('aria-checked', 'true')
        expect(on.className).toContain('bg-accent')
        fireEvent.click(on)
        await waitFor(() => expect(onSetAdded).toHaveBeenLastCalledWith(expect.objectContaining({ name: 'refund' }), false))
    })

    it('says why on the page when switching fails', async () => {
        panel({ company: [company({})], onSetAdded: vi.fn().mockRejectedValue(new Error('skill not found')), ...withPage })
        fireEvent.click(screen.getByRole('button', { name: 'Open refund' }))
        fireEvent.click(screen.getByRole('switch', { name: 'Use refund' }))
        expect(await screen.findByRole('alert')).toHaveTextContent('skill not found')
    })

    it('shows the owner and when it was updated for others, and only You for the caller', () => {
        vi.useFakeTimers({ toFake: ['Date'] })
        vi.setSystemTime(Date.parse('2026-12-15T12:00:00Z'))
        try {
            panel({
                company: [
                    company({ name: 'theirs', author: { id: 'u-1', display_name: 'Ada' }, synced_at: '2026-12-15T11:00:00Z' }),
                    company({ name: 'anon', author: { id: 'u-2', display_name: null } }),
                    company({ name: 'mine', mine: true, added: true, synced_at: '2026-12-15T11:00:00Z' }),
                ],
            })
            expect(screen.getByTestId('owner-theirs')).toHaveTextContent('Ada')
            expect(screen.getByTestId('updated-theirs')).toHaveTextContent('Updated 1 hour ago')
            expect(screen.getByTestId('owner-anon')).toHaveTextContent('Someone else')
            expect(screen.queryByTestId('updated-anon')).toBeNull()
            expect(screen.getByTestId('owner-mine')).toHaveTextContent('You')
            expect(screen.queryByTestId('updated-mine')).toBeNull()
            expect(screen.queryByTestId('not-published-mine')).toBeNull()
        } finally {
            vi.useRealTimers()
        }
    })

    it('says when a skill last changed in the repo, and when it was synced from an older server', () => {
        vi.useFakeTimers({ toFake: ['Date'] })
        vi.setSystemTime(Date.parse('2026-12-15T12:00:00Z'))
        try {
            panel({
                company: [
                    company({ name: 'dated', synced_at: '2026-12-15T11:59:30Z', updated_at: '2026-12-12T12:00:00Z' }),
                    company({ name: 'old', synced_at: '2026-12-15T09:00:00Z' }),
                    company({ name: 'house', tier: 'core', added: true, synced_at: '2026-12-15T11:59:30Z', updated_at: '2026-12-14T12:00:00Z' }),
                ],
            })
            expect(screen.getByTestId('updated-dated')).toHaveTextContent('Updated 3 days ago')
            expect(screen.getByTestId('updated-old')).toHaveTextContent('Updated 3 hours ago')
            openTab('Core')
            expect(screen.getByTestId('updated-house')).toHaveTextContent('Updated yesterday')
        } finally {
            vi.useRealTimers()
        }
    })

    it('says how many people added a skill, and nothing for none or without counts', () => {
        panel({
            company: [
                company({ name: 'many', counts: { votes: null, installs: 12 } }),
                company({ name: 'one', counts: { votes: null, installs: 1 } }),
                company({ name: 'none', counts: { votes: null, installs: 0 } }),
                company({ name: 'uncounted', counts: null }),
            ],
        })
        expect(screen.getByTestId('installs-many')).toHaveTextContent(/^12 installs$/)
        expect(screen.getByTestId('installs-one')).toHaveTextContent(/^1 install$/)
        expect(screen.queryByTestId('installs-none')).toBeNull()
        expect(screen.queryByTestId('installs-uncounted')).toBeNull()
    })

    it('gives every row an Open button and no publish or manage action', () => {
        panel({ company: [company({ name: 'theirs' }), company({ name: 'mine', mine: true, status: 'in_review', submission: submission({}) })], publishing: true, ...withPage })
        const open = screen.getByRole('button', { name: 'Open theirs' })
        expect(open.className).toContain('w-[102px]')
        expect(open).toHaveAttribute('data-variant', 'bordered')
        expect(open).not.toHaveAttribute('aria-disabled')
        expect(screen.getByRole('button', { name: 'Open mine' })).toBeInTheDocument()
        expect(screen.queryByTestId('manage-mine')).toBeNull()
        expect(screen.queryByRole('button', { name: /Publish|Submit|Details/ })).toBeNull()
    })

    it('sorts by name, or by installs with ties by name, and does not offer votes yet', () => {
        panel({
            company: [
                company({ name: 'uncounted', counts: null }),
                company({ name: 'some', counts: { votes: null, installs: 3 } }),
                company({ name: 'most', counts: { votes: null, installs: 12 } }),
                company({ name: 'also', counts: { votes: null, installs: 3 } }),
                company({ name: 'none', counts: { votes: null, installs: 0 } }),
            ],
        })
        const sort = screen.getByLabelText('Sort by:')
        expect(rowNames('company-skill-')).toEqual(['also', 'most', 'none', 'some', 'uncounted'])
        fireEvent.change(sort, { target: { value: 'popularity' } })
        expect(rowNames('company-skill-')).toEqual(['most', 'also', 'some', 'none', 'uncounted'])
        expect(within(sort).getByRole('option', { name: 'Votes (coming soon)' })).toBeDisabled()
        openTab('Core')
        expect(screen.queryByLabelText('Sort by:')).toBeNull()
        openTab('Marketplace')
        expect(screen.getByLabelText('Sort by:')).toHaveValue('popularity')
    })

    it('filters by search, on or off, and owner', () => {
        panel({
            company: [
                company({ name: 'audit', description: 'Checks the books.', added: true }),
                company({ name: 'brief', description: 'A short summary.' }),
                company({ name: 'cite', mine: true }),
            ],
        })
        expect(screen.queryByLabelText('Status')).toBeNull()
        fireEvent.change(screen.getByLabelText('Search the marketplace'), { target: { value: 'books' } })
        expect(rowNames('company-skill-')).toEqual(['audit'])
        fireEvent.change(screen.getByLabelText('Search the marketplace'), { target: { value: '' } })
        fireEvent.click(screen.getByRole('button', { name: 'On' }))
        expect(rowNames('company-skill-')).toEqual(['audit'])
        fireEvent.click(screen.getByRole('button', { name: 'Off' }))
        expect(rowNames('company-skill-')).toEqual(['brief', 'cite'])
        fireEvent.click(screen.getByRole('button', { name: 'All' }))
        fireEvent.change(screen.getByLabelText('Owner:'), { target: { value: 'me' } })
        expect(rowNames('company-skill-')).toEqual(['cite'])
        fireEvent.change(screen.getByLabelText('Search the marketplace'), { target: { value: 'nothing like it' } })
        expect(screen.getByText('No skills match these filters.')).toBeInTheDocument()
    })

    it('filters by where a skill works, counting one that runs code as outside the app, and by tag', () => {
        const runs = [{ kind: 'scripts', detail: 'scripts/ is not run', executes: true }]
        panel({
            ui: parseUiText({ app_name: 'Acme', tags: ['Dev', 'Data'] }),
            company: [
                company({ name: 'audit', works_in: 'app_only', tags: ['Data'] }),
                company({ name: 'brief', tags: ['Dev', 'Data'] }),
                company({ name: 'cite', unavailable: runs }),
                company({ name: 'draft', works_in: 'everywhere', unavailable: runs }),
            ],
        })
        const worksIn = screen.getByLabelText('Works in:')
        expect(within(worksIn).getAllByRole('option').map((option) => option.textContent)).toEqual(['Any', 'Everywhere', 'Only in Acme', 'Only outside Acme'])
        fireEvent.change(worksIn, { target: { value: 'everywhere' } })
        expect(rowNames('company-skill-')).toEqual(['brief', 'draft'])
        fireEvent.change(worksIn, { target: { value: 'app_only' } })
        expect(rowNames('company-skill-')).toEqual(['audit'])
        fireEvent.change(worksIn, { target: { value: 'outside_app' } })
        expect(rowNames('company-skill-')).toEqual(['cite'])
        fireEvent.change(worksIn, { target: { value: 'any' } })
        const tags = screen.getByLabelText('Tags:')
        expect(within(tags).getAllByRole('option').map((option) => option.textContent)).toEqual(['Any', 'Dev', 'Data'])
        fireEvent.change(tags, { target: { value: 'Data' } })
        expect(rowNames('company-skill-')).toEqual(['audit', 'brief'])
        fireEvent.change(tags, { target: { value: 'Dev' } })
        expect(rowNames('company-skill-')).toEqual(['brief'])
    })

    it('has no Tags filter when the app configures no tags', () => {
        panel({ company: [company({})] })
        expect(screen.getByLabelText('Works in:')).toBeInTheDocument()
        expect(screen.queryByLabelText('Tags:')).toBeNull()
    })
})

describe('copies in the lists', () => {
    const listing = (sync: SkillSummary['sync']) => ({ format: 'f', limits, skills: [skill({ name: 'copy', menu_name: 'copy', sync, base_version: 2 }), skill({ name: 'own', menu_name: 'own' })] })
    const mine = [company({ name: 'copy', mine: true, version: 3 }), company({ name: 'solo', mine: true, version: 1 })]

    it('marks a copy In sync or Out of sync in Personal, and its hover says which side changed', () => {
        const view = panel({ listing: listing('in_sync'), company: mine })
        openTab('Personal')
        expect(screen.getByTestId('sync-copy')).toHaveTextContent('In sync')
        expect(screen.getByTestId('sync-copy')).toHaveAccessibleDescription('Your personal copy is the same as version 3 in the marketplace.')
        expect(screen.queryByTestId('updated-copy')).toBeNull()
        expect(screen.queryByTestId('sync-own')).toBeNull()

        for (const sync of ['personal_ahead', 'marketplace_newer', 'both_changed'] as const) {
            view.rerender({ listing: listing(sync), company: mine })
            expect(screen.getByTestId('sync-copy')).toHaveTextContent('Out of sync')
            expect(screen.getByTestId('sync-copy')).toHaveAttribute('data-sync', sync)
            expect(screen.getByTestId('sync-copy')).toHaveAccessibleDescription(syncTip(sync, 3))
        }
    })

    it('shows the pill on the caller’s Marketplace row that has a copy, and nothing on one without', () => {
        panel({ listing: listing('marketplace_newer'), company: [...mine, company({ name: 'theirs', mine: false, synced_at: '2026-12-15T11:55:00Z' })] })
        expect(screen.getByTestId('sync-copy')).toHaveTextContent('Out of sync')
        expect(screen.queryByTestId('sync-solo')).toBeNull()
        expect(screen.queryByTestId('sync-theirs')).toBeNull()
        expect(screen.getByTestId('updated-theirs')).toBeInTheDocument()
    })

    it('says the direction in words for each state', () => {
        expect(syncTip('personal_ahead', 4)).toBe('You changed your personal copy. The marketplace still has version 4.')
        expect(syncTip('marketplace_newer', 4)).toBe('The marketplace has a newer version (4). Pull it to update your personal copy.')
        expect(syncTip('both_changed', 4)).toBe('You changed your personal copy, and the marketplace has a newer version (4).')
    })
})

describe('SkillsClient copies', () => {
    it('pulls with replace and forks with the new name and namespace', async () => {
        const fetch = vi.fn(async () => new Response(JSON.stringify(skill({})), { status: 201, headers: { 'content-type': 'application/json' } }))
        vi.stubGlobal('fetch', fetch)
        const client = new SkillsClient('http://api.test', undefined, vi.fn())
        await client.pull('review')
        await client.fork('shipped', 'house', 'house-copy')
        const sent = fetch.mock.calls.map((call) => {
            const [url, init] = call as unknown as [string, RequestInit]
            return [String(url), JSON.parse(String(init.body))]
        })
        expect(sent).toEqual([
            ['http://api.test/api/skills/company/edit', { name: 'review', replace: true }],
            ['http://api.test/api/skills/company/fork', { name: 'house', new_name: 'house-copy', namespace: 'shipped' }],
        ])
    })
    it('asks the publish check with a GET that carries the name', async () => {
        const answer: PublishCheck = { kind: null, refusal: 'runs_code', reason: 'it would run code' }
        const fetch = vi.fn(async () => new Response(JSON.stringify(answer), { status: 200, headers: { 'content-type': 'application/json' } }))
        vi.stubGlobal('fetch', fetch)
        const client = new SkillsClient('http://api.test', undefined, vi.fn())
        expect(await client.checkPublish('a b')).toEqual(answer)
        const [url, init] = fetch.mock.calls[0] as unknown as [string, RequestInit | undefined]
        expect(String(url)).toBe('http://api.test/api/skills/personal/publish/check?name=a%20b')
        expect(init?.method ?? 'GET').toBe('GET')
    })
})

describe('SkillsPanel core', () => {
    const withPage = { onLoadSkill: vi.fn().mockResolvedValue({ ...skill({ namespace: 'company' }), body: 'Body.', skill_md: 'Body.', frontmatter: {} }) }
    it('lists the owner, when it was updated and a Details placeholder without a page, with no search', () => {
        vi.useFakeTimers({ toFake: ['Date'] })
        vi.setSystemTime(Date.parse('2026-12-15T12:00:00Z'))
        try {
            panel({ company: [company({ name: 'house', tier: 'core', added: true, synced_at: '2026-12-14T12:00:00Z' })], onSetAdded: vi.fn() })
            openTab('Core')
            const row = screen.getByTestId('company-skill-house')
            expect(row).toHaveAttribute('data-tier', 'core')
            expect(row).toHaveTextContent('Core team')
            expect(screen.getByTestId('updated-house')).toHaveTextContent('Updated yesterday')
            expect(screen.queryByTestId('status-house')).toBeNull()
            expect(screen.queryByRole('searchbox')).toBeNull()
            expectComingSoon(screen.getByRole('button', { name: 'Details of house' }))
        } finally {
            vi.useRealTimers()
        }
    })

    it('shows the switch on its page on and locked, and says why on hover and focus', () => {
        const onSetAdded = vi.fn()
        panel({ company: [company({ name: 'house', tier: 'core', added: false })], onSetAdded, ...withPage })
        openTab('Core')
        expect(screen.queryByRole('switch')).toBeNull()
        fireEvent.click(screen.getByRole('button', { name: 'Open house' }))
        const toggle = screen.getByRole('switch', { name: 'Use house' })
        expect(toggle).toHaveAttribute('aria-checked', 'true')
        expect(toggle).toHaveAttribute('aria-disabled', 'true')
        expect(toggle.className).toContain('cursor-not-allowed')
        expect(toggle.className).toContain('opacity-50')
        expect(toggle).toHaveAccessibleDescription('Core skills are always on, so you cannot switch them off. The Core team updates them.')
        const tip = screen.getByTestId('switch-tip-house')
        expect(tip).toHaveAttribute('role', 'tooltip')
        expect(tip.className).toContain('group-hover:visible')
        expect(tip.className).toContain('group-focus-within:visible')
        fireEvent.click(toggle)
        expect(onSetAdded).not.toHaveBeenCalled()
        expect(toggle).toHaveAttribute('aria-checked', 'true')
    })

    it('lists the skills shipped with this agent among the core ones, by name, each opening its page', () => {
        const onEdit = vi.fn()
        const { onLoadSkill } = withPage
        panel({
            onLoadSkill,
            listing: { format: 'f', limits, skills: [skill({}), skill({ namespace: 'shipped', name: 'brief', menu_name: 'brief', mode: 'agent', updated_at: '2026-12-14T12:00:00Z' })] },
            company: [company({ name: 'house', tier: 'core', added: true }), company({ name: 'access', tier: 'core', added: true })],
            onEdit,
        })
        expect(screen.queryByTestId('skill-shipped-brief')).toBeNull()
        openTab('Core')
        expect(screen.getByTestId('tab-count-core')).toHaveTextContent('3')
        const names = screen.getAllByRole('listitem').map((row) => row.getAttribute('data-testid'))
        expect(names).toEqual(['company-skill-access', 'skill-shipped-brief', 'company-skill-house'])
        expect(screen.getByTestId('skill-shipped-brief')).toHaveTextContent('App team')
        expect(screen.queryByTestId('updated-brief')).toBeNull()
        fireEvent.click(screen.getByRole('button', { name: 'Open brief' }))
        expect(onLoadSkill).toHaveBeenLastCalledWith('shipped', 'brief')
        expect(screen.getByTestId('skill-page')).toHaveAttribute('data-namespace', 'shipped')
        expect(screen.getByRole('switch', { name: 'Use brief' })).toHaveAttribute('aria-disabled', 'true')
        expect(screen.getByRole('switch', { name: 'Use brief' })).toHaveAccessibleDescription('Shipped skills come with this app and are always on, so you cannot switch them off.')
        expect(screen.getByTestId('switch-tip-brief')).not.toHaveTextContent('Core team')
        expect(onEdit).not.toHaveBeenCalled()
    })

    it('shows the shipped skills before the company list arrives, and when it never does', () => {
        const shippedOnly = { format: 'f', limits, skills: [skill({ namespace: 'shipped', name: 'brief', menu_name: 'brief' })] }
        const { unmount } = panel({ listing: shippedOnly, company: null })
        openTab('Core')
        expect(screen.getByTestId('skill-shipped-brief')).toBeInTheDocument()
        expect(screen.getByText('Loading…')).toBeInTheDocument()
        unmount()
        panel({ listing: shippedOnly, company: null, error: 'company list failed' })
        openTab('Core')
        expect(screen.getByTestId('skill-shipped-brief')).toBeInTheDocument()
        expect(screen.queryByText('Loading…')).toBeNull()
    })
})

describe('SkillsPanel personal', () => {
    const withPage = { onLoadSkill: vi.fn().mockResolvedValue({ ...skill({ namespace: 'company' }), body: 'Body.', skill_md: 'Body.', frontmatter: {} }) }
    it('marks a skill with parts that will not run, opens its page from Open, and the editor from Edit and New', () => {
        const onEdit = vi.fn()
        panel({
            ...withPage,
            listing: {
                format: 'f',
                limits,
                skills: [
                    skill({ unavailable: [{ kind: 'hooks', detail: 'frontmatter hooks (PreToolUse) are not registered', executes: true }] }),
                    skill({ namespace: 'shipped', name: 'house', menu_name: 'house' }),
                ],
            },
            onEdit,
        })
        openTab('Personal')
        const chip = screen.getByTestId('not-run-refund')
        expect(chip.tagName).toBe('BUTTON')
        expect(chip).toHaveAccessibleDescription('Not run here: frontmatter hooks (PreToolUse) are not registered')
        expect(screen.getByTestId('not-run-tip-refund')).toHaveAttribute('role', 'tooltip')
        expect(screen.queryByTestId('skill-shipped-house')).toBeNull()
        expect(screen.queryByRole('button', { name: 'Edit refund' })).toBeNull()
        fireEvent.click(screen.getByRole('button', { name: 'New' }))
        expect(onEdit).toHaveBeenLastCalledWith({ kind: 'new' })
        const open = screen.getByRole('button', { name: 'Open refund' })
        expect(open.className).toContain('w-[102px]')
        fireEvent.click(open)
        fireEvent.click(screen.getByRole('button', { name: 'Edit refund' }))
        expect(onEdit).toHaveBeenLastCalledWith({ kind: 'edit', skill: expect.objectContaining({ name: 'refund' }) })
        expect(screen.queryByRole('button', { name: /New skill/ })).toBeNull()
    })

    it('says when a skill was updated, and nothing for a copy of the caller’s company skill', () => {
        vi.useFakeTimers({ toFake: ['Date'] })
        vi.setSystemTime(Date.parse('2026-12-15T12:00:00Z'))
        try {
            panel({
                listing: {
                    format: 'f',
                    limits,
                    skills: [
                        skill({ name: 'own', menu_name: 'own', updated_at: '2026-12-15T11:55:00Z' }),
                        skill({ name: 'copy', menu_name: 'copy', updated_at: '2026-12-15T11:55:00Z' }),
                        skill({ name: 'theirs', menu_name: 'theirs', updated_at: '2026-12-15T11:55:00Z' }),
                    ],
                },
                company: [company({ name: 'copy', mine: true }), company({ name: 'theirs', mine: false })],
            })
            openTab('Personal')
            expect(screen.getByTestId('updated-own')).toHaveTextContent('Updated 5 minutes ago')
            expect(screen.getByTestId('updated-theirs')).toHaveTextContent('Updated 5 minutes ago')
            expect(screen.queryByTestId('updated-copy')).toBeNull()
            expect(screen.queryByTestId('not-published-copy')).toBeNull()
            expect(screen.queryByTestId('status-own')).toBeNull()
        } finally {
            vi.useRealTimers()
        }
    })

    it('shows the switch on its page, on and locked until personal skills can be switched off', () => {
        panel({ listing: { format: 'f', limits, skills: [skill({})] }, ...withPage })
        openTab('Personal')
        expect(screen.queryByRole('switch')).toBeNull()
        fireEvent.click(screen.getByRole('button', { name: 'Open refund' }))
        const toggle = screen.getByRole('switch', { name: 'Use refund' })
        expect(toggle).toHaveAttribute('aria-checked', 'true')
        expect(toggle).toHaveAttribute('aria-disabled', 'true')
        expect(toggle).toHaveAccessibleDescription('Switching personal skills off is coming soon.')
        expect(screen.getByTestId('switch-tip-refund')).toHaveAttribute('role', 'tooltip')
    })

    it('counts the personal skills against the limit', () => {
        panel({ listing: { format: 'f', limits, skills: [skill({})] } })
        openTab('Personal')
        expect(screen.getByTestId('personal-limit')).toHaveTextContent('1 of 10 personal skills')
    })

    it('filters by search, and on or off', () => {
        panel({
            listing: {
                format: 'f',
                limits,
                skills: [skill({ name: 'refund', menu_name: 'refund', description: 'When money is owed.' }), skill({ name: 'brief', menu_name: 'brief', description: 'A short summary.' })],
            },
        })
        openTab('Personal')
        expect(screen.queryByLabelText('Status')).toBeNull()
        fireEvent.change(screen.getByLabelText('Search personal skills'), { target: { value: 'MONEY' } })
        expect(rowNames('skill-personal-')).toEqual(['refund'])
        fireEvent.change(screen.getByLabelText('Search personal skills'), { target: { value: '' } })
        fireEvent.click(screen.getByRole('button', { name: 'Off' }))
        expect(rowNames('skill-personal-')).toEqual([])
        expect(screen.getByText('No skills match these filters.')).toBeInTheDocument()
        fireEvent.click(screen.getByRole('button', { name: 'On' }))
        expect(rowNames('skill-personal-')).toEqual(['brief', 'refund'])
    })

    it('filters by where a skill works and by tag', () => {
        panel({
            ui: parseUiText({ app_name: 'Acme', tags: ['Dev', 'HR'] }),
            listing: {
                format: 'f',
                limits,
                skills: [
                    skill({ name: 'refund', menu_name: 'refund', works_in: 'app_only', tags: ['HR'] }),
                    skill({ name: 'brief', menu_name: 'brief', tags: ['Dev'] }),
                    skill({ name: 'lint', menu_name: 'lint', unavailable: [{ kind: 'scripts', detail: 'scripts/ is not run', executes: true }] }),
                ],
            },
        })
        openTab('Personal')
        fireEvent.change(screen.getByLabelText('Works in:'), { target: { value: 'everywhere' } })
        expect(rowNames('skill-personal-')).toEqual(['brief'])
        fireEvent.change(screen.getByLabelText('Works in:'), { target: { value: 'outside_app' } })
        expect(rowNames('skill-personal-')).toEqual(['lint'])
        fireEvent.change(screen.getByLabelText('Works in:'), { target: { value: 'any' } })
        fireEvent.change(screen.getByLabelText('Tags:'), { target: { value: 'HR' } })
        expect(rowNames('skill-personal-')).toEqual(['refund'])
    })
})

describe('SkillsPanel submissions', () => {
    it('lists the caller’s company skills and the personal skills sent for their first review, by name', () => {
        panel({
            listing: {
                format: 'f',
                limits,
                skills: [
                    skill({ name: 'zeta', menu_name: 'zeta', submission: submission({}) }),
                    skill({ name: 'copy', menu_name: 'copy', submission: submission({ kind: 'version' }) }),
                    skill({ name: 'plain', menu_name: 'plain' }),
                    skill({ name: 'landed', menu_name: 'landed', submission: submission({ state: 'merged' }) }),
                ],
            },
            company: [company({ name: 'copy', mine: true, status: 'in_review' }), company({ name: 'alpha', tier: 'core', mine: true }), company({ name: 'other' })],
            publishing: true,
        })
        openTab('Submissions')
        expect(rowNames('submission-')).toEqual(['alpha', 'copy', 'zeta'])
        expect(screen.getByTestId('tab-count-submissions')).toHaveTextContent('3')
        expect(screen.queryByRole('switch')).toBeNull()
    })

    it.each([
        ['published', 'public', 'Public'],
        ['in_review', 'in_review', 'In review'],
        ['changes_requested', 'changes_requested', 'Changes requested'],
        ['checks_failed', 'checks_failed', 'Checks failed'],
        ['not_accepted', 'declined', 'Declined'],
        ['removal_in_review', 'removal_in_review', 'In review'],
    ] as const)('shows a company skill that is %s as %s, with no Not published pill', (status, shown, label) => {
        panel({ company: [company({ mine: true, status })], publishing: true })
        openTab('Submissions')
        const badge = screen.getByTestId('status-refund')
        expect(badge).toHaveAttribute('data-status', shown)
        expect(badge).toHaveTextContent(label)
        // The author must act on these two: the whole badge is amber, not only its dot.
        expect(badge.firstElementChild!.className.includes('border-warning')).toBe(['changes_requested', 'checks_failed'].includes(shown))
        expect(screen.queryByTestId('not-published-refund')).toBeNull()
    })

    it('shows the sync pill of the caller’s copy on their company skill’s row', () => {
        panel({ listing: { format: 'f', limits, skills: [skill({ sync: 'personal_ahead' })] }, company: [company({ mine: true })], publishing: true })
        openTab('Submissions')
        expect(within(screen.getByTestId('submission-refund')).getByTestId('sync-refund')).toHaveTextContent('Out of sync')
    })

    it.each([
        ['open', 'In review', 'Only in Personal until a reviewer merges it.'],
        ['changes_requested', 'Changes requested', 'Only in Personal until a reviewer merges it.'],
        ['checks_failed', 'Checks failed', 'Only in Personal until a reviewer merges it.'],
        ['closed', 'Declined', 'Only in Personal. A reviewer declined it, so it is not in the marketplace.'],
    ] as const)('shows a first submission that is %s as %s and Not published', (state, label, tip) => {
        panel({ listing: { format: 'f', limits, skills: [skill({ submission: submission({ state }) })] }, company: [], publishing: true })
        openTab('Submissions')
        const badge = screen.getByTestId('status-refund')
        expect(badge).toHaveTextContent(label)
        expect(badge).toHaveAttribute('href', 'https://github.test/pull/7')
        const pill = screen.getByTestId('not-published-refund')
        expect(pill).toHaveTextContent('Not published')
        expect(pill.tagName).toBe('BUTTON')
        expect(pill).toHaveAccessibleDescription(tip)
        expect(screen.getByTestId('not-published-tip-refund')).toHaveAttribute('role', 'tooltip')
    })

    it('renders a non-http pull request url as text without a link', () => {
        panel({ listing: { format: 'f', limits, skills: [skill({ submission: submission({ url: 'javascript:alert(1)' }) })] }, company: [], publishing: true })
        openTab('Submissions')
        expect(screen.getByTestId('status-refund')).not.toHaveAttribute('href')
    })

    it('says submitting is not available when the server cannot publish', () => {
        panel({ listing: { format: 'f', limits, skills: [skill({ submission: submission({}) })] }, company: [company({ name: 'mine', mine: true })], publishing: false })
        expect(screen.queryByTestId('tab-count-submissions')).toBeNull()
        openTab('Submissions')
        expectComingSoon(screen.getByTestId('submissions-submit'))
        const placeholder = screen.getByTestId('submissions-unavailable')
        expect(placeholder).toHaveTextContent('Submitting is not available here yet')
        expect(placeholder).toHaveTextContent('We are working on it. Until then, your skills stay in Personal, and the marketplace shows the skills already shared in your organization.')
        expect(rowNames('submission-')).toEqual([])
    })
})

const passes: PublishCheck = { kind: 'publish', refusal: null, reason: null }
const checksBy = (answers: Record<string, PublishCheck>) => vi.fn((name: string) => Promise.resolve(answers[name] ?? passes))
const words = { ...DEFAULT_UI_TEXT, app_name: 'Northwind', review_noun: 'pull request', source_label: 'GitHub' }
const toasted = (props: Partial<PanelProps>) => {
    const view = render(
        <ToastProvider>
            <SkillsPanel {...baseProps()} {...props} />
        </ToastProvider>
    )
    return view
}

describe('SkillsPanel submissions for a host without the publish check', () => {
    it('Submit lists the personal skills not in the marketplace and not waiting for a reviewer, and sends one', async () => {
        const onPublish = vi.fn().mockResolvedValue(undefined)
        panel({
            listing: {
                format: 'f',
                limits,
                skills: [
                    skill({ name: 'zeta', menu_name: 'zeta' }),
                    skill({ name: 'alpha', menu_name: 'alpha', submission: submission({ state: 'closed' }) }),
                    skill({ name: 'open', menu_name: 'open', submission: submission({ state: 'open' }) }),
                    skill({ name: 'asked', menu_name: 'asked', submission: submission({ state: 'changes_requested' }) }),
                    skill({ name: 'fixing', menu_name: 'fixing', submission: submission({ state: 'checks_failed' }) }),
                    skill({ name: 'copy', menu_name: 'copy' }),
                    skill({ name: 'landed', menu_name: 'landed', submission: submission({ state: 'merged' }) }),
                    skill({ name: 'hooks', menu_name: 'hooks', unavailable: [{ kind: 'hooks', detail: 'hooks are not registered', executes: true }] }),
                    skill({ name: 'model', menu_name: 'model', unavailable: [{ kind: 'model', detail: '`model: x` is not applied', executes: false }] }),
                ],
            },
            company: [company({ name: 'copy', mine: true })],
            publishing: true,
            onPublish,
        })
        openTab('Submissions')
        const submit = screen.getByTestId('submissions-submit')
        expect(submit).toHaveAttribute('data-variant', 'solid')
        fireEvent.click(submit)
        expect(screen.getByRole('menu').dataset.surface).toBe('menu')
        expect(screen.getAllByRole('menuitem').map((item) => item.textContent)).toEqual(['/alpha', '/asked', '/fixing', '/hooksHas parts that would run code', '/model', '/zeta'])
        const refused = screen.getByTestId('submit-hooks')
        expect(refused).toHaveAttribute('aria-disabled', 'true')
        fireEvent.click(refused)
        expect(onPublish).not.toHaveBeenCalled()
        fireEvent.click(screen.getByRole('menuitem', { name: '/zeta' }))
        await waitFor(() => expect(onPublish).toHaveBeenCalledWith('zeta', ''))
    })
    it('Submit says when there is nothing to submit, and shows the reason a submission fails', async () => {
        const onPublish = vi.fn().mockRejectedValue(new Error('a company skill named refund already exists'))
        const { rerender } = panel({ listing: { format: 'f', limits, skills: [] }, company: [], publishing: true, onPublish })
        openTab('Submissions')
        fireEvent.click(screen.getByTestId('submissions-submit'))
        const none = screen.getByRole('menuitem', { name: 'No personal skills to submit' })
        expect(none).toHaveAttribute('aria-disabled', 'true')
        fireEvent.click(none)
        expect(onPublish).not.toHaveBeenCalled()
        expect(screen.getByRole('menu')).toBeInTheDocument()
        fireEvent.keyDown(none, { key: 'Escape' })

        rerender({ listing: { format: 'f', limits, skills: [skill({})] }, company: [], publishing: true, onPublish, tab: 'submissions' })
        fireEvent.click(screen.getByTestId('submissions-submit'))
        fireEvent.click(screen.getByRole('menuitem', { name: '/refund' }))
        expect(await screen.findByRole('alert')).toHaveTextContent('already exists')
    })
    it('Manage on a company skill edits it, then submits the new version with notes', async () => {
        const onEditCompany = vi.fn().mockResolvedValue(undefined)
        const onPublish = vi.fn().mockResolvedValue(undefined)
        const { rerender } = panel({ company: [company({ mine: true })], publishing: true, onEditCompany, onPublish })
        openTab('Submissions')
        const manage = screen.getByTestId('manage-refund')
        expect(manage.className).toContain('w-[102px]')
        expect(manage).not.toHaveAttribute('data-size')
        expect(menuItems('refund')).toEqual(['Edit'])
        fireEvent.click(screen.getByRole('menuitem', { name: 'Edit' }))
        await waitFor(() => expect(onEditCompany).toHaveBeenCalledWith(expect.objectContaining({ name: 'refund' })))

        rerender({ company: [company({ mine: true, draft: true })], publishing: true, onEditCompany, onPublish, tab: 'submissions' })
        expect(screen.queryByTestId('draft-refund')).toBeNull()
        expect(screen.queryByTestId('notes-refund')).toBeNull()
        expect(menuItems('refund')).toEqual(['Submit new version'])
        fireEvent.click(screen.getByRole('menuitem', { name: 'Submit new version' }))
        fireEvent.change(screen.getByTestId('notes-refund'), { target: { value: ' Clearer steps ' } })
        fireEvent.click(screen.getByTestId('publish-version-refund'))
        await waitFor(() => expect(onPublish).toHaveBeenCalledWith('refund', 'Clearer steps'))
        expect(screen.queryByTestId('notes-refund')).toBeNull()
    })
    it('keeps the new-version form and its notes when the submission fails', async () => {
        const onPublish = vi.fn().mockRejectedValueOnce(new Error('pull request failed')).mockResolvedValueOnce(undefined)
        panel({ company: [company({ mine: true, draft: true })], publishing: true, onPublish, tab: 'submissions' })
        fireEvent.click(screen.getByTestId('manage-refund'))
        fireEvent.click(screen.getByRole('menuitem', { name: 'Submit new version' }))
        fireEvent.change(screen.getByTestId('notes-refund'), { target: { value: 'Clearer steps' } })
        fireEvent.click(screen.getByTestId('publish-version-refund'))
        expect(await screen.findByRole('alert')).toHaveTextContent('pull request failed')
        expect(screen.getByTestId('notes-refund')).toHaveValue('Clearer steps')
        fireEvent.click(screen.getByTestId('publish-version-refund'))
        await waitFor(() => expect(screen.queryByTestId('notes-refund')).toBeNull())
        expect(onPublish).toHaveBeenLastCalledWith('refund', 'Clearer steps')
    })
    it('sends the new version with Enter in the notes field', async () => {
        const onPublish = vi.fn().mockResolvedValue(undefined)
        panel({ company: [company({ mine: true, draft: true })], publishing: true, onPublish, tab: 'submissions' })
        fireEvent.click(screen.getByTestId('manage-refund'))
        fireEvent.click(screen.getByRole('menuitem', { name: 'Submit new version' }))
        const notes = screen.getByTestId('notes-refund')
        fireEvent.change(notes, { target: { value: ' Clearer steps ' } })
        expect(screen.getByRole('button', { name: 'Cancel' })).toHaveAttribute('type', 'button')
        fireEvent.submit(notes.closest('form') as HTMLFormElement)
        await waitFor(() => expect(onPublish).toHaveBeenCalledWith('refund', 'Clearer steps'))
    })
    it('Manage on a company skill in review only opens its review', () => {
        panel({ company: [company({ mine: true, draft: true, status: 'in_review', submission: submission({ kind: 'version' }) })], publishing: true, onPublish: vi.fn(), onEditCompany: vi.fn() })
        openTab('Submissions')
        expect(menuItems('refund')).toEqual(['Open review'])
        expect(screen.getByRole('menuitem', { name: 'Open review' })).toHaveAttribute('href', 'https://github.test/pull/7')
    })
    it.each(['changes_requested', 'checks_failed'] as const)('Manage on a company skill whose new version is %s submits it again', (state) => {
        panel({ company: [company({ mine: true, draft: true, status: state, submission: submission({ state, kind: 'version' }) })], publishing: true, onPublish: vi.fn(), onEditCompany: vi.fn() })
        openTab('Submissions')
        expect(screen.getByTestId('status-refund')).toHaveAttribute('data-status', state)
        expect(menuItems('refund')).toEqual(['Submit new version', 'Open review'])
    })
    it('Manage is disabled when a company skill offers nothing', () => {
        panel({ company: [company({ mine: true, draft: true, submission: submission({ url: 'javascript:alert(1)' }) })], publishing: true })
        openTab('Submissions')
        expectBlocked(screen.getByTestId('manage-refund'), 'Nothing to do with this skill here yet.')
    })
    it('Manage on a first submission edits the personal skill and opens its review', () => {
        const onEdit = vi.fn()
        panel({ listing: { format: 'f', limits, skills: [skill({ submission: submission({}) })] }, company: [], publishing: true, onEdit })
        openTab('Submissions')
        expect(menuItems('refund')).toEqual(['Edit', 'Open review'])
        expect(screen.getByRole('menuitem', { name: 'Open review' })).toHaveAttribute('href', 'https://github.test/pull/7')
        fireEvent.click(screen.getByRole('menuitem', { name: 'Edit' }))
        expect(onEdit).toHaveBeenCalledWith({ kind: 'edit', skill: expect.objectContaining({ name: 'refund' }) })
    })
    it('toasts a submission whose host resolves onPublish to nothing', async () => {
        const onPublish = vi.fn().mockResolvedValue(undefined)
        toasted({ ui: words, listing: { format: 'f', limits, skills: [skill({})] }, company: [], publishing: true, onPublish, onCheckPublish: checksBy({}), tab: 'submissions' })
        fireEvent.click(screen.getByTestId('submissions-submit'))
        await waitFor(() => expect(screen.getByTestId('pick-refund')).not.toHaveAttribute('aria-disabled'))
        fireEvent.click(screen.getByTestId('pick-refund'))
        fireEvent.click(screen.getByTestId('skill-submit-confirm'))
        await waitFor(() => expect(screen.queryByTestId('skill-submit')).toBeNull())
        expect(onPublish).toHaveBeenCalledWith('refund', '')
        expect(screen.getByRole('status')).toHaveTextContent('Pull request opened.')
    })
})

describe('SkillsPanel submitting', () => {
    it('New opens a pick of the personal skills; one the server would refuse is disabled with its reason', async () => {
        const onCheckPublish = checksBy({
            hooks: { kind: null, refusal: 'runs_code', reason: "'hooks' cannot be published because it would run code: hooks" },
            taken: { kind: null, refusal: 'name_taken', reason: "a company skill is already called 'taken'" },
            asked: { kind: null, refusal: 'in_review', reason: "'asked' is already in review" },
            same: { kind: null, refusal: 'nothing_to_submit', reason: "nothing changed in 'same' since the company version" },
        })
        panel({
            listing: { format: 'f', limits, skills: ['zeta', 'hooks', 'taken', 'asked', 'same'].map((name) => skill({ name, menu_name: name })) },
            company: [company({ name: 'taken' }), company({ name: 'same', mine: true, version: 2 })],
            publishing: true,
            onPublish: vi.fn(),
            onCheckPublish,
            tab: 'submissions',
        })
        const submit = screen.getByTestId('submissions-submit')
        expect(submit).toHaveAttribute('data-variant', 'solid')
        fireEvent.click(submit)
        expect(screen.getByRole('heading', { name: 'Submit a personal skill' })).toBeInTheDocument()
        expect(rowNames('pick-').filter((id) => !id.startsWith('reason-'))).toEqual(['asked', 'hooks', 'same', 'taken', 'zeta'])
        expect(screen.getByTestId('pick-zeta')).toHaveAttribute('aria-disabled', 'true')
        expect(screen.getByTestId('pick-reason-zeta')).toHaveTextContent('Checking whether it can be submitted…')
        await waitFor(() => expect(screen.getByTestId('pick-zeta')).not.toHaveAttribute('aria-disabled'))
        expect(screen.getByTestId('pick-hooks')).toHaveAccessibleDescription('Not allowed: skills that run scripts cannot be submitted yet.')
        expect(screen.getByTestId('pick-taken')).toHaveAccessibleDescription('A marketplace skill has this name, so you cannot submit yours. Rename it to submit it.')
        expect(screen.getByTestId('pick-asked')).toHaveAccessibleDescription('Not allowed: it is in review already.')
        expect(screen.getByTestId('pick-same')).toHaveAccessibleDescription('Nothing to submit: your copy is the same as version 2.')
        expect(onCheckPublish).toHaveBeenCalledTimes(5)

        fireEvent.click(screen.getByTestId('pick-hooks'))
        expect(screen.getByTestId('skill-pick')).toBeInTheDocument()
        fireEvent.click(screen.getByTestId('pick-zeta'))
        expect(screen.queryByTestId('skill-pick')).toBeNull()
        expect(screen.getByRole('heading', { name: 'Submit zeta' })).toBeInTheDocument()
        fireEvent.click(screen.getByTestId('skill-submit-back'))
        expect(await screen.findByTestId('skill-pick')).toBeInTheDocument()
    })

    it('the pick runs at most four checks at once, checks names added while open, and a failed check leaves the row usable', async () => {
        const pending: { name: string; resolve: (answer: PublishCheck) => void; reject: (error: Error) => void }[] = []
        const onCheckPublish = vi.fn(
            (name: string) =>
                new Promise<PublishCheck>((resolve, reject) => {
                    pending.push({ name, resolve, reject })
                })
        )
        const names = ['a1', 'a2', 'a3', 'a4', 'a5', 'a6']
        const props = (list: string[]): Partial<PanelProps> => ({
            listing: { format: 'f', limits, skills: list.map((name) => skill({ name, menu_name: name })) },
            company: [],
            publishing: true,
            onPublish: vi.fn(),
            onCheckPublish,
            tab: 'submissions',
        })
        const { rerender } = panel(props(names))
        fireEvent.click(screen.getByTestId('submissions-submit'))
        expect(onCheckPublish).toHaveBeenCalledTimes(4)
        await act(async () => pending[0].resolve(passes))
        expect(onCheckPublish).toHaveBeenCalledTimes(5)
        await act(async () => pending[1].reject(new Error('network down')))
        expect(onCheckPublish).toHaveBeenCalledTimes(6)
        expect(screen.getByTestId('pick-a2')).not.toHaveAttribute('aria-disabled')
        expect(screen.queryByTestId('pick-reason-a2')).toBeNull()

        rerender(props([...names, 'b7']))
        await act(async () => {
            for (const call of pending.slice(2)) call.resolve(passes)
        })
        await act(async () => {
            for (const call of pending.slice(6)) call.resolve(passes)
        })
        expect(onCheckPublish.mock.calls.map(([name]) => name).sort()).toEqual([...names, 'b7'])
        expect(screen.queryByText('Checking whether it can be submitted…')).toBeNull()
        expect(screen.getByTestId('pick-b7')).not.toHaveAttribute('aria-disabled')
    })

    it('disables Back and Cancel while a Submit runs, and frees them when it is refused', async () => {
        let refuse: (error: Error) => void = () => {}
        const onPublish = vi.fn(
            () =>
                new Promise<Submission>((_, reject) => {
                    refuse = reject
                })
        )
        toasted({ ui: words, listing: { format: 'f', limits, skills: [skill({})] }, company: [], publishing: true, onPublish, onCheckPublish: checksBy({}), tab: 'submissions' })
        fireEvent.click(screen.getByTestId('submissions-submit'))
        await waitFor(() => expect(screen.getByTestId('pick-refund')).not.toHaveAttribute('aria-disabled'))
        fireEvent.click(screen.getByTestId('pick-refund'))
        fireEvent.click(screen.getByTestId('skill-submit-confirm'))
        await waitFor(() => expect(screen.getByTestId('skill-submit-back')).toBeDisabled())
        expect(screen.getByTestId('skill-submit-confirm')).toBeDisabled()
        fireEvent.click(screen.getByTestId('skill-submit-back'))
        expect(screen.getByTestId('skill-submit')).toBeInTheDocument()
        await act(async () => refuse(new Error('could not open the pull request: RuntimeError')))
        expect(await screen.findByTestId('skill-submit-error')).toBeInTheDocument()
        expect(screen.getByTestId('skill-submit-back')).not.toBeDisabled()
        fireEvent.click(screen.getByTestId('skill-submit-back'))
        expect(await screen.findByTestId('skill-pick')).toBeInTheDocument()
    })

    it('offers Rename on a pick row whose name a marketplace skill took, and opens the editor on its Name', async () => {
        const onEdit = vi.fn()
        panel({
            listing: { format: 'f', limits, skills: ['taken', 'zeta'].map((name) => skill({ name, menu_name: name })) },
            company: [company({ name: 'taken' })],
            publishing: true,
            onPublish: vi.fn(),
            onCheckPublish: checksBy({ taken: { kind: null, refusal: 'name_taken', reason: "a company skill is already called 'taken'" } }),
            onEdit,
            tab: 'submissions',
        })
        fireEvent.click(screen.getByTestId('submissions-submit'))
        const rename = await screen.findByRole('button', { name: 'Rename taken' })
        expect(screen.getByTestId('pick-taken')).toHaveAccessibleDescription('A marketplace skill has this name, so you cannot submit yours. Rename it to submit it.')
        expect(screen.queryByRole('button', { name: 'Rename zeta' })).toBeNull()
        fireEvent.click(rename)
        expect(onEdit).toHaveBeenCalledWith({ kind: 'edit', skill: expect.objectContaining({ name: 'taken' }), focus: 'name' })
        expect(screen.queryByTestId('skill-pick')).toBeNull()
    })

    it('offers Rename on a pick row for every refusal that says to rename, also with no marketplace skill of that name', async () => {
        const onEdit = vi.fn()
        panel({
            listing: { format: 'f', limits, skills: ['busy', 'pr_review', 'long', 'zeta'].map((name) => skill({ name, menu_name: name })) },
            company: [],
            publishing: true,
            onPublish: vi.fn(),
            onCheckPublish: checksBy({
                busy: { kind: null, refusal: 'name_taken', reason: "someone else's skill called 'busy' is already in review" },
                pr_review: { kind: null, refusal: 'not_publishable', reason: 'x', rule: 'underscore' },
                long: { kind: null, refusal: 'not_publishable', reason: 'x', rule: 'description_too_long' },
            }),
            onEdit,
            tab: 'submissions',
        })
        fireEvent.click(screen.getByTestId('submissions-submit'))
        await screen.findByRole('button', { name: 'Rename busy' })
        expect(screen.getByRole('button', { name: 'Rename pr_review' })).toBeInTheDocument()
        expect(screen.queryByRole('button', { name: 'Rename long' })).toBeNull()
        expect(screen.queryByRole('button', { name: 'Rename zeta' })).toBeNull()
        fireEvent.click(screen.getByRole('button', { name: 'Rename pr_review' }))
        expect(onEdit).toHaveBeenCalledWith({ kind: 'edit', skill: expect.objectContaining({ name: 'pr_review' }), focus: 'name' })
    })

    it('the pick says when there is no personal skill to submit', () => {
        panel({ listing: { format: 'f', limits, skills: [] }, company: [], publishing: true, onPublish: vi.fn(), onCheckPublish: checksBy({}), tab: 'submissions' })
        fireEvent.click(screen.getByTestId('submissions-submit'))
        expect(screen.getByTestId('skill-pick-none')).toHaveTextContent('Nothing to submit: you have no personal skills. Make one in Personal first.')
        fireEvent.click(screen.getByTestId('skill-pick-cancel'))
        expect(screen.queryByTestId('skill-pick')).toBeNull()
    })

    it('the Submit dialog lists its steps in the app’s words, with a Preview to come and an optional note', async () => {
        panel({ ui: words, listing: { format: 'f', limits, skills: [skill({})] }, company: [], publishing: true, onPublish: vi.fn(), onCheckPublish: checksBy({}), tab: 'submissions' })
        fireEvent.click(screen.getByTestId('submissions-submit'))
        await waitFor(() => expect(screen.getByTestId('pick-refund')).not.toHaveAttribute('aria-disabled'))
        fireEvent.click(screen.getByTestId('pick-refund'))
        const steps = screen.getByTestId('skill-submit-steps')
        expect(steps.tagName).toBe('OL')
        expect(within(steps).getAllByRole('listitem').map((item) => item.textContent)).toEqual([
            '01Northwind opens a pull request for you. Your name is in its description.',
            '02A reviewer checks it. Submissions shows In review until then.',
            '03After the merge, the skill is in the marketplace and anyone can switch it on.',
        ])
        expect(screen.getByTestId('skill-submit-preview')).toHaveTextContent('Coming soon. You will see what goes into the pull request before you submit.')
        expect(screen.getByLabelText(/Note for reviewers/)).toHaveAttribute('placeholder', 'What changed and why')
        expect(screen.getByText('(optional, added to the pull request)')).toBeInTheDocument()
    })

    it('words the steps of a new version and of an update to an open pull request, neutral without a config', () => {
        expect(submitSteps({ name: 'refund', kind: 'version', version: 3, openPull: null }, DEFAULT_UI_TEXT)).toEqual([
            'This app opens a review for you. Your name is in its description.',
            'A reviewer checks it. Submissions shows In review; the marketplace keeps version 3 until then.',
            'After the merge, everyone who has it on gets version 4. Your personal copy is In sync again.',
        ])
        expect(submitSteps({ name: 'refund', kind: 'publish', version: null, openPull: submission({ number: 41 }) }, words)[0]).toBe('Updates pull request #41.')
    })

    it('after Submit, toasts the pull request it opened; a refusal stays in the dialog with the note kept', async () => {
        const onPublish = vi.fn().mockRejectedValueOnce(new Error('could not open the pull request: RuntimeError')).mockResolvedValueOnce(submission({ number: 42 }))
        toasted({ ui: words, listing: { format: 'f', limits, skills: [skill({})] }, company: [], publishing: true, onPublish, onCheckPublish: checksBy({}), tab: 'submissions' })
        fireEvent.click(screen.getByTestId('submissions-submit'))
        await waitFor(() => expect(screen.getByTestId('pick-refund')).not.toHaveAttribute('aria-disabled'))
        fireEvent.click(screen.getByTestId('pick-refund'))
        fireEvent.change(screen.getByTestId('skill-submit-notes'), { target: { value: ' Clearer steps ' } })
        fireEvent.click(screen.getByTestId('skill-submit-confirm'))
        expect(await screen.findByTestId('skill-submit-error')).toHaveTextContent('could not open the pull request: RuntimeError')
        expect(screen.getByTestId('skill-submit-notes')).toHaveValue(' Clearer steps ')
        fireEvent.click(screen.getByTestId('skill-submit-confirm'))
        await waitFor(() => expect(screen.queryByTestId('skill-submit')).toBeNull())
        expect(onPublish).toHaveBeenLastCalledWith('refund', 'Clearer steps')
        expect(screen.getByRole('status')).toHaveTextContent('Pull request #42 opened.')
    })

    it('offers Submit into the caller’s own open pull request, says so, and toasts that it was updated', async () => {
        for (const state of ['open', 'changes_requested', 'checks_failed'] as const) {
            const onPublish = vi.fn().mockResolvedValue(submission({ number: 7, state: 'open' }))
            toasted({
                ui: words,
                listing: { format: 'f', limits, skills: [skill({ sync: 'personal_ahead', submission: submission({ state, kind: 'version' }) })] },
                company: [company({ mine: true, version: 3 })],
                publishing: true,
                onPublish,
                onCheckPublish: checksBy({ refund: { kind: 'version', refusal: null, reason: null } }),
                page: { namespace: 'personal', name: 'refund', from: 'submissions', view: 'manage' },
            })
            await waitFor(() => expect(screen.getByTestId('manage-submit')).not.toHaveAttribute('aria-disabled'))
            expect(screen.getByTestId('manage-submit')).toHaveAccessibleDescription('Updates pull request #7.')
            fireEvent.click(screen.getByTestId('manage-submit'))
            expect(screen.getByRole('heading', { name: 'Submit a new version of refund' })).toBeInTheDocument()
            expect(within(screen.getByTestId('skill-submit-steps')).getAllByRole('listitem')[0]).toHaveTextContent('Updates pull request #7.')
            fireEvent.click(screen.getByTestId('skill-submit-confirm'))
            await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent('Pull request #7 updated.'))
            cleanup()
        }
    })

    it('shows the server’s refusal as the reason while it refuses a Submit into an open pull request', async () => {
        panel({
            listing: { format: 'f', limits, skills: [skill({ sync: 'personal_ahead', submission: submission({ state: 'changes_requested', kind: 'version' }) })] },
            company: [company({ mine: true, status: 'changes_requested', submission: submission({ state: 'changes_requested', kind: 'version' }) })],
            publishing: true,
            onPublish: vi.fn(),
            onCheckPublish: checksBy({ refund: { kind: null, refusal: 'in_review', reason: "'refund' is already in review" } }),
            page: { namespace: 'personal', name: 'refund', from: 'submissions', view: 'manage' },
        })
        await waitFor(() => expectBlocked(screen.getByTestId('manage-submit'), 'Not allowed: it is in review already.'))
    })

    it('words each refusal, falling back to the server’s own sentence', () => {
        const refused = (refusal: PublishCheck['refusal'], reason: string | null = null, rule: PublishCheck['rule'] = null) => refusalText({ kind: null, refusal, reason, rule }, null)
        expect(refused(null)).toBeNull()
        expect(refused('publishing_off')).toBe('Coming soon')
        expect(refused('not_found')).toBe('Nothing to submit: you have no personal copy. Pull makes one.')
        expect(refused('nothing_to_submit')).toBe('Nothing to submit: your copy is the same as the marketplace version.')
        expect(refused('in_review', "'refund' is already in review")).toBe('Not allowed: it is in review already.')
        expect(refused('merged', "'refund' is merged and reaches the marketplace soon")).toBe('Nothing to submit: it is merged and reaches the marketplace soon.')
        expect(refused('name_taken', "someone else's skill called 'refund' is already in review")).toBe("Not allowed: someone else's skill of this name is in review. Rename yours to submit it.")
        expect(refused('not_publishable', 'x', 'underscore')).toBe('Not allowed: the marketplace takes no _ in a name. Rename it with - instead to submit it.')
        expect(refused('not_publishable', 'x', 'double_hyphen')).toBe('Not allowed: the marketplace takes no -- in a name. Rename it to submit it.')
        expect(refused('not_publishable', 'x', 'reserved_word')).toBe('Not allowed: the marketplace takes no name with “claude” or “anthropic” in it. Rename it to submit it.')
        expect(refused('not_publishable', 'x', 'description_too_long')).toBe('Not allowed: the description is longer than the marketplace takes (1024 characters). Shorten it to submit it.')
        expect(refusalText({ kind: null, refusal: 'not_publishable', reason: 'x', rule: 'description_too_long', max_description_chars: 500 }, null)).toBe(
            'Not allowed: the description is longer than the marketplace takes (500 characters). Shorten it to submit it.'
        )
        // Only a refusal the panel has no words for shows the server's own sentence.
        expect(refused('not_publishable', "'a_b' cannot be published: something new")).toBe("Not allowed: 'a_b' cannot be published: something new.")
    })
})

describe('Manage', () => {
    const manage = (props: Partial<PanelProps>) =>
        panel({ ui: words, publishing: true, onPublish: vi.fn(), page: { namespace: 'personal', name: 'refund', from: 'submissions', view: 'manage' }, ...props })
    // The one blue button of the page: a solid one outside the version switch.
    const primary = () => Array.from(screen.getByTestId('manage-page').querySelectorAll<HTMLElement>('[data-variant="solid"]'))

    it('opens from a Submissions row and goes back to Submissions', () => {
        const onPageChange = vi.fn()
        panel({ listing: { format: 'f', limits, skills: [skill({ submission: submission({}) })] }, company: [], publishing: true, onPageChange, onCheckPublish: checksBy({}) })
        openTab('Submissions')
        fireEvent.click(within(screen.getByTestId('submission-refund')).getByRole('button', { name: 'Open refund' }))
        expect(onPageChange).toHaveBeenLastCalledWith({ namespace: 'personal', name: 'refund', from: 'submissions', view: 'manage' })
        expect(screen.getByTestId('manage-page')).toBeInTheDocument()
        expect(screen.getByTestId('version-submission')).toHaveAttribute('aria-current', 'page')
        fireEvent.click(screen.getByRole('button', { name: 'Back to Submissions' }))
        expect(screen.queryByTestId('manage-page')).toBeNull()
        expect(screen.getByTestId('submission-refund')).toBeInTheDocument()
    })

    it('shows a first submission in review: Edit blue, no marketplace side yet, and the review to come', () => {
        manage({ listing: { format: 'f', limits, skills: [skill({ submission: submission({}) })] }, company: [] })
        expect(screen.getByTestId('manage-personal-state')).toHaveTextContent('Changed')
        expect(screen.getByTestId('manage-marketplace-state')).toHaveTextContent('Not in the marketplace yet')
        expect(screen.getByTestId('manage-marketplace')).toHaveTextContent('It appears after a reviewer merges it.')
        expect(primary().map((element) => element.textContent)).toEqual(['Edit'])
        expectBlocked(screen.getByTestId('manage-pull'), 'Nothing to pull: it is not in the marketplace yet.')
        expectComingSoon(screen.getByTestId('manage-remove'))
        expectBlocked(screen.getByTestId('version-company'), 'Nothing to show: it is not in the marketplace yet.')
        expect(screen.getByTestId('manage-review')).toHaveTextContent('Coming soon. Until then, open the pull request on GitHub.')
        expect(screen.getByTestId('manage-view-pull')).toHaveAttribute('href', 'https://github.test/pull/7')
        expect(screen.getByTestId('manage-page')).toHaveTextContent('Going back to an older version will come later.')
        expect(screen.queryByRole('table')).toBeNull()
    })

    it.each(['changes_requested', 'checks_failed'] as const)('makes View pull request the blue button and the status amber when %s', (state) => {
        manage({
            listing: { format: 'f', limits, skills: [skill({ sync: 'personal_ahead', submission: submission({ state, kind: 'version' }) })] },
            company: [company({ mine: true, status: state, submission: submission({ state, kind: 'version' }) })],
        })
        expect(screen.getByTestId('manage-view-pull')).toHaveAttribute('data-variant', 'solid')
        expect(primary().map((element) => element.textContent)).toEqual(['View pull request'])
        expect(screen.getByTestId('status-refund').firstElementChild!.className).toContain('border-warning')
    })

    it('makes Submit blue for a copy that differs, with hovers on Submit and Pull, and asks before Pull', async () => {
        const onPull = vi.fn().mockResolvedValue(undefined)
        manage({ listing: { format: 'f', limits, skills: [skill({ sync: 'personal_ahead', updated_at: new Date().toISOString() })] }, company: [company({ mine: true, version: 3 })], onPull })
        expect(screen.getByTestId('manage-personal-state')).toHaveTextContent('Changed just now')
        expect(screen.getByTestId('manage-marketplace-state')).toHaveTextContent('Version 3')
        expect(screen.getByTestId('manage-marketplace')).toHaveTextContent('What everyone in your organization uses.')
        expect(primary().map((element) => element.textContent)).toEqual(['Submit'])
        expect(screen.getByTestId('manage-submit')).toHaveAccessibleDescription('Send your changes for review as version 4.')
        expect(screen.getByTestId('manage-pull')).toHaveAccessibleDescription('Replace your personal copy with version 3 from the marketplace.')
        expect(screen.getByTestId('manage-review')).toHaveTextContent('No open pull request.Submit your changes to open one.')
        expect(screen.queryByTestId('manage-view-pull')).toBeNull()
        fireEvent.click(screen.getByTestId('manage-pull'))
        expect(await screen.findByText('Your personal copy is replaced with version 3 from the marketplace. Your changes in it are lost.')).toBeInTheDocument()
        fireEvent.click(screen.getByRole('button', { name: 'Confirm pull refund' }))
        await waitFor(() => expect(onPull).toHaveBeenCalledWith('refund'))
    })

    it('keeps Submit busy while the check loads, never enabled before it says no', async () => {
        let answer: (check: PublishCheck) => void = () => {}
        const onCheckPublish = vi.fn(
            () =>
                new Promise<PublishCheck>((resolve) => {
                    answer = resolve
                })
        )
        manage({ listing: { format: 'f', limits, skills: [skill({ sync: 'personal_ahead' })] }, company: [company({ mine: true, version: 3 })], onCheckPublish })
        const loading = screen.getByTestId('manage-submit')
        expect(loading).toBeDisabled()
        expect(loading).toHaveAttribute('aria-busy', 'true')
        expect(loading).toHaveAccessibleDescription('Checking whether it can be submitted…')
        await act(async () => answer({ kind: null, refusal: 'runs_code', reason: 'it would run code' }))
        expectBlocked(screen.getByTestId('manage-submit'), 'Not allowed: skills that run scripts cannot be submitted yet.')
        cleanup()
        manage({ listing: { format: 'f', limits, skills: [skill({ sync: 'personal_ahead' })] }, company: [company({ mine: true, version: 3 })], onCheckPublish })
        await act(async () => answer({ kind: 'version', refusal: null, reason: null }))
        expect(screen.getByTestId('manage-submit')).not.toBeDisabled()
        expect(screen.getByTestId('manage-submit')).not.toHaveAttribute('aria-busy')
    })

    it('makes Edit blue for a copy in sync, and blocks Submit and Pull with their reasons', async () => {
        manage({
            listing: { format: 'f', limits, skills: [skill({ sync: 'in_sync' })] },
            company: [company({ mine: true, version: 3 })],
            onPull: vi.fn(),
            onCheckPublish: checksBy({ refund: { kind: null, refusal: 'nothing_to_submit', reason: "nothing changed in 'refund' since the company version" } }),
        })
        expect(screen.getByTestId('manage-personal-state')).toHaveTextContent('Same as version 3')
        expect(primary().map((element) => element.textContent)).toEqual(['Edit'])
        expectBlocked(screen.getByTestId('manage-pull'), 'Nothing to pull: your copy is the same as version 3.')
        await waitFor(() => expectBlocked(screen.getByTestId('manage-submit'), 'Nothing to submit: your copy is the same as version 3.'))
    })

    it('makes Pull blue when only the marketplace moved on', () => {
        manage({ listing: { format: 'f', limits, skills: [skill({ sync: 'marketplace_newer' })] }, company: [company({ mine: true, version: 4 })], onPull: vi.fn() })
        expect(primary().map((element) => element.textContent)).toEqual(['Pull'])
    })

    it('without a personal copy, Pull is blue and makes one at once, Edit is blocked and Personal says there is none', async () => {
        const onEditCompany = vi.fn().mockResolvedValue(undefined)
        const onPull = vi.fn().mockResolvedValue(undefined)
        manage({ listing: { format: 'f', limits, skills: [] }, company: [company({ mine: true })], onEditCompany, onPull, page: { namespace: 'company', name: 'refund', from: 'submissions', view: 'manage' } })
        expect(screen.getByTestId('manage-personal-state')).toHaveTextContent('No personal copy')
        expectBlocked(screen.getByTestId('version-personal'), 'Nothing to show: you have no personal copy. Pull makes one.')
        expectBlocked(screen.getByTestId('manage-submit'), 'Nothing to submit: you have no personal copy. Pull makes one.')
        expectBlocked(screen.getByTestId('manage-edit'), 'Nothing to edit: you have no personal copy. Pull makes one.')
        expect(primary().map((element) => element.textContent)).toEqual(['Pull'])
        expect(screen.getByTestId('manage-pull')).toHaveAccessibleDescription('Make your personal copy from version 3 in the marketplace.')
        fireEvent.click(screen.getByTestId('manage-pull'))
        await waitFor(() => expect(onPull).toHaveBeenCalledWith('refund'))
        expect(screen.queryByText(/Pull version/)).toBeNull()
        expect(onEditCompany).not.toHaveBeenCalled()
    })

    it.each([
        ['merged', 'Pull request #7 is merged.', 'The marketplace shows version 4 after the next sync.'],
        ['closed', 'Pull request #7 was closed.', "Read the reviewer's comments, change your copy and submit it again."],
    ] as const)('says what happened to a %s pull request', (state, title, text) => {
        manage({ listing: { format: 'f', limits, skills: [skill({ sync: 'personal_ahead', submission: submission({ state, kind: 'version' }) })] }, company: [company({ mine: true, version: 3 })] })
        expect(screen.getByTestId('manage-review')).toHaveTextContent(`${title}${text}`)
    })

    describe('in the skill page layout', () => {
        const onLoadSkill = vi.fn().mockResolvedValue({ ...skill({}), body: 'Body.', skill_md: 'Body.', frontmatter: {} })
        const header = () => {
            const badge = screen.getByTestId('status-refund')
            return {
                title: screen.getByRole('heading', { level: 3, name: 'refund' }).hasAttribute('data-page-title'),
                tags: screen.getByTestId('page-tags').textContent,
                switch: within(screen.getByTestId('page-actions')).queryByTestId('version-switch') !== null,
                status: [badge.dataset.status, badge.getAttribute('href')],
            }
        }
        const sides = [
            { namespace: 'company', name: 'refund', from: 'submissions' },
            { namespace: 'personal', name: 'refund', from: 'submissions' },
            { namespace: 'personal', name: 'refund', from: 'submissions', view: 'manage' },
        ] as const

        it('puts Review in the main column and the two cards in the side column', () => {
            manage({ listing: { format: 'f', limits, skills: [skill({ sync: 'personal_ahead' })] }, company: [company({ mine: true })] })
            const grid = within(screen.getByTestId('manage-page')).getByTestId('page-grid')
            expect(within(within(grid).getByTestId('page-main')).getByRole('region', { name: 'Review' })).toContainElement(screen.getByTestId('manage-review'))
            expect(within(within(grid).getByTestId('page-main')).getByText('Going back to an older version will come later.')).toBeInTheDocument()
            expect(within(within(grid).getByTestId('page-side')).getAllByRole('region').map((section) => section.dataset.testid)).toEqual(['manage-personal', 'manage-marketplace'])
        })

        it('has the same header as the Marketplace and Personal sides of a copy', () => {
            const listing = { format: 'f', limits, skills: [skill({ sync: 'personal_ahead', tags: ['Finance'], submission: submission({ number: 9, url: 'https://github.test/pull/9', kind: 'version' }) })] }
            const own = company({ mine: true, status: 'in_review', tags: ['Finance'], submission: submission({ number: 8, url: 'https://github.test/pull/8', kind: 'version' }) })
            const seen = sides.map((page) => {
                manage({ listing, company: [own], onLoadSkill, page })
                const shown = header()
                cleanup()
                return shown
            })
            expect(seen).toEqual(Array(3).fill({ title: true, tags: 'Finance', switch: true, status: ['in_review', 'https://github.test/pull/9'] }))
        })

        it('has the same status on a first submission’s Personal side', () => {
            const listing = { format: 'f', limits, skills: [skill({ tags: ['Finance'], submission: submission({}) })] }
            const seen = sides.slice(1).map((page) => {
                manage({ listing, company: [], onLoadSkill, page })
                const shown = header()
                cleanup()
                return shown
            })
            expect(seen).toEqual(Array(2).fill({ title: true, tags: 'Finance', switch: true, status: ['in_review', 'https://github.test/pull/7'] }))
        })
    })

    it('switches to the Marketplace and Personal sides, keeping the back link to Submissions', () => {
        const onPageChange = vi.fn()
        manage({ listing: { format: 'f', limits, skills: [skill({ sync: 'in_sync' })] }, company: [company({ mine: true })], onPageChange })
        fireEvent.click(screen.getByTestId('version-company'))
        expect(onPageChange).toHaveBeenLastCalledWith({ namespace: 'company', name: 'refund', from: 'submissions' })
        fireEvent.click(screen.getByTestId('version-personal'))
        expect(onPageChange).toHaveBeenLastCalledWith({ namespace: 'personal', name: 'refund', from: 'submissions' })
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
        panel({ listing: { format: 'f', limits, skills: [skill({ name: 'weekly-status', menu_name: 'weekly-status', revision_number: 2 })] }, onImportFiles })
        openTab('Personal')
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

    it('clears an import error and a delete confirmation when the tab changes', async () => {
        const onImportZip = vi.fn().mockRejectedValue(new Error('zip is broken'))
        const onDelete = vi.fn().mockResolvedValue(undefined)
        panel({ listing: { format: 'f', limits, skills: [skill({})] }, company: [], onImportZip, onDelete, onEdit: undefined })
        openTab('Personal')
        const zip = new File(['x'], 'bad.zip')
        Object.defineProperty(zip, 'arrayBuffer', { value: async () => new ArrayBuffer(1) })
        fireEvent.change(screen.getByTestId('zip-input'), { target: { files: [zip] } })
        expect(await screen.findByRole('alert')).toHaveTextContent('zip is broken')
        openTab('Marketplace')
        expect(screen.queryByRole('alert')).toBeNull()

        openTab('Personal')
        fireEvent.click(screen.getByTestId('manage-refund'))
        fireEvent.click(screen.getByRole('menuitem', { name: 'Delete' }))
        expect(screen.getByRole('button', { name: 'Confirm delete refund' })).toBeInTheDocument()
        openTab('Marketplace')
        openTab('Personal')
        expect(screen.queryByRole('button', { name: 'Confirm delete refund' })).toBeNull()
    })

    it('Import offers a zip or a folder and opens the matching picker', () => {
        panel({})
        openTab('Personal')
        const zipClick = vi.spyOn(screen.getByTestId('zip-input'), 'click')
        const dirClick = vi.spyOn(screen.getByTestId('dir-input'), 'click')
        fireEvent.click(screen.getByRole('button', { name: 'Import a skill' }))
        fireEvent.click(screen.getByRole('menuitem', { name: 'Import zip' }))
        expect(zipClick).toHaveBeenCalledTimes(1)
        fireEvent.click(screen.getByRole('button', { name: 'Import a skill' }))
        fireEvent.click(screen.getByRole('menuitem', { name: 'Import folder' }))
        expect(dirClick).toHaveBeenCalledTimes(1)
    })

    it('the Import menu moves with the arrow keys and Esc closes it', () => {
        panel({})
        openTab('Personal')
        const trigger = screen.getByRole('button', { name: 'Import a skill' })
        fireEvent.click(trigger)
        expect(trigger).toHaveAttribute('aria-expanded', 'true')
        const [zip, folder] = screen.getAllByRole('menuitem')
        expect(zip).toHaveFocus()
        fireEvent.keyDown(zip, { key: 'ArrowDown' })
        expect(folder).toHaveFocus()
        fireEvent.keyDown(folder, { key: 'ArrowDown' })
        expect(zip).toHaveFocus()
        fireEvent.keyDown(zip, { key: 'End' })
        expect(folder).toHaveFocus()
        fireEvent.keyDown(folder, { key: 'Escape' })
        expect(screen.queryByRole('menu')).toBeNull()
        expect(trigger).toHaveFocus()
    })


    it('New and Edit are placeholders when the host has no editor and no page', () => {
        panel({ onEdit: undefined, listing: { format: 'f', limits, skills: [skill({})] } })
        openTab('Personal')
        expectComingSoon(screen.getByRole('button', { name: 'New' }))
        expectComingSoon(screen.getByRole('button', { name: 'Edit refund' }))
    })
})

describe('SkillsPanel on a host without pages', () => {
    // A host written before the skill page: base props only, no `onLoadSkill`.
    const listingOf = { format: 'f', limits, skills: [skill({}), skill({ namespace: 'shipped', name: 'brief', menu_name: 'brief' })] }

    it('puts every row in five slots, the last one the switch', () => {
        panel({ listing: listingOf, company: [company({ name: 'audit' }), company({ name: 'house', tier: 'core' })] })
        const slots = (testId: string) => {
            const row = screen.getByTestId(testId)
            expect(row.className).toContain('grid-cols-[minmax(0,1fr)_160px_172px_102px_64px]')
            return row.children.length
        }
        expect(slots('company-skill-audit')).toBe(5)
        openTab('Core')
        expect(slots('company-skill-house')).toBe(5)
        expect(slots('skill-shipped-brief')).toBe(5)
        openTab('Personal')
        expect(slots('skill-personal-refund')).toBe(5)
        expect(screen.queryByRole('button', { name: /^Open / })).toBeNull()
    })

    it('switches a marketplace skill on and off from its row', async () => {
        const onSetAdded = vi.fn().mockResolvedValue(undefined)
        panel({ company: [company({ name: 'audit' }), company({ name: 'cite', added: true })], onSetAdded })
        expectComingSoon(screen.getByRole('button', { name: 'Details of audit' }))
        fireEvent.click(screen.getByTestId('switch-audit'))
        await waitFor(() => expect(onSetAdded).toHaveBeenCalledWith(expect.objectContaining({ name: 'audit' }), true))
        fireEvent.click(screen.getByTestId('switch-cite'))
        await waitFor(() => expect(onSetAdded).toHaveBeenCalledWith(expect.objectContaining({ name: 'cite' }), false))
    })

    it('shows core and shipped rows locked on, and opens a shipped skill read-only in the editor', () => {
        const onEdit = vi.fn()
        panel({ listing: listingOf, company: [company({ name: 'house', tier: 'core' })], onEdit })
        openTab('Core')
        expect(screen.getByTestId('switch-house')).toHaveAttribute('aria-disabled', 'true')
        expect(screen.getByTestId('switch-tip-house')).toHaveTextContent('Core skills are always on')
        expect(screen.getByTestId('switch-brief')).toHaveAttribute('aria-disabled', 'true')
        fireEvent.click(screen.getByRole('button', { name: 'Details of brief' }))
        expect(onEdit).toHaveBeenCalledWith({ kind: 'view', skill: expect.objectContaining({ name: 'brief' }) })
    })

    it('edits a personal skill from its row when the host has an editor', () => {
        const onEdit = vi.fn()
        panel({ listing: listingOf, onEdit })
        openTab('Personal')
        expect(screen.getByTestId('switch-refund')).toHaveAttribute('aria-disabled', 'true')
        fireEvent.click(screen.getByTestId('edit-refund'))
        expect(onEdit).toHaveBeenCalledWith({ kind: 'edit', skill: expect.objectContaining({ name: 'refund' }) })
    })

    it('offers Export and Delete in the row\'s Manage menu when the host has no editor', async () => {
        const onExport = vi.fn().mockResolvedValue(undefined)
        const onDelete = vi.fn().mockResolvedValue(undefined)
        panel({ onEdit: undefined, onExport, onDelete, listing: listingOf })
        openTab('Personal')
        expect(screen.queryByRole('button', { name: 'Edit refund' })).toBeNull()
        expect(menuItems('refund')).toEqual(['Export', 'Delete'])
        fireEvent.click(screen.getByRole('menuitem', { name: 'Export' }))
        await waitFor(() => expect(onExport).toHaveBeenCalledWith(expect.objectContaining({ name: 'refund' })))

        fireEvent.click(screen.getByTestId('manage-refund'))
        fireEvent.click(screen.getByRole('menuitem', { name: 'Delete' }))
        expect(onDelete).not.toHaveBeenCalled()
        fireEvent.click(screen.getByRole('button', { name: 'Keep' }))
        expect(screen.queryByRole('button', { name: 'Confirm delete refund' })).toBeNull()
        fireEvent.click(screen.getByTestId('manage-refund'))
        fireEvent.click(screen.getByRole('menuitem', { name: 'Delete' }))
        fireEvent.click(screen.getByRole('button', { name: 'Confirm delete refund' }))
        await waitFor(() => expect(onDelete).toHaveBeenCalledWith(expect.objectContaining({ name: 'refund' })))
    })
})

describe('SkillsPanel tab row and toolbar', () => {
    it('puts each tab’s actions in the tab row', () => {
        panel({ company: [company({ synced_at: '2026-12-15T11:00:00Z' })], onShowCompany: vi.fn(), publishing: true, onPublish: vi.fn(), onCheckPublish: checksBy({}) })
        expect(tabActions()).toEqual(['Refresh'])
        expect(screen.getByTestId('company-synced')).toBeInTheDocument()
        openTab('Core')
        expect(tabActions()).toEqual(['Refresh'])
        openTab('Personal')
        expect(tabActions()).toEqual(['Import', 'New'])
        openTab('Submissions')
        expect(tabActions()).toEqual(['Refresh', 'New'])
        expect(screen.getByTestId('company-synced')).toBeInTheDocument()
        fireEvent.click(screen.getByRole('button', { name: 'New submission' }))
        expect(screen.getByTestId('skill-pick-none')).toHaveTextContent('Nothing to submit: you have no personal skills.')
    })

    it('keeps Submissions’ New in the tab row, with its reason, when submitting is off or the list is loading', () => {
        const { rerender } = panel({ publishing: false })
        openTab('Submissions')
        expectComingSoon(within(screen.getByTestId('tab-actions')).getByRole('button', { name: 'New' }))
        rerender({ publishing: true, onPublish: vi.fn(), company: null, tab: 'submissions' })
        expectBlocked(screen.getByTestId('submissions-submit'), 'Loading the skills you can submit.')
    })

    it('says why Import and New are off at the limit', () => {
        const full = { ...limits, max_personal_skills: 1 }
        panel({ listing: { format: 'f', limits: full, skills: [skill({})] } })
        openTab('Personal')
        const reason = 'You keep the most skills allowed (1); delete one first.'
        expectBlocked(screen.getByTestId('personal-import'), reason)
        expectBlocked(screen.getByTestId('personal-new'), reason)
    })

    it('a blocked button is focusable and ignores clicks', () => {
        const onShowCompany = vi.fn()
        const props = baseProps()
        panel({ ...props, company: [company({})], onShowCompany })
        const details = screen.getByRole('button', { name: 'Details of refund' })
        details.focus()
        expect(details).toHaveFocus()
        const shown = onShowCompany.mock.calls.length
        fireEvent.click(details)
        expect(screen.getByTestId('company-skill-refund')).toBeInTheDocument()
        expect(screen.getByTestId('details-refund-reason')).toHaveTextContent('Coming soon')
        expect(onShowCompany).toHaveBeenCalledTimes(shown)
        for (const callback of [props.onImportZip, props.onImportFiles, props.onEdit]) expect(callback).not.toHaveBeenCalled()
        expect(screen.queryByRole('menuitem')).toBeNull()
    })

    it('a blocked Import opens no menu and no file input, by click, Enter or Space', () => {
        const inputClick = vi.spyOn(HTMLInputElement.prototype, 'click')
        panel({ listing: { format: 'f', limits: { ...limits, max_personal_skills: 1 }, skills: [skill({})] } })
        openTab('Personal')
        const button = screen.getByTestId('personal-import')
        button.focus()
        fireEvent.click(button)
        fireEvent.keyDown(button, { key: 'Enter' })
        fireEvent.keyDown(button, { key: ' ' })
        expect(screen.queryByRole('menuitem')).toBeNull()
        expect(inputClick).not.toHaveBeenCalled()
        inputClick.mockRestore()
    })

    it('a blocked New at the limit opens no editor, by click, Enter or Space', () => {
        const props = baseProps()
        panel({ ...props, listing: { format: 'f', limits: { ...limits, max_personal_skills: 1 }, skills: [skill({})] } })
        openTab('Personal')
        const button = screen.getByTestId('personal-new')
        button.focus()
        fireEvent.click(button)
        fireEvent.keyDown(button, { key: 'Enter' })
        fireEvent.keyDown(button, { key: ' ' })
        expect(props.onEdit).not.toHaveBeenCalled()
    })

    it('disables Refresh and Submissions’ New while busy', () => {
        const onShowCompany = vi.fn()
        panel({ busy: true, publishing: true, onPublish: vi.fn(), company: [company({})], onShowCompany, tab: 'submissions' })
        const shown = onShowCompany.mock.calls.length
        const refresh = screen.getByTestId('skills-refresh')
        expect(refresh).toBeDisabled()
        fireEvent.click(refresh)
        expect(onShowCompany).toHaveBeenCalledTimes(shown)
        const submit = screen.getByRole('button', { name: 'New submission' })
        expect(submit).toBeDisabled()
        fireEvent.click(submit)
        expect(screen.queryByRole('menuitem')).toBeNull()
    })

    it('tells a failed company list from a loading one in Submissions’ New', () => {
        panel({ publishing: true, onPublish: vi.fn(), company: null, companyFailed: true, tab: 'submissions' })
        expectBlocked(screen.getByTestId('submissions-submit'), 'Could not load the marketplace. Use Refresh to try again.')
    })

    it('says below All, On and Off that they apply to this app only, in its own name', () => {
        const { unmount } = panel({ company: [company({})] })
        const group = screen.getByRole('group', { name: 'Show' })
        expect(group).toHaveAccessibleDescription('On and Off apply to this app only.')
        const tip = screen.getByTestId('on-off-tip')
        expect(tip).toHaveAttribute('role', 'tooltip')
        expect(tip.className).toContain('top-full')
        unmount()
        const { unmount: unmount2 } = panel({ company: [company({})], ui: { ...DEFAULT_UI_TEXT, app_name: 'Northwind' } })
        expect(screen.getByRole('group', { name: 'Show' })).toHaveAccessibleDescription('On and Off apply to Northwind only.')
        unmount2()
        panel({ company: [company({})], ui: { ...DEFAULT_UI_TEXT, app_name: 'Northwind', on_off_note: 'Claude has its own settings.' } })
        expect(screen.getByRole('group', { name: 'Show' })).toHaveAccessibleDescription('On and Off apply to Northwind only. Claude has its own settings.')
    })

    it('has a 272px search, a visible Owner label and darker control borders', () => {
        panel({ company: [company({})] })
        const search = screen.getByRole('searchbox', { name: 'Search the marketplace' })
        expect(search).toHaveAttribute('placeholder', 'Search by name or description')
        expect(search.closest('label')!.className).toContain('w-[272px]')
        expect(search.closest('label')!.className).toContain('border-ink-faint')
        expect(screen.getByText('Owner:')).toBeVisible()
        expect(screen.getByLabelText('Owner:').className).toContain('border-ink-faint')
        expect(screen.getByRole('group', { name: 'Show' }).className).toContain('border-ink-faint')
    })
})

describe('SkillsPanel empty state', () => {
    it('invites the first skill with the toolbar actions', () => {
        const onEdit = vi.fn()
        panel({ onEdit })
        openTab('Personal')
        expect(screen.getByText('No skills of your own yet')).toBeInTheDocument()
        expect(screen.getByTestId('personal-limit')).toHaveTextContent('0 of 10 personal skills')
        fireEvent.click(screen.getByRole('button', { name: 'New' }))
        expect(onEdit).toHaveBeenCalledWith({ kind: 'new' })
    })
})

describe('SkillPage', () => {
    const detailOf = (over: Partial<SkillDetail> = {}): SkillDetail => ({
        ...skill({ namespace: 'company', files: [] }),
        body: 'Read the diff.',
        skill_md: '---\ndescription: Reviews.\n---\n\nRead the diff.\n',
        frontmatter: {},
        ...over,
    })
    const clients = parseUiText({
        app_name: 'Acme',
        source_label: 'GitHub',
        clients: [
            { label: 'Chat', text: 'Switch it on in its settings.', action: 'link', url: 'https://chat.test/settings', namespaces: ['company'] },
            { label: 'Agent', text: 'Run once to install it:', action: 'command', command: '/plugin install {name}@{marketplace}', marketplaces: { contrib: 'acme-skills' }, namespaces: ['company', 'shipped'] },
            { label: 'Chat', text: 'Upload it in its settings.', action: 'export', namespaces: ['personal'] },
            { label: 'Other', action: 'soon' },
        ],
    })
    const onPage = (props: Partial<PanelProps>, detail: SkillDetail = detailOf()) => {
        const onLoadSkill = vi.fn().mockResolvedValue(detail)
        const view = panel({ onLoadSkill, ui: clients, ...props })
        return { ...view, onLoadSkill }
    }

    it('shows a marketplace skill that is off: header, SKILL.md first, the other files A to Z, About and Popularity', async () => {
        vi.useFakeTimers({ toFake: ['Date'] })
        vi.setSystemTime(Date.parse('2026-12-15T12:00:00Z'))
        try {
            const files = [
                { path: 'scripts/z.md', content_type: 'text/markdown', size: 3 },
                { path: 'examples.md', content_type: 'text/markdown', size: 3 },
                { path: 'logo.png', content_type: 'image/png', size: 2048 },
            ]
            const { onLoadSkill } = onPage(
                {
                    company: [company({ name: 'review', description: 'Reviews a pull request.', author: { id: 'u-1', display_name: 'Ada' }, synced_at: '2026-12-14T12:00:00Z', files })],
                    page: { namespace: 'company', name: 'review', from: 'marketplace' },
                },
                detailOf({ name: 'review', files })
            )
            expect(onLoadSkill).toHaveBeenCalledWith('company', 'review')
            expect(screen.queryByRole('tablist')).toBeNull()
            expect(screen.getByRole('heading', { name: 'review' })).toBeInTheDocument()
            expect(screen.getByText('Reviews a pull request.')).toBeInTheDocument()
            const skillMd = await screen.findByTestId('file-text-SKILL.md')
            expect(skillMd).toHaveTextContent('Read the diff.')
            const blocks = screen.getAllByTestId(/^file-(?!text-)/).map((block) => block.dataset.testid)
            expect(blocks).toEqual(['file-SKILL.md', 'file-examples.md', 'file-logo.png', 'file-scripts/z.md'])
            expect(within(screen.getByTestId('file-SKILL.md')).getByRole('button', { name: 'SKILL.md' })).toHaveAttribute('aria-expanded', 'true')
            expect(within(screen.getByTestId('file-examples.md')).getByRole('button', { name: 'examples.md' })).toHaveAttribute('aria-expanded', 'false')
            const about = screen.getByTestId('page-about')
            expect(within(about).getAllByRole('term').map((term) => term.textContent)).toEqual(['Owner', 'Version', 'Updated'])
            expect(within(about).getAllByRole('definition').map((value) => value.textContent)).toEqual(['Ada', '3', 'Yesterday'])
            expect(screen.getByTestId('page-popularity')).toHaveTextContent('VotesComing soonInstallsComing soon')
            expectComingSoon(screen.getByRole('button', { name: 'Report review' }))
            expect(screen.queryByTestId('page-source')).toBeNull()
            expect(screen.queryByRole('button', { name: /^(Fork|Make a copy)$/ })).toBeNull()
            expect(screen.queryByTestId('same-name')).toBeNull()
        } finally {
            vi.useRealTimers()
        }
    })

    it('shows the installs once counted, zero too, while votes are still to come', async () => {
        onPage(
            { company: [company({ name: 'review', counts: { votes: null, installs: 0 } })], page: { namespace: 'company', name: 'review', from: 'marketplace' } },
            detailOf({ name: 'review' })
        )
        await screen.findByTestId('file-text-SKILL.md')
        expect(screen.getByTestId('page-popularity')).toHaveTextContent(/^VotesComing soonInstalls0$/)
    })

    it('dates About by the last change in the repo, else by the sync', async () => {
        vi.useFakeTimers({ toFake: ['Date'] })
        vi.setSystemTime(Date.parse('2026-12-15T12:00:00Z'))
        try {
            const dated = company({ name: 'review', synced_at: '2026-12-15T11:59:30Z', updated_at: '2026-12-12T12:00:00Z' })
            const { unmount } = onPage({ company: [dated], page: { namespace: 'company', name: 'review', from: 'marketplace' } }, detailOf({ name: 'review' }))
            await screen.findByTestId('file-text-SKILL.md')
            expect(within(screen.getByTestId('page-about')).getAllByRole('definition').map((value) => value.textContent)).toContain('3 days ago')
            unmount()

            const old = company({ name: 'review', synced_at: '2026-12-14T12:00:00Z' })
            onPage({ company: [old], page: { namespace: 'company', name: 'review', from: 'marketplace' } }, detailOf({ name: 'review' }))
            await screen.findByTestId('file-text-SKILL.md')
            expect(within(screen.getByTestId('page-about')).getAllByRole('definition').map((value) => value.textContent)).toContain('Yesterday')
        } finally {
            vi.useRealTimers()
        }
    })

    it('loads a file when it is opened, and says a binary file is not shown without asking for it', async () => {
        const files = [
            { path: 'examples.md', content_type: 'text/markdown', size: 3 },
            { path: 'logo.png', content_type: 'image/png', size: 2048 },
        ]
        const onLoadFile = vi.fn().mockResolvedValue({ path: 'examples.md', content_type: 'text/markdown', size: 3, text: '- one' })
        onPage({ company: [company({ name: 'review', files })], page: { namespace: 'company', name: 'review', from: 'marketplace' }, onLoadFile }, detailOf({ name: 'review', files }))
        const toggle = within(await screen.findByTestId('file-examples.md')).getByRole('button', { name: 'examples.md' })
        expect(onLoadFile).not.toHaveBeenCalled()
        fireEvent.click(toggle)
        expect(toggle).toHaveAttribute('aria-expanded', 'true')
        expect(await screen.findByTestId('file-text-examples.md')).toHaveTextContent('- one')
        expect(onLoadFile).toHaveBeenCalledWith('company', 'review', 'examples.md')
        fireEvent.click(toggle)
        expect(toggle).toHaveAttribute('aria-expanded', 'false')
        fireEvent.click(within(screen.getByTestId('file-logo.png')).getByRole('button', { name: 'logo.png' }))
        expect(screen.getByTestId('file-logo.png')).toHaveTextContent('Not text (2 KB), so it is not shown here.')
        expect(onLoadFile).toHaveBeenCalledTimes(1)
    })

    it('has no Copy button on any file card', async () => {
        const files = [
            { path: 'examples.md', content_type: 'text/markdown', size: 3 },
            { path: 'logo.png', content_type: 'image/png', size: 2048 },
        ]
        const onLoadFile = vi.fn().mockResolvedValue({ path: 'examples.md', content_type: 'text/markdown', size: 3, text: '- one' })
        onPage({ company: [company({ name: 'review', files })], page: { namespace: 'company', name: 'review', from: 'marketplace' }, onLoadFile }, detailOf({ name: 'review', files }))
        await screen.findByTestId('file-SKILL.md')
        fireEvent.click(within(screen.getByTestId('file-examples.md')).getByRole('button', { name: 'examples.md' }))
        await screen.findByTestId('file-text-examples.md')
        expect(screen.queryByRole('button', { name: /^Copy (SKILL|examples|logo)/ })).toBeNull()
    })

    it('shows the SKILL.md composed from frontmatter and body when the API sends none', async () => {
        onPage({ company: [company({ name: 'review' })], page: { namespace: 'company', name: 'review', from: 'marketplace' } }, detailOf({ name: 'review', skill_md: null, frontmatter: { description: 'Reviews.' }, body: 'Read the diff.' }))
        const text = await screen.findByTestId('file-text-SKILL.md')
        expect(text.textContent).toBe(composeSkillMd({ description: 'Reviews.' }, 'Read the diff.'))
    })

    it('says why a file did not load', async () => {
        const files = [{ path: 'examples.md', content_type: 'text/markdown', size: 3 }]
        const onLoadFile = vi.fn().mockRejectedValue(new Error('no such file'))
        onPage({ company: [company({ name: 'review', files })], page: { namespace: 'company', name: 'review', from: 'marketplace' }, onLoadFile }, detailOf({ name: 'review', files }))
        fireEvent.click(within(await screen.findByTestId('file-examples.md')).getByRole('button', { name: 'examples.md' }))
        expect(await within(screen.getByTestId('file-examples.md')).findByRole('alert')).toHaveTextContent('no such file')
    })

    it('puts the switch in Try it out and calls the same handler as the list did', async () => {
        const onSetAdded = vi.fn().mockResolvedValue(undefined)
        const { rerender } = onPage({ company: [company({ name: 'review' })], page: { namespace: 'company', name: 'review', from: 'marketplace' }, onSetAdded })
        const app = screen.getByTestId('client-app')
        expect(app).toHaveTextContent('AcmeUse it in chat.')
        fireEvent.click(within(app).getByRole('switch', { name: 'Use review' }))
        await waitFor(() => expect(onSetAdded).toHaveBeenCalledWith(expect.objectContaining({ name: 'review' }), true))
        rerender({ company: [company({ name: 'review', added: true })], page: { namespace: 'company', name: 'review', from: 'marketplace' }, onSetAdded, onLoadSkill: vi.fn().mockResolvedValue(detailOf()), ui: clients })
        expect(screen.getByRole('switch', { name: 'Use review' })).toHaveAttribute('aria-checked', 'true')
    })

    it('renders each declared client row by its action, for the namespaces it names', async () => {
        onPage({ company: [company({ name: 'review' })], page: { namespace: 'company', name: 'review', from: 'marketplace' } })
        const open = screen.getByTestId('client-0-open')
        expect(open).toHaveAttribute('href', 'https://chat.test/settings')
        expect(open).toHaveAttribute('target', '_blank')
        expect(screen.getByTestId('client-0')).toHaveTextContent('Switch it on in its settings.')
        const command = screen.getByTestId('client-1-command')
        expect(command).toHaveTextContent('/plugin install review@acme-skills')
        expect(within(command).getByRole('button', { name: 'Copy code' })).toBeInTheDocument()
        expect(screen.queryByTestId('client-2')).toBeNull()
        expect(screen.getByTestId('client-3')).toHaveAttribute('data-greyed', 'true')
        expect(screen.getByTestId('client-3')).toHaveTextContent('OtherComing soon')
    })

    it('opens the header tooltips below their button, clear of the panel header above the page', () => {
        onPage({
            listing: { format: 'f', limits, skills: [skill({ name: 'review', menu_name: 'personal/review' })] },
            company: [company({ name: 'review' })],
            page: { namespace: 'company', name: 'review', from: 'marketplace' },
        })
        const report = screen.getByTestId('page-report-reason')
        expect(report).toHaveTextContent('Coming soon')
        expect(report.className).toContain('top-full')
        expect(report.className).not.toContain('bottom-full')
        expect(screen.getByTestId('same-name-tip').className).toContain('top-full')
    })

    it('wraps a long command so all of it is readable, and its copy button copies all of it', async () => {
        const writeText = vi.fn().mockResolvedValue(undefined)
        vi.stubGlobal('navigator', { ...navigator, clipboard: { writeText } })
        const long = 'release-notes-for-the-whole-quarter-and-every-team'
        onPage({ company: [company({ name: long })], page: { namespace: 'company', name: long, from: 'marketplace' } })
        const command = screen.getByTestId('client-1-command')
        expect(command.className.split(' ')).toEqual(expect.arrayContaining(['[&_pre]:whitespace-pre-wrap', '[&_pre]:break-all']))
        fireEvent.click(within(command).getByRole('button', { name: 'Copy code' }))
        await waitFor(() => expect(writeText).toHaveBeenCalledWith(`/plugin install ${long}@acme-skills`))
    })

    it('leaves out a command row whose template needs a marketplace the tier has none of', () => {
        onPage({ company: [company({ name: 'house', tier: 'core', added: true })], page: { namespace: 'company', name: 'house', from: 'core' } })
        expect(screen.queryByTestId('client-1')).toBeNull()
        expect(screen.getByTestId('client-0')).toBeInTheDocument()
    })

    it('shows the Source button only when the skill has a source url, labelled from the config', () => {
        onPage({ company: [company({ name: 'review', source_url: 'https://github.test/skills/tree/c1/review' })], page: { namespace: 'company', name: 'review', from: 'marketplace' } })
        const source = screen.getByTestId('page-source')
        expect(source).toHaveTextContent('GitHub')
        expect(source).toHaveAttribute('href', 'https://github.test/skills/tree/c1/review')
        cleanup()
        onPage({ company: [company({ name: 'review', source_url: 'javascript:alert(1)' })], page: { namespace: 'company', name: 'review', from: 'marketplace' } })
        expect(screen.queryByTestId('page-source')).toBeNull()
    })

    it('marks a company skill that shares its name with a personal one, and says which runs', () => {
        onPage({
            listing: { format: 'f', limits, skills: [skill({ name: 'review', menu_name: 'personal/review' })] },
            company: [company({ name: 'review', tags: ['Testing'] })],
            page: { namespace: 'company', name: 'review', from: 'marketplace' },
        })
        const pill = screen.getByTestId('same-name')
        expect(pill).toHaveTextContent('You have a personal skill with this name')
        expect(pill).toHaveAccessibleDescription('In chat, /review runs your personal one; this one is company/review.')
        expect(screen.getByTestId('page-tags')).toHaveTextContent('Testing')
    })

    it('shows a core skill locked on with For: Everyone, and no Popularity', () => {
        onPage({ company: [company({ name: 'house', tier: 'core', added: true })], page: { namespace: 'company', name: 'house', from: 'core' } })
        const about = screen.getByTestId('page-about')
        expect(within(about).getAllByRole('definition').map((value) => value.textContent)).toEqual(['Core team', '3', 'Everyone'])
        const toggle = screen.getByRole('switch', { name: 'Use house' })
        expect(toggle).toHaveAttribute('aria-disabled', 'true')
        expect(toggle).toHaveAccessibleDescription('Core skills are always on, so you cannot switch them off. The Core team updates them.')
        expect(screen.queryByTestId('page-popularity')).toBeNull()
    })

    it('shows a shipped skill with only what it has, and the other clients greyed as working only in the app', () => {
        onPage(
            { listing: { format: 'f', limits, skills: [skill({ namespace: 'shipped', name: 'brief', menu_name: 'brief' })] }, page: { namespace: 'shipped', name: 'brief', from: 'core' } },
            detailOf({ namespace: 'shipped', name: 'brief' })
        )
        const about = screen.getByTestId('page-about')
        expect(within(about).getAllByRole('term').map((term) => term.textContent)).toEqual(['Owner', 'For'])
        expect(within(about).getAllByRole('definition').map((value) => value.textContent)).toEqual(['App team', 'Everyone'])
        expect(screen.getByRole('switch', { name: 'Use brief' })).toHaveAccessibleDescription('Shipped skills come with Acme and are always on, so you cannot switch them off.')
        expect(screen.getByTestId('client-1')).toHaveAttribute('data-greyed', 'true')
        expect(screen.getByTestId('client-1')).toHaveTextContent('Works only in Acme.')
        expect(screen.queryByTestId('client-0')).toBeNull()
    })

    it('says parts of a skill that runs code do not run here, and blocks switching it on with that reason', () => {
        const onSetAdded = vi.fn()
        onPage({
            company: [company({ name: 'review', unavailable: [{ kind: 'scripts', detail: 'scripts/ is not run', executes: true }] })],
            page: { namespace: 'company', name: 'review', from: 'marketplace' },
            onSetAdded,
        })
        const app = screen.getByTestId('client-app')
        expect(app).toHaveAttribute('data-greyed', 'true')
        expect(app).toHaveTextContent('Parts do not run in Acme.')
        expect(app).not.toHaveTextContent(/only outside/)
        const toggle = within(app).getByRole('switch', { name: 'Use review' })
        expect(toggle).toHaveAttribute('aria-checked', 'false')
        expectBlocked(toggle, 'Parts do not run in Acme.')
        fireEvent.click(toggle)
        expect(onSetAdded).not.toHaveBeenCalled()
    })

    it('keeps the switch of a skill that runs code and is on, so it can be switched off', async () => {
        const onSetAdded = vi.fn().mockResolvedValue(undefined)
        onPage({
            company: [company({ name: 'review', added: true, unavailable: [{ kind: 'scripts', detail: 'scripts/ is not run', executes: true }] })],
            page: { namespace: 'company', name: 'review', from: 'marketplace' },
            onSetAdded,
        })
        const app = screen.getByTestId('client-app')
        expect(app).toHaveTextContent('Parts do not run in Acme.')
        const toggle = within(app).getByRole('switch', { name: 'Use review' })
        expect(toggle).toHaveAttribute('aria-checked', 'true')
        expect(toggle).not.toHaveAttribute('aria-disabled')
        fireEvent.click(toggle)
        await waitFor(() => expect(onSetAdded).toHaveBeenCalledWith(expect.objectContaining({ name: 'review' }), false))
    })

    it('shows no same-name chip and no Report on the caller’s own marketplace skill, and keeps its source link', () => {
        onPage({
            listing: { format: 'f', limits, skills: [skill({ name: 'release-notes', menu_name: 'personal/release-notes' })] },
            company: [company({ name: 'release-notes', mine: true, source_url: 'https://github.test/skills/tree/c1/release-notes' })],
            page: { namespace: 'company', name: 'release-notes', from: 'marketplace' },
        })
        expect(screen.queryByTestId('same-name')).toBeNull()
        expect(screen.queryByTestId('page-report')).toBeNull()
        expect(screen.getByTestId('page-source')).toHaveAttribute('href', 'https://github.test/skills/tree/c1/release-notes')
    })

    it('shows Loading in the app row until the company list arrives, with no guessed switch or tier', () => {
        onPage({ company: null, page: { namespace: 'company', name: 'house', from: 'core' } })
        const app = screen.getByTestId('client-app')
        expect(app).toHaveTextContent('Loading…')
        expect(within(app).queryByRole('switch')).toBeNull()
        expect(screen.queryByText(/Core skills are always on/)).toBeNull()
        expect(screen.queryByTestId('client-1')).toBeNull()
        expect(screen.getByTestId('client-0')).toBeInTheDocument()
    })

    it('drops a file’s old text when a new revision arrives', async () => {
        const files = [{ path: 'examples.md', content_type: 'text/markdown', size: 3 }]
        const page = { namespace: 'company', name: 'review', from: 'marketplace' } as const
        const onLoadSkill = vi.fn().mockResolvedValue(detailOf({ name: 'review', files }))
        const onLoadFile = vi.fn().mockResolvedValue({ path: 'examples.md', content_type: 'text/markdown', size: 3, text: 'old text' })
        const { rerender } = panel({ company: [company({ name: 'review', files })], page, onLoadSkill, onLoadFile, ui: clients })
        fireEvent.click(within(await screen.findByTestId('file-examples.md')).getByRole('button', { name: 'examples.md' }))
        expect(await screen.findByTestId('file-text-examples.md')).toHaveTextContent('old text')
        onLoadFile.mockResolvedValue({ path: 'examples.md', content_type: 'text/markdown', size: 3, text: 'new text' })
        rerender({ company: [company({ name: 'review', files, version: 4, commit: 'c2' })], page, onLoadSkill, onLoadFile, ui: clients })
        await waitFor(() => expect(onLoadSkill).toHaveBeenCalledTimes(2))
        expect(screen.queryByText('old text')).toBeNull()
        fireEvent.click(within(screen.getByTestId('file-examples.md')).getByRole('button', { name: 'examples.md' }))
        expect(await screen.findByTestId('file-text-examples.md')).toHaveTextContent('new text')
    })

    it('disables Export while busy, like Edit and Delete', () => {
        onPage({
            listing: { format: 'f', limits, skills: [skill({})] },
            page: { namespace: 'personal', name: 'refund', from: 'personal' },
            busy: true,
            onDelete: vi.fn(),
            onExportSkill: vi.fn(),
        })
        expect(screen.getByRole('button', { name: 'Edit refund' })).toBeDisabled()
        expect(screen.getByRole('button', { name: 'Delete refund' })).toBeDisabled()
        expect(screen.getByTestId('client-2-export')).toBeDisabled()
    })

    it('greys the app row, with no switch, of a skill that works only outside the app', () => {
        onPage({
            company: [company({ name: 'review', works_in: 'outside_app' })],
            page: { namespace: 'company', name: 'review', from: 'marketplace' },
        })
        const app = screen.getByTestId('client-app')
        expect(app).toHaveAttribute('data-greyed', 'true')
        expect(app).toHaveTextContent('Works only outside Acme.')
        expect(within(app).queryByRole('switch')).toBeNull()
        expect(screen.getByTestId('client-0')).not.toHaveAttribute('data-greyed')
    })

    it('keeps the switch of a skill that works only outside the app but is on, so it can be switched off', async () => {
        const onSetAdded = vi.fn().mockResolvedValue(undefined)
        onPage({
            company: [company({ name: 'review', works_in: 'outside_app', added: true, unavailable: [{ kind: 'scripts', detail: 'scripts/ is not run', executes: true }] })],
            page: { namespace: 'company', name: 'review', from: 'marketplace' },
            onSetAdded,
        })
        const app = screen.getByTestId('client-app')
        expect(app).not.toHaveAttribute('data-greyed')
        expect(app).toHaveTextContent('Made for use outside Acme. Parts do not run in Acme.')
        expect(app).not.toHaveTextContent(/only outside/)
        const toggle = within(app).getByRole('switch', { name: 'Use review' })
        expect(toggle).toHaveAttribute('aria-checked', 'true')
        fireEvent.click(toggle)
        await waitFor(() => expect(onSetAdded).toHaveBeenCalledWith(expect.objectContaining({ name: 'review' }), false))
    })

    it('does not say a core skill that is always on works only outside the app', () => {
        onPage({ company: [company({ name: 'house', tier: 'core', added: true, works_in: 'outside_app' })], page: { namespace: 'company', name: 'house', from: 'core' } })
        const app = screen.getByTestId('client-app')
        expect(app).toHaveTextContent('Made for use outside Acme.')
        expect(app).not.toHaveTextContent(/only outside/)
        expect(within(app).getByRole('switch', { name: 'Use house' })).toHaveAttribute('aria-checked', 'true')
    })

    it('greys the other clients of a skill that works only in the app, and keeps its switch', () => {
        onPage({
            company: [company({ name: 'review', works_in: 'app_only' })],
            page: { namespace: 'company', name: 'review', from: 'marketplace' },
        })
        expect(within(screen.getByTestId('client-app')).getByRole('switch', { name: 'Use review' })).toBeInTheDocument()
        expect(screen.getByTestId('client-app')).toHaveTextContent('Use it in chat.')
        for (const id of ['client-0', 'client-1']) {
            expect(screen.getByTestId(id)).toHaveAttribute('data-greyed', 'true')
            expect(screen.getByTestId(id)).toHaveTextContent('Works only in Acme.')
        }
    })

    it('shows a skill that works everywhere with every client row as declared', () => {
        onPage({
            company: [company({ name: 'review', works_in: 'everywhere' })],
            page: { namespace: 'company', name: 'review', from: 'marketplace' },
        })
        expect(screen.getByTestId('client-app')).not.toHaveAttribute('data-greyed')
        expect(screen.getByTestId('client-0')).not.toHaveAttribute('data-greyed')
        expect(screen.getByTestId('client-1-command')).toBeInTheDocument()
    })

    it('shows the tags after the description, for a company and a personal skill', () => {
        onPage({ company: [company({ name: 'review', tags: ['Dev', 'Data'] })], page: { namespace: 'company', name: 'review', from: 'marketplace' } })
        expect(screen.getByTestId('page-tags')).toHaveTextContent('DevData')
        cleanup()
        onPage(
            { listing: { format: 'f', limits, skills: [skill({ tags: ['HR'] })] }, page: { namespace: 'personal', name: 'refund', from: 'personal' } },
            detailOf({ namespace: 'personal' })
        )
        expect(screen.getByTestId('page-tags')).toHaveTextContent('HR')
    })

    it('gives a personal skill Edit, Delete with a confirm, and its export rows, and no Report or Source', async () => {
        const onEdit = vi.fn()
        const onDelete = vi.fn().mockResolvedValue(undefined)
        const onExportSkill = vi.fn().mockResolvedValue(undefined)
        const onPageChange = vi.fn()
        onPage({
            listing: { format: 'f', limits, skills: [skill({ revision_number: 3 })] },
            page: { namespace: 'personal', name: 'refund', from: 'personal' },
            onPageChange,
            onEdit,
            onDelete,
            onExportSkill,
        })
        expect(screen.queryByTestId('page-report')).toBeNull()
        expect(screen.queryByTestId('page-source')).toBeNull()
        expect(within(screen.getByTestId('page-about')).getAllByRole('definition').map((value) => value.textContent)).toEqual(['You', '3'])
        expect(screen.getByRole('switch', { name: 'Use refund' })).toHaveAccessibleDescription('Switching personal skills off is coming soon.')
        expect(screen.getByTestId('client-2')).toHaveTextContent('Upload it in its settings.')
        fireEvent.click(screen.getByTestId('client-2-export'))
        await waitFor(() => expect(onExportSkill).toHaveBeenCalledWith('personal', 'refund'))
        fireEvent.click(screen.getByRole('button', { name: 'Edit refund' }))
        expect(onEdit).toHaveBeenLastCalledWith({ kind: 'edit', skill: expect.objectContaining({ name: 'refund' }) })
        fireEvent.click(screen.getByRole('button', { name: 'Delete refund' }))
        fireEvent.click(screen.getByRole('button', { name: 'Confirm delete refund' }))
        await waitFor(() => expect(onDelete).toHaveBeenCalledWith(expect.objectContaining({ name: 'refund' })))
        await waitFor(() => expect(onPageChange).toHaveBeenCalledWith(null))
    })
})

describe('FileBlock', () => {
    it('loads the text on mount when it starts open and has none', async () => {
        const load = vi.fn().mockResolvedValue({ path: 'a.md', content_type: 'text/markdown', size: 5, text: 'Hello' })
        render(<FileBlock path="a.md" defaultOpen load={load} />)
        expect(await screen.findByTestId('file-text-a.md')).toHaveTextContent('Hello')
        expect(load).toHaveBeenCalledTimes(1)
    })
})

describe('SkillPage copies and forks', () => {
    const pageDetail = (namespace: SkillSummary['namespace']): SkillDetail => ({ ...skill({ namespace }), body: 'Body.', skill_md: 'Body.', frontmatter: {} })
    const personalPage = (props: Partial<PanelProps>) =>
        panel({ onLoadSkill: vi.fn().mockResolvedValue(pageDetail('personal')), page: { namespace: 'personal', name: 'refund', from: 'personal' }, ...props })
    const companyPage = (props: Partial<PanelProps>, namespace: 'company' | 'shipped' = 'company') =>
        panel({ onLoadSkill: vi.fn().mockResolvedValue(pageDetail(namespace)), page: { namespace, name: 'refund', from: 'marketplace' }, ...props })
    const copy = (over: Partial<SkillSummary> = {}) => skill({ sync: 'marketplace_newer', base_version: 2, source: { kind: 'edit', company_version: 2 }, revision_number: 5, ...over })
    const controls = () => within(screen.getByTestId('page-controls')).getAllByRole('button').map((button) => button.textContent?.trim())

    it('gives a copy Edit, Pull and Delete, its sync pill, "Copy of version N" and the version switch', () => {
        const onPageChange = vi.fn()
        personalPage({ listing: { format: 'f', limits, skills: [copy()] }, company: [company({ mine: true, version: 3 })], onPull: vi.fn(), onDelete: vi.fn(), publishing: true, onPublish: vi.fn(), onPageChange })
        expect(controls()).toEqual(['Edit', 'Pull', 'Delete'])
        expect(screen.getByTestId('sync-refund')).toHaveTextContent('Out of sync')
        expect(screen.getByTestId('sync-refund')).toHaveAccessibleDescription('The marketplace has a newer version (3). Pull it to update your personal copy.')
        expect(within(screen.getByTestId('page-about')).getAllByRole('definition').map((value) => value.textContent)).toEqual(['You', 'Copy of version 2'])
        expect(screen.getByTestId('version-personal')).toHaveAttribute('aria-current', 'page')
        fireEvent.click(screen.getByTestId('version-company'))
        expect(onPageChange).toHaveBeenLastCalledWith({ namespace: 'company', name: 'refund', from: 'personal' })
        fireEvent.click(screen.getByTestId('version-submission'))
        expect(onPageChange).toHaveBeenLastCalledWith({ namespace: 'personal', name: 'refund', from: 'personal', view: 'manage' })
    })

    it('exports a personal skill from its page, with no client row configured', async () => {
        const onExportSkill = vi.fn().mockResolvedValue(undefined)
        personalPage({ listing: { format: 'f', limits, skills: [skill({})] }, onExportSkill })
        fireEvent.click(screen.getByRole('button', { name: 'Export refund' }))
        await waitFor(() => expect(onExportSkill).toHaveBeenCalledWith('personal', 'refund'))
    })

    it('does not take the version of the skill a fork came from for its own', () => {
        const source = { kind: 'editor', from: 'orig', from_namespace: 'company', company_version: 5 }
        personalPage({ listing: { format: 'f', limits, skills: [copy({ base_version: null, source })] }, company: [company({ mine: true, version: 2 })], onPull: vi.fn() })
        expect(screen.getByTestId('page-about')).not.toHaveTextContent('Copy of version')
        expect(screen.getByTestId('page-about')).toHaveTextContent('orig, version 5')
    })

    it('opens the sync tooltip below the pill on the page, so the header does not cut it off', () => {
        personalPage({ listing: { format: 'f', limits, skills: [copy()] }, company: [company({ mine: true, version: 3 })], onPull: vi.fn(), onDelete: vi.fn() })
        const tip = screen.getByTestId('sync-tip-refund')
        expect(tip.className).toContain('top-full')
        expect(tip.className).not.toContain('bottom-full')
    })

    it('asks before Pull, says changes are lost, and blocks Pull when the copy is in sync', async () => {
        const onPull = vi.fn().mockResolvedValue(undefined)
        const view = personalPage({ listing: { format: 'f', limits, skills: [copy({ sync: 'both_changed' })] }, company: [company({ mine: true, version: 3 })], onPull })
        fireEvent.click(screen.getByTestId('page-pull'))
        expect(await screen.findByText('Pull version 3?')).toBeInTheDocument()
        expect(screen.getByText('Your personal copy is replaced with version 3 from the marketplace. Your changes in it are lost.')).toBeInTheDocument()
        expect(onPull).not.toHaveBeenCalled()
        fireEvent.click(screen.getByRole('button', { name: 'Confirm pull refund' }))
        await waitFor(() => expect(onPull).toHaveBeenCalledWith('refund'))

        view.rerender({ listing: { format: 'f', limits, skills: [copy({ sync: 'in_sync' })] }, company: [company({ mine: true, version: 3 })], onPull, onLoadSkill: vi.fn().mockResolvedValue(pageDetail('personal')), page: { namespace: 'personal', name: 'refund', from: 'personal' } })
        expectBlocked(screen.getByTestId('page-pull'), 'Nothing to pull: your copy is the same as version 3.')
        fireEvent.click(screen.getByTestId('page-pull'))
        expect(onPull).toHaveBeenCalledTimes(1)
    })

    it('says "gone for good" only for a skill with no marketplace version of its own', async () => {
        const onDelete = vi.fn().mockResolvedValue(undefined)
        personalPage({ listing: { format: 'f', limits, skills: [skill({})] }, onDelete })
        fireEvent.click(screen.getByTestId('page-delete'))
        expect(await screen.findByText('It is only in Personal, so it is gone for good.')).toBeInTheDocument()
        fireEvent.click(screen.getByTestId('skill-delete-confirm-cancel'))
        expect(onDelete).not.toHaveBeenCalled()
        cleanup()

        personalPage({ listing: { format: 'f', limits, skills: [copy()] }, company: [company({ mine: true, version: 3 })], onDelete })
        fireEvent.click(screen.getByTestId('page-delete'))
        expect(await screen.findByText('Your personal copy goes. Version 3 stays in the marketplace.')).toBeInTheDocument()
        expect(screen.queryByText(/gone for good/)).toBeNull()
        fireEvent.click(screen.getByRole('button', { name: 'Confirm delete refund' }))
        await waitFor(() => expect(onDelete).toHaveBeenCalledWith(expect.objectContaining({ name: 'refund' })))
    })

    it('blocks Delete while the skill is in review, and allows it once the review ended', () => {
        for (const state of ['open', 'changes_requested', 'checks_failed'] as const) {
            personalPage({ listing: { format: 'f', limits, skills: [skill({ submission: submission({ state }) })] }, onDelete: vi.fn() })
            expectBlocked(screen.getByTestId('page-delete'), 'Not allowed: it is in review. You can delete it after the review ends.')
            cleanup()
        }
        personalPage({ listing: { format: 'f', limits, skills: [skill({ submission: submission({ state: 'closed' }) })] }, onDelete: vi.fn() })
        expect(screen.getByTestId('page-delete')).not.toHaveAttribute('aria-disabled')
    })

    it('says Submission is coming soon on the version switch where submitting is off', () => {
        personalPage({ listing: { format: 'f', limits, skills: [copy()] }, company: [company({ mine: true, version: 3 })], publishing: false })
        expectComingSoon(screen.getByTestId('version-submission'))
    })

    it('gives a first submission’s page the version switch, with no Marketplace side yet', () => {
        personalPage({ listing: { format: 'f', limits, skills: [skill({ submission: submission({}) })] }, company: [], publishing: true, onPublish: vi.fn() })
        expect(screen.getByTestId('version-personal')).toHaveAttribute('aria-current', 'page')
        expectBlocked(screen.getByTestId('version-company'), 'Nothing to show: it is not in the marketplace yet.')
    })

    it('gives a skill only in Personal Submit, blocked with its reason when it cannot be submitted', async () => {
        const onPublish = vi.fn().mockResolvedValue(submission({ number: 8 }))
        const reasonFor = (over: Partial<SkillSummary>, props: Partial<PanelProps> = {}) => {
            personalPage({ listing: { format: 'f', limits, skills: [skill(over)] }, publishing: true, onPublish, ...props })
            const button = screen.getByTestId('page-submit')
            const reason = button.getAttribute('aria-disabled') ? button.getAttribute('aria-describedby') && document.getElementById(button.getAttribute('aria-describedby')!)?.textContent : null
            cleanup()
            return reason
        }
        expect(reasonFor({}, { publishing: false })).toBe('Coming soon')
        expect(reasonFor({ unavailable: [{ kind: 'scripts', detail: 'scripts/run.sh', executes: true }] })).toBe('Not allowed: skills that run scripts cannot be submitted yet.')
        expect(reasonFor({ submission: submission({ state: 'merged' }) })).toBe('Nothing to submit: it is merged and reaches the marketplace soon.')
        // In review is offered: the Submit updates the open pull request, unless the server says no.
        expect(reasonFor({ submission: submission({ state: 'open' }) })).toBeNull()
        const refusing = vi.fn().mockResolvedValue({ kind: null, refusal: 'in_review', reason: "'refund' is already in review" })
        personalPage({ listing: { format: 'f', limits, skills: [skill({ submission: submission({ state: 'open' }) })] }, publishing: true, onPublish, onCheckPublish: refusing })
        await waitFor(() => expectBlocked(screen.getByTestId('page-submit'), 'Not allowed: it is in review already.'))
        expect(refusing).toHaveBeenCalledWith('refund')
        cleanup()
        expect(reasonFor({}, { company: [company({ mine: false })] })).toBe('A marketplace skill has this name, so you cannot submit yours. Rename it to submit it.')
        expect(reasonFor({}, { company: [company({ mine: false, tier: 'core' })] })).toBe('A core skill has this name, so you cannot submit yours. Rename it to submit it.')
        expect(reasonFor({})).toBeNull()

        personalPage({ listing: { format: 'f', limits, skills: [skill({})] }, publishing: true, onPublish, company: [company({ mine: false })] })
        expect(screen.getByTestId('name-taken')).toHaveAccessibleDescription(/A marketplace skill has this name/)
        fireEvent.click(screen.getByTestId('page-submit'))
        expect(onPublish).not.toHaveBeenCalled()
        cleanup()
        personalPage({ listing: { format: 'f', limits, skills: [skill({})] }, publishing: true, onPublish })
        fireEvent.click(screen.getByTestId('page-submit'))
        expect(onPublish).not.toHaveBeenCalled()
        expect(screen.getByRole('heading', { name: 'Submit refund' })).toBeInTheDocument()
        expect(screen.queryByTestId('skill-submit-back')).toBeNull()
        fireEvent.click(screen.getByTestId('skill-submit-confirm'))
        await waitFor(() => expect(onPublish).toHaveBeenCalledWith('refund', ''))
        await waitFor(() => expect(screen.queryByTestId('skill-submit')).toBeNull())
    })

    it('offers Rename on a skill whose name a marketplace skill took, opening the editor on its Name', () => {
        const onEdit = vi.fn()
        personalPage({ listing: { format: 'f', limits, skills: [skill({})] }, publishing: true, onPublish: vi.fn(), onEdit, company: [company({ mine: false })] })
        expect(screen.getByTestId('name-taken')).toHaveAccessibleDescription('A marketplace skill has this name, so you cannot submit yours. Rename it to submit it.')
        expect(controls()).toEqual(['Edit', 'Rename', 'Submit'])
        fireEvent.click(screen.getByRole('button', { name: 'Rename refund' }))
        expect(onEdit).toHaveBeenCalledWith({ kind: 'edit', skill: expect.objectContaining({ name: 'refund' }), focus: 'name' })
        cleanup()
        personalPage({ listing: { format: 'f', limits, skills: [skill({})] }, publishing: true, onPublish: vi.fn(), onEdit })
        expect(screen.queryByRole('button', { name: 'Rename refund' })).toBeNull()
    })

    it('keeps Submit busy, never enabled, while the server checks the skill', async () => {
        let answer: (check: PublishCheck) => void = () => {}
        const onCheckPublish = vi.fn(() => new Promise<PublishCheck>((resolve) => (answer = resolve)))
        const onPublish = vi.fn()
        personalPage({ listing: { format: 'f', limits, skills: [skill({})] }, publishing: true, onPublish, onCheckPublish })
        const submit = screen.getByTestId('page-submit')
        expect(submit).toBeDisabled()
        expect(submit).toHaveAttribute('aria-busy', 'true')
        expect(submit).toHaveAccessibleDescription('Checking whether it can be submitted…')
        fireEvent.click(submit)
        expect(onPublish).not.toHaveBeenCalled()
        await act(async () => answer({ kind: 'publish', refusal: null, reason: null }))
        expect(screen.getByTestId('page-submit')).not.toBeDisabled()
        expect(screen.getByTestId('page-submit')).not.toHaveAttribute('aria-busy')
    })

    it('offers Rename on the page when the server’s check says to rename, with no marketplace skill of that name', async () => {
        const cases: [PublishCheck, boolean][] = [
            [{ kind: null, refusal: 'name_taken', reason: "someone else's skill called 'refund' is already in review" }, true],
            [{ kind: null, refusal: 'not_publishable', reason: 'x', rule: 'reserved_word' }, true],
            [{ kind: null, refusal: 'not_publishable', reason: 'x', rule: 'description_too_long' }, false],
            [{ kind: 'publish', refusal: null, reason: null }, false],
        ]
        for (const [answer, offered] of cases) {
            const onEdit = vi.fn()
            personalPage({ listing: { format: 'f', limits, skills: [skill({})] }, publishing: true, onPublish: vi.fn(), onEdit, onCheckPublish: vi.fn().mockResolvedValue(answer) })
            await waitFor(() => expect(screen.getByTestId('page-submit')).not.toHaveAttribute('aria-busy'))
            if (offered) {
                fireEvent.click(screen.getByRole('button', { name: 'Rename refund' }))
                expect(onEdit).toHaveBeenCalledWith({ kind: 'edit', skill: expect.objectContaining({ name: 'refund' }), focus: 'name' })
            } else {
                expect(screen.queryByRole('button', { name: 'Rename refund' })).toBeNull()
            }
            cleanup()
        }
    })

    it('offers Rename for a name the marketplace refuses, with no marketplace skill of that name', () => {
        for (const [name, reason] of [
            ['pr_review', 'Not allowed: the marketplace takes no _ in a name. Rename it with - instead to submit it.'],
            ['pr--review', 'Not allowed: the marketplace takes no -- in a name. Rename it to submit it.'],
            ['claude-notes', 'Not allowed: the marketplace takes no name with “claude” or “anthropic” in it. Rename it to submit it.'],
        ] as const) {
            const onEdit = vi.fn()
            const onPublish = vi.fn()
            personalPage({ listing: { format: 'f', limits, skills: [skill({ name, menu_name: name })] }, publishing: true, onPublish, onEdit, page: { namespace: 'personal', name, from: 'personal' } })
            expectBlocked(screen.getByTestId('page-submit'), reason)
            expect(controls()).toEqual(['Edit', 'Rename', 'Submit'])
            fireEvent.click(screen.getByRole('button', { name: `Rename ${name}` }))
            expect(onEdit).toHaveBeenCalledWith({ kind: 'edit', skill: expect.objectContaining({ name }), focus: 'name' })
            fireEvent.click(screen.getByTestId('page-submit'))
            expect(onPublish).not.toHaveBeenCalled()
            cleanup()
        }
    })

    it('offers Fork on a skill the caller does not own, with the new name prefilled, and opens the fork', async () => {
        const onFork = vi.fn().mockRejectedValueOnce(new Error("'refund-copy' is the name of a core skill")).mockResolvedValue(undefined)
        const onPageChange = vi.fn()
        companyPage({ company: [company({ source_url: 'https://github.test/refund' })], onFork, onPageChange })
        expect(within(screen.getByTestId('page-actions')).getAllByRole('button').map((b) => b.textContent?.trim())).toEqual(['Fork', 'Report'])
        expect(screen.getByTestId('page-source')).toBeInTheDocument()
        expect(screen.queryByTestId('page-controls')).toBeNull()
        fireEvent.click(screen.getByTestId('page-fork'))
        const input = await screen.findByLabelText('Name of your fork')
        expect(input).toHaveValue('refund-copy')
        fireEvent.click(screen.getByTestId('skill-fork-confirm'))
        expect(await screen.findByTestId('skill-fork-error')).toHaveTextContent('is the name of a core skill')
        fireEvent.change(input, { target: { value: '' } })
        expectBlocked(screen.getByTestId('skill-fork-confirm'), 'Nothing to fork yet: give your fork a name.')
        fireEvent.change(input, { target: { value: 'my-refund' } })
        fireEvent.click(screen.getByTestId('skill-fork-confirm'))
        await waitFor(() => expect(onFork).toHaveBeenLastCalledWith('company', 'refund', 'my-refund'))
        await waitFor(() => expect(onPageChange).toHaveBeenLastCalledWith({ namespace: 'personal', name: 'my-refund', from: 'personal' }))
    })

    it('offers Fork on a shipped skill, and blocks it at the personal limit', () => {
        const onFork = vi.fn()
        companyPage({ listing: { format: 'f', limits: { ...limits, max_personal_skills: 1 }, skills: [skill({ namespace: 'shipped' }), skill({ name: 'mine', menu_name: 'mine' })] }, onFork }, 'shipped')
        expectBlocked(screen.getByTestId('page-fork'), 'You keep the most skills allowed (1); delete one first.')
    })

    it('gives the caller’s own marketplace skill Pull, no Edit, and the switch, Personal blocked without a copy', () => {
        companyPage({ company: [company({ mine: true })], onEditCompany: vi.fn(), onPull: vi.fn(), onFork: vi.fn() })
        expect(screen.queryByTestId('page-fork')).toBeNull()
        expect(screen.queryByTestId('page-edit')).toBeNull()
        expect(controls()).toEqual(['Pull'])
        expect(screen.getByTestId('version-company')).toHaveAttribute('aria-current', 'page')
        expectBlocked(screen.getByTestId('version-personal'), 'Nothing to show: you have no personal copy. Pull makes one.')
    })

    it('makes the copy when Pull is pressed on the caller’s own marketplace skill without one, then shows it', async () => {
        const onEditCompany = vi.fn()
        const onPull = vi.fn().mockResolvedValue(undefined)
        const onPageChange = vi.fn()
        companyPage({ company: [company({ mine: true })], onEditCompany, onPull, onPageChange })
        fireEvent.click(screen.getByTestId('page-pull'))
        await waitFor(() => expect(onPull).toHaveBeenCalledWith('refund'))
        await waitFor(() => expect(onPageChange).toHaveBeenLastCalledWith({ namespace: 'personal', name: 'refund', from: 'marketplace' }))
        expect(onEditCompany).not.toHaveBeenCalled()
    })

    it('gives the caller’s own marketplace skill with a copy no Edit and no Pull: the switch leads to the copy', () => {
        const onPageChange = vi.fn()
        companyPage({ listing: { format: 'f', limits, skills: [copy()] }, company: [company({ mine: true, version: 3 })], onEditCompany: vi.fn(), onPull: vi.fn(), onPageChange })
        expect(screen.queryByTestId('page-edit')).toBeNull()
        expect(screen.queryByTestId('page-pull')).toBeNull()
        fireEvent.click(screen.getByTestId('version-personal'))
        expect(onPageChange).toHaveBeenLastCalledWith({ namespace: 'personal', name: 'refund', from: 'marketplace' })
    })

    it('marks the current version clearly, keeps aria-current, and opens the header reasons below', () => {
        const tipOf = (element: HTMLElement) => document.getElementById(element.getAttribute('aria-describedby')!)!
        companyPage({ company: [company({ mine: true })], onEditCompany: vi.fn() })
        const current = screen.getByTestId('version-company')
        expect(current).toHaveAttribute('aria-current', 'page')
        expect(current.className.split(' ')).toEqual(expect.arrayContaining(['bg-accent-soft!', 'text-accent!', 'font-semibold']))
        expect(screen.getByTestId('version-switch').className).not.toContain('overflow-hidden')
        for (const id of ['version-personal', 'version-submission']) {
            expect(screen.getByTestId(id).className).not.toContain('bg-accent-soft')
            expect(tipOf(screen.getByTestId(id)).className).toContain('top-full')
        }
        cleanup()
        companyPage({ listing: { format: 'f', limits: { ...limits, max_personal_skills: 1 }, skills: [skill({ name: 'mine', menu_name: 'mine' })] }, company: [company({})], onFork: vi.fn() })
        expect(tipOf(screen.getByTestId('page-fork')).className).toContain('top-full')
        expect(screen.getByTestId('page-report-reason').className).toContain('top-full')
    })

    it('keeps one header and grid on both sides of the caller’s own skill, with its status and Popularity', () => {
        const own = company({ mine: true, status: 'in_review', tags: ['Finance'], counts: { votes: 4, installs: 9 }, submission: submission({ number: 8, url: 'https://github.test/pull/8' }) })
        const listing = { format: 'f', limits, skills: [copy({ tags: ['Finance'], submission: submission({ number: 9, url: 'https://github.test/pull/9' }) })] }
        const layout = () => {
            const grid = screen.getByTestId('page-grid')
            const side = within(grid).getByTestId('page-side')
            const badge = screen.getByTestId('status-refund')
            return {
                title: screen.getByRole('heading', { level: 3, name: 'refund' }).hasAttribute('data-page-title'),
                main: within(within(grid).getByTestId('page-main')).queryByRole('region', { name: 'Files' }) !== null,
                side: within(side).getAllByRole('region').map((section) => section.getAttribute('aria-label')),
                tags: screen.getByTestId('page-tags').textContent,
                switch: within(screen.getByTestId('page-actions')).queryByTestId('version-switch') !== null,
                status: [badge.dataset.status, badge.getAttribute('href')],
                popularity: within(side).getByTestId('page-popularity').textContent,
            }
        }
        const expected = {
            title: true,
            main: true,
            side: ['Control panel', 'About', 'Popularity', 'Try it out'],
            tags: 'Finance',
            switch: true,
            status: ['in_review', 'https://github.test/pull/9'],
            popularity: 'Votes4Installs9',
        }
        // With a copy, the marketplace side has no controls of its own: the switch leads to the copy.
        companyPage({ listing, company: [own], onEditCompany: vi.fn(), onPull: vi.fn() })
        expect(layout()).toEqual({ ...expected, side: ['About', 'Popularity', 'Try it out'] })
        cleanup()
        personalPage({ listing, company: [own], onPull: vi.fn(), onDelete: vi.fn() })
        expect(layout()).toEqual(expected)
    })

    it('shows no status badge and no Popularity on a personal skill that is not a copy', () => {
        personalPage({ listing: { format: 'f', limits, skills: [skill({})] }, company: [company({ name: 'other', mine: true })] })
        expect(screen.getByTestId('page-side')).toBeInTheDocument()
        expect(screen.queryByTestId('status-refund')).toBeNull()
        expect(screen.queryByTestId('page-popularity')).toBeNull()
    })

    it('says where a fork came from', () => {
        personalPage({ listing: { format: 'f', limits, skills: [skill({ revision_number: 2, source: { kind: 'editor', from: 'review', from_namespace: 'company', company_version: 4 } })] } })
        expect(within(screen.getByTestId('page-about')).getAllByRole('definition').map((value) => value.textContent)).toEqual(['You', '2', 'review, version 4'])
    })
})

describe('SkillsPanel opening a skill page', () => {
    const detail = (namespace: SkillSummary['namespace']): SkillDetail => ({ ...skill({ namespace }), body: 'Body.', skill_md: 'Body.', frontmatter: {} })

    it.each([
        ['Marketplace', 'company', 'review', 'company-skill-review'],
        ['Core', 'company', 'house', 'company-skill-house'],
        ['Core', 'shipped', 'brief', 'skill-shipped-brief'],
        ['Personal', 'personal', 'refund', 'skill-personal-refund'],
    ] as const)('opens from %s’s Open (%s/%s) and the back link returns to the tab', async (tabName, namespace, name, rowId) => {
        const onLoadSkill = vi.fn().mockResolvedValue(detail(namespace))
        panel({
            onLoadSkill,
            listing: { format: 'f', limits, skills: [skill({}), skill({ namespace: 'shipped', name: 'brief', menu_name: 'brief' })] },
            company: [company({ name: 'review' }), company({ name: 'house', tier: 'core', added: true })],
        })
        openTab(tabName)
        fireEvent.click(within(screen.getByTestId(rowId)).getByRole('button', { name: `Open ${name}` }))
        expect(onLoadSkill).toHaveBeenCalledWith(namespace, name)
        expect(screen.getByTestId('skill-page')).toHaveAttribute('data-namespace', namespace)
        expect(screen.getByRole('heading', { name })).toBeInTheDocument()
        expect(screen.queryByRole('tablist')).toBeNull()
        await screen.findByTestId('file-text-SKILL.md')
        const back = screen.getByRole('button', { name: `Back to ${tabName}` })
        expect(back).toHaveTextContent(`← ${tabName}`)
        fireEvent.click(back)
        expect(screen.queryByTestId('skill-page')).toBeNull()
        expect(screen.getByRole('tab', { name: new RegExp(`^${tabName}`) })).toHaveAttribute('aria-selected', 'true')
        expect(screen.getByTestId(rowId)).toBeInTheDocument()
    })

    it('moves focus to the page title on opening and back to the row’s Open on returning', async () => {
        panel({ onLoadSkill: vi.fn().mockResolvedValue(detail('company')), company: [company({ name: 'audit' }), company({ name: 'review' })] })
        fireEvent.click(screen.getByRole('button', { name: 'Open review' }))
        expect(screen.getByRole('heading', { name: 'review' })).toHaveFocus()
        await screen.findByTestId('file-text-SKILL.md')
        fireEvent.click(screen.getByRole('button', { name: 'Back to Marketplace' }))
        expect(screen.getByRole('button', { name: 'Open review' })).toHaveFocus()
    })

    it('moves focus to the title of the Submission side, from a row and from the version switch', async () => {
        const mine = company({ name: 'review', mine: true })
        panel({ onLoadSkill: vi.fn().mockResolvedValue(detail('company')), company: [mine], publishing: true, onCheckPublish: checksBy({}) })
        openTab('Submissions')
        fireEvent.click(screen.getByRole('button', { name: 'Open review' }))
        expect(screen.getByTestId('manage-page')).toBeInTheDocument()
        expect(screen.getByRole('heading', { name: 'review' })).toHaveFocus()
        fireEvent.click(screen.getByTestId('version-company'))
        expect(screen.getByTestId('skill-page')).toBeInTheDocument()
        expect(screen.getByRole('heading', { name: 'review' })).toHaveFocus()
        await screen.findByTestId('file-text-SKILL.md')
        fireEvent.click(screen.getByRole('button', { name: 'Back to Submissions' }))
        expect(screen.getByRole('button', { name: 'Open review' })).toHaveFocus()
    })

    it('returns focus to the row’s Open when a host closes the page', () => {
        const props = { onLoadSkill: vi.fn().mockResolvedValue(detail('company')), onPageChange: vi.fn(), company: [company({ name: 'review' })] }
        const { rerender } = panel({ ...props, page: { namespace: 'company', name: 'review', from: 'marketplace' } })
        expect(screen.getByRole('heading', { name: 'review' })).toHaveFocus()
        rerender({ ...props, page: null })
        expect(screen.getByRole('button', { name: 'Open review' })).toHaveFocus()
    })

    it('reports the page to a host that shows the back link itself, and draws none of its own', () => {
        const onPageChange = vi.fn()
        panel({ onLoadSkill: vi.fn().mockResolvedValue(detail('company')), onPageChange, page: null, company: [company({ name: 'review' })] })
        fireEvent.click(screen.getByRole('button', { name: 'Open review' }))
        expect(onPageChange).toHaveBeenCalledWith({ namespace: 'company', name: 'review', from: 'marketplace' })
        cleanup()
        panel({ onLoadSkill: vi.fn().mockResolvedValue(detail('company')), onPageChange, page: { namespace: 'company', name: 'review', from: 'marketplace' }, company: [company({ name: 'review' })] })
        expect(screen.getByTestId('skill-page')).toBeInTheDocument()
        expect(screen.queryByTestId('skill-page-back')).toBeNull()
    })
})

describe('SkillsPanel agreed decisions', () => {
    const TABS = ['Marketplace', 'Core', 'Personal', 'Submissions'] as const
    const ui = parseUiText({
        app_name: 'Acme',
        core_owner: 'Platform team',
        shipped_owner: 'Acme team',
        organization: 'Acme Corp',
        review_noun: 'review',
        source_label: 'Repo',
        clients: [
            { label: 'Desktop', text: 'Switch it on in its settings.', action: 'link', url: 'https://desktop.test/settings', namespaces: ['company'] },
            { label: 'Terminal', text: 'Run once to install it:', action: 'command', command: 'install {name}@{marketplace}', marketplaces: { contrib: 'acme' }, namespaces: ['company', 'shipped'] },
            { label: 'Desktop', text: 'Upload it in its settings.', action: 'export', namespaces: ['personal'] },
            { label: 'Other', action: 'soon' },
        ],
    })
    const listingOf = { format: 'f', limits, skills: [skill({}), skill({ name: 'review', menu_name: 'personal/review', submission: submission({}) }), skill({ namespace: 'shipped', name: 'brief', menu_name: 'brief' })] }
    const companyOf = [
        company({ name: 'review', author: { id: 'u-1', display_name: 'Ada' }, source_url: 'https://git.test/review' }),
        company({ name: 'mine', mine: true, status: 'in_review', submission: submission({}) }),
        company({ name: 'house', tier: 'core', added: true }),
    ]
    const props = (over: Partial<PanelProps> = {}): Partial<PanelProps> => ({
        ui,
        listing: listingOf,
        company: companyOf,
        publishing: true,
        onPublish: vi.fn(),
        onSetAdded: vi.fn(),
        onShowCompany: vi.fn(),
        onLoadSkill: vi.fn().mockResolvedValue({ ...skill({ namespace: 'company' }), body: 'Body.', skill_md: 'Body.', frontmatter: {} }),
        onExportSkill: vi.fn(),
        onDelete: vi.fn(),
        ...over,
    })
    /** Every word a person can see or hear: the text, and the labels and titles read out instead of it. */
    const words = () =>
        [document.body.textContent ?? '', ...Array.from(document.body.querySelectorAll('[aria-label], [title], [placeholder]')).flatMap((el) => ['aria-label', 'title', 'placeholder'].map((name) => el.getAttribute(name) ?? ''))].join(' ')
    const pages = [
        ['Marketplace', 'review'],
        ['Marketplace', 'mine'],
        ['Core', 'house'],
        ['Core', 'brief'],
        ['Personal', 'refund'],
    ] as const
    const openPage = (tabName: (typeof TABS)[number], name: string) => {
        openTab(tabName)
        fireEvent.click(screen.getByRole('button', { name: `Open ${name}` }))
    }

    it('names no app, team or review tool of its own when the config gives other words', () => {
        const forbidden = /Northwind|dOS team|pull request/i
        for (const tab of ['marketplace', 'core', 'personal', 'submissions'] as const) {
            for (const publishing of [true, false]) expect(tabSubtitle(tab, publishing, ui)).not.toMatch(forbidden)
        }
        const view = panel(props())
        for (const tabName of TABS) {
            openTab(tabName)
            expect(words()).not.toMatch(forbidden)
        }
        view.unmount()
        for (const [tabName, name] of pages) {
            const page = panel(props())
            openPage(tabName, name)
            expect(screen.getByTestId('skill-page')).toBeInTheDocument()
            expect(words()).not.toMatch(forbidden)
            page.unmount()
        }
    })

    it('has no on/off switch in any tab’s rows, only on a skill’s page', () => {
        panel(props())
        for (const tabName of TABS) {
            openTab(tabName)
            expect(screen.queryAllByRole('listitem').length).toBeGreaterThan(0)
            expect(screen.queryByRole('switch')).toBeNull()
        }
        openPage('Marketplace', 'review')
        expect(screen.getByRole('switch', { name: 'Use review' })).toBeInTheDocument()
    })

    /** Each control that cannot act here is reachable by keyboard, says why, and does nothing when pressed. */
    const expectEveryBlockedControlExplains = (handlers: ReturnType<typeof vi.fn>[]) => {
        const blocked = Array.from(document.body.querySelectorAll<HTMLElement>('[aria-disabled="true"]'))
        for (const control of blocked) {
            expect(control).not.toHaveAttribute('disabled')
            expect(control.tabIndex).toBeGreaterThanOrEqual(0)
            control.focus()
            expect(control).toHaveFocus()
            expect(control.getAttribute('aria-describedby')).toBeTruthy()
            expect(computeDescription(control)).not.toBe('')
            fireEvent.click(control)
            fireEvent.keyDown(control, { key: 'Enter' })
            fireEvent.keyDown(control, { key: ' ' })
        }
        for (const handler of handlers) expect(handler).not.toHaveBeenCalled()
        expect(screen.queryByRole('menuitem')).toBeNull()
        return blocked.length
    }
    const computeDescription = (control: HTMLElement) =>
        (control.getAttribute('aria-describedby') ?? '')
            .split(/\s+/)
            .map((id) => document.getElementById(id)?.textContent?.trim() ?? '')
            .join(' ')
            .trim()

    it('keeps every disabled control in the panel focusable, described and inert', () => {
        const handlers = { onImportZip: vi.fn(), onImportFiles: vi.fn(), onEdit: vi.fn(), onPublish: vi.fn(), onSetAdded: vi.fn() }
        // At the limit, with no page and with submitting off: the states that block the most.
        panel({ ...props(handlers), listing: { ...listingOf, limits: { ...limits, max_personal_skills: 1 } }, publishing: false, onLoadSkill: undefined })
        let seen = 0
        for (const tabName of TABS) {
            openTab(tabName)
            seen += expectEveryBlockedControlExplains(Object.values(handlers))
        }
        expect(seen).toBeGreaterThan(0)
    })

    it('keeps every disabled control on a skill page focusable, described and inert', () => {
        const runsCode = [{ kind: 'scripts', detail: 'scripts/ is not run', executes: true }]
        let seen = 0
        for (const [tabName, name] of [...pages, ['Marketplace', 'scripted'] as const]) {
            const handlers = { onSetAdded: vi.fn(), onEdit: vi.fn(), onDelete: vi.fn(), onExportSkill: vi.fn() }
            const view = panel(props({ ...handlers, company: [...companyOf, company({ name: 'scripted', unavailable: runsCode })] }))
            openPage(tabName, name)
            seen += expectEveryBlockedControlExplains(Object.values(handlers))
            view.unmount()
        }
        // Report, the locked switches of core, shipped and personal skills, and the blocked one of 'scripted'.
        expect(seen).toBeGreaterThanOrEqual(5)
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
        expect(states.at(-1)).toMatchObject({
            name: 'refund-policy-',
            text: '---\ndescription: When money is owed.\nargument-hint: "[order id]"\ndisable-model-invocation: true\n---\nRefund order $0.\n',
            saveable: true,
            dirty: true,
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
        expect(states.at(-1)).toMatchObject({ name: 'refund', text: '---\ndescription: From the text.\nuser-invocable: false\n---\nBody\n', saveable: true })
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
        expect(within(screen.getByRole('group', { name: 'Who can run it' })).getAllByRole('radio')).toHaveLength(3)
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

    it('shows what will not run or apply, without a facts row, for an existing skill only', () => {
        const existing = skill({
            mode: 'agent',
            unavailable: [
                { kind: 'hooks', detail: 'frontmatter hooks (PreToolUse) are not registered', executes: true },
                { kind: 'model', detail: '`model: x` is not applied', executes: false },
            ],
            files: [{ path: 'scripts/run.sh', content_type: 'text/x-shellscript', size: 10 }],
            unknown_fields: ['color'],
        })
        const { rerender } = render(<SkillEditor target={{ kind: 'edit', skill: existing }} load={vi.fn().mockResolvedValue(detail({}))} error={null} onStateChange={vi.fn()} onCopy={vi.fn()} />)
        const notes = screen.getByTestId('skill-notes')
        expect(notes).not.toHaveTextContent(/invoked by|bundled file|unknown fields kept/)
        expect(screen.getByRole('list', { name: 'Not run for refund' })).toHaveTextContent('Not run here: frontmatter hooks (PreToolUse) are not registered')
        expect(screen.getByRole('list', { name: 'Not applied for refund' })).toHaveTextContent('Not applied: `model: x` is not applied')
        rerender(<SkillEditor target={{ kind: 'new' }} load={vi.fn()} error={null} onStateChange={vi.fn()} onCopy={vi.fn()} />)
        expect(screen.queryByTestId('skill-notes')).toBeNull()
    })

    it('has no Export or Delete button, whatever the target', () => {
        const onCopy = vi.fn()
        const editor = (target: React.ComponentProps<typeof SkillEditor>['target']) => (
            <SkillEditor target={target} load={vi.fn().mockResolvedValue(detail({}))} error={null} onStateChange={vi.fn()} onCopy={onCopy} />
        )
        const { rerender } = render(editor({ kind: 'edit', skill: skill({}) }))
        for (const target of [{ kind: 'edit', skill: skill({}) }, { kind: 'new' }, { kind: 'view', skill: skill({ namespace: 'shipped' }) }] as const) {
            rerender(editor(target))
            expect(screen.queryByTestId('skill-export')).toBeNull()
            expect(screen.queryByTestId('skill-delete')).toBeNull()
        }
        expect(screen.getByRole('button', { name: 'Make a copy' })).toBeInTheDocument()
    })

    it('preselects where the skill works as its page shows it when the file does not say', async () => {
        const states: SkillEditorState[] = []
        const stored = '---\ndescription: x\n---\nBody\n'
        const runsScripts = skill({ unavailable: [{ kind: 'scripts', detail: 'scripts do not run here', executes: true }] })
        const { rerender } = render(
            <SkillEditor target={{ kind: 'edit', skill: runsScripts }} load={vi.fn().mockResolvedValue(detail({ skill_md: stored }))} error={null} onStateChange={(state) => states.push(state)} onCopy={vi.fn()} />
        )
        await waitFor(() => expect(screen.getByTestId('skill-works-in-outside_app')).toBeChecked())
        expect(states.at(-1)).toMatchObject({ text: stored, dirty: false })
        rerender(
            <SkillEditor target={{ kind: 'edit', skill: skill({}) }} load={vi.fn().mockResolvedValue(detail({ skill_md: stored }))} error={null} onStateChange={(state) => states.push(state)} onCopy={vi.fn()} />
        )
        await waitFor(() => expect(screen.getByTestId('skill-works-in-everywhere')).toBeChecked())
        fireEvent.change(screen.getByTestId('skill-description-input'), { target: { value: 'y' } })
        expect(states.at(-1)?.text).toBe('---\ndescription: y\n---\nBody\n')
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
        expect(screen.getByTestId('skill-body-input')).toHaveValue('Refund order $0.\n')
        expect(within(screen.getByRole('region', { name: 'Files' })).getAllByRole('button', { expanded: false }).map((button) => button.textContent)).toEqual(['references/a.md'])
        expect(screen.queryByText(/Kept as they are/)).toBeNull()
        await waitFor(() => expect(states.at(-1)).toMatchObject({ name: 'refund', text: stored, saveable: true, dirty: false }))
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

    const acme = parseUiText({ app_name: 'Acme', tags: ['Dev', 'Data', 'Docs', 'HR'] })
    const editExisting = (stored: string, states: SkillEditorState[] = [], ui = acme) =>
        render(
            <SkillEditor
                target={{ kind: 'edit', skill: skill({}) }}
                load={vi.fn().mockResolvedValue(detail({ skill_md: stored }))}
                error={null}
                onStateChange={(state) => states.push(state)}
                onCopy={vi.fn()}
                ui={ui}
            />
        )

    it('puts the first focus on Description when editing and on Name for a new skill', async () => {
        editExisting('---\ndescription: x\n---\nBody\n')
        await waitFor(() => expect(screen.getByTestId('skill-description-input')).toHaveFocus())
        cleanup()
        render(<SkillEditor target={{ kind: 'new' }} load={vi.fn()} error={null} onStateChange={vi.fn()} onCopy={vi.fn()} />)
        expect(screen.getByTestId('skill-name-input')).toHaveFocus()
        cleanup()
        render(<SkillEditor target={{ kind: 'edit', skill: skill({}), focus: 'name' }} load={vi.fn().mockResolvedValue(detail({ skill_md: '---\ndescription: x\n---\nBody\n' }))} error={null} onStateChange={vi.fn()} onCopy={vi.fn()} />)
        expect(screen.getByTestId('skill-name-input')).toHaveFocus()
    })

    it('lets an existing skill be renamed in the Name field, and discards the new name with the rest', async () => {
        const stored = '---\ndescription: x\n---\nBody\n'
        const states: SkillEditorState[] = []
        editExisting(stored, states)
        await waitFor(() => expect(states.at(-1)).toMatchObject({ text: stored, dirty: false }))
        const name = screen.getByLabelText('Name')
        expect(name).not.toHaveAttribute('readonly')
        expect(screen.queryByTestId('skill-name-hint')).toBeNull()
        expect(screen.queryByText(/cannot be changed yet/)).toBeNull()
        fireEvent.change(name, { target: { value: 'Money Back' } })
        expect(states.at(-1)).toMatchObject({ name: 'money-back', text: stored, dirty: true, saveable: true })
        act(() => states.at(-1)!.discard())
        expect(screen.getByLabelText('Name')).toHaveValue('refund')
        expect(states.at(-1)).toMatchObject({ name: 'refund', dirty: false })
    })

    it('shows the name read-only with the reason when the skill keeps its name', async () => {
        for (const reason of ['A copy keeps the name of its marketplace skill.', 'You can rename it after the review ends.']) {
            render(
                <SkillEditor
                    target={{ kind: 'edit', skill: skill({}) }}
                    load={vi.fn().mockResolvedValue(detail({ skill_md: '---\ndescription: x\n---\nBody\n' }))}
                    error={null}
                    onStateChange={vi.fn()}
                    onCopy={vi.fn()}
                    nameLocked={reason}
                />
            )
            const name = screen.getByLabelText('Name')
            expect(name).toHaveAttribute('readonly')
            expect(name).toHaveAccessibleDescription(reason)
            cleanup()
        }
        render(<SkillEditor target={{ kind: 'new' }} load={vi.fn()} error={null} onStateChange={vi.fn()} onCopy={vi.fn()} ui={acme} />)
        expect(screen.getByLabelText('Name')).not.toHaveAttribute('readonly')
        expect(screen.queryByTestId('skill-name-hint')).toBeNull()
    })

    it('says why a skill keeps its name: a copy, in review or merged', () => {
        const mine = [company({ name: 'refund', mine: true })]
        expect(renameRefusal(skill({}), mine)).toBe('A copy keeps the name of its marketplace skill.')
        expect(renameRefusal(skill({}), [company({ name: 'refund', mine: false })])).toBeNull()
        expect(renameRefusal(skill({}), null)).toBeNull()
        expect(renameRefusal(skill({ submission: submission({ state: 'open' }) }), [])).toBe('You can rename it after the review ends.')
        expect(renameRefusal(skill({ submission: submission({ state: 'changes_requested' }) }), [])).toBe('You can rename it after the review ends.')
        expect(renameRefusal(skill({ submission: submission({ state: 'checks_failed' }) }), [])).toBe('You can rename it after the review ends.')
        expect(renameRefusal(skill({ submission: submission({ state: 'merged' }) }), [])).toMatch(/merged and reaches the marketplace soon/)
        expect(renameRefusal(skill({ submission: submission({ state: 'closed' }) }), [])).toBeNull()
    })

    const withFiles = [
        { path: 'logo.png', content_type: 'image/png', size: 4 },
        { path: 'examples.md', content_type: 'text/markdown', size: 6 },
    ]
    const editWithFiles = (states: SkillEditorState[], loadFile = vi.fn().mockResolvedValue({ path: 'examples.md', content_type: 'text/markdown', size: 6, text: '- one\n' })) => {
        render(
            <SkillEditor
                target={{ kind: 'edit', skill: skill({ files: withFiles }) }}
                load={vi.fn().mockResolvedValue(detail({ skill_md: '---\ndescription: x\n---\nBody\n', files: withFiles }))}
                error={null}
                onStateChange={(state) => states.push(state)}
                onCopy={vi.fn()}
                loadFile={loadFile}
            />
        )
        return loadFile
    }

    const card = (path: string) => screen.getByTestId(`skill-file-${path}`)
    const toggleOf = (path: string) => within(card(path)).getByRole('button', { name: new RegExp(`^${path.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}`) })
    const cardPaths = () => Array.from(screen.getByRole('region', { name: 'Files' }).querySelectorAll('[data-testid^="skill-file-"] > div > button[aria-expanded]')).map((button) => button.textContent)

    it('shows every file as a card under the fields: SKILL.md open, the others collapsed until opened', async () => {
        const states: SkillEditorState[] = []
        const loadFile = editWithFiles(states)
        await waitFor(() => expect(states.at(-1)).toMatchObject({ dirty: false, saveable: true }))
        expect(cardPaths()).toEqual(['SKILL.md', 'examples.md', 'logo.png'])
        expect(toggleOf('SKILL.md')).toHaveAttribute('aria-expanded', 'true')
        expect(within(card('SKILL.md')).getByTestId('skill-body-input')).toHaveValue('Body\n')
        expect(toggleOf('examples.md')).toHaveAttribute('aria-expanded', 'false')
        expect(screen.queryByRole('tab')).toBeNull()
        expect(loadFile).not.toHaveBeenCalled()

        fireEvent.click(toggleOf('examples.md'))
        expect(await within(card('examples.md')).findByRole('textbox', { name: 'examples.md' })).toHaveValue('- one\n')
        expect(loadFile).toHaveBeenCalledWith('examples.md')
        expect(screen.getByTestId('skill-description-input')).toHaveValue('x')
        fireEvent.change(screen.getByRole('textbox', { name: 'examples.md' }), { target: { value: '- two\n' } })
        expect(states.at(-1)).toMatchObject({ files: { 'examples.md': '- two\n' }, dirty: true })

        fireEvent.click(toggleOf('examples.md'))
        expect(screen.queryByRole('textbox', { name: 'examples.md' })).toBeNull()
        fireEvent.click(toggleOf('examples.md'))
        expect(screen.getByRole('textbox', { name: 'examples.md' })).toHaveValue('- two\n')
        expect(loadFile).toHaveBeenCalledTimes(1)
    })

    it('marks each card with unsaved changes with a dot', async () => {
        const states: SkillEditorState[] = []
        editWithFiles(states)
        await waitFor(() => expect(states.at(-1)).toMatchObject({ dirty: false }))
        expect(screen.queryByTestId('skill-file-SKILL.md-dirty')).toBeNull()
        fireEvent.click(toggleOf('examples.md'))
        fireEvent.change(await screen.findByRole('textbox', { name: 'examples.md' }), { target: { value: '- two\n' } })
        expect(screen.getByTestId('skill-file-examples.md-dirty')).toHaveTextContent('Unsaved changes')
        expect(screen.queryByTestId('skill-file-SKILL.md-dirty')).toBeNull()
        expect(screen.queryByTestId('skill-file-logo.png-dirty')).toBeNull()
        fireEvent.change(screen.getByTestId('skill-body-input'), { target: { value: 'Other\n' } })
        expect(screen.getByTestId('skill-file-SKILL.md-dirty')).toBeInTheDocument()
        fireEvent.change(screen.getByRole('textbox', { name: 'examples.md' }), { target: { value: '- one\n' } })
        expect(screen.queryByTestId('skill-file-examples.md-dirty')).toBeNull()
    })

    it('says a binary file cannot be edited, with Delete and no Copy', async () => {
        const states: SkillEditorState[] = []
        editWithFiles(states)
        await waitFor(() => expect(states.at(-1)).toMatchObject({ dirty: false }))
        expect(within(card('logo.png')).queryByRole('button', { name: 'Copy logo.png' })).toBeNull()
        expect(within(card('logo.png')).getByRole('button', { name: 'Delete logo.png' })).toBeInTheDocument()
        fireEvent.click(toggleOf('logo.png'))
        expect(within(card('logo.png')).getByTestId('skill-file-binary')).toHaveTextContent('This file cannot be edited here.')
        expect(within(card('logo.png')).queryByRole('textbox')).toBeNull()
    })

    it('shows a file that did not load with its error on its card', async () => {
        const states: SkillEditorState[] = []
        editWithFiles(states, vi.fn().mockRejectedValue(new Error('no such file')))
        await waitFor(() => expect(states.at(-1)).toMatchObject({ dirty: false }))
        fireEvent.click(toggleOf('examples.md'))
        expect(await within(card('examples.md')).findByRole('alert')).toHaveTextContent('no such file')
        expect(within(card('examples.md')).queryByRole('textbox')).toBeNull()
        expect(within(card('SKILL.md')).queryByRole('alert')).toBeNull()
    })

    it('copies a card’s text: SKILL.md whole, another file loaded on click and as edited', async () => {
        const writeText = vi.fn().mockResolvedValue(undefined)
        vi.stubGlobal('navigator', { ...navigator, clipboard: { writeText } })
        const states: SkillEditorState[] = []
        const loadFile = editWithFiles(states)
        await waitFor(() => expect(states.at(-1)).toMatchObject({ dirty: false }))
        fireEvent.click(screen.getByTestId('skill-raw-toggle'))
        const copySkill = within(card('SKILL.md')).getByRole('button', { name: 'Copy SKILL.md' })
        fireEvent.click(copySkill)
        await waitFor(() => expect(writeText).toHaveBeenCalledWith('---\ndescription: x\n---\nBody\n'))
        expect(copySkill).toHaveTextContent('Copied')
        expect(within(card('SKILL.md')).getByRole('status')).toHaveTextContent('Copied SKILL.md')

        fireEvent.click(within(card('examples.md')).getByRole('button', { name: 'Copy examples.md' }))
        await waitFor(() => expect(writeText).toHaveBeenLastCalledWith('- one\n'))
        expect(loadFile).toHaveBeenCalledTimes(1)
        fireEvent.click(toggleOf('examples.md'))
        fireEvent.change(await screen.findByRole('textbox', { name: 'examples.md' }), { target: { value: '- two\n' } })
        fireEvent.click(within(card('examples.md')).getByRole('button', { name: 'Copy examples.md' }))
        await waitFor(() => expect(writeText).toHaveBeenLastCalledWith('- two\n'))
        expect(loadFile).toHaveBeenCalledTimes(1)
    })

    it('deletes a file only after a confirm, and Discard brings back every file as loaded', async () => {
        const states: SkillEditorState[] = []
        editWithFiles(states)
        await waitFor(() => expect(states.at(-1)).toMatchObject({ dirty: false }))
        expect(within(card('SKILL.md')).queryByRole('button', { name: /^Delete/ })).toBeNull()
        fireEvent.click(toggleOf('examples.md'))
        fireEvent.change(await screen.findByRole('textbox', { name: 'examples.md' }), { target: { value: '- two\n' } })
        fireEvent.click(within(card('logo.png')).getByRole('button', { name: 'Delete logo.png' }))
        const ask = screen.getByRole('alertdialog', { name: 'Delete logo.png?' })
        fireEvent.click(within(ask).getByRole('button', { name: 'Cancel' }))
        expect(card('logo.png')).toBeInTheDocument()
        expect(states.at(-1)?.files).toEqual({ 'examples.md': '- two\n' })

        fireEvent.click(within(card('logo.png')).getByRole('button', { name: 'Delete logo.png' }))
        fireEvent.click(within(card('logo.png')).getByTestId('skill-file-delete-yes'))
        expect(screen.queryByTestId('skill-file-logo.png')).toBeNull()
        expect(states.at(-1)).toMatchObject({ files: { 'examples.md': '- two\n', 'logo.png': null }, dirty: true })

        act(() => states.at(-1)!.discard())
        expect(cardPaths()).toEqual(['SKILL.md', 'examples.md', 'logo.png'])
        expect(toggleOf('examples.md')).toHaveAttribute('aria-expanded', 'false')
        expect(states.at(-1)).toMatchObject({ files: {}, dirty: false })
        fireEvent.click(toggleOf('examples.md'))
        expect(screen.getByRole('textbox', { name: 'examples.md' })).toHaveValue('- one\n')
    })

    it('adds a text file at a path it checks, as an open empty card, and drops it again on delete', async () => {
        const states: SkillEditorState[] = []
        editWithFiles(states)
        await waitFor(() => expect(states.at(-1)).toMatchObject({ dirty: false }))
        fireEvent.click(screen.getByRole('button', { name: '+ Add file' }))
        const path = screen.getByLabelText('New file')
        const add = screen.getByTestId('skill-file-add-confirm')
        const problem = screen.getByTestId('skill-file-path-problem')
        expect(add).toBeDisabled()
        for (const [typed, reason] of [
            ['SKILL.md', 'SKILL.md is the skill itself'],
            ['examples.md', 'has a file of this name already'],
            ['../up.md', 'a path inside the skill'],
            ['logo.gif', 'Only text files can be added here'],
        ]) {
            fireEvent.change(path, { target: { value: typed } })
            expect(problem).toHaveTextContent(reason)
            expect(path).toHaveAttribute('aria-invalid', 'true')
            expect(add).toBeDisabled()
        }
        fireEvent.change(path, { target: { value: ' references/new.md ' } })
        expect(add).not.toBeDisabled()
        fireEvent.click(add)
        expect(cardPaths().at(-1)).toMatch(/^references\/new\.md/)
        expect(toggleOf('references/new.md')).toHaveAttribute('aria-expanded', 'true')
        expect(screen.getByRole('textbox', { name: 'references/new.md' })).toHaveValue('')
        expect(screen.getByTestId('skill-file-references/new.md-dirty')).toBeInTheDocument()
        expect(states.at(-1)).toMatchObject({ files: { 'references/new.md': '' }, dirty: true })
        fireEvent.change(screen.getByRole('textbox', { name: 'references/new.md' }), { target: { value: '# New\n' } })
        expect(states.at(-1)?.files).toEqual({ 'references/new.md': '# New\n' })

        fireEvent.click(within(card('references/new.md')).getByRole('button', { name: 'Delete references/new.md' }))
        fireEvent.click(within(card('references/new.md')).getByTestId('skill-file-delete-yes'))
        expect(screen.queryByTestId('skill-file-references/new.md')).toBeNull()
        expect(states.at(-1)).toMatchObject({ files: {}, dirty: false })
    })

    it('checks a new file’s path the way the server types files', () => {
        expect(newFileProblem('', [])).toMatch(/Type a path/)
        expect(newFileProblem('/abs.md', [])).toMatch(/inside the skill/)
        expect(newFileProblem('a//b.md', [])).toMatch(/inside the skill/)
        expect(newFileProblem('skill.md', [])).toMatch(/skill itself/)
        expect(newFileProblem('A.md', ['a.md'])).toMatch(/already/)
        expect(newFileProblem('Makefile', [])).toMatch(/Only text files/)
        expect(newFileProblem('notes/a.yaml', [])).toBeNull()
    })

    it('ignores spaces around a new file’s path, as the path is added trimmed', () => {
        expect(newFileProblem(' notes/a.md ', [])).toBeNull()
        expect(newFileProblem('notes/a.md ', ['Notes/A.md'])).toMatch(/already/)
        expect(newFileProblem(' SKILL.md', [])).toMatch(/skill itself/)
        expect(newFileProblem('   ', [])).toMatch(/Type a path/)
    })

    it('shows no Add file and no Delete for a shipped skill opened read-only, and offers Copy in markdown mode', async () => {
        const shipped = skill({ namespace: 'shipped', name: 'house', files: [{ path: 'a.md', content_type: 'text/markdown', size: 1 }] })
        render(
            <SkillEditor
                target={{ kind: 'view', skill: shipped }}
                load={vi.fn().mockResolvedValue(detail({ ...shipped, body: 'Be brief.', frontmatter: { description: 'd' } }))}
                error={null}
                onStateChange={vi.fn()}
                onCopy={vi.fn()}
                loadFile={vi.fn().mockResolvedValue({ path: 'a.md', content_type: 'text/markdown', size: 1, text: 'A' })}
            />
        )
        expect(screen.queryByTestId('skill-file-add')).toBeNull()
        fireEvent.click(toggleOf('a.md'))
        expect(await screen.findByRole('textbox', { name: 'a.md' })).toHaveAttribute('readonly')
        expect(screen.queryByTestId('skill-file-delete')).toBeNull()
        expect(within(card('a.md')).queryByRole('button', { name: 'Copy a.md' })).toBeNull()
        fireEvent.click(screen.getByTestId('skill-raw-toggle'))
        expect(within(card('a.md')).getByRole('button', { name: 'Copy a.md' })).toBeInTheDocument()
    })

    it('shows Copy only in markdown mode, on every text card, copying the card’s current text', async () => {
        const writeText = vi.fn().mockResolvedValue(undefined)
        vi.stubGlobal('navigator', { ...navigator, clipboard: { writeText } })
        const states: SkillEditorState[] = []
        editWithFiles(states)
        await waitFor(() => expect(states.at(-1)).toMatchObject({ dirty: false }))
        expect(screen.queryAllByRole('button', { name: /^Copy / })).toEqual([])
        fireEvent.click(screen.getByTestId('skill-raw-toggle'))
        expect(screen.getAllByRole('button', { name: /^Copy / }).map((button) => button.getAttribute('aria-label') ?? button.textContent)).toHaveLength(2)
        expect(within(card('SKILL.md')).getByRole('button', { name: 'Copy SKILL.md' })).toBeInTheDocument()
        expect(within(card('examples.md')).getByRole('button', { name: 'Copy examples.md' })).toBeInTheDocument()
        expect(within(card('logo.png')).queryByRole('button', { name: 'Copy logo.png' })).toBeNull()
        fireEvent.change(screen.getByTestId('skill-md-input'), { target: { value: '---\ndescription: y\n---\nBody\n' } })
        fireEvent.click(within(card('SKILL.md')).getByRole('button', { name: 'Copy SKILL.md' }))
        await waitFor(() => expect(writeText).toHaveBeenLastCalledWith('---\ndescription: y\n---\nBody\n'))
        fireEvent.click(toggleOf('examples.md'))
        fireEvent.change(await screen.findByRole('textbox', { name: 'examples.md' }), { target: { value: '- edited\n' } })
        fireEvent.click(within(card('examples.md')).getByRole('button', { name: 'Copy examples.md' }))
        await waitFor(() => expect(writeText).toHaveBeenLastCalledWith('- edited\n'))
        fireEvent.click(screen.getByTestId('skill-raw-toggle'))
        expect(screen.queryAllByRole('button', { name: /^Copy / })).toEqual([])
    })

    it('edits SKILL.md as markdown in its card, with the fields hidden and the other cards as they were', async () => {
        const states: SkillEditorState[] = []
        editWithFiles(states)
        await waitFor(() => expect(states.at(-1)).toMatchObject({ dirty: false }))
        fireEvent.click(toggleOf('examples.md'))
        await screen.findByRole('textbox', { name: 'examples.md' })
        const toggle = within(card('SKILL.md')).getByTestId('skill-raw-toggle')
        expect(toggle).toHaveTextContent('Edit as markdown')
        fireEvent.click(toggle)
        expect(within(card('SKILL.md')).getByTestId('skill-md-input')).toHaveValue('---\ndescription: x\n---\nBody\n')
        expect(screen.queryByTestId('skill-description-input')).toBeNull()
        expect(screen.queryByRole('group', { name: 'Who can run it' })).toBeNull()
        expect(screen.getByLabelText('Name')).toHaveValue('refund')
        expect(screen.getByRole('textbox', { name: 'examples.md' })).toHaveValue('- one\n')
        expect(cardPaths()).toEqual(['SKILL.md', 'examples.md', 'logo.png'])

        fireEvent.change(screen.getByTestId('skill-md-input'), { target: { value: '---\ndescription: y\n---\nNew body\n' } })
        fireEvent.click(within(card('SKILL.md')).getByRole('button', { name: 'Back to the form' }))
        expect(screen.getByTestId('skill-description-input')).toHaveValue('y')
        expect(screen.getByTestId('skill-body-input')).toHaveValue('New body\n')
        expect(states.at(-1)).toMatchObject({ text: '---\ndescription: y\n---\nNew body\n', files: {}, dirty: true })
    })

    it('saves only the files that changed, were added or were deleted', async () => {
        const states: SkillEditorState[] = []
        editWithFiles(states)
        await waitFor(() => expect(states.at(-1)).toMatchObject({ dirty: false }))
        fireEvent.click(toggleOf('examples.md'))
        await screen.findByRole('textbox', { name: 'examples.md' })
        expect(states.at(-1)?.files).toEqual({})
        fireEvent.click(screen.getByRole('button', { name: '+ Add file' }))
        fireEvent.change(screen.getByLabelText('New file'), { target: { value: 'notes.md' } })
        fireEvent.click(screen.getByTestId('skill-file-add-confirm'))
        fireEvent.change(screen.getByRole('textbox', { name: 'notes.md' }), { target: { value: 'N\n' } })
        fireEvent.click(within(card('logo.png')).getByRole('button', { name: 'Delete logo.png' }))
        fireEvent.click(within(card('logo.png')).getByTestId('skill-file-delete-yes'))
        expect(states.at(-1)?.files).toEqual({ 'notes.md': 'N\n', 'logo.png': null })
    })

    it('labels the fields as agreed, with no hint lines under them', async () => {
        editExisting('---\ndescription: x\n---\nBody\n')
        await waitFor(() => expect(screen.getByLabelText('Description')).toHaveValue('x'))
        expect(screen.getByLabelText(/Argument hint/)).toBeInTheDocument()
        expect(screen.getByLabelText('SKILL.md')).toHaveValue('Body\n')
        expect(screen.queryByText('Content')).toBeNull()
        expect(screen.getByRole('group', { name: 'Who can run it' })).toBeInTheDocument()
        expect(screen.getByRole('group', { name: 'Where it works' })).toBeInTheDocument()
        expect(screen.getByRole('group', { name: /Tags/ })).toHaveTextContent('Tags (up to 3)')
        expect(screen.queryByText(/The agent reads it when choosing a skill/)).toBeNull()
        expect(screen.queryByText(/Markdown the agent follows/)).toBeNull()
    })

    it('moves each choice’s detail into a tooltip read as its description, in the app’s own name', async () => {
        editExisting('---\ndescription: x\n---\nBody\n')
        await waitFor(() => expect(screen.getByTestId('skill-mode-both')).toBeChecked())
        expect(screen.getByRole('radio', { name: 'Only you' })).toHaveAccessibleDescription('A slash command: a prompt you reuse, a step you run on purpose.')
        expect(screen.getByRole('radio', { name: 'Everywhere' })).toHaveAccessibleDescription('Here and in other tools.')
        expect(screen.getByRole('radio', { name: 'Only in Acme' })).toHaveAccessibleDescription('It needs Acme tools.')
        expect(screen.getByRole('radio', { name: 'Only outside Acme' })).toHaveAccessibleDescription('It runs scripts, which Acme never runs.')
        expect(screen.getByTestId('skill-works-in-app_only-tip')).toHaveAttribute('role', 'tooltip')
        expect(screen.getAllByRole('radio').filter((radio) => (radio as HTMLInputElement).checked)).toHaveLength(2)
    })

    it('writes where it works into metadata, keeping the other metadata keys', async () => {
        const states: SkillEditorState[] = []
        editExisting('---\ndescription: x\nmetadata:\n  team: ops\n  works_in: app_only\n---\nBody\n', states)
        await waitFor(() => expect(screen.getByRole('radio', { name: 'Only in Acme' })).toBeChecked())
        fireEvent.click(screen.getByRole('radio', { name: 'Only outside Acme' }))
        expect(states.at(-1)?.text).toBe('---\ndescription: x\nmetadata:\n  team: ops\n  works_in: outside_app\n---\nBody\n')
        fireEvent.click(screen.getByTestId('skill-raw-toggle'))
        expect(screen.getByTestId('skill-md-input')).toHaveValue(states.at(-1)?.text)
    })

    it('toggles up to three tags, says why a fourth is not allowed, and ignores its click', async () => {
        const states: SkillEditorState[] = []
        editExisting('---\ndescription: x\n---\nBody\n', states)
        await waitFor(() => expect(screen.getByTestId('skill-tag-Dev')).toHaveAttribute('aria-pressed', 'false'))
        for (const tag of ['Dev', 'Docs', 'Data']) fireEvent.click(screen.getByTestId(`skill-tag-${tag}`))
        expect(states.at(-1)?.text).toBe('---\ndescription: x\nmetadata:\n  tags: Dev, Docs, Data\n---\nBody\n')
        const hr = screen.getByTestId('skill-tag-HR')
        expect(hr).toHaveAttribute('aria-disabled', 'true')
        expect(hr).toHaveAccessibleDescription('Not allowed: a skill takes up to 3 tags. Remove one first.')
        fireEvent.click(hr)
        expect(hr).toHaveAttribute('aria-pressed', 'false')
        fireEvent.click(screen.getByTestId('skill-tag-Docs'))
        expect(screen.getByTestId('skill-tag-HR')).not.toHaveAttribute('aria-disabled')
        expect(states.at(-1)?.text).toBe('---\ndescription: x\nmetadata:\n  tags: Dev, Data\n---\nBody\n')
    })

    it('hides the tags when the app configures none', async () => {
        editExisting('---\ndescription: x\n---\nBody\n', [], parseUiText({ app_name: 'Acme' }))
        await waitFor(() => expect(screen.getByLabelText('Description')).toHaveValue('x'))
        expect(screen.queryByTestId('skill-tags')).toBeNull()
    })

    it('shows the tags a skill already has, and lets them be removed, when the app configures none', async () => {
        const states: SkillEditorState[] = []
        editExisting('---\ndescription: x\nmetadata:\n  tags: Legacy\n---\nBody\n', states, parseUiText({ app_name: 'Acme' }))
        const chip = await screen.findByTestId('skill-tag-Legacy')
        expect(chip).toHaveAttribute('aria-pressed', 'true')
        fireEvent.click(chip)
        expect(states.at(-1)?.text).not.toContain('Legacy')
    })

    it('reports unsaved changes and discards them back to the loaded text', async () => {
        const stored = '---\ndescription: x\n---\nBody\n'
        const states: SkillEditorState[] = []
        editExisting(stored, states)
        await waitFor(() => expect(states.at(-1)).toMatchObject({ text: stored, dirty: false }))
        fireEvent.change(screen.getByLabelText('Description'), { target: { value: 'y' } })
        expect(states.at(-1)?.dirty).toBe(true)
        act(() => states.at(-1)!.discard())
        expect(screen.getByLabelText('Description')).toHaveValue('x')
        expect(states.at(-1)).toMatchObject({ text: stored, dirty: false })
    })

    describe('the name in markdown mode', () => {
        const named = '---\nname: refund\ndescription: x\n---\nBody\n'
        const NAME_ERROR = 'Change the name in the Name field above.'
        const openRaw = async (stored: string, states: SkillEditorState[] = []) => {
            editExisting(stored, states)
            await waitFor(() => expect(states.at(-1)).toMatchObject({ text: stored }))
            fireEvent.click(screen.getByTestId('skill-raw-toggle'))
            return screen.getByTestId('skill-md-input')
        }

        it('follows the Name field in the raw text, and saves with the new name', async () => {
            const states: SkillEditorState[] = []
            const raw = await openRaw(named, states)
            fireEvent.change(screen.getByTestId('skill-name-input'), { target: { value: 'refunds' } })
            const renamed = '---\nname: refunds\ndescription: x\n---\nBody\n'
            expect(raw).toHaveValue(renamed)
            expect(screen.queryByTestId('skill-name-line-error')).toBeNull()
            expect(states.at(-1)).toMatchObject({ name: 'refunds', text: renamed, saveable: true, dirty: true })
        })

        it('blocks Save and Back to the form while the raw name line differs, until it matches again', async () => {
            const states: SkillEditorState[] = []
            const raw = await openRaw(named, states)
            fireEvent.change(raw, { target: { value: named.replace('name: refund', 'name: other') } })
            expect(screen.getByTestId('skill-name-line-error')).toHaveTextContent(NAME_ERROR)
            expect(states.at(-1)).toMatchObject({ name: 'refund', saveable: false, problem: NAME_ERROR })
            expectBlocked(screen.getByTestId('skill-raw-toggle'), NAME_ERROR)
            fireEvent.click(screen.getByTestId('skill-raw-toggle'))
            expect(screen.getByTestId('skill-md-input')).toBeInTheDocument()
            fireEvent.change(screen.getByTestId('skill-md-input'), { target: { value: named.replace('name: refund\n', '') } })
            expect(screen.getByTestId('skill-name-line-error')).toBeInTheDocument()
            fireEvent.change(screen.getByTestId('skill-md-input'), { target: { value: named } })
            expect(screen.queryByTestId('skill-name-line-error')).toBeNull()
            expect(states.at(-1)?.saveable).toBe(true)
            fireEvent.click(screen.getByTestId('skill-raw-toggle'))
            expect(screen.getByTestId('skill-description-input')).toHaveValue('x')
        })

        it('leaves a file without a name line editable', async () => {
            const states: SkillEditorState[] = []
            const stored = '---\ndescription: x\n---\nBody\n'
            const raw = await openRaw(stored, states)
            fireEvent.change(raw, { target: { value: `${stored}More\n` } })
            expect(screen.queryByTestId('skill-name-line-error')).toBeNull()
            expect(states.at(-1)?.saveable).toBe(true)
            fireEvent.change(screen.getByTestId('skill-name-input'), { target: { value: 'refunds' } })
            expect(screen.getByTestId('skill-md-input')).toHaveValue(`${stored}More\n`)
        })

        it('applies the same rule when the Name field is read-only', async () => {
            render(<SkillEditor target={{ kind: 'view', skill: skill({}) }} load={vi.fn().mockResolvedValue(detail({ skill_md: named }))} error={null} onStateChange={vi.fn()} onCopy={vi.fn()} />)
            await waitFor(() => expect(screen.getByTestId('skill-raw-toggle')).toBeInTheDocument())
            fireEvent.click(screen.getByTestId('skill-raw-toggle'))
            expect(screen.getByTestId('skill-name-input')).toHaveAttribute('readonly')
            fireEvent.change(screen.getByTestId('skill-md-input'), { target: { value: named.replace('name: refund', 'name: other') } })
            expect(screen.getByTestId('skill-name-line-error')).toHaveTextContent(NAME_ERROR)
        })
    })

    it('keeps a file that was deleted and then added again at the same path', async () => {
        const states: SkillEditorState[] = []
        editWithFiles(states)
        await waitFor(() => expect(states.at(-1)).toMatchObject({ dirty: false }))
        fireEvent.click(within(card('examples.md')).getByRole('button', { name: 'Delete examples.md' }))
        fireEvent.click(within(card('examples.md')).getByTestId('skill-file-delete-yes'))
        expect(states.at(-1)?.files).toEqual({ 'examples.md': null })
        fireEvent.click(screen.getByRole('button', { name: '+ Add file' }))
        fireEvent.change(screen.getByLabelText('New file'), { target: { value: 'examples.md' } })
        fireEvent.click(screen.getByTestId('skill-file-add-confirm'))
        fireEvent.change(screen.getByRole('textbox', { name: 'examples.md' }), { target: { value: '- new\n' } })
        expect(states.at(-1)?.files).toEqual({ 'examples.md': '- new\n' })
        expect(cardPaths().filter((path) => path?.startsWith('examples.md'))).toHaveLength(1)
        fireEvent.click(within(card('examples.md')).getByRole('button', { name: 'Delete examples.md' }))
        fireEvent.click(within(card('examples.md')).getByTestId('skill-file-delete-yes'))
        expect(states.at(-1)?.files).toEqual({ 'examples.md': null })
    })

    it('returns focus to the card after Cancel, and to the next card or + Add file after Delete', async () => {
        const states: SkillEditorState[] = []
        editWithFiles(states)
        await waitFor(() => expect(states.at(-1)).toMatchObject({ dirty: false }))
        fireEvent.click(within(card('examples.md')).getByRole('button', { name: 'Delete examples.md' }))
        fireEvent.click(within(card('examples.md')).getByRole('button', { name: 'Cancel' }))
        await waitFor(() => expect(toggleOf('examples.md')).toHaveFocus())
        fireEvent.click(within(card('examples.md')).getByRole('button', { name: 'Delete examples.md' }))
        fireEvent.click(within(card('examples.md')).getByTestId('skill-file-delete-yes'))
        await waitFor(() => expect(toggleOf('logo.png')).toHaveFocus())
        fireEvent.click(within(card('logo.png')).getByRole('button', { name: 'Delete logo.png' }))
        fireEvent.click(within(card('logo.png')).getByTestId('skill-file-delete-yes'))
        await waitFor(() => expect(screen.getByRole('button', { name: '+ Add file' })).toHaveFocus())
    })

    it('shows a save error that names a file on that file’s card too, keeping its text box', async () => {
        render(
            <SkillEditor
                target={{ kind: 'edit', skill: skill({ files: withFiles }) }}
                load={vi.fn().mockResolvedValue(detail({ skill_md: '---\ndescription: x\n---\nBody\n', files: withFiles }))}
                error="'examples.md' is not a text file, so it cannot be written here"
                onStateChange={vi.fn()}
                onCopy={vi.fn()}
                loadFile={vi.fn().mockResolvedValue({ path: 'examples.md', content_type: 'text/markdown', size: 6, text: '- one\n' })}
            />
        )
        expect(within(card('examples.md')).getByRole('alert')).toHaveTextContent("'examples.md' is not a text file")
        expect(within(card('logo.png')).queryByRole('alert')).toBeNull()
        fireEvent.click(toggleOf('examples.md'))
        expect(await screen.findByRole('textbox', { name: 'examples.md' })).toHaveValue('- one\n')
    })

    it('keeps Export and Delete for a host that passes them, with the old confirm', async () => {
        const onExport = vi.fn().mockResolvedValue(undefined)
        const onDelete = vi.fn().mockResolvedValue(undefined)
        const target = { kind: 'edit', skill: skill({}) } as const
        const { rerender } = render(
            <SkillEditor target={target} load={vi.fn().mockResolvedValue(detail({}))} error={null} onStateChange={vi.fn()} onCopy={vi.fn()} onExport={onExport} onDelete={onDelete} />
        )
        fireEvent.click(screen.getByTestId('skill-export'))
        expect(onExport).toHaveBeenCalledWith(target.skill)
        fireEvent.click(screen.getByTestId('skill-delete'))
        expect(onDelete).not.toHaveBeenCalled()
        fireEvent.click(screen.getByRole('button', { name: 'Confirm delete refund' }))
        expect(onDelete).toHaveBeenCalledWith(target.skill)
        await waitFor(() => expect(screen.getByTestId('skill-delete')).toBeInTheDocument())
        rerender(<SkillEditor target={target} load={vi.fn().mockResolvedValue(detail({}))} error={null} onStateChange={vi.fn()} onCopy={vi.fn()} onExport={onExport} onDelete={onDelete} busy />)
        expect(screen.getByTestId('skill-export')).toBeDisabled()
        expect(screen.getByTestId('skill-delete')).toBeDisabled()
    })

    it('takes the words of an older host without a tag list, and its state without the new fields', () => {
        const { tags: _tags, ...older } = DEFAULT_UI_TEXT
        const ui: SkillsUiText = older
        const state: SkillEditorState = { name: '', text: '', saveable: false }
        render(<SkillEditor target={{ kind: 'new' }} load={vi.fn()} error={null} onStateChange={vi.fn()} onCopy={vi.fn()} ui={ui} />)
        expect(screen.queryByTestId('skill-tags')).toBeNull()
        expect(state.files ?? {}).toEqual({})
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

    it('shows the words from features.skills.ui in the panel and its subtitle', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => json(listing([skill({})]))))
        const { ctx } = context({
            featureConfig: { personal: true, format: 'f', limits: { max_personal_skills: 10 }, ui: { app_name: 'Northwind', core_owner: 'dOS team', organization: 'the company' } },
        })
        const Ui = plugin.Ui!
        render(<Ui ctx={ctx} />)
        fireEvent.click(await screen.findByTestId('skills-workspace-item'))
        expect(await screen.findByText('Skills shared by people in the company. Switch on the ones you want to use.')).toBeInTheDocument()
        openTab('Core')
        expect(screen.getByText('Core skills come from the dOS team or with Northwind itself, and are on for everyone.')).toBeInTheDocument()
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
        expect(panel).toHaveClass('max-w-[1040px]')
        expect(screen.getByRole('heading', { name: 'Skills' })).toBeInTheDocument()
        expect(screen.getByRole('tab', { name: /^Marketplace/ })).toHaveAttribute('aria-selected', 'true')

        expect(screen.getByText('Skills shared by people in your organization. Switch on the ones you want to use.')).toBeInTheDocument()
        openTab('Core')
        expect(screen.getByText('Core skills come from the Core team or with this app itself, and are on for everyone.')).toBeInTheDocument()
        openTab('Submissions')
        expect(screen.getByText('Submit a personal skill to share it with your organization. A reviewer checks it first; the marketplace version stays until a change is merged.')).toBeInTheDocument()
        openTab('Personal')
        expect(screen.getByText('Only you can see and use personal skills.')).toBeInTheDocument()
        expect(screen.getByTestId('skill-personal-refund')).toBeInTheDocument()

        // Esc inside the Import menu closes the menu only; the next one closes the panel.
        fireEvent.click(screen.getByRole('button', { name: 'Import a skill' }))
        fireEvent.keyDown(screen.getAllByRole('menuitem')[0], { key: 'Escape' })
        expect(screen.queryByRole('menu')).toBeNull()
        expect(screen.getByTestId('skills-panel')).toBeInTheDocument()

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
        fireEvent.click(screen.getByRole('tab', { name: /^Personal/ }))
        fireEvent.click(await screen.findByRole('button', { name: 'Open refund' }))
        fireEvent.click(await screen.findByRole('button', { name: 'Edit refund' }))
        const drawer = await screen.findByTestId('skills-editor')
        expect(drawer.parentElement).toHaveAttribute('data-surface', 'drawer')
        expect(screen.getByTestId('skills-panel')).toBeInTheDocument()
        await waitFor(() => expect(screen.getByTestId('skill-body-input')).toHaveValue('Refund order $0.\n'))
        fireEvent.change(screen.getByTestId('skill-body-input'), { target: { value: 'Refund order $0.\nPolitely.\n' } })
        fireEvent.click(screen.getByTestId('skill-save'))
        await waitFor(() => expect(screen.queryByTestId('skills-editor')).toBeNull())
        const save = calls.find((call) => call.url.endsWith('/api/skills/personal'))
        expect(save?.init?.method).toBe('PUT')
        expect(JSON.parse(String(save?.init?.body))).toEqual({ name: 'refund', skill_md: stored + 'Politely.\n', base_revision: 'r1' })
        // The list is reloaded after the save; the panel stayed open beneath the drawer.
        expect(calls.filter((call) => call.url.endsWith('/api/skills')).length).toBeGreaterThanOrEqual(2)
        expect(screen.getByTestId('skills-panel')).toBeInTheDocument()
    })

    it('saves a new skill as a create, and says why when the name is in use', async () => {
        const bodies: Record<string, unknown>[] = []
        vi.stubGlobal(
            'fetch',
            vi.fn(async (url: string, init?: RequestInit) => {
                if (url.endsWith('/api/skills/personal')) {
                    bodies.push(JSON.parse(String(init?.body)))
                    return new Response(JSON.stringify({ detail: 'you already have a skill called refund' }), { status: 409 })
                }
                if (url.endsWith('/api/skills/company')) return json({ format: 'f', skills: [] })
                return json(listing([skill({})]))
            })
        )
        const { ctx } = context()
        const Ui = plugin.Ui!
        render(<Ui ctx={ctx} />)
        fireEvent.click(await screen.findByTestId('skills-workspace-item'))
        fireEvent.click(await screen.findByRole('tab', { name: /^Personal/ }))
        fireEvent.click(await screen.findByTestId('personal-new'))
        fireEvent.change(await screen.findByTestId('skill-name-input'), { target: { value: 'refund' } })
        fireEvent.change(screen.getByTestId('skill-description-input'), { target: { value: 'Another one.' } })
        fireEvent.click(screen.getByTestId('skill-save'))
        expect(await screen.findByText(/you already have a skill called refund/)).toBeInTheDocument()
        expect(bodies).toEqual([expect.objectContaining({ name: 'refund', create: true })])
    })

    it('saves a rename and the changed files in one PUT, and the open page follows the new name', async () => {
        const stored = '---\nname: refund\ndescription: x\n---\n\nBody\n'
        const files = [{ path: 'examples.md', content_type: 'text/markdown', size: 6 }]
        const calls: { url: string; init?: RequestInit }[] = []
        let renamed = false
        vi.stubGlobal(
            'fetch',
            vi.fn(async (url: string, init?: RequestInit) => {
                calls.push({ url, init })
                const current = renamed ? skill({ name: 'money-back', menu_name: 'money-back', files }) : skill({ files })
                if (url.endsWith('/api/skills')) return json(listing([current]))
                if (url.includes('/api/skills/file?')) return json({ path: 'examples.md', content_type: 'text/markdown', size: 6, text: '- one\n' })
                if (url.includes('/api/skills/skill?')) return json({ ...current, body: 'Body', skill_md: stored, frontmatter: {} })
                if (url.endsWith('/api/skills/personal')) {
                    renamed = true
                    return json({ ...current, name: 'money-back', skill_md: stored })
                }
                return json({ format: 'f', skills: [] })
            })
        )
        const { ctx } = context()
        const Ui = plugin.Ui!
        render(<Ui ctx={ctx} />)
        fireEvent.click(await screen.findByTestId('skills-workspace-item'))
        await screen.findByTestId('skills-panel')
        fireEvent.click(screen.getByRole('tab', { name: /^Personal/ }))
        fireEvent.click(await screen.findByRole('button', { name: 'Open refund' }))
        fireEvent.click(await screen.findByRole('button', { name: 'Edit refund' }))
        await waitFor(() => expect(screen.getByLabelText('Description')).toHaveValue('x'))
        fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'money-back' } })
        fireEvent.click(within(screen.getByTestId('skill-file-examples.md')).getByRole('button', { name: 'examples.md' }))
        fireEvent.change(await screen.findByRole('textbox', { name: 'examples.md' }), { target: { value: '- two\n' } })
        expect(screen.getByTestId('skill-unsaved')).toBeInTheDocument()
        fireEvent.click(screen.getByTestId('skill-save'))
        await waitFor(() => expect(screen.queryByTestId('skills-editor')).toBeNull())
        const save = calls.find((call) => call.url.endsWith('/api/skills/personal'))
        expect(JSON.parse(String(save?.init?.body))).toEqual({ name: 'refund', skill_md: stored.replace('name: refund', 'name: money-back'), files: { 'examples.md': '- two\n' }, new_name: 'money-back', base_revision: 'r1' })
        expect(calls.some((call) => call.url.includes('/api/skills/file?') && call.url.includes('name=refund') && call.url.includes('path=examples.md'))).toBe(true)
        expect(await screen.findByRole('heading', { name: 'money-back' })).toBeInTheDocument()
    })

    it('opens a copy in the editor with its Name read-only and the copy reason', async () => {
        vi.stubGlobal(
            'fetch',
            vi.fn(async (url: string) => {
                if (url.endsWith('/api/skills/company')) return json({ format: 'f', skills: [company({ mine: true })] })
                if (url.includes('/api/skills/skill?')) return json({ ...skill({}), body: 'Body', skill_md: '---\ndescription: x\n---\n\nBody\n', frontmatter: {} })
                return json(listing([skill({ sync: 'in_sync' })]))
            })
        )
        const { ctx } = context()
        const Ui = plugin.Ui!
        render(<Ui ctx={ctx} />)
        fireEvent.click(await screen.findByTestId('skills-workspace-item'))
        await screen.findByTestId('skills-panel')
        fireEvent.click(screen.getByRole('tab', { name: /^Personal/ }))
        fireEvent.click(await screen.findByRole('button', { name: 'Open refund' }))
        fireEvent.click(await screen.findByRole('button', { name: 'Edit refund' }))
        await screen.findByTestId('skills-editor')
        const name = await screen.findByLabelText('Name')
        expect(name).toHaveAttribute('readonly')
        expect(name).toHaveAccessibleDescription('A copy keeps the name of its marketplace skill.')
    })

    const openEditorOf = async (stored: string) => {
        vi.stubGlobal(
            'fetch',
            vi.fn(async (url: string) => {
                if (url.includes('/api/skills/skill?')) return json({ ...skill({}), body: 'Body', skill_md: stored, frontmatter: {} })
                return json(listing([skill({})]))
            })
        )
        const { ctx } = context()
        const Ui = plugin.Ui!
        render(<Ui ctx={ctx} />)
        fireEvent.click(await screen.findByTestId('skills-workspace-item'))
        await screen.findByTestId('skills-panel')
        fireEvent.click(screen.getByRole('tab', { name: /^Personal/ }))
        fireEvent.click(await screen.findByRole('button', { name: 'Open refund' }))
        fireEvent.click(await screen.findByRole('button', { name: 'Edit refund' }))
        const drawer = await screen.findByTestId('skills-editor')
        await waitFor(() => expect(screen.getByLabelText('Description')).toHaveValue('x'))
        return drawer
    }

    it('opens the editor wide, titled with the skill, and shows Unsaved changes with Discard only after a change', async () => {
        const drawer = await openEditorOf('---\ndescription: x\n---\nBody\n')
        expect(drawer).toHaveClass('max-w-[1088px]')
        expect(within(drawer).getByRole('heading', { name: 'Edit refund' })).toBeInTheDocument()
        expect(screen.queryByTestId('skill-unsaved')).toBeNull()
        expect(screen.queryByTestId('skill-discard')).toBeNull()
        fireEvent.change(screen.getByLabelText('Description'), { target: { value: 'y' } })
        expect(screen.getByTestId('skill-unsaved')).toHaveTextContent('Unsaved changes')
        fireEvent.click(screen.getByTestId('skill-discard'))
        expect(screen.getByLabelText('Description')).toHaveValue('x')
        expect(screen.queryByTestId('skill-unsaved')).toBeNull()
    })

    it('asks before closing with unsaved changes: Keep editing stays, Discard changes closes', async () => {
        const drawer = await openEditorOf('---\ndescription: x\n---\nBody\n')
        fireEvent.change(screen.getByLabelText('Description'), { target: { value: 'y' } })
        fireEvent.click(within(drawer).getByRole('button', { name: 'Close' }))
        const ask = await screen.findByRole('dialog', { name: 'Leave without saving?' })
        expect(ask.parentElement).toHaveAttribute('data-surface', 'modal')
        fireEvent.click(within(ask).getByRole('button', { name: 'Keep editing' }))
        await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Leave without saving?' })).toBeNull())
        expect(screen.getByLabelText('Description')).toHaveValue('y')

        fireEvent.keyDown(screen.getByLabelText('Description'), { key: 'Escape' })
        const again = await screen.findByRole('dialog', { name: 'Leave without saving?' })
        fireEvent.click(within(again).getByRole('button', { name: 'Discard changes' }))
        await waitFor(() => expect(screen.queryByTestId('skills-editor')).toBeNull())
        expect(screen.getByTestId('skills-panel')).toBeInTheDocument()
    })

    it('closes at once when nothing changed', async () => {
        const drawer = await openEditorOf('---\ndescription: x\n---\nBody\n')
        fireEvent.click(within(drawer).getByRole('button', { name: 'Close' }))
        await waitFor(() => expect(screen.queryByTestId('skills-editor')).toBeNull())
        expect(screen.queryByRole('dialog', { name: 'Leave without saving?' })).toBeNull()
    })

    it('shows a save refused by the server, such as a taken name, in the editor', async () => {
        vi.stubGlobal(
            'fetch',
            vi.fn(async (url: string, init?: RequestInit) => {
                if (url.endsWith('/api/skills/personal') && init?.method === 'PUT') {
                    return new Response(JSON.stringify({ detail: "'handbook' is the name of a core skill, which everyone has; pick another name" }), {
                        status: 409,
                        headers: { 'content-type': 'application/json' },
                    })
                }
                return json(listing([]))
            })
        )
        const { ctx } = context()
        const Ui = plugin.Ui!
        render(<Ui ctx={ctx} />)
        fireEvent.click(await screen.findByTestId('skills-workspace-item'))
        fireEvent.click(screen.getByRole('tab', { name: /^Personal/ }))
        fireEvent.click(await screen.findByRole('button', { name: /^New/ }))
        await screen.findByTestId('skills-editor')
        const blocked = screen.getByTestId('skill-save')
        expect(blocked).toHaveAttribute('aria-disabled', 'true')
        expect(blocked).toHaveAccessibleDescription('Nothing to save yet: Give the skill a name.')
        fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'handbook' } })
        fireEvent.change(screen.getByLabelText('Description'), { target: { value: 'Answers.' } })
        fireEvent.click(screen.getByTestId('skill-save'))
        expect(await screen.findByRole('alert')).toHaveTextContent('name of a core skill')
        expect(screen.getByTestId('skills-editor')).toBeInTheDocument()
    })

    it('opens a skill page with the back link in the panel title, loading files through GET /api/skills/file', async () => {
        const calls: string[] = []
        const marketplace = [{ ...company({ name: 'review', files: [{ path: 'examples.md', content_type: 'text/markdown', size: 5 }] }) }]
        vi.stubGlobal(
            'fetch',
            vi.fn(async (url: string) => {
                calls.push(url)
                if (url.endsWith('/api/skills')) return json(listing([skill({})]))
                if (url.endsWith('/api/skills/company')) return json({ format: 'f', skills: marketplace })
                if (url.includes('/api/skills/skill?')) return json({ ...skill({ namespace: 'company', name: 'review', files: marketplace[0].files }), body: 'Read it.', skill_md: 'Read it.\n', frontmatter: {} })
                if (url.includes('/api/skills/file?')) return json({ path: 'examples.md', content_type: 'text/markdown', size: 5, text: '- one' })
                throw new Error(`unexpected ${url}`)
            })
        )
        const { ctx } = context()
        const Ui = plugin.Ui!
        render(<Ui ctx={ctx} />)
        fireEvent.click(await screen.findByTestId('skills-workspace-item'))
        fireEvent.click(await screen.findByRole('button', { name: 'Open review' }))
        expect(await screen.findByTestId('file-text-SKILL.md')).toHaveTextContent('Read it.')
        expect(calls).toContain('http://api.test/api/skills/skill?name=review&namespace=company')
        const back = screen.getByRole('button', { name: 'Back to Marketplace' })
        expect(back).toHaveTextContent('← Marketplace')
        expect(back.closest('h2')).not.toBeNull()
        expect(screen.queryByText('Skills shared by people in your organization. Switch on the ones you want to use.')).toBeNull()
        fireEvent.click(within(screen.getByTestId('file-examples.md')).getByRole('button', { name: 'examples.md' }))
        expect(await screen.findByTestId('file-text-examples.md')).toHaveTextContent('- one')
        expect(calls).toContain('http://api.test/api/skills/file?namespace=company&name=review&path=examples.md')
        fireEvent.click(screen.getByTestId('skill-page-back'))
        expect(await screen.findByRole('heading', { name: 'Skills' })).toBeInTheDocument()
        expect(screen.getByTestId('company-skill-review')).toBeInTheDocument()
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

    it('sends the revision it loaded with a save and says so when the skill changed elsewhere', async () => {
        const calls: { url: string; init?: RequestInit }[] = []
        vi.stubGlobal(
            'fetch',
            vi.fn(async (url: string, init?: RequestInit) => {
                calls.push({ url, init })
                if (url.endsWith('/api/skills/personal') && init?.method === 'PUT') {
                    return new Response(JSON.stringify({ detail: 'This skill changed in another window. Reload it and try again.' }), {
                        status: 409,
                        headers: { 'content-type': 'application/json' },
                    })
                }
                if (url.includes('/api/skills/skill?')) return json({ ...skill({ revision: 'loaded-rev' }), body: 'Body', skill_md: '---\ndescription: x\n---\nBody\n', frontmatter: {} })
                return json(listing([skill({})]))
            })
        )
        const { ctx } = context()
        const Ui = plugin.Ui!
        render(<Ui ctx={ctx} />)
        fireEvent.click(await screen.findByTestId('skills-workspace-item'))
        fireEvent.click(screen.getByRole('tab', { name: /^Personal/ }))
        fireEvent.click(await screen.findByRole('button', { name: 'Open refund' }))
        fireEvent.click(await screen.findByRole('button', { name: 'Edit refund' }))
        await waitFor(() => expect(screen.getByLabelText('Description')).toHaveValue('x'))
        fireEvent.change(screen.getByLabelText('Description'), { target: { value: 'y' } })
        fireEvent.click(screen.getByTestId('skill-save'))
        expect(await screen.findByRole('alert')).toHaveTextContent('This skill changed in another window. Reload it and try again.')
        const save = calls.find((call) => call.url.endsWith('/api/skills/personal'))
        expect(JSON.parse(String(save?.init?.body))).toMatchObject({ name: 'refund', base_revision: 'loaded-rev' })
        expect(screen.getByTestId('skills-editor')).toBeInTheDocument()
    })

    it('keeps the Name read-only, saying Checking…, until the company list says whether the skill is a copy', async () => {
        let answer: (response: Response) => void = () => {}
        vi.stubGlobal(
            'fetch',
            vi.fn(async (url: string) => {
                if (url.endsWith('/api/skills/company')) return new Promise<Response>((resolve) => (answer = resolve))
                if (url.includes('/api/skills/skill?')) return json({ ...skill({}), body: 'Body', skill_md: '---\ndescription: x\n---\nBody\n', frontmatter: {} })
                return json(listing([skill({})]))
            })
        )
        const { ctx } = context()
        const Ui = plugin.Ui!
        render(<Ui ctx={ctx} />)
        fireEvent.click(await screen.findByTestId('skills-workspace-item'))
        fireEvent.click(screen.getByRole('tab', { name: /^Personal/ }))
        fireEvent.click(await screen.findByRole('button', { name: 'Open refund' }))
        fireEvent.click(await screen.findByRole('button', { name: 'Edit refund' }))
        await waitFor(() => expect(screen.getByLabelText('Description')).toHaveValue('x'))
        expect(screen.getByLabelText('Name')).toHaveAttribute('readonly')
        expect(screen.getByLabelText('Name')).toHaveAccessibleDescription('Checking…')
        await act(async () => answer(json({ skills: [company({ name: 'refund', mine: true })], synced_at: null })))
        await waitFor(() => expect(screen.getByLabelText('Name')).toHaveAccessibleDescription('A copy keeps the name of its marketplace skill.'))
    })
})

describe('SkillDialogs while busy', () => {
    it('disables Cancel in the confirm dialog', () => {
        render(<ConfirmDialog shell={new ShellSurfaces()} id="t.confirm" open title="Delete?" text="Sure?" action="Delete" busy onConfirm={vi.fn()} onClose={vi.fn()} testId="t-confirm" />)
        expect(screen.getByTestId('t-confirm-cancel')).toBeDisabled()
        expect(screen.getByTestId('t-confirm-confirm')).toBeDisabled()
    })

    it('disables Cancel and the name in the fork dialog', () => {
        render(<ForkDialog shell={new ShellSurfaces()} open name="refund" busy onFork={vi.fn()} onClose={vi.fn()} />)
        expect(screen.getByTestId('skill-fork-cancel')).toBeDisabled()
        expect(screen.getByLabelText('Name of your fork')).toBeDisabled()
    })
})
