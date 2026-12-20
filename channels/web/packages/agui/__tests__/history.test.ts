import { afterEach, describe, expect, it, vi } from 'vitest'
import { ApiError } from '../src/transport'
import { HistoryApiError, HistoryClient, replayEntries, type ReplayTurn } from '../src/history'

function mockFetch(status: number, body?: unknown) {
    const fn = vi.fn(async () => new Response(body === undefined ? null : JSON.stringify(body), { status }))
    vi.stubGlobal('fetch', fn)
    return fn
}

afterEach(() => vi.unstubAllGlobals())

describe('HistoryClient.delete', () => {
    it('sends DELETE with credentials and the configured headers', async () => {
        const fetchMock = mockFetch(204)
        const client = new HistoryClient({
            baseUrl: 'http://x/',
            headers: { Authorization: 'Bearer t' },
        })
        await client.delete('conv/1')
        expect(fetchMock).toHaveBeenCalledWith(
            'http://x/api/conversations?conversation_id=conv%2F1',
            {
                method: 'DELETE',
                credentials: 'include',
                headers: { Authorization: 'Bearer t' },
            }
        )
    })

    it('treats 404 as already gone — a repeated delete is not an error', async () => {
        mockFetch(404)
        await expect(
            new HistoryClient({ baseUrl: 'http://x' }).delete('c1')
        ).resolves.toBeUndefined()
    })

    it('surfaces server failures', async () => {
        mockFetch(500)
        await expect(
            new HistoryClient({ baseUrl: 'http://x' }).delete('c1')
        ).rejects.toThrow('HTTP 500')
    })
})

describe('HistoryClient.delete with dependents', () => {
    const listing = { dependents: [{ conversation_id: 'e1', kind: 'demo', title: 'An excerpt' }], fingerprint: 'f1' }

    it('sends the opt-in with the listing fingerprint and never a dependent id', async () => {
        const fetchMock = mockFetch(204)
        await new HistoryClient({ baseUrl: 'http://x' }).delete('c1', { withDependents: listing })
        expect(fetchMock).toHaveBeenCalledWith(
            'http://x/api/conversations?conversation_id=c1&dependents=true&fingerprint=f1',
            expect.anything()
        )
    })

    it('sends no flag when the option is absent', async () => {
        const fetchMock = mockFetch(204)
        await new HistoryClient({ baseUrl: 'http://x' }).delete('c1', {})
        expect(fetchMock).toHaveBeenCalledWith('http://x/api/conversations?conversation_id=c1', expect.anything())
    })

    it('surfaces a refused erase', async () => {
        mockFetch(409)
        await expect(
            new HistoryClient({ baseUrl: 'http://x' }).delete('c1', { withDependents: listing })
        ).rejects.toThrow('HTTP 409')
    })

    it('carries the server reason and status of a refused erase', async () => {
        mockFetch(409, { detail: 'a dependent conversation belongs to someone else; nothing was erased' })
        const refused = new HistoryClient({ baseUrl: 'http://x' }).delete('c1', { withDependents: listing })
        await expect(refused).rejects.toBeInstanceOf(HistoryApiError)
        await expect(refused).rejects.toMatchObject({
            status: 409,
            message: 'a dependent conversation belongs to someone else; nothing was erased',
        })
    })

    it('throws on 404: a source already gone took no dependents along', async () => {
        mockFetch(404, { detail: 'unknown conversation' })
        await expect(
            new HistoryClient({ baseUrl: 'http://x' }).delete('c1', { withDependents: listing })
        ).rejects.toMatchObject({ status: 404 })
    })
})

describe('HistoryClient.dependentsListing', () => {
    it('returns the dependents with the fingerprint that names them', async () => {
        const dependents = [{ conversation_id: 'e1', kind: 'demo', title: 'An excerpt' }]
        const fetchMock = mockFetch(200, { dependents, fingerprint: 'f1' })
        const listing = await new HistoryClient({ baseUrl: 'http://x' }).dependentsListing('conv/1')
        expect(listing).toEqual({ dependents, fingerprint: 'f1' })
        expect(fetchMock).toHaveBeenCalledWith('http://x/api/conversations/dependents?conversation_id=conv%2F1', expect.anything())
    })

    it('throws a HistoryApiError for a conversation the caller does not own', async () => {
        mockFetch(404, { detail: 'unknown conversation' })
        await expect(new HistoryClient({ baseUrl: 'http://x' }).dependentsListing('c1')).rejects.toMatchObject({
            status: 404,
        })
    })

    it('throws a HistoryApiError for a set the erase would refuse', async () => {
        mockFetch(409, { detail: 'a dependent conversation belongs to someone else' })
        await expect(new HistoryClient({ baseUrl: 'http://x' }).dependentsListing('c1')).rejects.toMatchObject({
            status: 409,
        })
    })
})

describe('HistoryClient.rename', () => {
    it('sends PATCH with credentials, headers, and a JSON title body', async () => {
        const fetchMock = mockFetch(200, { conversation_id: 'conv/1', title: 'New name' })
        const client = new HistoryClient({
            baseUrl: 'http://x/',
            headers: { Authorization: 'Bearer t' },
        })
        await client.rename('conv/1', 'New name')
        expect(fetchMock).toHaveBeenCalledWith(
            'http://x/api/conversations',
            {
                method: 'PATCH',
                credentials: 'include',
                headers: { Authorization: 'Bearer t', 'content-type': 'application/json' },
                body: JSON.stringify({ conversation_id: 'conv/1', title: 'New name' }),
            }
        )
    })

    it('resolves with the server-echoed title', async () => {
        mockFetch(200, { conversation_id: 'c1', title: 'Trimmed name' })
        await expect(
            new HistoryClient({ baseUrl: 'http://x' }).rename('c1', '  Trimmed name  ')
        ).resolves.toEqual({ title: 'Trimmed name' })
    })

    it('throws a HistoryApiError carrying the status on 404 — unlike delete, there is no already-gone equivalence for rename', async () => {
        mockFetch(404)
        const client = new HistoryClient({ baseUrl: 'http://x' })
        await expect(client.rename('c1', 'name')).rejects.toBeInstanceOf(HistoryApiError)
        await expect(client.rename('c1', 'name')).rejects.toMatchObject({ status: 404 })
    })

    it('surfaces the server-provided detail message instead of a bare status code', async () => {
        mockFetch(400, { detail: 'title must be at most 80 characters' })
        await expect(
            new HistoryClient({ baseUrl: 'http://x' }).rename('c1', 'x'.repeat(81))
        ).rejects.toThrow('title must be at most 80 characters')
    })

    it('falls back to a generic message when the server sends no detail', async () => {
        mockFetch(500)
        await expect(
            new HistoryClient({ baseUrl: 'http://x' }).rename('c1', 'name')
        ).rejects.toThrow('HTTP 500')
    })

    it('falls back to a generic message when the error body is not valid JSON', async () => {
        const fn = vi.fn(async () => new Response('not JSON', { status: 500 }))
        vi.stubGlobal('fetch', fn)
        await expect(
            new HistoryClient({ baseUrl: 'http://x' }).rename('c1', 'name')
        ).rejects.toThrow('HTTP 500')
    })
})

describe('HistoryClient.reportBug', () => {
    const bodyOf = (fetchMock: ReturnType<typeof mockFetch>) =>
        JSON.parse(String((fetchMock.mock.calls[0] as unknown as [string, RequestInit])[1].body))

    it('sends the selected message ids beside the consent', async () => {
        const fetchMock = mockFetch(201, { id: 4 })
        await new HistoryClient({ baseUrl: 'http://x' }).reportBug({
            kind: 'bug',
            description: 'wrong',
            conversationId: 'c1',
            includeConversation: true,
            messageIds: ['u1', 'a1'],
        })
        expect(bodyOf(fetchMock)).toMatchObject({
            conversation_id: 'c1',
            include_conversation: true,
            message_ids: ['u1', 'a1'],
        })
    })

    it('hands back the conversation a delivery shared', async () => {
        mockFetch(201, { id: 4, status: 'new', external_ref: null, shared_conversation_id: 'c-copy' })
        const filed = await new HistoryClient({ baseUrl: 'http://x' }).reportBug({ kind: 'bug', description: 'wrong' })
        expect(filed.shared_conversation_id).toBe('c-copy')
    })

    it('fails with the status, the server\'s reason and how long to wait', async () => {
        vi.stubGlobal(
            'fetch',
            vi.fn(
                async () =>
                    new Response(JSON.stringify({ detail: 'too many bug reports' }), {
                        status: 429,
                        headers: { 'Retry-After': '3600' },
                    })
            )
        )
        const failure = await new HistoryClient({ baseUrl: 'http://x' })
            .reportBug({ kind: 'bug', description: 'wrong' })
            .catch((error: unknown) => error)
        expect(failure).toBeInstanceOf(HistoryApiError)
        expect(failure).toMatchObject({ status: 429, message: 'too many bug reports', retryAfterSeconds: 3600 })
    })

    it('leaves message_ids out when nothing is selected, so an older server still takes the report', async () => {
        const fetchMock = mockFetch(201, { id: 4 })
        const client = new HistoryClient({ baseUrl: 'http://x' })
        await client.reportBug({ kind: 'bug', description: 'wrong', conversationId: 'c1', includeConversation: true })
        await client.reportBug({ kind: 'bug', description: 'wrong', messageIds: [] })
        for (const call of fetchMock.mock.calls) {
            expect(JSON.parse(String((call as unknown as [string, RequestInit])[1].body))).not.toHaveProperty('message_ids')
        }
    })
})

describe('HistoryClient.previewReportExcerpt', () => {
    it('posts the selection and hands back turns the replay fold can render', async () => {
        const turns = [
            {
                turn_index: 0,
                user: { message_id: 'u1', content: 'hi' },
                events: [{ type: 'TEXT_MESSAGE_CONTENT', messageId: 'a1', delta: 'hello' }],
            },
        ] as ReplayTurn[]
        const fetchMock = mockFetch(200, { turns })
        const preview = await new HistoryClient({ baseUrl: 'http://x' }).previewReportExcerpt('c1', ['u1'])
        const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit]
        expect(url).toBe('http://x/api/bug-reports/excerpt-preview')
        expect(JSON.parse(String(init.body))).toEqual({ conversation_id: 'c1', message_ids: ['u1'] })
        expect(preview.turns).toEqual(turns)
        expect(preview.entries).toEqual(replayEntries(turns))
        expect(preview.entries.length).toBeGreaterThan(0)
    })

    it('throws on a refusal instead of previewing nothing', async () => {
        mockFetch(404, { detail: 'unknown conversation' })
        await expect(new HistoryClient({ baseUrl: 'http://x' }).previewReportExcerpt('c1', ['u1'])).rejects.toThrow()
    })
})

describe('HistoryClient.rate', () => {
    it('sends the rating without category or comment when no detail is given, so an in-flight note survives', async () => {
        const fetchMock = mockFetch(200)
        await new HistoryClient({ baseUrl: 'http://x' }).rate('c1', 'm1', 'up')
        const body = JSON.parse((fetchMock.mock.calls[0] as unknown as [string, RequestInit])[1].body as string)
        expect(body).toEqual({ conversation_id: 'c1', message_id: 'm1', rating: 'up' })
    })

    it('does not retry a 404 — the persist race it used to paper over is gone (the row is written at turn start)', async () => {
        // The server writes the conversation row at turn start now, so a 404 can no longer mean
        // "the turn has not been persisted yet". It means the conversation is not the caller's,
        // and a second identical request would only fail again 700ms later.
        const fetchMock = mockFetch(404)
        await expect(
            new HistoryClient({ baseUrl: 'http://x' }).rate('c1', 'm1', 'up')
        ).rejects.toThrow('POST /api/feedback failed: HTTP 404')
        expect(fetchMock).toHaveBeenCalledTimes(1)
    })
})

describe('HistoryClient sharing', () => {
    it('keeps opaque conversation, grantee, email, and token ids out of path segments', async () => {
        const fetchMock = mockFetch(200, {})
        const client = new HistoryClient({ baseUrl: 'http://x' })

        await client.load('tenant/acme/c1')
        await client.listShares('tenant/acme/c1')
        await client.invite('tenant/acme/c1', 'team/one@example.com', 'write')
        await client.setSharePermission('tenant/acme/c1', 'oidc/acme/bob', 'write')
        await client.revokeShare('tenant/acme/c1', 'oidc/acme/bob')
        await client.cancelPendingShare('tenant/acme/c1', 'team/one@example.com')
        await client.createShareLink('tenant/acme/c1', 'write')
        await client.revokeShareLink('tenant/acme/c1', 'token/one')

        const calls = fetchMock.mock.calls as unknown as [string, RequestInit][]
        expect(calls.map(([url]) => url)).toEqual([
            'http://x/api/conversations/replay?conversation_id=tenant%2Facme%2Fc1',
            'http://x/api/conversations/shares?conversation_id=tenant%2Facme%2Fc1',
            'http://x/api/conversations/invites',
            'http://x/api/conversations/shares',
            'http://x/api/conversations/shares?conversation_id=tenant%2Facme%2Fc1&grantee_user_id=oidc%2Facme%2Fbob',
            'http://x/api/conversations/pending-shares?conversation_id=tenant%2Facme%2Fc1&email=team%2Fone%40example.com',
            'http://x/api/conversations/share-links',
            'http://x/api/conversations/share-links?conversation_id=tenant%2Facme%2Fc1&token=token%2Fone',
        ])
        expect(JSON.parse(calls[2][1].body as string)).toEqual({
            conversation_id: 'tenant/acme/c1',
            email: 'team/one@example.com',
            permission: 'write',
        })
        expect(JSON.parse(calls[3][1].body as string)).toEqual({
            conversation_id: 'tenant/acme/c1',
            grantee_user_id: 'oidc/acme/bob',
            permission: 'write',
        })
        expect(JSON.parse(calls[6][1].body as string)).toEqual({
            conversation_id: 'tenant/acme/c1',
            permission: 'write',
        })
    })

    it('list marks owned vs shared conversations and defaults owned when the server omits the flag', async () => {
        mockFetch(200, {
            conversations: [
                { conversation_id: 'mine', owned: true, shared_by: null },
                { conversation_id: 'theirs', owned: false, shared_by: 'alice' },
                { conversation_id: 'legacy' }, // an older server without sharing
            ],
        })
        const rows = await new HistoryClient({ baseUrl: 'http://x' }).list()
        expect(rows.map((r) => [r.conversationId, r.owned, r.sharedBy])).toEqual([
            ['mine', true, null],
            ['theirs', false, 'alice'],
            ['legacy', true, null],
        ])
    })

    it('list carries permission and the unseen badge, defaulting each safely', async () => {
        mockFetch(200, {
            conversations: [
                { conversation_id: 'mine', owned: true },
                { conversation_id: 'reply', owned: false, permission: 'write', unseen: true },
                { conversation_id: 'view', owned: false, permission: 'read', unseen: false },
                // A server predating permissions: a shared row must not be assumed writable.
                { conversation_id: 'legacy-shared', owned: false },
            ],
        })
        const rows = await new HistoryClient({ baseUrl: 'http://x' }).list()
        expect(rows.map((r) => [r.conversationId, r.permission, r.unseen])).toEqual([
            ['mine', 'write', false],
            ['reply', 'write', true],
            ['view', 'read', false],
            ['legacy-shared', 'read', false],
        ])
    })

    it('load reports ownership and permission separately, so a write grantee can reply', async () => {
        mockFetch(200, { turns: [], feedback: {}, owned: false, permission: 'write' })
        const replay = await new HistoryClient({ baseUrl: 'http://x' }).load('c1')
        expect(replay.owned).toBe(false)
        expect(replay.permission).toBe('write')
    })

    it('load carries the conversation rating, 0 included, and reads anything else as unrated', async () => {
        const at = '2026-11-12T10:01:00+00:00'
        mockFetch(200, { turns: [], feedback: {}, owned: true, conversation_rating: { rating: 0, rated_at: at } })
        const rated = await new HistoryClient({ baseUrl: 'http://x' }).load('c1')
        expect(rated.conversationRating).toEqual({ rating: 0, ratedAt: at })

        for (const conversation_rating of [null, undefined, { rating: 2.5 }, { rating: '3' }]) {
            mockFetch(200, { turns: [], feedback: {}, owned: true, conversation_rating })
            const replay = await new HistoryClient({ baseUrl: 'http://x' }).load('c1')
            expect(replay.conversationRating).toBeNull()
        }
    })

    it('load degrades an unrecognised permission to read rather than to write', async () => {
        mockFetch(200, { turns: [], feedback: {}, owned: false, permission: 'admin' })
        const replay = await new HistoryClient({ baseUrl: 'http://x' }).load('c1')
        expect(replay.permission).toBe('read')
    })

    it('load carries the author of a turn written by someone other than the owner', async () => {
        mockFetch(200, {
            turns: [
                {
                    user: { message_id: 'u1', content: 'from bob', author_name: 'Bob Chen' },
                    events: [],
                },
                { user: { message_id: 'u2', content: 'from the owner' }, events: [] },
            ],
            feedback: {},
            owned: false,
            permission: 'write',
        })
        const replay = await new HistoryClient({ baseUrl: 'http://x' }).load('c1')
        expect(replay.entries).toEqual([
            { type: 'USER_MESSAGE', id: 'u1', content: 'from bob', authorName: 'Bob Chen' },
            { type: 'USER_MESSAGE', id: 'u2', content: 'from the owner' },
        ])
    })

    it('load marks a turn with no stored message id, whose id the client has to make up', async () => {
        mockFetch(200, {
            turns: [
                { user: { message_id: 'u1', content: 'stored' }, events: [] },
                { user: { content: 'recorded before message ids' }, events: [] },
            ],
            feedback: {},
            owned: true,
            permission: 'admin',
        })
        const replay = await new HistoryClient({ baseUrl: 'http://x' }).load('c1')
        const [stored, legacy] = replay.entries as Array<{ id: string; stored?: boolean }>
        expect(stored).not.toHaveProperty('stored')
        expect(legacy.stored).toBe(false)
        expect(legacy.id).not.toBe('u1')
    })

    it('invite returns a granted result for a known user', async () => {
        mockFetch(200, { status: 'granted', grantee_user_id: 'bob', permission: 'write' })
        await expect(
            new HistoryClient({ baseUrl: 'http://x' }).invite('c1', 'bob@acme.com', 'write')
        ).resolves.toEqual({ status: 'granted', granteeUserId: 'bob', permission: 'write' })
    })

    it('invite parks a pending share for an invitee with no account, handing back no token', async () => {
        mockFetch(200, { status: 'pending', email: 'new@acme.com', permission: 'read' })
        const result = await new HistoryClient({ baseUrl: 'http://x' }).invite(
            'c1',
            'new@acme.com'
        )
        expect(result).toEqual({
            status: 'pending',
            email: 'new@acme.com',
            permission: 'read',
            outsideOrg: false,
        })
        expect(result).not.toHaveProperty('token')
    })

    it('invite carries the warning that an address cannot join this org', async () => {
        mockFetch(200, {
            status: 'pending',
            email: 'out@elsewhere.com',
            permission: 'read',
            outside_org: true,
        })
        const result = await new HistoryClient({ baseUrl: 'http://x' }).invite('c1', 'out@elsewhere.com')
        expect(result).toMatchObject({ status: 'pending', outsideOrg: true })
    })

    it('invite surfaces the server reason for a cross-tenant address', async () => {
        mockFetch(400, { detail: 'that user belongs to another organization' })
        await expect(
            new HistoryClient({ baseUrl: 'http://x' }).invite('c1', 'out@other.com')
        ).rejects.toThrow('another organization')
    })

    it('resolveShareLink resolves with the conversation to open', async () => {
        mockFetch(200, { conversation_id: 'c1' })
        await expect(
            new HistoryClient({ baseUrl: 'http://x' }).resolveShareLink('tok-1')
        ).resolves.toEqual({ conversationId: 'c1' })
    })

    it('resolveShareLink surfaces a revoked link as a HistoryApiError carrying the status', async () => {
        mockFetch(404, { detail: 'this link is no longer valid' })
        const client = new HistoryClient({ baseUrl: 'http://x' })
        // The status matters, not just the message: the widget keeps the token across a 401 (sign in
        // first) and strips it on a 404, so a bare Error would collapse the two.
        await expect(client.resolveShareLink('tok-1')).rejects.toBeInstanceOf(HistoryApiError)
        await expect(client.resolveShareLink('tok-1')).rejects.toThrow('no longer valid')
    })

    it('createShareLink sends the permission and returns the token unchanged', async () => {
        mockFetch(200, { token: 'tok-3', permission: 'write' })
        await expect(
            new HistoryClient({ baseUrl: 'http://x' }).createShareLink('c1', 'write')
        ).resolves.toEqual({ token: 'tok-3', permission: 'write' })
    })

    it('listShares maps the owner, grantees, pending invites, and the org link', async () => {
        mockFetch(200, {
            owner: { user_id: 'alice', name: 'Alice', email: 'alice@acme.com' },
            shares: [
                {
                    grantee_user_id: 'bob',
                    name: 'Bob',
                    email: 'bob@acme.com',
                    permission: 'write',
                    opened_at: '2026-10-27T09:00:00+00:00',
                },
            ],
            pending: [{ email: 'new@acme.com', permission: 'read' }],
            link: { token: 'tok-3', permission: 'read' },
        })
        const shares = await new HistoryClient({ baseUrl: 'http://x' }).listShares('c1')
        expect(shares).toEqual({
            shares: [
                {
                    granteeUserId: 'bob',
                    name: 'Bob',
                    email: 'bob@acme.com',
                    permission: 'write',
                    openedAt: '2026-10-27T09:00:00+00:00',
                },
            ],
            pending: [{ email: 'new@acme.com', permission: 'read' }],
            link: { token: 'tok-3', permission: 'read' },
            owner: { userId: 'alice', name: 'Alice', email: 'alice@acme.com' },
        })
    })

    it('listShares reports no link when none is live', async () => {
        mockFetch(200, { shares: [], pending: [], link: null })
        const shares = await new HistoryClient({ baseUrl: 'http://x' }).listShares('c1')
        expect(shares.link).toBeNull()
    })
})

it('keeps replay requests under the app prefix and refuses a cancelled load', async () => {
    const fetchMock = mockFetch(200, { turns: [] })
    const client = new HistoryClient({ baseUrl: 'https://example.test/app/', headers: { Authorization: 'Bearer test' } })
    await client.load('conv/one')
    expect(fetchMock).toHaveBeenCalledWith(
        'https://example.test/app/api/conversations/replay?conversation_id=conv%2Fone',
        expect.objectContaining({ credentials: 'include', headers: { Authorization: 'Bearer test' } }),
    )
    fetchMock.mockClear()
    const controller = new AbortController()
    controller.abort()
    await expect(client.load('conv/two', controller.signal)).rejects.toMatchObject({ name: 'AbortError' })
    expect(fetchMock).not.toHaveBeenCalled()
})

describe('HistoryClient.listWithSections', () => {
    const section = {
        id: 'reports',
        title: 'Reports',
        conversations: [{ conversation_id: 'r1', title: 'Excerpt', owned: true }],
        delete_hint: 'Reviewers lose access.',
    }

    it('parses sections beside the flat list, and list() stays the flat rows only', async () => {
        mockFetch(200, { conversations: [{ conversation_id: 'c1' }], sections: [section] })
        const listing = await new HistoryClient({ baseUrl: 'http://x' }).listWithSections()
        expect(listing.conversations.map((r) => r.conversationId)).toEqual(['c1'])
        expect(listing.sections).toMatchObject([
            {
                id: 'reports',
                title: 'Reports',
                actions: ['delete'],
                deleteHint: 'Reviewers lose access.',
                placement: 'after_owned',
            },
        ])
        expect(listing.sections[0].conversations.map((r) => r.conversationId)).toEqual(['r1'])

        mockFetch(200, { conversations: [{ conversation_id: 'c1' }], sections: [section] })
        const rows = await new HistoryClient({ baseUrl: 'http://x' }).list()
        expect(rows.map((r) => r.conversationId)).toEqual(['c1'])
    })

    it('keeps the known actions and ignores the unknown ones', async () => {
        mockFetch(200, { conversations: [], sections: [{ ...section, actions: ['rename', 'explode', 'delete'] }] })
        const { sections } = await new HistoryClient({ baseUrl: 'http://x' }).listWithSections()
        expect(sections[0].actions).toEqual(['delete', 'rename'])
    })

    it.each([undefined, null, 'reports', 7, {}, [null, 3, { id: 'no-title' }, { title: 'no-id' }]])(
        'ignores malformed sections without throwing (%j)',
        async (sections) => {
            mockFetch(200, { conversations: [{ conversation_id: 'c1' }], sections })
            const listing = await new HistoryClient({ baseUrl: 'http://x' }).listWithSections()
            expect(listing.conversations).toHaveLength(1)
            expect(listing.sections).toEqual([])
        },
    )

    it('treats a section whose rows are not a list as empty', async () => {
        mockFetch(200, { conversations: [], sections: [{ id: 'a', title: 'A', conversations: 'nope' }] })
        const { sections } = await new HistoryClient({ baseUrl: 'http://x' }).listWithSections()
        expect(sections[0].conversations).toEqual([])
    })

    it('reads collapsible, collapsed and searchable, and falls back to false for anything else', async () => {
        mockFetch(200, {
            conversations: [],
            sections: [
                { ...section, collapsible: true, collapsed: true, searchable: true },
                { ...section, id: 'b', collapsible: 'yes', collapsed: 1, searchable: 'true' },
                { ...section, id: 'c' },
            ],
        })
        const { sections } = await new HistoryClient({ baseUrl: 'http://x' }).listWithSections()
        expect(sections.map((s) => [s.collapsible, s.collapsed, s.searchable])).toEqual([
            [true, true, true],
            [false, false, false],
            [false, false, false],
        ])
    })
})

it('preserves HTTP metadata and the readable body across history methods', async () => {
    const client = new HistoryClient({ baseUrl: '/project' })
    for (const call of [
        () => client.load('id'),
        () => client.rate('id', 'msg', 'up'),
        () => client.revokeShare('id', 'user'),
        () => client.reportBug({ description: 'problem', kind: 'bug' }),
    ]) {
        const response = new Response('{"detail":"retry later"}', { status: 429, headers: { 'Retry-After': '12' } })
        vi.stubGlobal('fetch', async () => response)
        const result = call()
        await expect(result).rejects.toBeInstanceOf(ApiError)
        await expect(result).rejects.toBeInstanceOf(HistoryApiError)
        await expect(result).rejects.toMatchObject({ status: 429, retryAfterSeconds: 12, detail: 'retry later', response })
        expect(await response.json()).toEqual({ detail: 'retry later' })
    }
})

describe('replay integrity', () => {
    it.each([
        { events: [{ type: 'RUN_STARTED', threadId: 'other' }] },
        { events: [{ type: 'RUN_FINISHED', threadId: 'other' }] },
        { events: [{ type: 'USER_MESSAGE', content: 'not sent' }] },
        { events: 'invalid' },
        { user: { content: { text: 'invalid' } } },
    ])('refuses malformed or misrouted history (%j)', async turn => {
        mockFetch(200, { turns: [turn] })
        await expect(new HistoryClient({ baseUrl: '/app' }).load('c1')).rejects.toThrow(/replay/i)
    })

    it('keeps partial legacy turns and unknown plugin events', async () => {
        const events = [{ type: 'RUN_STARTED' }, { type: 'APP_EVENT' }]
        mockFetch(200, { turns: [{ events }] })
        expect((await new HistoryClient({ baseUrl: '/app' }).load('c1')).entries).toEqual(events)
    })
})
