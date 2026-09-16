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
    /** True while this is a grant an operator pre-created and nobody has signed in against yet. */
    pending?: boolean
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
        /** The roles this project declares. Empty on a project whose `ragbits` predates declared
         *  roles — see {@link assignableRoles}, which is what the UI should read. */
        roles?: string[]
        /** The sign-in providers a new user may be pre-provisioned against. Empty means none is
         *  configured, and creating a user would have nothing to claim the grant. */
        providers?: string[]
    }
    usage: {
        /** False when there is no per-user usage to be had — the project's host could not answer.
         *  Distinct from "nobody has used this project"; `reason` says which. */
        available: boolean
        /** Where the numbers came from, so the tab can say. */
        source: string | null
        exact: boolean | null
        window: { days: number; bucket_days: number; start: string; end: string } | null
        unattributed: UserUsage | null
    }
}

/**
 * Whether the listing carries usage at all. Two states, not three: an instance that did not answer
 * and one with no analytics plugin are the same `none` here, because the payload no longer tells
 * them apart — `listingNotice` below is what says an instance was missed, and it says it from the
 * listing's own scope rather than from this flag.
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

export type UserState = 'active' | 'disabled' | 'pending' | 'unmanaged'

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
    if (user.disabled) return 'disabled'
    // `pending` before `active` for the same reason `unmanaged` is its own state: the access exists
    // but nobody has authenticated against it, and calling that "active" would report a sign-in that
    // has not happened. An operator checking whether an invite landed needs to see the difference.
    return user.pending ? 'pending' : 'active'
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

const STATE_ORDER: Record<UserState, number> = { disabled: 0, pending: 1, active: 2, unmanaged: 3 }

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
    pending: number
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
        pending: rows.filter((user) => userState(user) === 'pending').length,
        unmanaged: rows.filter((user) => userState(user) === 'unmanaged').length,
        turns,
        spend,
    }
}

/**
 * The roles the UI may offer, which is never an empty set.
 *
 * A project that declares none — or one on a `ragbits` old enough not to send the header at all —
 * falls back to `admin`, the role that has always existed and the only one the console ever
 * offered. Without the fallback an upgrade of the console against an older project would silently
 * remove the admin checkbox.
 */
export function assignableRoles(listing: AccessListing): string[] {
    return rolesOrDefault(listing.directory.roles)
}

/**
 * The same fallback, over a bare `directory.roles` — the Users page provisions into projects and
 * needs it without holding a whole `AccessListing`.
 *
 * One copy on purpose: two `?? ['admin']` in two files drift the moment one of them learns about a
 * second legacy shape, and the console would then offer different roles on two screens for the
 * same project.
 */
export function rolesOrDefault(declared: string[] | undefined): string[] {
    return declared?.length ? declared : ['admin']
}

/** Whether this project can pre-provision at all: a grant is claimed at sign-in, so with no sign-in
 *  provider there would be nothing to claim it, and the launcher refuses the create. */
export function canCreateUsers(listing: AccessListing): boolean {
    return listing.directory.available && (listing.directory.providers ?? []).length > 0
}

/** The one provider whose accounts this project stores itself, rather than delegating to an IdP. */
export const PASSWORD_PROVIDER = 'password'

/** True when the chosen provider needs a username and a secret rather than an address. */
export function isLocalProvider(provider: string): boolean {
    return provider === PASSWORD_PROVIDER
}

/**
 * What the operator has typed into the add-user form.
 *
 * One draft covers both provider kinds, and the fields the chosen one does not use are simply
 * ignored — switching the provider selector must not throw away what was already typed, because an
 * operator who picks the wrong one first should not be punished for it.
 */
export interface NewUserDraft {
    provider: string
    roles: string[]
    /** OAuth2 providers. */
    email: string
    name: string
    /** The local password provider. */
    username: string
    password: string
    mustChangePassword: boolean
}

/**
 * The provider a new user is created against — **derived, never asked**.
 *
 * The console used to offer this as a choice, and it was a false one. An account is keyed on its
 * address (ADR 0069), not on the way its owner arrived: a pending grant records no provider at all
 * and is claimed by the first sign-in that *verifies* the address, through any of them; and a local
 * account is resolved onto by a later issuer sign-in asserting the same verified address. So
 * picking `google` over `cognito` wrote an identical row, and picking either over `password`
 * decided something the operator was not being asked about — whether a password is set now.
 *
 * What is left is not a preference but a fact about the project: it either stores accounts itself
 * or it does not. Prefer the local provider when the project serves one, because that account is
 * usable immediately *and* still reachable through every issuer the project serves.
 */
export function providerFor(listing: AccessListing): string {
    const providers = listing.directory.providers ?? []
    return providers.find(isLocalProvider) ?? providers[0] ?? ''
}

export function emptyDraft(listing: AccessListing): NewUserDraft {
    return {
        provider: providerFor(listing),
        roles: [],
        email: '',
        name: '',
        username: '',
        password: '',
        // A password an administrator chose is a password an administrator knows, so the account is
        // not really the holder's until they have replaced it. Matches the project's own default.
        mustChangePassword: true,
    }
}

/** Mirrors `ragbits_auth.credentials.EMAIL_PATTERN` — a local account signs in with its email
 *  address (ADR 0069), which is what lets a later Google or SSO sign-in land on the same
 *  account. The project is the authority; this only names the problem beside the field.
 *
 *  Exported because the console provisions local accounts from two screens now: here, and the
 *  Users page's project step. A second copy would drift. */
export const EMAIL_PATTERN = /^[a-z0-9._+-]{1,64}@[a-z0-9-]+(\.[a-z0-9-]+)+$/

/** Mirrors `ragbits_auth.credentials.MIN_PASSWORD_LENGTH`. */
export const MIN_PASSWORD_LENGTH = 12

/** Per-field complaints, keyed by field; an empty object means the draft is submittable. */
export type DraftErrors = Partial<Record<keyof NewUserDraft, string>>

/**
 * Check a draft before it costs a round trip.
 *
 * Every rule here is also enforced by the project, which is the authority — this exists to name the
 * problem next to the field the operator can fix, not to be the gate. The duplicate check is the
 * one worth having client-side: the project answers a repeat address with a 409 whose text cannot
 * say *which* existing row it collided with, and the listing already knows.
 */
export function validateNewUser(draft: NewUserDraft, listing: AccessListing): DraftErrors {
    const errors: DraftErrors = {}

    if (isLocalProvider(draft.provider)) {
        // A local account's id *is* its address (ADR 0069), so the clash to look for is on
        // `user_id` — the same row a redirect sign-in for that address would land on.
        const username = draft.username.trim().toLowerCase()
        if (!username) errors.username = 'An email address is required.'
        else if (!EMAIL_PATTERN.test(username))
            errors.username = 'An email address, e.g. ada@example.com — it is the account.'
        else if (listing.users.some((user) => user.user_id.toLowerCase() === username))
            errors.username = 'This project already has an account at that address.'

        if (draft.password.length < MIN_PASSWORD_LENGTH)
            errors.password = `At least ${MIN_PASSWORD_LENGTH} characters.`
    } else {
        const email = draft.email.trim()
        if (!email) errors.email = 'An email address is required.'
        else if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email))
            errors.email = 'That does not look like an email address.'
        else if (listing.users.some((user) => user.email?.trim().toLowerCase() === email.toLowerCase()))
            errors.email = 'This project already has a user with that address.'

        if (!draft.name.trim()) errors.name = 'A name is required.'
    }

    const allowed = new Set(assignableRoles(listing))
    const undeclared = draft.roles.filter((role) => !allowed.has(role))
    if (undeclared.length) errors.roles = `This project does not declare: ${undeclared.join(', ')}.`

    const providers = listing.directory.providers ?? []
    if (!draft.provider) errors.provider = 'Choose a sign-in provider.'
    else if (!providers.includes(draft.provider))
        errors.provider = `This project does not serve ${draft.provider}.`

    return errors
}

/**
 * The fields to keep from a write's confirmation, falling back to what was asked for.
 *
 * The project's answer is parsed JSON from another process, so it is validated rather than trusted:
 * a body missing `roles`, or carrying something that is not an array, must not overwrite a row with
 * `undefined` — every consumer of `AccessUser.roles` reads it as an array, and one bad response
 * would take the panel down on its next render.
 */
export function confirmedAccess(
    confirmed: Partial<AccessWrite> | null | undefined,
    requested: { roles: string[]; disabled: boolean }
): { roles: string[]; disabled: boolean } {
    const roles = confirmed?.roles
    const disabled = confirmed?.disabled
    return {
        roles: Array.isArray(roles) && roles.every((role) => typeof role === 'string') ? roles : requested.roles,
        disabled: typeof disabled === 'boolean' ? disabled : requested.disabled,
    }
}

/** Replace one user's row, leaving every other row identically referenced (React sees one change). */
export function withUser(users: AccessUser[], userId: string, patch: Partial<AccessUser>): AccessUser[] {
    return users.map((user) => (user.user_id === userId ? { ...user, ...patch } : user))
}

/** Add a freshly created row to the listing, newest first so the operator sees what they just did. */
export function withNewUser(users: AccessUser[], created: AccessUser): AccessUser[] {
    return [created, ...users.filter((user) => user.user_id !== created.user_id)]
}

/** The users a bulk action may actually touch — never the unmanaged ones, whose write would 404. */
export function bulkTargets(users: AccessUser[], selected: ReadonlySet<string>): AccessUser[] {
    return users.filter((user) => selected.has(user.user_id) && isEditable(user))
}
