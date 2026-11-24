import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ANNOTATIONS_MANAGE, ANNOTATIONS_READ, CONVERSATIONS_READ, type Permissions } from '../permissions'
import { AnnotationsPage } from './AnnotationsPage'
import { MAX_DIMENSIONS } from './annotationsState'
import type { AnnotationsDocument, Dimension } from './annotationsState'

const dimension = (overrides: Partial<Dimension> = {}): Dimension => ({
    name: 'mood',
    display_name: '',
    labels: ['happy', 'upset'],
    prompt: 'pick the mood',
    model: null,
    phase: 'after',
    multi_label: false,
    input: 'message',
    version: '1',
    enabled: true,
    ...overrides,
})

const permissions = (...ids: string[]): Permissions => ({
    allow: ids.map((permission) => ({ permission, projects: null })),
    deny: [],
})

let sent: { url: string; method: string; body: unknown }[]
let stored: AnnotationsDocument
/** What the launcher reports as the project's `live` config, or null for a project that is not running. */
let live: unknown
/** What the running instance answers for `/annotations/status`, or a status code to fail with —
 *  a stopped project, or an image whose annotations extension has no such route. */
let running: unknown
let statusStatus = 200
/** What a preview answers, or a status code to refuse with. */
let preview: unknown
let previewStatus = 200
/** The launcher's annotation fact rows, or a status to fail with — reading them needs
 *  `conversations.read`, which a role holding only annotation permissions need not have. */
let annotationFacts: unknown
let factsStatus = 200

/** A fake launcher holding a mutable document, so a write is observable in the next read. */
function serve(options: { conflictOnce?: AnnotationsDocument; detailStatus?: number } = {}) {
    let conflict = options.conflictOnce
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
        const method = init?.method ?? 'GET'
        const body = init?.body ? JSON.parse(String(init.body)) : undefined
        sent.push({ url, method, body })
        if (url.endsWith('/annotations') && method === 'GET') {
            return new Response(JSON.stringify(stored), { status: 200 })
        }
        if (url.endsWith('/annotations') && method === 'PUT') {
            if (conflict) {
                const refusal = { detail: 'someone else saved these dimensions first', current: conflict }
                conflict = undefined
                return new Response(JSON.stringify(refusal), { status: 409 })
            }
            stored = {
                revision: body.revision + 1,
                updated_at: 'now',
                updated_by: 'ada',
                dimensions: body.dimensions.map((d: Omit<Dimension, 'version'>) => ({ ...d, version: '1' })),
            }
            return new Response(JSON.stringify(stored), { status: 200 })
        }
        if (url.includes('/analytics/facts')) {
            return new Response(JSON.stringify(annotationFacts), { status: factsStatus })
        }
        if (url.endsWith('/annotations/status')) {
            return new Response(JSON.stringify(running), { status: statusStatus })
        }
        if (url.endsWith('/annotations/preview')) {
            return new Response(
                previewStatus === 200 ? JSON.stringify(preview) : JSON.stringify({ detail: preview }),
                { status: previewStatus },
            )
        }
        if (options.detailStatus) return new Response('forbidden\n', { status: options.detailStatus })
        return new Response(JSON.stringify({ live }), { status: 200 })
    }))
}

async function open(held = permissions(ANNOTATIONS_READ, ANNOTATIONS_MANAGE)) {
    render(<AnnotationsPage project="shop" held={held} />)
    await waitFor(() => expect(screen.queryByText('Loading…')).toBeNull())
}

beforeEach(() => {
    sent = []
    stored = { revision: 1, updated_at: 'then', updated_by: 'ada', dimensions: [dimension()] }
    live = { features: { annotations: { declared: [{ name: 'topic', phase: 'before', labels: ['a', 'b'] }] } } }
    running = { revision: 1, updated_at: 'then', applied_at: 'now', dimensions: [
        { name: 'mood', state: 'running', detail: '', last_ok: 'now' },
    ] }
    statusStatus = 200
    preview = { labels: ['happy'], duration_ms: 42, detail: '' }
    previewStatus = 200
    annotationFacts = {
        stats: { returned_conversations: 3, truncated: false },
        annotations: [
            { conversation_id: 'c1', dimension: 'mood', label: 'happy', role: 'main', version: '1', at: '2026-09-08T10:00:00Z' },
            { conversation_id: 'c2', dimension: 'mood', label: 'happy', role: 'main', version: '1', at: '2026-09-08T11:00:00Z' },
            { conversation_id: 'c3', dimension: 'mood', label: 'upset', role: 'main', version: '1', at: '2026-09-08T12:00:00Z' },
        ],
    }
    factsStatus = 200
    serve()
})

afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
})

describe('the two lists', () => {
    it('shows what the code declares as read-only, beside what is configured here', async () => {
        await open()

        expect(await screen.findByText(/Declared in this project’s code/)).toBeInTheDocument()
        expect(screen.getByRole('heading', { name: 'topic' })).toBeInTheDocument()
        expect(screen.getByRole('heading', { name: 'mood' })).toBeInTheDocument()
        // Only the configured one is editable: the agent function reads a declared dimension's
        // labels, so the console must not be able to redefine it.
        expect(screen.getAllByRole('button', { name: 'Edit' })).toHaveLength(1)
    })

    /// `live` is null whenever the project is not running, and "none declared" would be a claim the
    /// console cannot make — while the record itself stays editable, since the launcher holds it.
    it('says it cannot list declared dimensions for a stopped project, rather than showing none', async () => {
        live = null
        await open()

        expect(screen.getByText(/not running, so the dimensions declared in its code cannot be listed/))
            .toBeInTheDocument()
        expect(screen.getByRole('heading', { name: 'mood' })).toBeInTheDocument()
    })

    /// A role may hold `annotations.read` without `projects.read`. Then the project detail is a 403,
    /// which is not the same thing as the project being down and must not be reported as such.
    it('tells a role that may not read the project so, rather than calling the project stopped', async () => {
        serve({ detailStatus: 403 })
        await open()

        expect(screen.getByText(/needs project read access/)).toBeInTheDocument()
        expect(screen.queryByText(/not running/)).toBeNull()
        expect(screen.getByRole('heading', { name: 'mood' })).toBeInTheDocument()
    })
})

describe('saving', () => {
    it('sends the whole document with the revision it read', async () => {
        await open()
        fireEvent.click(screen.getByRole('button', { name: 'Add a dimension' }))
        fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'sentiment' } })
        fireEvent.change(screen.getByLabelText('Labels'), { target: { value: 'warm\ncold' } })
        fireEvent.change(screen.getByLabelText('Prompt'), { target: { value: 'how does it read' } })

        fireEvent.click(screen.getByRole('button', { name: 'Create' }))

        await waitFor(() => expect(sent.some((call) => call.method === 'PUT')).toBe(true))
        const put = sent.find((call) => call.method === 'PUT')!
        const body = put.body as { revision: number; dimensions: Dimension[] }
        expect(body.revision).toBe(1)
        expect(body.dimensions.map((d) => d.name)).toEqual(['mood', 'sentiment'])
        expect(body.dimensions[1].labels).toEqual(['warm', 'cold'])
    })

    it('deletes by saving the document without it', async () => {
        await open()
        fireEvent.click(screen.getByRole('button', { name: 'Delete' }))
        // The confirm names the dimension: two buttons called "Delete" would read the same to a
        // screen reader, and only one of them does anything irreversible.
        fireEvent.click(screen.getByRole('button', { name: 'Delete mood' }))

        await waitFor(() => expect(sent.some((call) => call.method === 'PUT')).toBe(true))
        expect((sent.find((call) => call.method === 'PUT')!.body as { dimensions: unknown[] }).dimensions)
            .toEqual([])
    })

    /// The form seeds its draft once. A card-level save while it is open — here, the switch — changes
    /// the dimension underneath it; saving that stale draft afterwards would flip the switch back
    /// without anyone asking. So any save closes the form.
    it('closes an open form when a card-level save changes the document under it', async () => {
        await open()
        fireEvent.click(screen.getByRole('button', { name: 'Edit' }))
        expect(screen.getByRole('heading', { name: 'Edit mood' })).toBeInTheDocument()

        fireEvent.click(screen.getByRole('switch', { name: 'Classify with mood' }))

        await waitFor(() => expect(screen.queryByRole('heading', { name: 'Edit mood' })).toBeNull())
        const put = sent.find((call) => call.method === 'PUT')!
        expect((put.body as { dimensions: Dimension[] }).dimensions[0].enabled).toBe(false)
        expect(sent.filter((call) => call.method === 'PUT')).toHaveLength(1)
    })

    it('warns before a save that starts a new taxonomy version', async () => {
        await open()
        fireEvent.click(screen.getByRole('button', { name: 'Edit' }))

        expect(screen.queryByText(/Saving starts taxonomy version/)).toBeNull()
        fireEvent.change(screen.getByLabelText('Prompt'), { target: { value: 'a different question' } })

        expect(await screen.findByText(/Saving starts taxonomy version 2/)).toBeInTheDocument()
    })

    /// Recovering from a concurrent write means showing what the other operator saved — which is
    /// why the refusal carries a document rather than only a sentence.
    it('reloads from the refusal when someone else saved first', async () => {
        const theirs: AnnotationsDocument = {
            revision: 9,
            updated_at: 'now',
            updated_by: 'grace',
            dimensions: [dimension({ name: 'theirs' })],
        }
        serve({ conflictOnce: theirs })
        await open()
        fireEvent.click(screen.getByRole('button', { name: 'Delete' }))
        fireEvent.click(screen.getByRole('button', { name: 'Delete mood' }))

        expect(await screen.findByText(/Someone else saved/)).toBeInTheDocument()
        expect(screen.getByRole('heading', { name: 'theirs' })).toBeInTheDocument()
    })
})

describe('the cap on one project s taxonomy', () => {
    it('stops offering another dimension at the limit, and says why', async () => {
        // The one bound the draft form cannot name, because it is the document's and not a field's.
        // Without it the 65th dimension was a filled-in form, a save, and a 422 from the launcher.
        stored = {
            revision: 1,
            updated_at: 'then',
            updated_by: 'ada',
            dimensions: Array.from({ length: MAX_DIMENSIONS }, (_, i) => dimension({ name: `d${i}` })),
        }
        serve()

        await open()

        expect(screen.queryByRole('button', { name: 'Add a dimension' })).toBeNull()
        expect(screen.getByText(/limit of 64 dimensions/)).toBeInTheDocument()
    })

    it('still offers one with room to spare', async () => {
        stored = {
            revision: 1,
            updated_at: 'then',
            updated_by: 'ada',
            dimensions: Array.from({ length: MAX_DIMENSIONS - 1 }, (_, i) => dimension({ name: `d${i}` })),
        }
        serve()

        await open()

        expect(screen.getByRole('button', { name: 'Add a dimension' })).toBeInTheDocument()
        expect(screen.queryByText(/limit of 64 dimensions/)).toBeNull()
    })
})

describe('without permission to manage', () => {
    it('shows the dimensions and no way to change them', async () => {
        await open(permissions(ANNOTATIONS_READ))

        expect(screen.getByRole('heading', { name: 'mood' })).toBeInTheDocument()
        expect(screen.queryByRole('button', { name: 'Edit' })).toBeNull()
        expect(screen.queryByRole('button', { name: 'Add a dimension' })).toBeNull()
        expect(screen.queryByRole('switch')).toBeNull()
    })
})

describe('what the running instance is doing', () => {
    it('reports a dimension that classifies nothing, with the reason', async () => {
        // The case the whole status route exists for: saved, enabled, and silently inert because the
        // project has no API key. Before this it read as "on" for as long as the key stayed missing.
        running = { revision: 1, updated_at: 'then', applied_at: 'now', dimensions: [
            { name: 'mood', state: 'failing', detail: 'UserError: Set the OPENAI_API_KEY environment variable', last_ok: null },
        ] }
        await open()

        expect(screen.getByText('not classifying')).toBeInTheDocument()
        expect(screen.getByText(/OPENAI_API_KEY/)).toBeInTheDocument()
        expect(screen.queryByText('on')).toBeNull()
    })

    it('says a dimension has not been used yet rather than calling it healthy', async () => {
        running = { revision: 1, updated_at: 'then', applied_at: 'now', dimensions: [
            { name: 'mood', state: 'idle', detail: '', last_ok: null },
        ] }
        await open()

        expect(screen.getByText('not used yet')).toBeInTheDocument()
        expect(screen.getByText(/No turn has used this yet/)).toBeInTheDocument()
    })

    it('marks the pill unverified when no instance could be asked, and still shows the record', async () => {
        statusStatus = 503
        await open()

        expect(screen.getByText('on · unverified')).toBeInTheDocument()
        expect(screen.getByRole('heading', { name: 'mood' })).toBeInTheDocument()
    })

    /// The relayed body comes from another process — an older image, a route that never existed. It
    /// must cost the reading, never the page, since the record itself is the launcher's and is fine.
    it('survives a status body of the wrong shape', async () => {
        running = { detail: 'no such route' }
        await open()

        expect(screen.getByRole('heading', { name: 'mood' })).toBeInTheDocument()
        expect(screen.getByText('on · unverified')).toBeInTheDocument()
    })

    it('says so when the instance is behind the revision just saved', async () => {
        running = { revision: 1, updated_at: 'then', applied_at: 'now', dimensions: [] }
        stored = { revision: 4, updated_at: 'then', updated_by: 'ada', dimensions: [dimension()] }
        await open()

        expect(screen.getByText(/still running revision 1; you have saved 4/)).toBeInTheDocument()
    })
})

describe('testing a draft before saving it', () => {
    it('classifies the sample and shows the label, without saving anything', async () => {
        await open()
        fireEvent.click(screen.getByRole('button', { name: 'Edit' }))
        fireEvent.change(screen.getByLabelText('Try it on a message'), {
            target: { value: 'my flight was cancelled' },
        })
        fireEvent.click(screen.getByRole('button', { name: 'Test' }))

        // Scoped to the result line: "happy" is also a label chip on the card above it.
        const verdict = await screen.findByText(/Classified as/)
        expect(verdict).toHaveTextContent('Classified as happy in 42 ms.')
        const previewed = sent.filter((call) => call.url.endsWith('/annotations/preview'))
        expect(previewed).toHaveLength(1)
        expect((previewed[0].body as { dimension: { name: string } }).dimension.name).toBe('mood')
        // The point of previewing a draft: it is not a write.
        expect(sent.filter((call) => call.method === 'PUT')).toHaveLength(0)
    })

    it('tests what is typed, not what is stored', async () => {
        await open()
        fireEvent.click(screen.getByRole('button', { name: 'Edit' }))
        fireEvent.change(screen.getByLabelText('Prompt'), { target: { value: 'a rewritten question' } })
        fireEvent.change(screen.getByLabelText('Try it on a message'), { target: { value: 'hello' } })
        fireEvent.click(screen.getByRole('button', { name: 'Test' }))

        await screen.findByText(/Classified as/)
        const [call] = sent.filter((c) => c.url.endsWith('/annotations/preview'))
        expect((call.body as { dimension: { prompt: string } }).dimension.prompt).toBe('a rewritten question')
    })

    it('shows the instance’s own reason when the model cannot be reached', async () => {
        previewStatus = 502
        preview = 'UserError: Set the OPENAI_API_KEY environment variable'
        await open()
        fireEvent.click(screen.getByRole('button', { name: 'Edit' }))
        fireEvent.change(screen.getByLabelText('Try it on a message'), { target: { value: 'hello' } })
        fireEvent.click(screen.getByRole('button', { name: 'Test' }))

        expect(await screen.findByText(/OPENAI_API_KEY/)).toBeInTheDocument()
    })

    it('will not test an empty sample', async () => {
        await open()
        fireEvent.click(screen.getByRole('button', { name: 'Edit' }))

        expect(screen.getByRole('button', { name: 'Test' })).toBeDisabled()
        expect(sent.filter((call) => call.url.endsWith('/annotations/preview'))).toHaveLength(0)
    })
})

describe('what the dimension has been labelling', () => {
    it('shows the counts on the card without opening anything', async () => {
        await open()

        expect(screen.getByText('3 conversations labelled')).toBeInTheDocument()
        expect(screen.getByRole('button', { name: 'Statistics' })).toBeInTheDocument()
    })

    it('opens the full table, including labels nothing ever landed on', async () => {
        // A label the model never picks is dead weight in the taxonomy, and it is exactly what a
        // chart of what *did* happen cannot show.
        stored = {
            revision: 1,
            updated_at: 'then',
            updated_by: 'ada',
            dimensions: [dimension({ labels: ['happy', 'upset', 'furious'] })],
        }
        await open()
        fireEvent.click(screen.getByRole('button', { name: 'Statistics' }))

        const table = screen.getByRole('table')
        expect(table).toHaveTextContent('furious')
        expect(screen.getByText(/Nothing has ever been labelled furious/)).toBeInTheDocument()
        expect(screen.getByText(/Counted over 3 conversations/)).toBeInTheDocument()
    })

    it('closes again, and only one dimension is open at a time', async () => {
        await open()
        const toggle = screen.getByRole('button', { name: 'Statistics' })
        fireEvent.click(toggle)
        expect(screen.getByRole('table')).toBeInTheDocument()

        fireEvent.click(screen.getByRole('button', { name: 'Hide statistics' }))
        expect(screen.queryByRole('table')).toBeNull()
    })

    it('warns that labels from different taxonomy versions do not compare', async () => {
        annotationFacts = {
            stats: { returned_conversations: 2, truncated: false },
            annotations: [
                { conversation_id: 'c1', dimension: 'mood', label: 'happy', role: 'main', version: '1', at: 'a' },
                { conversation_id: 'c2', dimension: 'mood', label: 'happy', role: 'main', version: '2', at: 'b' },
            ],
        }
        await open()
        fireEvent.click(screen.getByRole('button', { name: 'Statistics' }))

        expect(screen.getByText(/v2 \(1\), v1 \(1\)/)).toBeInTheDocument()
        expect(screen.getByText(/judged by different instructions/)).toBeInTheDocument()
    })

    it('says so when nothing has been classified yet', async () => {
        annotationFacts = { stats: { returned_conversations: 0, truncated: false }, annotations: [] }
        await open()

        // Both the declared and the configured card say so — each has its own numbers.
        expect(screen.getAllByText('No conversation carries this label yet.')).toHaveLength(2)
        expect(screen.queryByRole('button', { name: 'Statistics' })).toBeNull()
    })

    /// The numbers come from the analytics endpoint, gated on `conversations.read`. A role without
    /// it must still get the page — the record and its health are not analytics.
    it('shows the card without numbers when the facts cannot be read', async () => {
        factsStatus = 403
        await open()

        expect(screen.getByRole('heading', { name: 'mood' })).toBeInTheDocument()
        expect(screen.queryByText(/conversations labelled/)).toBeNull()
        expect(screen.queryByRole('button', { name: 'Statistics' })).toBeNull()
    })

    it('survives a facts body of the wrong shape', async () => {
        annotationFacts = { detail: 'no such route' }
        await open()

        expect(screen.getByRole('heading', { name: 'mood' })).toBeInTheDocument()
        expect(screen.queryByText(/conversations labelled/)).toBeNull()
    })

    it('says when the scan was capped, so a count is not mistaken for a total', async () => {
        annotationFacts = {
            stats: { returned_conversations: 500, truncated: true },
            annotations: [
                { conversation_id: 'c1', dimension: 'mood', label: 'happy', role: 'main', version: '1', at: 'a' },
            ],
        }
        await open()
        fireEvent.click(screen.getByRole('button', { name: 'Statistics' }))

        expect(screen.getByText(/most recent 500 conversations/)).toBeInTheDocument()
    })
})

describe('readiness and effective sources', () => {
    const ready = {
        contract: 'ragbits.insights.v1',
        state: 'no_data',
        summary: '2 dimensions active, nothing classified yet',
        checks: [
            { id: 'dimension.mood', label: 'mood (configured, v1)', ok: true },
            { id: 'dimension.topic', label: 'topic (declared, v4)', ok: true },
            { id: 'configured.extra', label: 'extra (configured, v1) — overridden by code', ok: false, detail: 'declared in code' },
        ],
        next_action: { label: 'Preview a dimension', route: 'annotations', permission: 'admin:annotations:manage' },
    }

    beforeEach(() => {
        running = {
            revision: 1, updated_at: 'then', applied_at: 'now',
            dimensions: [{ name: 'mood', state: 'running', detail: '', last_ok: 'now' }],
            disabled: [],
            effective: [
                { name: 'mood', source: 'configured', version: '1', phase: 'after', labels: ['happy', 'upset'] },
                { name: 'topic', source: 'declared', version: '4', phase: 'before', labels: ['a', 'b'] },
            ],
            insights: ready,
        }
    })

    it('shows the instance’s readiness with its failing checks named', async () => {
        await open()

        const panel = screen.getByRole('region', { name: 'Annotation readiness' })
        expect(panel).toHaveTextContent('2 dimensions active, nothing classified yet')
        expect(panel).toHaveTextContent('no labels yet')
        expect(panel).toHaveTextContent('overridden by code — declared in code')
    })

    it('shows each card’s effective source and taxonomy version', async () => {
        await open()

        expect(screen.getByText('Active · declared in code · taxonomy v4')).toBeInTheDocument()
        expect(screen.getByText('Active · configured here · taxonomy v1')).toBeInTheDocument()
        expect(screen.getByText('v4')).toBeInTheDocument()
    })

    it('says plainly when the instance does not classify with a configured dimension', async () => {
        running = { ...(running as object), effective: [] }
        await open()

        expect(screen.getByText('The running instance does not classify with mood.')).toBeInTheDocument()
    })

    it('says an instance older than the contract reports no readiness, without failing', async () => {
        running = { revision: 1, updated_at: 'then', applied_at: 'now', dimensions: [] }
        await open()

        expect(screen.getByText(/does not report readiness/)).toBeInTheDocument()
        expect(screen.getByRole('heading', { name: 'mood' })).toBeInTheDocument()
    })
})

describe('drilling into Analytics and conversations', () => {
    beforeEach(() => {
        annotationFacts = {
            stats: { returned_conversations: 2, truncated: false },
            annotations: [
                { tenant_id: 't1', conversation_id: 'c1', dimension: 'mood', label: 'happy', role: 'main', version: '1', at: '2026-09-08T10:00:00Z', time_exact: 1 },
                { tenant_id: 't1', conversation_id: 'c1', dimension: 'mood', label: 'upset', role: 'seen_only', version: '1', at: '2026-09-08T10:00:00Z', time_exact: 0 },
                { tenant_id: 't1', conversation_id: 'c2', dimension: 'mood', label: 'upset', role: 'main', version: '1', at: '2026-09-08T09:00:00Z', time_exact: 1 },
            ],
        }
    })

    it('links a dimension and each current label to Analytics with the contract’s filters', async () => {
        await open(permissions(ANNOTATIONS_READ, 'admin:analytics:read'))

        const open_ = screen.getByRole('link', { name: 'Open in Analytics' })
        const query = new URLSearchParams(open_.getAttribute('href')!.split('?')[1])
        expect(query.get('dataset')).toBe('annotations')
        expect(query.getAll('filter').map((f) => JSON.parse(f))).toEqual([
            ['dimension', 'eq', 'mood'],
            ['role', 'in', ['main', 'additional']],
        ])

        fireEvent.click(screen.getAllByRole('button', { name: 'Statistics' })[0])
        const happy = screen.getByTitle('Conversations currently labelled happy, in Analytics')
        expect(new URLSearchParams(happy.getAttribute('href')!.split('?')[1]).getAll('filter'))
            .toContain(JSON.stringify(['label', 'eq', 'happy']))
    })

    it('offers no Analytics link to an operator who cannot open Analytics', async () => {
        await open(permissions(ANNOTATIONS_READ))

        expect(screen.queryByRole('link', { name: 'Open in Analytics' })).toBeNull()
    })

    it('links recent conversations carrying a label only with conversation access', async () => {
        await open(permissions(ANNOTATIONS_READ, CONVERSATIONS_READ))
        fireEvent.click(screen.getAllByRole('button', { name: 'Statistics' })[0])

        const hrefs = screen.getAllByRole('link', { name: '#1' }).map((link) => link.getAttribute('href'))
        // c1 for happy (current); c2 for upset — c1 only *saw* upset earlier, so it is no example of it.
        expect(hrefs.sort()).toEqual([
            '/admin/conversation?agent=shop&tenant=t1&id=c1',
            '/admin/conversation?agent=shop&tenant=t1&id=c2',
        ])
        cleanup()

        await open(permissions(ANNOTATIONS_READ))
        fireEvent.click(screen.getAllByRole('button', { name: 'Statistics' })[0])
        expect(screen.queryByRole('link', { name: '#1' })).toBeNull()
    })

    it('explains that an earlier-only label is undated and counts it apart from current ones', async () => {
        await open()
        fireEvent.click(screen.getAllByRole('button', { name: 'Statistics' })[0])

        expect(screen.getByText(/has no date and is never charted over time/)).toBeInTheDocument()
        const upset = screen.getByRole('row', { name: /^upset/ })
        // Leading 1 (c2), share 50%, also current —, earlier only 1 (c1).
        expect(upset).toHaveTextContent('upset150%—1')
    })
})

describe('creating from an example', () => {
    it('fills the form from an example, saved switched off until activated', async () => {
        await open()
        fireEvent.click(screen.getByRole('button', { name: 'Add a dimension' }))
        fireEvent.click(screen.getByRole('button', { name: 'Outcome' }))

        expect(screen.getByLabelText('Name')).toHaveValue('outcome')
        expect(screen.getByRole('checkbox', { name: /Active/ })).not.toBeChecked()
        fireEvent.click(screen.getByRole('button', { name: 'Create' }))

        await waitFor(() => expect(sent.some((call) => call.method === 'PUT')).toBe(true))
        const body = sent.find((call) => call.method === 'PUT')!.body as { dimensions: Dimension[] }
        expect(body.dimensions.find((d) => d.name === 'outcome')).toMatchObject({
            enabled: false,
            input: 'conversation',
            labels: ['resolved', 'unresolved', 'escalated', 'abandoned'],
        })
    })

    it('does not offer an example whose name the code already declares', async () => {
        live = { features: { annotations: { declared: [{ name: 'topic', phase: 'after', labels: ['a', 'b'] }] } } }
        await open()
        fireEvent.click(screen.getByRole('button', { name: 'Add a dimension' }))

        expect(screen.queryByRole('button', { name: 'Topic' })).toBeNull()
        expect(screen.getByRole('button', { name: 'Language' })).toBeInTheDocument()
    })
})
