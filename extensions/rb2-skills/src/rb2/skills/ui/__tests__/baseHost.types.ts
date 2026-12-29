/**
 * Props and values a host wrote against the panel before the skill page. Nothing runs here: the
 * plugin's `tsc` (`ui/tsconfig.json` includes this file) fails if one of them stops type-checking.
 */
import type { CompanySkill } from '../src/api'
import type { SkillsPanelProps, SkillsUiText, SkillSummary } from '../src/index'

const unused = async (): Promise<never> => {
    throw new Error('not called')
}

const ui: SkillsUiText = {
    app_name: 'Acme',
    core_owner: 'Core team',
    shipped_owner: 'App team',
    organization: 'Acme',
    review_noun: 'review',
    subtitles: {},
}

const company: CompanySkill = {
    name: 'audit',
    description: 'Checks the books.',
    tier: 'contrib',
    version: 1,
    added: false,
    mine: false,
    draft: false,
    submission: null,
    status: 'published',
    commit: 'c1',
    synced_at: null,
    author: { id: null, display_name: null },
    tags: null,
    counts: null,
}

export const baseHostProps: SkillsPanelProps = {
    listing: null,
    error: null,
    busy: false,
    onImportZip: unused,
    onImportFiles: unused,
    onExport: async (skill: SkillSummary) => void skill.name,
    onDelete: async (skill: SkillSummary) => void skill.name,
    company: [company],
    onSetAdded: async (skill: CompanySkill, added: boolean) => void [skill, added],
    ui,
}
