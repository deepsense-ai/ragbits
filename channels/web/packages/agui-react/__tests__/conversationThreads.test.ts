import { describe, expect, it } from 'vitest'
import type { ConversationSummary } from '@ragbits/agui'
import { nestedCount, parentIds, threadHolds, threadRows } from '../src/components/conversationThreads'

function row(id: string, parent: string | null = null): ConversationSummary {
    return {
        conversationId: id,
        title: id,
        sdk: 'stub',
        status: 'active',
        createdAt: null,
        updatedAt: null,
        owned: true,
        sharedBy: null,
        permission: 'write',
        unseen: false,
        sharedWith: 0,
        orgLink: false,
        parentConversationId: parent,
    }
}

const shape = (rows: ConversationSummary[]) => {
    const walk = (thread: ReturnType<typeof threadRows>[number]): unknown =>
        thread.children.length ? { [thread.row.conversationId]: thread.children.map(walk) } : thread.row.conversationId
    return threadRows(rows).map(walk)
}

describe('threadRows (ADR 0261)', () => {
    it('nests a deep dive under the breakdown home it was started from, keeping the list order', () => {
        const rows = [row('dive-b', 'home'), row('other'), row('home'), row('dive-a', 'home')]
        expect(shape(rows)).toEqual(['other', { home: ['dive-b', 'dive-a'] }])
        const [, home] = threadRows(rows)
        expect(nestedCount(home)).toBe(2)
        expect(threadHolds(home, 'dive-a')).toBe(true)
        expect(parentIds(rows)).toEqual(['home'])
    })

    it('lists a child top-level when its parent is not in the list', () => {
        expect(shape([row('dive', 'gone'), row('home')])).toEqual(['dive', 'home'])
    })

    it('cuts a loop rather than hiding its rows', () => {
        expect(shape([row('a', 'b'), row('b', 'a')])).toEqual(['a', 'b'])
    })

    it('nests several levels deep', () => {
        expect(shape([row('c', 'b'), row('b', 'a'), row('a')])).toEqual([{ a: [{ b: ['c'] }] }])
    })
})
