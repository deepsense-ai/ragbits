import { describe, expect, it } from 'vitest'
import {
    type Account,
    accountState,
    accountTarget,
    automaticCount,
    bulkSelection,
    filterAccounts,
    isManageable,
    kindCounts,
    originBadge,
    outcomeProblems,
    sortAccounts,
} from './accountsState'

const account = (id: string, over: Partial<Account> = {}): Account => ({
    id,
    kind: 'person',
    origin: null,
    origin_source: null,
    display_name: id,
    email: null,
    subject: null,
    user_id: id,
    disabled: false,
    linked_by: null,
    console: null,
    project: { user_id: id, roles: [], disabled: false, in_directory: true },
    ...over,
})

const person = account('ada')
const manual = account('support', { kind: 'service_account', origin: 'manual' })
const automatic = account('slack-bot', { kind: 'service_account', origin: 'automatic', origin_source: 'slack-location-auto-create' })
const unknownOrigin = account('old-bot', { kind: 'service_account', origin: 'unknown' })
const usageOnly = account('ghost', { kind: 'unknown', project: { user_id: 'ghost', roles: [], disabled: false, in_directory: false } })
const ALL = [person, manual, automatic, unknownOrigin, usageOnly]

const shown = (filter: Partial<Parameters<typeof filterAccounts>[1]>) =>
    filterAccounts(ALL, { kind: 'all', showAutomatic: true, query: '', ...filter }).map((row) => row.id)

describe('filtering', () => {
    it('All shows everything, a kind unknown included', () => {
        expect(shown({})).toEqual(['ada', 'support', 'slack-bot', 'old-bot', 'ghost'])
    })

    it('Users shows people and Service accounts shows service accounts, by recorded kind', () => {
        expect(shown({ kind: 'people' })).toEqual(['ada'])
        expect(shown({ kind: 'service' })).toEqual(['support', 'slack-bot', 'old-bot'])
    })

    it('a name that reads like a bot is still a person, and one that reads like a person is not', () => {
        const misleading = [
            account('slack-auto', { kind: 'person', display_name: 'service-account_bot' }),
            account('alice', { kind: 'service_account', origin: 'manual', display_name: 'Alice' }),
        ]
        const people = filterAccounts(misleading, { kind: 'people', showAutomatic: true, query: '' })
        expect(people.map((row) => row.id)).toEqual(['slack-auto'])
    })

    it('hiding automatic accounts hides only what is known to be automatic', () => {
        expect(shown({ kind: 'service', showAutomatic: false })).toEqual(['support', 'old-bot'])
        expect(shown({ showAutomatic: false })).toContain('old-bot')
    })

    it('counts follow the toggle so a tab never promises rows it will not show', () => {
        expect(kindCounts(ALL, false)).toEqual({ all: 4, people: 1, service: 2 })
        expect(automaticCount(ALL)).toBe(1)
    })

    it('searches names, addresses, roles and what created an account', () => {
        expect(shown({ query: 'auto-create' })).toEqual(['slack-bot'])
    })
})

describe('bulk selection', () => {
    it('acts only on what is visible and ticked', () => {
        const visible = filterAccounts(ALL, { kind: 'service', showAutomatic: false, query: '' })
        const { targets, hidden } = bulkSelection(visible, ALL, new Set(['support', 'slack-bot', 'ada']))
        expect(targets.map((row) => row.id)).toEqual(['support'])
        expect(hidden).toBe(2)
    })

    it('never targets a row nothing can be written to', () => {
        const { targets } = bulkSelection(ALL, ALL, new Set(['ghost', 'ada']))
        expect(targets.map((row) => row.id)).toEqual(['ada'])
        expect(isManageable(usageOnly)).toBe(false)
    })

    it('names an account by both keys, so a write reaches both planes', () => {
        const both = account('ada', { subject: 'ada@corp', user_id: 'google_1' })
        expect(accountTarget(both)).toEqual({ subject: 'ada@corp', user_id: 'google_1' })
        expect(accountTarget(account('x', { subject: null, user_id: 'acct_1' }))).toEqual({ user_id: 'acct_1' })
    })
})

describe('provenance', () => {
    it('badges each origin, and unknown says so rather than borrowing an answer', () => {
        expect(originBadge(automatic)?.label).toBe('automatic')
        expect(originBadge(automatic)?.title).toContain('slack-location-auto-create')
        expect(originBadge(manual)?.label).toBe('manual')
        expect(originBadge(unknownOrigin)?.label).toBe('origin unknown')
        expect(originBadge(person)).toBeNull()
    })
})

describe('state', () => {
    it('disabled outranks everything, and expiry is read at the moment asked', () => {
        const row = account('ada', { project: { user_id: 'ada', roles: [], disabled: false, in_directory: true, expires_at: '2026-01-02T00:00:00Z' } })
        expect(accountState(row, new Date('2026-01-01T00:00:00Z'))).toBe('active')
        expect(accountState(row, new Date('2026-01-03T00:00:00Z'))).toBe('expired')
        expect(accountState({ ...row, disabled: true }, new Date('2026-01-03T00:00:00Z'))).toBe('disabled')
    })

    it('an account analytics alone saw is unmanaged, not active', () => {
        expect(accountState(usageOnly)).toBe('unmanaged')
    })
})

describe('sorting', () => {
    const used = (id: string, turns: number) =>
        account(id, { project: { user_id: id, roles: [], disabled: false, in_directory: true, usage: { turns } as never } })

    it('keeps unknown usage last whichever way it runs: it is not zero', () => {
        const rows = [person, used('b', 2), used('c', 9)]
        expect(sortAccounts(rows, 'turns', 'desc').map((row) => row.id)).toEqual(['c', 'b', 'ada'])
        expect(sortAccounts(rows, 'turns', 'asc').map((row) => row.id)).toEqual(['b', 'c', 'ada'])
    })
})

describe('a write across two planes', () => {
    it('names the plane that failed and stays quiet about the one that worked', () => {
        expect(outcomeProblems({
            console: { status: 200, detail: null },
            project: { status: 503, detail: 'the project could not be reached' },
        })).toEqual(['Project: the project could not be reached'])
        expect(outcomeProblems({ console: { status: 200, detail: null }, project: null })).toEqual([])
    })
})
