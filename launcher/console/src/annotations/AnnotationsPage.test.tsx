import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ANNOTATIONS_MANAGE, ANNOTATIONS_READ, type Permissions } from '../permissions'
import { AnnotationsPage } from './AnnotationsPage'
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
/** What the project's own `/api/config` reports, or null for a project that is not running. */
let live: unknown

/** A fake launcher holding a mutable document, so a write is observable in the next read. */
function serve(options: { conflictOnce?: AnnotationsDocument } = {}) {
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
        return new Response(JSON.stringify({ live }), { status: 200 })
    }))
}

async function open(held = permissions(ANNOTATIONS_READ, ANNOTATIONS_MANAGE)) {
    render(<AnnotationsPage project="shop" held={held} onBack={() => {}} />)
    await waitFor(() => expect(screen.queryByText('Loading…')).toBeNull())
}

beforeEach(() => {
    sent = []
    stored = { revision: 1, updated_at: 'then', updated_by: 'ada', dimensions: [dimension()] }
    live = { features: { annotations: { declared: [{ name: 'topic', phase: 'before', labels: ['a', 'b'] }] } } }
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

describe('without permission to manage', () => {
    it('shows the dimensions and no way to change them', async () => {
        await open(permissions(ANNOTATIONS_READ))

        expect(screen.getByRole('heading', { name: 'mood' })).toBeInTheDocument()
        expect(screen.queryByRole('button', { name: 'Edit' })).toBeNull()
        expect(screen.queryByRole('button', { name: 'Add a dimension' })).toBeNull()
        expect(screen.queryByRole('switch')).toBeNull()
    })
})
