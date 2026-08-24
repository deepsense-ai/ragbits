import { describe, expect, it } from 'vitest'
import {
    type AccessListing,
    type AccessUser,
    type UserUsage,
    bulkTargets,
    displayName,
    isEditable,
    listingNotice,
    matches,
    sortUsers,
    totals,
    usageAvailability,
    userState,
    visibleUsers,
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

const listing = (users: AccessUser[], unattributed: UserUsage | null = null): AccessListing => ({
    users,
    directory: { available: true, truncated: false, instance: 'travel' },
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
        expect(summary).toEqual({ users: 3, disabled: 1, unmanaged: 1, turns: 10, spend: 1.75 })
    })

    it('reports unknown spend as unknown rather than zero', () => {
        const summary = totals(listing([user({ usage: usage({ cost_usd: null }) })]))
        expect(summary.spend).toBeNull()
        expect(summary.turns).toBe(10)
    })

    it('reports unknown usage as unknown, not an empty project', () => {
        const summary = totals(listing([user({ usage: null })]))
        expect(summary).toEqual({ users: 1, disabled: 0, unmanaged: 0, turns: null, spend: null })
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
