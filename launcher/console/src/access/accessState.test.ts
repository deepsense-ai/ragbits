import { describe, expect, it } from 'vitest'
import {
    type AccessListing,
    type AccessUser,
    type UserUsage,
    assignableRoles,
    bulkTargets,
    canCreateUsers,
    confirmedAccess,
    emptyDraft,
    displayName,
    isEditable,
    listingNotice,
    matches,
    sortUsers,
    totals,
    usageAvailability,
    userState,
    isLocalProvider,
    validateNewUser,
    visibleUsers,
    withNewUser,
    withUser,
} from './accessState'

const usage = (overrides: Partial<UserUsage> = {}): UserUsage => ({
    conversations_owned: 1,
    conversations_written: 1,
    agents: ['billing'],
    turns: 10,
    failed_turns: 0,
    messages: 4,
    tool_calls: 1,
    input_tokens: 100,
    output_tokens: 20,
    cached_tokens: 0,
    total_tokens: 120,
    priced_calls: 2,
    unpriced_calls: 0,
    cost_usd: 0.5,
    first_activity_at: '2026-08-01T00:00:00+00:00',
    last_activity_at: '2026-08-10T00:00:00+00:00',
    window_turns: 10,
    window_total_tokens: 120,
    buckets: [],
    ...overrides,
})

const user = (overrides: Partial<AccessUser> = {}): AccessUser => ({
    user_id: 'ada',
    email: 'ada@example.com',
    name: 'Ada Lovelace',
    provider: 'google',
    roles: [],
    disabled: false,
    in_directory: true,
    usage: usage(),
    ...overrides,
})

const listing = (
    users: AccessUser[],
    unattributed: UserUsage | null = null,
    directory: Partial<AccessListing['directory']> = {}
): AccessListing => ({
    users,
    directory: {
        available: true,
        truncated: false,
        instance: 'travel',
        roles: ['admin', 'reviewer'],
        providers: ['google'],
        ...directory,
    },
    usage: { available: true, source: 'aggregate', exact: true, window: null, unattributed },
})

describe('displayName', () => {
    it('prefers a real name, then an address, then the opaque id', () => {
        expect(displayName(user())).toBe('Ada Lovelace')
        expect(displayName(user({ name: null }))).toBe('ada@example.com')
        expect(displayName(user({ name: '   ', email: null }))).toBe('ada')
    })
})

describe('userState', () => {
    it('separates a user with no directory row from an active one', () => {
        // Not "active": nothing granted them access, so calling it active implies a decision the
        // project never made.
        expect(userState(user({ in_directory: false }))).toBe('unmanaged')
        expect(userState(user())).toBe('active')
        expect(userState(user({ disabled: true }))).toBe('disabled')
    })

    it('marks only directory rows editable', () => {
        expect(isEditable(user())).toBe(true)
        expect(isEditable(user({ in_directory: false }))).toBe(false)
        // Absent means "the server did not say", which the launcher only does for directory rows.
        expect(isEditable(user({ in_directory: undefined }))).toBe(true)
    })
})

describe('matches', () => {
    it('searches the fields an operator would type', () => {
        const ada = user({ roles: ['reviewer'] })
        expect(matches(ada, 'lovelace')).toBe(true)
        expect(matches(ada, 'ADA@EXAMPLE')).toBe(true)
        expect(matches(ada, 'reviewer')).toBe(true)
        expect(matches(ada, 'google')).toBe(true)
        expect(matches(ada, 'grace')).toBe(false)
    })

    it('is not confused by a blank query or absent fields', () => {
        expect(matches(user(), '   ')).toBe(true)
        expect(matches(user({ name: null, email: null, provider: null }), 'ada')).toBe(true)
    })
})

describe('sortUsers', () => {
    const busy = user({ user_id: 'busy', name: 'Busy', usage: usage({ turns: 90, cost_usd: 9 }) })
    const quiet = user({ user_id: 'quiet', name: 'Quiet', usage: usage({ turns: 3, cost_usd: 0.1 }) })
    const unknown = user({ user_id: 'unknown', name: 'Unknown', usage: null })

    it('pins unknown measures last in both directions', () => {
        // `cost_usd: null` means "this project cannot state what they spent". Sorted naively, that
        // lands at the top of a descending sort and reads as the biggest spender.
        expect(sortUsers([unknown, busy, quiet], 'spend', 'desc').map((row) => row.user_id)).toEqual([
            'busy',
            'quiet',
            'unknown',
        ])
        expect(sortUsers([unknown, busy, quiet], 'spend', 'asc').map((row) => row.user_id)).toEqual([
            'quiet',
            'busy',
            'unknown',
        ])
    })

    it('orders by turns, name and recency', () => {
        expect(sortUsers([quiet, busy], 'turns', 'desc')[0].user_id).toBe('busy')
        expect(sortUsers([quiet, busy], 'user', 'asc')[0].user_id).toBe('busy')
        const stale = user({ user_id: 'stale', usage: usage({ last_activity_at: '2026-01-01T00:00:00+00:00' }) })
        expect(sortUsers([stale, busy], 'last', 'desc')[0].user_id).toBe('busy')
    })

    it('puts disabled users first when sorting by access state', () => {
        const off = user({ user_id: 'off', disabled: true })
        const unmanaged = user({ user_id: 'guest', in_directory: false })
        expect(sortUsers([unmanaged, busy, off], 'state', 'asc').map((row) => row.user_id)).toEqual([
            'off',
            'busy',
            'guest',
        ])
    })

    it('is stable, so equal rows keep the order the server sent', () => {
        const first = user({ user_id: 'a', usage: usage({ turns: 5 }) })
        const second = user({ user_id: 'b', usage: usage({ turns: 5 }) })
        expect(sortUsers([first, second], 'turns', 'desc').map((row) => row.user_id)).toEqual(['a', 'b'])
        expect(sortUsers([second, first], 'turns', 'desc').map((row) => row.user_id)).toEqual(['b', 'a'])
    })

    it('does not mutate the array it was given', () => {
        const rows = [quiet, busy]
        sortUsers(rows, 'turns', 'desc')
        expect(rows.map((row) => row.user_id)).toEqual(['quiet', 'busy'])
    })
})

describe('visibleUsers', () => {
    it('filters then sorts', () => {
        const rows = [
            user({ user_id: 'a', name: 'Ada', email: 'a@example.com', usage: usage({ turns: 1 }) }),
            user({ user_id: 'b', name: 'Ada Two', email: 'b@example.com', usage: usage({ turns: 7 }) }),
            user({ user_id: 'c', name: 'Grace', email: 'c@example.com', usage: usage({ turns: 99 }) }),
        ]
        expect(visibleUsers(rows, 'ada', 'turns', 'desc').map((row) => row.user_id)).toEqual(['b', 'a'])
    })
})

describe('totals', () => {
    it('counts the states and folds in the unattributed bucket', () => {
        // Excluding unattributed would make this page's spend quietly disagree with the project's.
        const summary = totals(
            listing(
                [
                    user({ user_id: 'a', usage: usage({ turns: 4, cost_usd: 1 }) }),
                    user({ user_id: 'b', disabled: true, usage: usage({ turns: 1, cost_usd: 0.5 }) }),
                    user({ user_id: 'c', in_directory: false, usage: usage({ turns: 2, cost_usd: null }) }),
                ],
                usage({ turns: 3, cost_usd: 0.25 })
            )
        )
        expect(summary).toEqual({ users: 3, disabled: 1, pending: 0, unmanaged: 1, turns: 10, spend: 1.75 })
    })

    it('reports unknown spend as unknown rather than zero', () => {
        const summary = totals(listing([user({ usage: usage({ cost_usd: null }) })]))
        expect(summary.spend).toBeNull()
        expect(summary.turns).toBe(10)
    })

    it('reports unknown usage as unknown, not an empty project', () => {
        const summary = totals(listing([user({ usage: null })]))
        expect(summary).toEqual({ users: 1, disabled: 0, pending: 0, unmanaged: 0, turns: null, spend: null })
    })
})

describe('withUser', () => {
    it('replaces only the target row and leaves the others identical', () => {
        const rows = [user({ user_id: 'a' }), user({ user_id: 'b' })]
        const next = withUser(rows, 'b', { disabled: true })
        expect(next[1].disabled).toBe(true)
        expect(next[0]).toBe(rows[0])
        expect(rows[1].disabled).toBe(false)
    })
})

describe('bulkTargets', () => {
    it('never includes a user with no directory row', () => {
        const rows = [user({ user_id: 'a' }), user({ user_id: 'guest', in_directory: false })]
        const selected = new Set(['a', 'guest'])
        expect(bulkTargets(rows, selected).map((row) => row.user_id)).toEqual(['a'])
    })
})

describe('usageAvailability', () => {
    it('separates "no usage to be had" from "nobody has used it"', () => {
        const base = listing([])
        expect(usageAvailability(base)).toBe('ok')
        // No aggregate, or a project it has never heard from. Every row's usage is unknown — which
        // the tab must not render as zero.
        expect(usageAvailability({ ...base, usage: { ...base.usage, available: false } })).toBe('none')
    })
})

describe('listingNotice', () => {
    it('is silent about a complete listing', () => {
        expect(listingNotice(listing([user()]))).toBe('')
    })

    it('names a missing directory and a capped one', () => {
        const base = listing([user()])
        expect(
            listingNotice({ ...base, directory: { ...base.directory, available: false } })
        ).toMatch(/no user directory/i)
        expect(
            listingNotice({ ...base, directory: { ...base.directory, truncated: true } })
        ).toMatch(/capped/i)
    })

    it('reports every scope problem at once rather than only the first', () => {
        const notice = listingNotice({
            ...listing([user()]),
            directory: { available: false, truncated: true, instance: 'travel' },
        })
        expect(notice).toMatch(/no user directory/i)
        expect(notice).toMatch(/capped/i)
    })
})

describe('userState for a pre-created row', () => {
    it('separates an invited user from one who has actually signed in', () => {
        // The access exists, but nobody has authenticated against it. Reporting that as "active"
        // would tell an operator an invite landed when it has not.
        expect(userState(user({ pending: true }))).toBe('pending')
        expect(userState(user({ pending: false }))).toBe('active')
        expect(userState(user({}))).toBe('active')
    })

    it('still reports disabled ahead of pending — a revoked invite is revoked', () => {
        expect(userState(user({ pending: true, disabled: true }))).toBe('disabled')
    })

    it('counts invited rows in the header tiles', () => {
        const summary = totals(listing([user({ user_id: 'a', pending: true }), user({ user_id: 'b' })]))
        expect(summary.pending).toBe(1)
        expect(summary.users).toBe(2)
    })

    it('is editable like any other directory row', () => {
        expect(isEditable(user({ pending: true }))).toBe(true)
    })
})

describe('assignableRoles', () => {
    it('offers what the project declares', () => {
        expect(assignableRoles(listing([]))).toEqual(['admin', 'reviewer'])
    })

    it('falls back to admin when the project declares nothing', () => {
        // A project on a `ragbits` that predates declared roles sends no vocabulary. Without the
        // fallback, upgrading the console would silently remove the admin checkbox.
        expect(assignableRoles(listing([], null, { roles: [] }))).toEqual(['admin'])
        expect(assignableRoles(listing([], null, { roles: undefined }))).toEqual(['admin'])
    })
})

describe('canCreateUsers', () => {
    it('needs both a directory to write to and a provider to claim the grant', () => {
        expect(canCreateUsers(listing([]))).toBe(true)
        expect(canCreateUsers(listing([], null, { providers: [] }))).toBe(false)
        expect(canCreateUsers(listing([], null, { providers: undefined }))).toBe(false)
        expect(canCreateUsers(listing([], null, { available: false }))).toBe(false)
    })
})

describe('emptyDraft', () => {
    it('preselects the project’s only provider so the common case needs no choice', () => {
        expect(emptyDraft(listing([]))).toEqual({
            provider: 'google',
            roles: [],
            email: '',
            name: '',
            username: '',
            password: '',
            mustChangePassword: true,
        })
    })

    it('leaves the provider blank when there is none to preselect', () => {
        expect(emptyDraft(listing([], null, { providers: [] })).provider).toBe('')
    })

    it('prefers the local provider, so the account is usable now and still reachable by SSO', () => {
        // Not a preference between issuers — there is nothing to prefer, since a grant records no
        // provider and any verifying sign-in claims it. The only real difference is whether a
        // password is set now, and a local account loses nothing: a later issuer sign-in asserting
        // the same verified address resolves onto it (ADR 0069).
        expect(emptyDraft(listing([], null, { providers: ['google', 'password'] })).provider).toBe('password')
        expect(emptyDraft(listing([], null, { providers: ['password', 'google'] })).provider).toBe('password')
    })
})

describe('validateNewUser', () => {
    const draft = (overrides: Partial<ReturnType<typeof emptyDraft>> = {}) => ({
        provider: 'google',
        roles: ['admin'],
        email: 'grace@example.com',
        name: 'Grace Hopper',
        username: '',
        password: '',
        mustChangePassword: true,
        ...overrides,
    })

    it('passes a complete draft', () => {
        expect(validateNewUser(draft(), listing([]))).toEqual({})
    })

    it('requires an address that looks like one', () => {
        expect(validateNewUser(draft({ email: '' }), listing([])).email).toBeDefined()
        expect(validateNewUser(draft({ email: '   ' }), listing([])).email).toBeDefined()
        expect(validateNewUser(draft({ email: 'grace' }), listing([])).email).toBeDefined()
        expect(validateNewUser(draft({ email: 'grace@example' }), listing([])).email).toBeDefined()
    })

    it('catches a duplicate address before it costs a 409', () => {
        // The project refuses this too, but its answer cannot name which row was hit.
        const errors = validateNewUser(draft({ email: 'ADA@Example.com' }), listing([user()]))
        expect(errors.email).toContain('already')
    })

    it('ignores surrounding whitespace when matching an existing address', () => {
        const existing = listing([user({ email: '  ada@example.com  ' })])
        expect(validateNewUser(draft({ email: 'ada@example.com' }), existing).email).toBeDefined()
    })

    it('requires a name', () => {
        expect(validateNewUser(draft({ name: '  ' }), listing([])).name).toBeDefined()
    })

    it('refuses a role the project does not declare', () => {
        const errors = validateNewUser(draft({ roles: ['admin', 'wizard'] }), listing([]))
        expect(errors.roles).toContain('wizard')
    })

    it('accepts no roles at all — access without a role is still access', () => {
        expect(validateNewUser(draft({ roles: [] }), listing([]))).toEqual({})
    })

    it('refuses a provider the project does not serve', () => {
        expect(validateNewUser(draft({ provider: 'password' }), listing([])).provider).toContain('password')
        expect(validateNewUser(draft({ provider: '' }), listing([])).provider).toBeDefined()
    })

    it('reports every bad field at once rather than one at a time', () => {
        const errors = validateNewUser(draft({ email: '', name: '', provider: 'nope' }), listing([]))
        expect(Object.keys(errors).sort()).toEqual(['email', 'name', 'provider'])
    })
})

describe('withNewUser', () => {
    it('puts the new row first, where the operator is looking', () => {
        const created = user({ user_id: 'new', pending: true })
        expect(withNewUser([user({ user_id: 'ada' })], created).map((row) => row.user_id)).toEqual(['new', 'ada'])
    })

    it('replaces rather than duplicates a row the listing already had', () => {
        const created = user({ user_id: 'ada', roles: ['admin'] })
        const merged = withNewUser([user({ user_id: 'ada' }), user({ user_id: 'bob' })], created)
        expect(merged.map((row) => row.user_id)).toEqual(['ada', 'bob'])
        expect(merged[0].roles).toEqual(['admin'])
    })
})

describe('confirmedAccess', () => {
    const requested = { roles: ['admin'], disabled: true }

    it('takes the project’s answer when it is well formed', () => {
        expect(confirmedAccess({ roles: ['reviewer'], disabled: false }, requested)).toEqual({
            roles: ['reviewer'],
            disabled: false,
        })
    })

    it('falls back to what was asked for when a field is missing', () => {
        // The row must never end up holding `undefined` where every reader expects an array — one
        // unexpected body would otherwise take the whole panel down on its next render.
        expect(confirmedAccess({}, requested)).toEqual(requested)
        expect(confirmedAccess(null, requested)).toEqual(requested)
        expect(confirmedAccess(undefined, requested)).toEqual(requested)
    })

    it('rejects a field of the wrong shape rather than storing it', () => {
        expect(confirmedAccess({ roles: 'admin' } as never, requested).roles).toEqual(['admin'])
        expect(confirmedAccess({ roles: [1, 2] } as never, requested).roles).toEqual(['admin'])
        expect(confirmedAccess({ disabled: 'yes' } as never, requested).disabled).toBe(true)
    })
})

describe('validateNewUser for a local password account', () => {
    const local = (overrides: Partial<ReturnType<typeof emptyDraft>> = {}) => ({
        provider: 'password',
        roles: ['admin'],
        email: '',
        name: '',
        username: 'ada.lovelace@example.com',
        password: 'a-long-enough-secret',
        mustChangePassword: true,
        ...overrides,
    })
    const withPassword = (users: AccessUser[] = []) =>
        listing(users, null, { providers: ['google', 'password'] })

    it('passes a complete local draft, needing no address or display name', () => {
        // The OAuth2 half's required fields are not this half's — a local account has no address
        // until somebody collects one.
        expect(validateNewUser(local(), withPassword())).toEqual({})
    })

    it('enforces the username shape the project will enforce anyway', () => {
        expect(validateNewUser(local({ username: '' }), withPassword()).username).toBeDefined()
        expect(validateNewUser(local({ username: 'ab' }), withPassword()).username).toBeDefined()
        expect(validateNewUser(local({ username: 'not-an-address' }), withPassword()).username).toBeDefined()
        // Plus-addressing is legal all the way through the relay (ADR 0069 review, P1-5).
        expect(validateNewUser(local({ username: 'ada+ops@example.com' }), withPassword()).username).toBeUndefined()
    })

    it('catches an address already taken, matching on the id a local account owns', () => {
        const taken = withPassword([user({ user_id: 'ada.lovelace@example.com', email: null })])
        expect(validateNewUser(local({ username: 'ADA.Lovelace@Example.com' }), taken).username).toContain('already')
    })

    it('holds the password floor', () => {
        expect(validateNewUser(local({ password: '' }), withPassword()).password).toBeDefined()
        expect(validateNewUser(local({ password: 'x'.repeat(11) }), withPassword()).password).toBeDefined()
        expect(validateNewUser(local({ password: 'x'.repeat(12) }), withPassword()).password).toBeUndefined()
    })

    it('does not hold the local draft to the OAuth2 half’s rules, or the reverse', () => {
        // Switching provider must not surface errors about fields the chosen half never reads.
        const localErrors = validateNewUser(local({ email: 'nonsense', name: '' }), withPassword())
        expect(localErrors.email).toBeUndefined()
        expect(localErrors.name).toBeUndefined()

        const oauthErrors = validateNewUser(
            local({ provider: 'google', email: 'grace@example.com', name: 'Grace', username: '!!', password: '' }),
            withPassword()
        )
        expect(oauthErrors.username).toBeUndefined()
        expect(oauthErrors.password).toBeUndefined()
    })

    it('still validates roles for both kinds', () => {
        expect(validateNewUser(local({ roles: ['wizard'] }), withPassword()).roles).toContain('wizard')
    })
})

describe('isLocalProvider', () => {
    it('names the one provider whose accounts this project stores itself', () => {
        expect(isLocalProvider('password')).toBe(true)
        expect(isLocalProvider('google')).toBe(false)
        expect(isLocalProvider('')).toBe(false)
    })
})
