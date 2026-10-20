import { describe, expect, it } from 'vitest'
import type { CompactionItem, TextItem, TimelineItem, UserItem } from '../src/reducer'
import { foldLog } from '../src/reducer'
import { groupTurns, turnOfMessage } from '../src/turns'
import { scenarioByKey } from '../src/fixtures'

const user = (id: string): UserItem => ({ kind: 'user', key: `user:${id}`, id, text: id })
const text = (id: string, streaming = false): TextItem => ({
    kind: 'text',
    key: `text:${id}`,
    messageId: id,
    text: id,
    streaming,
})
const compaction: CompactionItem = {
    kind: 'compaction',
    key: 'compaction:1',
    phase: 'done',
    reason: 'manual',
    beforeTokens: null,
    afterTokens: null,
    summary: null,
    prepared: false,
}
const keys = (items: TimelineItem[]) => items.map((item) => item.key)

describe('groupTurns', () => {
    it('is empty for an empty timeline', () => {
        expect(groupTurns([])).toEqual([])
    })

    it('cuts at each user item, the user item leading its turn', () => {
        const turns = groupTurns([user('a'), text('1'), text('2'), user('b'), text('3')])
        expect(turns.map((turn) => turn.id)).toEqual(['a', 'b'])
        expect(turns.map((turn) => keys(turn.items))).toEqual([
            ['user:a', 'text:1', 'text:2'],
            ['user:b', 'text:3'],
        ])
    })

    it('leaves items before the first user item in no turn', () => {
        const turns = groupTurns([text('orphan'), compaction, user('a'), text('1')])
        expect(turns).toHaveLength(1)
        expect(keys(turns[0].items)).toEqual(['user:a', 'text:1'])
    })

    it('keeps a compaction in the turn it falls in instead of starting one', () => {
        const turns = groupTurns([user('a'), text('1'), compaction, user('b')])
        expect(keys(turns[0].items)).toEqual(['user:a', 'text:1', 'compaction:1'])
        expect(turns[1].items).toHaveLength(1)
    })

    it('counts a turn still streaming, and one with no reply yet', () => {
        const turns = groupTurns([user('a'), text('1', true)])
        expect(turns).toHaveLength(1)
        expect(groupTurns([user('a'), text('1'), user('b')]).map((turn) => turn.id)).toEqual(['a', 'b'])
    })

    it('marks a turn whose id the client made up as not stored', () => {
        const made: UserItem = { ...user('made-up'), stored: false }
        expect(groupTurns([user('a'), text('1'), made]).map((turn) => [turn.id, turn.stored])).toEqual([
            ['a', true],
            ['made-up', false],
        ])
    })

    it('does not copy the items', () => {
        const items = [user('a'), text('1')]
        expect(groupTurns(items)[0].items[1]).toBe(items[1])
    })

    it('cuts a folded fixture into one turn per user message', () => {
        const fixture = scenarioByKey('demo')
        if (!fixture) throw new Error('no demo fixture')
        const turns = groupTurns(foldLog(fixture.log).items)
        expect(turns.map((turn) => turn.id)).toEqual(['user-run-demo'])
    })
})

describe('turnOfMessage', () => {
    const idOf = (items: TimelineItem[], messageId: string) => turnOfMessage(items, messageId)?.id ?? null

    it('names the turn whose items hold the answer', () => {
        const items = [user('a'), text('1'), text('2'), user('b'), text('3')]
        expect(idOf(items, '2')).toBe('a')
        expect(idOf(items, '3')).toBe('b')
    })

    it('is the same turn groupTurns cuts', () => {
        const items = [user('a'), text('1'), compaction, text('2'), user('b'), text('3')]
        const [first, second] = groupTurns(items)
        expect(turnOfMessage(items, '2')).toEqual(first)
        expect(turnOfMessage(items, '3')).toEqual(second)
    })

    it('finds an answer in the first turn', () => {
        expect(idOf([user('a'), text('1')], '1')).toBe('a')
    })

    it('is null for an id no turn holds, a user item id, and an empty timeline', () => {
        const items = [user('a'), text('1')]
        expect(turnOfMessage(items, 'nope')).toBeNull()
        expect(turnOfMessage(items, 'a')).toBeNull()
        expect(turnOfMessage([], '1')).toBeNull()
    })

    it('is null for an answer before the first user item', () => {
        expect(turnOfMessage([text('orphan'), user('a'), text('1')], 'orphan')).toBeNull()
    })

    it('finds a message that is still streaming', () => {
        expect(idOf([user('a'), text('1', true)], '1')).toBe('a')
    })

    it('keeps an answer with its request across a compaction between them', () => {
        expect(idOf([user('a'), compaction, text('1')], '1')).toBe('a')
    })

    it('says when the server does not know the turn, so a host leaves it alone', () => {
        const madeUp: UserItem = { ...user('made-up'), stored: false }
        expect(turnOfMessage([madeUp, text('1')], '1')).toMatchObject({ id: 'made-up', stored: false })
        expect(turnOfMessage([user('a'), text('1')], '1')?.stored).toBe(true)
    })
})
