import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ChatStore } from '@ragbits/agui'
import { ShellSurfaces, type ChatPluginUiContext } from '@ragbits/chat'
import { bundleFromPicked, clientCommand, composeSkillMd, DEFAULT_UI_TEXT, parseSkillsConfig, parseUiText, skillTemplate, suggestName, type CompanySkill, type SkillDetail, type SkillSummary, type Submission } from '../src/api'
import plugin from '../src/index'
import { SkillEditor, type SkillEditorState } from '../src/SkillEditor'
import { invocationText, SkillPicker } from '../src/SkillPicker'
import { SkillsPanel, tabSubtitle } from '../src/SkillsPanel'
import { companyStatus, latestSync, personalStatus, relativeTime } from '../src/status'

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
    it('points Personal to Submissions only when the server can publish', () => {
        expect(tabSubtitle('personal', true)).toBe('Only you can see and use personal skills. To share one with your organization, submit it from Submissions.')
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
        expect(tabSubtitle('personal', true, own)).toBe('Yours alone. To share one with the company, submit it from Submissions.')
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

    it('uses the review noun for the review link and its Manage entry', () => {
        panel({ ui, company: [company({ mine: true, status: 'in_review', submission: submission({}) })], publishing: true })
        openTab('Submissions')
        expect(screen.getByRole('link', { name: 'In review, open pull request #7' })).toHaveAttribute('href', 'https://github.test/pull/7')
        expect(menuItems('refund')).toEqual(['Edit', 'Open pull request'])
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
            expect(screen.getByTestId('owner-anon')).toHaveTextContent('u-2')
            expect(screen.queryByTestId('updated-anon')).toBeNull()
            expect(screen.getByTestId('owner-mine')).toHaveTextContent('You')
            expect(screen.queryByTestId('updated-mine')).toBeNull()
            expect(screen.queryByTestId('not-published-mine')).toBeNull()
        } finally {
            vi.useRealTimers()
        }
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
    ] as const)('shows a company skill that is %s as %s, with nothing in the sync slot', (status, shown, label) => {
        panel({ company: [company({ mine: true, status })], publishing: true })
        openTab('Submissions')
        const badge = screen.getByTestId('status-refund')
        expect(badge).toHaveAttribute('data-status', shown)
        expect(badge).toHaveTextContent(label)
        expect(screen.queryByTestId('not-published-refund')).toBeNull()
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
        panel({ company: [company({ synced_at: '2026-12-15T11:00:00Z' })], onShowCompany: vi.fn(), publishing: true, onPublish: vi.fn() })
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
        expect(screen.getByRole('menuitem', { name: 'No personal skills to submit' })).toBeInTheDocument()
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

    it('shows what will not run or apply, and the bundle facts, for an existing skill only', () => {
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
        expect(notes).toHaveTextContent('invoked by agent only')
        expect(notes).toHaveTextContent('[order]')
        expect(notes).toHaveTextContent('1 bundled file')
        expect(notes).toHaveTextContent('unknown fields kept: color')
        expect(screen.getByRole('list', { name: 'Not run for refund' })).toHaveTextContent('Not run here: frontmatter hooks (PreToolUse) are not registered')
        expect(screen.getByRole('list', { name: 'Not applied for refund' })).toHaveTextContent('Not applied: `model: x` is not applied')
        rerender(<SkillEditor target={{ kind: 'new' }} load={vi.fn()} error={null} onStateChange={vi.fn()} onCopy={vi.fn()} />)
        expect(screen.queryByTestId('skill-notes')).toBeNull()
    })

    it('exports and deletes a personal skill, deleting only after the user confirms', async () => {
        const onExport = vi.fn().mockResolvedValue(undefined)
        const onDelete = vi.fn().mockResolvedValue(undefined)
        const editor = (target: React.ComponentProps<typeof SkillEditor>['target']) => (
            <SkillEditor target={target} load={vi.fn().mockResolvedValue(detail({}))} error={null} onStateChange={vi.fn()} onCopy={vi.fn()} onExport={onExport} onDelete={onDelete} />
        )
        const { rerender } = render(editor({ kind: 'edit', skill: skill({}) }))
        fireEvent.click(screen.getByTestId('skill-export'))
        expect(onExport).toHaveBeenCalledWith(expect.objectContaining({ name: 'refund' }))

        fireEvent.click(screen.getByTestId('skill-delete'))
        expect(onDelete).not.toHaveBeenCalled()
        fireEvent.click(screen.getByRole('button', { name: 'Keep' }))
        expect(screen.queryByRole('button', { name: 'Confirm delete refund' })).toBeNull()
        fireEvent.click(screen.getByTestId('skill-delete'))
        fireEvent.click(screen.getByRole('button', { name: 'Confirm delete refund' }))
        await waitFor(() => expect(onDelete).toHaveBeenCalledWith(expect.objectContaining({ name: 'refund' })))

        rerender(editor({ kind: 'new' }))
        expect(screen.queryByTestId('skill-export')).toBeNull()
        expect(screen.queryByTestId('skill-delete')).toBeNull()
        rerender(editor({ kind: 'view', skill: skill({ namespace: 'shipped' }) }))
        expect(screen.queryByTestId('skill-export')).toBeNull()
        expect(screen.queryByTestId('skill-delete')).toBeNull()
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

    it('deletes a skill from the editor through DELETE /api/skills/personal and closes the drawer', async () => {
        const calls: { url: string; init?: RequestInit }[] = []
        vi.stubGlobal(
            'fetch',
            vi.fn(async (url: string, init?: RequestInit) => {
                calls.push({ url, init })
                if (url.includes('/api/skills/skill?')) return json({ ...skill({}), body: 'Refund order $0.', skill_md: null, frontmatter: {} })
                if (url.includes('/api/skills/personal?')) return json({})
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
        await screen.findByTestId('skills-editor')
        fireEvent.click(screen.getByTestId('skill-delete'))
        fireEvent.click(screen.getByRole('button', { name: 'Confirm delete refund' }))
        await waitFor(() => expect(screen.queryByTestId('skills-editor')).toBeNull())
        const removal = calls.find((call) => call.url.includes('/api/skills/personal?name=refund'))
        expect(removal?.init?.method).toBe('DELETE')
        expect(screen.getByTestId('skills-panel')).toBeInTheDocument()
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
})
