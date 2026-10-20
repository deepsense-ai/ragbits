import { afterEach, describe, expect, it, vi } from 'vitest'
import { HistoryApiError, HistoryClient } from '../src/history'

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

describe('HistoryClient sharing (ADR 0017)', () => {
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

    it('listShares maps grantees, pending invites, and the org link', async () => {
        mockFetch(200, {
            shares: [
                {
                    grantee_user_id: 'bob',
                    name: 'Bob',
                    email: 'bob@acme.com',
                    permission: 'write',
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
                },
            ],
            pending: [{ email: 'new@acme.com', permission: 'read' }],
            link: { token: 'tok-3', permission: 'read' },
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
