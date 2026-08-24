/**
 * The Access tab's read model and every decision it makes about ordering, matching and editing —
 * pure, so the parts that are easy to get quietly wrong are testable without a DOM or a server.
 *
 * The shapes mirror `GET /ragbits/api/agents/{project}/users`: the project's user directory joined to
 * per-user usage. Two of its honesty rules drive the code here. `usage: null` means *unknown* (the
 * project serves no usage, or this user has done nothing yet) and must never render as zero. And
 * `in_directory: false` marks someone analytics saw but auth never recorded — visible, because they
 * are spending, but not editable, because there is no row to write.
 */

export interface UsageBucket {
    start: string
    turns: number
    total_tokens: number
}

/** One user's usage, as `ragbits_analytics.users` folds it. Every measure covers every turn the scan
 *  saw; only `window_*` and `buckets` are windowed. */
export interface UserUsage {
    conversations_owned: number
    conversations_written: number
    agents: string[]
    turns: number
    failed_turns: number
    messages: number
    tool_calls: number
    input_tokens: number
    output_tokens: number
    cached_tokens: number
    total_tokens: number
    priced_calls: number
    unpriced_calls: number
    cost_usd: number | null
    first_activity_at: string | null
    last_activity_at: string | null
    window_turns: number
    window_total_tokens: number
    buckets: UsageBucket[]
}

export interface AccessUser {
    user_id: string
    email?: string | null
    name?: string | null
    provider?: string | null
    roles: string[]
    disabled: boolean
    /** False when analytics saw them but the directory has no row — usage without manageable access. */
    in_directory?: boolean
    /** True when the project's instances disagreed about this user's access. */
    divergent?: boolean
    usage?: UserUsage | null
}

export interface AccessListing {
    users: AccessUser[]
    directory: {
        /** False when the project serves no directory route at all — `rb2-auth` is not installed. */
        available: boolean
        /** True when the listing is the front of the directory rather than all of it. */
        truncated: boolean
        /** Which instance answered; the directory is that instance's own record. */
        instance: string | null
    }
    usage: {
        /** False when there is no per-user usage to be had: no aggregate, or a project it has never
         *  heard from. Distinct from "nobody has used this project". */
        available: boolean
        /** Where the numbers came from, so the tab can say. */
        source: string | null
        exact: boolean | null
        window: { days: number; bucket_days: number; start: string; end: string } | null
        unattributed: UserUsage | null
    }
}

/**
 * Why the usage column is what it is — the three states the payload distinguishes, kept apart because
 * the operator's next action differs for each. Collapsing "did not answer" into "not installed" tells
 * someone to install a plugin they already have.
 */
export type UsageAvailability = 'ok' | 'none'

export function usageAvailability(listing: AccessListing): UsageAvailability {
    return listing.usage.available ? 'ok' : 'none'
}

/**
 * The scope banner: what this listing does *not* cover. Separate from write errors on purpose — a
 * successful save must not erase the fact that an instance never answered.
 */
export function listingNotice(listing: AccessListing): string {
    const notes: string[] = []
    if (!listing.directory.available && listing.users.length) {
        notes.push(
            'This project has no user directory (rb2-auth is not installed), so these rows come from usage alone and none of them can be edited.'
        )
    }
    if (listing.directory.truncated) {
        notes.push(
            'The user directory was capped, so this is the first part of it rather than every user — search matches only the rows listed here.'
        )
    }
    return notes.join(' ')
}

/** What a write returns: the project's own updated record of the user. */
export type AccessWrite = AccessUser

export type UserState = 'active' | 'disabled' | 'unmanaged'

/** Whoever the operator would recognise: a real name, else an address, else the opaque id. */
export function displayName(user: AccessUser): string {
    return user.name?.trim() || user.email?.trim() || user.user_id
}

/**
 * `unmanaged` is deliberately its own state rather than "active": the row has no directory entry, so
 * nothing has granted or revoked anything and there is nothing to toggle. Calling that "active"
 * would imply an access decision the project never made.
 */
export function userState(user: AccessUser): UserState {
    if (user.in_directory === false) return 'unmanaged'
    return user.disabled ? 'disabled' : 'active'
}

export function isEditable(user: AccessUser): boolean {
    return user.in_directory !== false
}

/** Case-insensitive match over the fields an operator would actually search by. */
export function matches(user: AccessUser, query: string): boolean {
    const needle = query.trim().toLowerCase()
    if (!needle) return true
    const haystack = [user.user_id, user.email ?? '', user.name ?? '', user.provider ?? '', ...user.roles]
    return haystack.some((field) => field.toLowerCase().includes(needle))
}

export type SortKey = 'user' | 'state' | 'conversations' | 'turns' | 'spend' | 'last'
export type SortDirection = 'asc' | 'desc'

/** Which way a column wants to be read when you first click it: names up, magnitudes down. */
export const DEFAULT_DIRECTION: Record<SortKey, SortDirection> = {
    user: 'asc',
    state: 'asc',
    conversations: 'desc',
    turns: 'desc',
    spend: 'desc',
    last: 'desc',
}

const STATE_ORDER: Record<UserState, number> = { disabled: 0, active: 1, unmanaged: 2 }

/** The sort value, or `null` for genuinely unknown — which sorts last in *both* directions. */
function sortValue(user: AccessUser, key: SortKey): string | number | null {
    const usage = user.usage
    switch (key) {
        case 'user':
            return displayName(user).toLowerCase()
        case 'state':
            return STATE_ORDER[userState(user)]
        case 'conversations':
            return usage ? usage.conversations_written : null
        case 'turns':
            return usage ? usage.turns : null
        case 'spend':
            return usage?.cost_usd ?? null
        case 'last':
            return usage?.last_activity_at ?? null
    }
}

/**
 * Sort by one column, stably, with unknowns pinned last.
 *
 * Pinning matters: `cost_usd: null` means "this project cannot state what they spent". Letting it
 * fall wherever a comparison puts it would park unknowns at the top of a descending spend sort,
 * where they read as the biggest spenders.
 */
export function sortUsers(users: AccessUser[], key: SortKey, direction: SortDirection): AccessUser[] {
    const sign = direction === 'asc' ? 1 : -1
    return users
        .map((user, index) => ({ user, index, value: sortValue(user, key) }))
        .sort((left, right) => {
            if (left.value === null || right.value === null) {
                if (left.value !== right.value) return left.value === null ? 1 : -1
            } else if (left.value !== right.value) {
                return left.value < right.value ? -sign : sign
            }
            return left.index - right.index
        })
        .map((entry) => entry.user)
}

export function visibleUsers(
    users: AccessUser[],
    query: string,
    key: SortKey,
    direction: SortDirection
): AccessUser[] {
    return sortUsers(
        users.filter((user) => matches(user, query)),
        key,
        direction
    )
}

export interface AccessTotals {
    users: number
    disabled: number
    unmanaged: number
    turns: number | null
    /** Null when nothing here was priceable — an unpriced project must not read as a free one. */
    spend: number | null
}

/**
 * The header tiles. Usage totals include the `unattributed` bucket, so this page's spend agrees with
 * the project's own totals instead of quietly excluding the turns no person drove.
 */
export function totals(listing: AccessListing): AccessTotals {
    const rows = listing.users
    let turns: number | null = null
    let spend: number | null = null
    const fold = (usage: UserUsage | null | undefined) => {
        if (!usage) return
        turns = (turns ?? 0) + usage.turns
        if (usage.cost_usd !== null) spend = (spend ?? 0) + usage.cost_usd
    }
    rows.forEach((user) => fold(user.usage))
    fold(listing.usage.unattributed)
    return {
        users: rows.length,
        disabled: rows.filter((user) => userState(user) === 'disabled').length,
        unmanaged: rows.filter((user) => userState(user) === 'unmanaged').length,
        turns,
        spend,
    }
}

/** Replace one user's row, leaving every other row identically referenced (React sees one change). */
export function withUser(users: AccessUser[], userId: string, patch: Partial<AccessUser>): AccessUser[] {
    return users.map((user) => (user.user_id === userId ? { ...user, ...patch } : user))
}

/** The users a bulk action may actually touch — never the unmanaged ones, whose write would 404. */
export function bulkTargets(users: AccessUser[], selected: ReadonlySet<string>): AccessUser[] {
    return users.filter((user) => selected.has(user.user_id) && isEditable(user))
}
