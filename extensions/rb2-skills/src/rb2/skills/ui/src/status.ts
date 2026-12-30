import type { CompanySkill, SkillSummary, SyncState } from './api'

/** What the skills panel says about a skill: one value per badge in the Submissions tab. */
export type SkillStatus = 'public' | 'private' | 'in_review' | 'changes_requested' | 'checks_failed' | 'declined' | 'removal_in_review'

export const STATUS_LABEL: Record<SkillStatus, string> = {
    public: 'Public',
    private: 'Private',
    in_review: 'In review',
    changes_requested: 'Changes requested',
    checks_failed: 'Checks failed',
    declined: 'Declined',
    removal_in_review: 'In review',
}

/**
 * A personal skill's status from its pull request, then from the company list. The review state
 * wins, so the copy of a published skill reads like its Marketplace row while a new version is
 * in review, has changes requested or failed checks, or was declined.
 */
export function personalStatus(skill: SkillSummary, company: CompanySkill[] | null): SkillStatus {
    const state = skill.submission?.state
    if (state === 'open') return 'in_review'
    if (state === 'changes_requested') return 'changes_requested'
    if (state === 'checks_failed') return 'checks_failed'
    if (state === 'closed') return 'declined'
    if (state === 'merged') return 'public'
    if (company?.some((entry) => entry.name === skill.name && entry.mine)) return 'public'
    return 'private'
}

const COMPANY_STATUS: Record<CompanySkill['status'], SkillStatus> = {
    published: 'public',
    in_review: 'in_review',
    changes_requested: 'changes_requested',
    checks_failed: 'checks_failed',
    not_accepted: 'declined',
    removal_in_review: 'removal_in_review',
}

/** A company skill's status: the author's review state for their own, `public` for anyone else's. */
export function companyStatus(skill: CompanySkill): SkillStatus {
    return skill.mine ? COMPANY_STATUS[skill.status] : 'public'
}

/** The statuses in which the author must act before a reviewer goes on: shown in amber. */
export const NEEDS_ACTION: readonly SkillStatus[] = ['changes_requested', 'checks_failed']

export function byName<T extends { name: string }>(skills: readonly T[]): T[] {
    return [...skills].sort((a, b) => a.name.localeCompare(b.name))
}

/** The most added first; equal counts, and skills from a server that does not count, by name. */
export function byInstalls(skills: readonly CompanySkill[]): CompanySkill[] {
    return byName(skills).sort((a, b) => (b.counts?.installs ?? 0) - (a.counts?.installs ?? 0))
}

/** The newest `synced_at` of the company skills, or null when none was ever synced. */
export function latestSync(skills: readonly CompanySkill[]): string | null {
    let latest: string | null = null
    for (const skill of skills) {
        if (!skill.synced_at || Number.isNaN(Date.parse(skill.synced_at))) continue
        if (latest === null || Date.parse(skill.synced_at) > Date.parse(latest)) latest = skill.synced_at
    }
    return latest
}

const UNITS: [Intl.RelativeTimeFormatUnit, number][] = [
    ['year', 365 * 24 * 3600],
    ['month', 30 * 24 * 3600],
    ['week', 7 * 24 * 3600],
    ['day', 24 * 3600],
    ['hour', 3600],
    ['minute', 60],
]

/** "5 minutes ago", "yesterday", "just now" for an ISO time; the raw text when it does not parse. */
export function relativeTime(iso: string, now: number = Date.now()): string {
    const then = Date.parse(iso)
    if (Number.isNaN(then)) return iso
    // A server clock ahead of ours still reads as the past.
    const seconds = Math.min(0, Math.round((then - now) / 1000))
    if (Math.abs(seconds) < 60) return 'just now'
    const format = new Intl.RelativeTimeFormat('en', { numeric: 'auto' })
    for (const [unit, size] of UNITS) {
        if (Math.abs(seconds) >= size) return format.format(Math.trunc(seconds / size), unit)
    }
    return 'just now'
}

/**
 * What the sync pill of a copy says on hover: the same version, or which side changed. One "Out of
 * sync" pill covers the three ways a copy differs; it may split into ahead and behind later.
 */
export function syncTip(sync: SyncState, version: number): string {
    switch (sync) {
        case 'in_sync':
            return `Your personal copy is the same as version ${version} in the marketplace.`
        case 'personal_ahead':
            return `You changed your personal copy. The marketplace still has version ${version}.`
        case 'marketplace_newer':
            return `The marketplace has a newer version (${version}). Pull it to update your personal copy.`
        case 'both_changed':
            return `You changed your personal copy, and the marketplace has a newer version (${version}).`
    }
}
