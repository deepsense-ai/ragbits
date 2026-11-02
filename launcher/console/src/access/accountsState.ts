/**
 * The Access lists' read model: one person, one row, whichever planes they exist on (ADR 0222) —
 * pure, so the rules that are easy to get quietly wrong are testable without a DOM or a server.
 *
 * Three rules drive the code here. **Kind and origin are read, never derived**: `kind` is what the
 * project's inventory recorded, `unknown` stays unknown, and nothing looks at an id or a name. **A
 * filter decides what is shown, not what anyone may do**: authorization never reads it, and the
 * launcher never hears about it. **A bulk action acts on what is visible and ticked**: a row ticked
 * and then filtered away is reported and left alone, because acting on something the operator can
 * no longer see is how a bulk disable reaches the wrong account.
 */
import { type ConsoleAccount } from '../users/usersState'
import { type AccessUser, type UserUsage } from './accessState'

export type AccountKind = 'person' | 'service_account' | 'unknown'
export type AccountOrigin = 'automatic' | 'manual' | 'unknown'

/** The project half of a row, as the inventory or the directory reports it. */
export interface ProjectAccount extends AccessUser {
    kind?: AccountKind
    origin?: AccountOrigin | null
    origin_source?: string | null
    created_at?: string | null
    expires_at?: string | null
    provisioned?: boolean
    grants?: string[]
    denies?: string[]
    email_verified?: boolean | null
}

export interface Account {
    /** Stable for this listing: the launcher subject, or `project:<id>`. */
    id: string
    kind: AccountKind
    origin: AccountOrigin | null
    origin_source: string | null
    display_name: string
    email: string | null
    subject: string | null
    user_id: string | null
    /** Either plane stops the account. */
    disabled: boolean
    /** What joined the planes: `sign-in`, `address`, `pending`, or nothing. */
    linked_by: string | null
    console: ConsoleAccount | null
    project: ProjectAccount | null
}

export interface AccountsListing {
    accounts: Account[]
    /** Which planes this caller may read. A plane they cannot read is absent, not empty. */
    sections: { console: boolean; project: boolean }
    default_password_stands: boolean
    tenant: string | null
    directory: {
        available: boolean
        inventory: boolean
        truncated: boolean
        instance: string | null
        roles: string[]
        providers: string[]
        reason: string | null
    }
    usage: {
        available: boolean
        reason: string | null
        source: string | null
        exact: boolean | null
        window: { days: number; bucket_days: number; start: string; end: string } | null
        unattributed: UserUsage | null
    }
}

export type KindFilter = 'all' | 'people' | 'service'

export interface AccountFilter {
    kind: KindFilter
    /** Off hides accounts a policy created. `manual` and `unknown` always stay: only what is known
     *  to be automatic may be hidden, and an account nobody can vouch for must stay in sight. */
    showAutomatic: boolean
    query: string
}

export const isService = (account: Account): boolean => account.kind === 'service_account'
export const isAutomatic = (account: Account): boolean => isService(account) && account.origin === 'automatic'

function matchesKind(account: Account, kind: KindFilter): boolean {
    if (kind === 'people') return account.kind === 'person'
    if (kind === 'service') return isService(account)
    return true
}

function matchesQuery(account: Account, query: string): boolean {
    const needle = query.trim().toLowerCase()
    if (!needle) return true
    return [
        account.display_name,
        account.email ?? '',
        account.subject ?? '',
        account.user_id ?? '',
        account.console?.role ?? '',
        account.origin_source ?? '',
        ...(account.project?.roles ?? []),
    ].some((field) => field.toLowerCase().includes(needle))
}

export function filterAccounts(accounts: Account[], filter: AccountFilter): Account[] {
    return accounts.filter(
        (account) =>
            matchesKind(account, filter.kind) &&
            (filter.showAutomatic || !isAutomatic(account)) &&
            matchesQuery(account, filter.query),
    )
}

/** How many accounts each kind tab would show, before the text search. */
export function kindCounts(accounts: Account[], showAutomatic: boolean): Record<KindFilter, number> {
    const shown = accounts.filter((account) => showAutomatic || !isAutomatic(account))
    return {
        all: shown.length,
        people: shown.filter((account) => account.kind === 'person').length,
        service: shown.filter(isService).length,
    }
}

export const automaticCount = (accounts: Account[]): number => accounts.filter(isAutomatic).length

/** Whether a row can be written at all: analytics saw it, and nobody holds a record of it. */
export const isManageable = (account: Account): boolean =>
    account.console !== null || account.project?.in_directory !== false

/** What a bulk action would touch, and what it will not. `hidden` is ticked but filtered away. */
export function bulkSelection(
    visible: Account[],
    all: Account[],
    selected: ReadonlySet<string>,
): { targets: Account[]; hidden: number } {
    const targets = visible.filter((account) => selected.has(account.id) && isManageable(account))
    const shown = new Set(visible.map((account) => account.id))
    const hidden = all.filter((account) => selected.has(account.id) && !shown.has(account.id)).length
    return { targets, hidden }
}

/** The body naming one account: both keys it is known by, so the write reaches both planes. */
export const accountTarget = (account: Account): { subject?: string; user_id?: string } => ({
    ...(account.subject ? { subject: account.subject } : {}),
    ...(account.user_id ? { user_id: account.user_id } : {}),
})

export type AccountState = 'active' | 'disabled' | 'pending' | 'unmanaged' | 'expired'

export function accountState(account: Account, now: Date = new Date()): AccountState {
    if (!isManageable(account)) return 'unmanaged'
    if (account.disabled) return 'disabled'
    const expires = account.project?.expires_at
    if (expires && new Date(expires) <= now) return 'expired'
    return account.project?.pending ? 'pending' : 'active'
}

/** The badge a service account carries. Unknown says so rather than borrowing either answer. */
export function originBadge(account: Account): { label: string; tone: string; title: string } | null {
    if (!isService(account)) return null
    const from = account.origin_source ? ` by ${account.origin_source}` : ''
    if (account.origin === 'automatic')
        return { label: 'automatic', tone: 'pending', title: `Created automatically${from}.` }
    if (account.origin === 'manual')
        return { label: 'manual', tone: 'active', title: `Created by an operator${from}.` }
    return { label: 'origin unknown', tone: '', title: 'Created before origins were recorded.' }
}

/** Who decided a console role, in the operator's words. */
export function roleSourceNote(source: ConsoleAccount['role_source']): string {
    if (source === 'application') return 'set by the application at first sign-in; yours to change'
    if (source === 'operator') return 'set by an operator; sign-ins do not change it'
    if (source === 'migrated') return 'carried over from before; sign-ins do not change it'
    return 'not decided yet'
}

export type SortKey = 'user' | 'turns' | 'spend' | 'last'
export type SortDirection = 'asc' | 'desc'

const sortValue = (account: Account, key: SortKey): string | number | null => {
    const usage = account.project?.usage ?? null
    if (key === 'user') return account.display_name.toLowerCase()
    if (key === 'turns') return usage?.turns ?? null
    if (key === 'spend') return usage?.cost_usd ?? null
    return usage?.last_activity_at ?? null
}

/** Unknown sorts last in either direction: it is not zero, and must not pose as the smallest. */
export function sortAccounts(accounts: Account[], key: SortKey, direction: SortDirection): Account[] {
    const sign = direction === 'asc' ? 1 : -1
    return [...accounts].sort((a, b) => {
        const [left, right] = [sortValue(a, key), sortValue(b, key)]
        if (left === right) return a.display_name.localeCompare(b.display_name)
        if (left === null) return 1
        if (right === null) return -1
        return (left < right ? -1 : 1) * sign
    })
}

/** What this listing does not cover: said beside the rows rather than implied by their absence. */
export function listingNotes(listing: AccountsListing): string[] {
    const notes: string[] = []
    if (listing.sections.project && !listing.directory.available) {
        notes.push(
            listing.directory.reason
                ? `Project access is not shown: ${listing.directory.reason}.`
                : 'This project keeps no account directory, so only console accounts are listed.',
        )
    }
    if (listing.directory.truncated) notes.push('The list was capped, so this is the first part of the directory.')
    if (!listing.sections.console) notes.push('You may not read console accounts, so only project access is shown.')
    if (!listing.sections.project) notes.push('You may not read this project’s users, so only console accounts are shown.')
    return notes
}

/** A plane's outcome from `PATCH /access/accounts`. */
export interface PlaneOutcome {
    status: number
    detail: string | null
}

export interface EditOutcome {
    console: PlaneOutcome | null
    project: PlaneOutcome | null
}

/** What went wrong, per plane. Empty when everything that was asked for happened. */
export function outcomeProblems(outcome: EditOutcome): string[] {
    const problem = (plane: string, part: PlaneOutcome | null) =>
        part && (part.status < 200 || part.status >= 300) ? [`${plane}: ${part.detail ?? part.status}`] : []
    return [...problem('Console', outcome.console), ...problem('Project', outcome.project)]
}
