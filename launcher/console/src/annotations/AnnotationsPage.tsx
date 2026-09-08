/**
 * One project's annotation dimensions: the closed label sets an LLM picks from as each turn
 * persists (ADR 0010, ADR 0075).
 *
 * Two lists, and the difference between them is the whole shape of the page. Dimensions **declared**
 * in the agent's code are read-only here — the agent function may read their labels, so the console
 * must not be able to redefine them — and are listed first, greyed, from the project's public
 * `/api/config`. Dimensions **configured** here are the launcher's record, and every instance of the
 * project picks a change up within half a minute.
 *
 * The document saves whole: leaving a dimension out is how one is deleted, and merging two
 * concurrent edits of a set would silently resurrect what the other operator removed. A save
 * therefore carries the revision it read, and a conflict comes back with the document that won.
 */
import { useCallback, useEffect, useRef, useState } from 'react'

import { ANNOTATIONS_MANAGE, allows, type Permissions } from '../permissions'
import {
    type AnnotationsDocument,
    type DeclaredDimension,
    type Dimension,
    type DimensionDraft,
    annotationsUrl,
    bumpsVersion,
    describePhase,
    dimensionFromDraft,
    documentBody,
    draftFromDimension,
    emptyDimensionDraft,
    labelsFromText,
    nextVersion,
    toggled,
    validateDimensionDraft,
    withDimension,
    withoutDimension,
} from './annotationsState'

/** A refusal that carries a body, which the plain `send` shape throws away. Only the conflict needs
 *  it: recovering from a concurrent write means showing what the other operator saved, and no
 *  amount of `detail` text can carry a document. */
class HttpError extends Error {
    constructor(readonly status: number, detail: string) {
        super(detail)
    }
}

class ConflictError extends HttpError {
    constructor(readonly current: AnnotationsDocument) {
        super(409, 'someone else saved these dimensions first')
    }
}

async function send<T>(url: string, init?: RequestInit): Promise<T> {
    const response = await fetch(url, { headers: { 'content-type': 'application/json' }, ...init })
    const text = await response.text()
    if (!response.ok) {
        let detail = text.trim()
        let body: { detail?: string; current?: AnnotationsDocument } = {}
        try { body = JSON.parse(text) as typeof body } catch { /* plain-text refusal */ }
        if (response.status === 409 && body.current) throw new ConflictError(body.current)
        detail = body.detail ?? detail
        throw new HttpError(response.status, detail || `${response.status}`)
    }
    return (text ? JSON.parse(text) : undefined) as T
}

/** Why the code-declared list cannot be shown. Two reasons look alike from the record's side and
 *  must not read alike to the operator: a project that is not running has nothing to ask, and a
 *  role that may configure dimensions but not read the project may not ask it. */
type DeclaredUnavailable = 'not-running' | 'forbidden'

const DECLARED_NOTE: Record<DeclaredUnavailable, string> = {
    'not-running':
        'This project is not running, so the dimensions declared in its code cannot be listed right now. ' +
        'The ones configured here are unaffected.',
    forbidden:
        'You can’t see what this project’s code declares — that needs project read access. ' +
        'The ones configured here are unaffected.',
}

/** The sentinel `editing` holds while the create form is open — never a legal dimension name, which
 *  must start with a lower-case letter. */
const NEW = '+'

/** Labels shown on a card before the rest collapse into a count. */
const LABELS_SHOWN = 8

export function AnnotationsPage({ project, held, onBack }: {
    project: string
    held: Permissions | undefined
    onBack: () => void
}) {
    const [doc, setDoc] = useState<AnnotationsDocument | null>(null)
    /** The dimensions the agent's own code declares, or null when the project is not running and
     *  cannot be asked. Absent is not empty: saying "none declared" for a stopped project would be
     *  a claim the console cannot make. */
    const [declared, setDeclared] = useState<DeclaredDimension[] | DeclaredUnavailable>('not-running')
    const [error, setError] = useState('')
    const [notice, setNotice] = useState('')
    const [busy, setBusy] = useState(false)
    const [editing, setEditing] = useState<string>('')
    const [deleting, setDeleting] = useState<string>('')
    const mayManage = allows(held, ANNOTATIONS_MANAGE, project)
    const form = useRef<HTMLElement>(null)
    useEffect(() => {
        // Optional-called: jsdom has no `scrollIntoView`, and bringing the form into view is a
        // courtesy — an environment without it should render the page, not throw on open.
        if (editing) form.current?.scrollIntoView?.({ behavior: 'smooth', block: 'start' })
    }, [editing])

    const load = useCallback(async () => {
        try {
            const document = await send<AnnotationsDocument>(annotationsUrl(project))
            setDoc(document)
        } catch (e) { setError(String(e)) }
        try {
            // The project's own `/api/config`, relayed by the launcher. `live` is null whenever the
            // project is not running, which is why this is a second, separately-failing read: the
            // record is the launcher's and stays editable either way.
            const detail = await send<{ live?: { features?: { annotations?: { declared?: DeclaredDimension[] } } } }>(
                `/ragbits/api/agents/${encodeURIComponent(project)}`,
            )
            setDeclared(detail.live?.features?.annotations?.declared ?? 'not-running')
        } catch (e) { setDeclared(e instanceof HttpError && e.status === 403 ? 'forbidden' : 'not-running') }
    }, [project])
    useEffect(() => { void load() }, [load])

    const save = async (dimensions: Array<Omit<Dimension, 'version'>>, done?: () => void) => {
        if (!doc) return
        setBusy(true)
        setError('')
        setNotice('')
        try {
            const saved = await send<AnnotationsDocument>(annotationsUrl(project), {
                method: 'PUT',
                body: JSON.stringify(documentBody(doc.revision, dimensions)),
            })
            setDoc(saved)
            // Any save closes an open form. A form seeds its draft once, from the dimension as it
            // was when Edit was clicked; a card-level save (the switch, a delete) can change that
            // dimension underneath it, and saving the stale draft afterwards would silently undo
            // the card's change. Closing is the only honest option — the draft was of a document
            // that no longer exists.
            setEditing('')
            done?.()
        } catch (e) {
            if (e instanceof ConflictError) {
                setDoc(e.current)
                setNotice('Someone else saved this project’s dimensions — reloaded; re-apply your change.')
            } else setError(String(e))
        } finally { setBusy(false) }
    }

    const configured = doc?.dimensions ?? []
    const editingDimension = configured.find((dimension) => dimension.name === editing)

    return <main className="accessScreen">
        <header className="accessHeader">
            <button onClick={onBack}>← Back</button>
            <h2>Annotations · {project}</h2>
            <p>
                A dimension is a closed set of labels a small model picks from on every turn — labels,
                never quotes, so they outlive the conversation they describe. Changes reach every
                running instance within about half a minute.
            </p>
        </header>
        {error ? <div className="error accessNotice" role="alert">{error}</div> : null}
        {notice ? <div className="panel accessNotice" role="status">{notice}</div> : null}

        {typeof declared === 'string'
            ? <p className="accessFieldHint">{DECLARED_NOTE[declared]}</p>
            : declared.map((dimension) => <section key={dimension.name} className="panel is-muted">
                <h3>{dimension.name}</h3>
                <div className="chips">
                    {dimension.labels.map((label) => <span key={label} className="accessState">{label}</span>)}
                </div>
                <em className="accessFieldHint">
                    Declared in this project’s code, {describePhase(dimension.phase)} — edit it there.
                </em>
            </section>)}

        {doc === null ? (error ? null : <p>Loading…</p>) : configured.length === 0
            ? <p>No dimensions configured yet.</p>
            : configured.map((dimension) => <section key={dimension.name} className="panel">
                <h3>{dimension.display_name || dimension.name}</h3>
                <span className="accessState">v{dimension.version}</span>
                <span className="accessState">{describePhase(dimension.phase)}</span>
                {dimension.enabled ? null : <span className="accessState disabled">off</span>}
                <div className="chips">
                    {dimension.labels.slice(0, LABELS_SHOWN).map((label) =>
                        <span key={label} className="accessState">{label}</span>)}
                    {dimension.labels.length > LABELS_SHOWN
                        ? <span className="accessState">+{dimension.labels.length - LABELS_SHOWN} more</span>
                        : null}
                </div>
                {mayManage ? <div className="accessActions">
                    <button
                        className="accessSwitch"
                        role="switch"
                        aria-checked={dimension.enabled}
                        aria-label={`Classify with ${dimension.name}`}
                        disabled={busy}
                        onClick={() => void save(toggled(configured, dimension.name))}
                    ><i /></button>
                    <button disabled={busy} onClick={() => setEditing(dimension.name)}>Edit</button>
                    <button disabled={busy} onClick={() => setDeleting(dimension.name)}>Delete</button>
                </div> : null}
                {deleting === dimension.name ? <div className="confirmDelete">
                    <b>Delete {dimension.name}?</b>
                    <span>
                        Labels it already wrote stay on their conversations; nothing new is classified.
                    </span>
                    <button
                        className="is-danger"
                        disabled={busy}
                        onClick={() => void save(withoutDimension(configured, dimension.name), () => setDeleting(''))}
                    >{busy ? 'Working…' : `Delete ${dimension.name}`}</button>
                    <button disabled={busy} onClick={() => setDeleting('')}>Cancel</button>
                </div> : null}
            </section>)}

        {mayManage && doc !== null && !editing
            ? <button onClick={() => setEditing(NEW)}>Add a dimension</button>
            : null}

        {mayManage && editing ? <DimensionForm
            key={editing}
            panel={form}
            stored={editingDimension}
            taken={configured.filter((d) => d.name !== editing).map((d) => d.name)}
            declared={typeof declared === 'string' ? [] : declared.map((d) => d.name)}
            busy={busy}
            onCancel={() => setEditing('')}
            onSave={(draft) => {
                const next = dimensionFromDraft(draft)
                const rest = editingDimension
                    ? withoutDimension(configured, editingDimension.name)
                    : configured
                void save(withDimension<Omit<Dimension, 'version'>>(rest, next), () => setEditing(''))
            }}
        /> : null}
    </main>
}

function DimensionForm({ panel, stored, taken, declared, busy, onCancel, onSave }: {
    panel: React.RefObject<HTMLElement | null>
    stored: Dimension | undefined
    taken: string[]
    declared: string[]
    busy: boolean
    onCancel: () => void
    onSave: (draft: DimensionDraft) => void
}) {
    const [draft, setDraft] = useState<DimensionDraft>(
        stored ? draftFromDimension(stored) : emptyDimensionDraft(),
    )
    const errors = validateDimensionDraft(draft, taken, declared)
    const change = (fields: Partial<DimensionDraft>) => setDraft({ ...draft, ...fields })
    const willBump = bumpsVersion(stored, draft)

    return <section className="panel" ref={panel}>
        <h3>{stored ? `Edit ${stored.name}` : 'New dimension'}</h3>

        <div className="formStep">
            <span className="formStepNo">1</span>
            <h4>Name and labels</h4>
            <p>The name becomes a column in Analytics. The labels are the only values that can ever
                be stored — anything else the model says is dropped.</p>
            <div className="accessField">
                <label><span>Name</span>
                    <input
                        value={draft.name}
                        disabled={Boolean(stored)}
                        aria-invalid={Boolean(draft.name && errors.name)}
                        onChange={(e) => change({ name: e.target.value })}
                    />
                </label>
                {draft.name && errors.name
                    ? <em className="accessFieldError">{errors.name}</em>
                    : <em className="accessFieldHint">
                        {stored ? 'A name is permanent — the rows already written use it.' : 'Lower-case letters, digits and underscores.'}
                    </em>}
            </div>
            <div className="accessField">
                <label><span>Display name</span>
                    <input value={draft.displayName} onChange={(e) => change({ displayName: e.target.value })} />
                </label>
                {errors.displayName
                    ? <em className="accessFieldError">{errors.displayName}</em>
                    : <em className="accessFieldHint">Optional — how it reads on this page.</em>}
            </div>
            <div className="accessField">
                <label><span>Labels</span>
                    <textarea
                        rows={4}
                        value={draft.labels}
                        aria-invalid={Boolean(draft.labels && errors.labels)}
                        onChange={(e) => change({ labels: e.target.value })}
                    />
                </label>
                {draft.labels && errors.labels
                    ? <em className="accessFieldError">{errors.labels}</em>
                    : <em className="accessFieldHint">
                        One per line, or comma-separated. {labelsFromText(draft.labels).length} so far.
                    </em>}
            </div>
            <label className="checkRow">
                <input
                    type="checkbox"
                    checked={draft.multiLabel}
                    onChange={(e) => change({ multiLabel: e.target.checked })}
                />
                <span>Several labels may apply at once</span>
            </label>
        </div>

        <div className="formStep">
            <span className="formStepNo">2</span>
            <h4>Classifier</h4>
            <p>The prompt reaches a model on every turn of every conversation, so keep it short and
                say what each label means.</p>
            <div className="accessField">
                <label><span>Prompt</span>
                    <textarea
                        rows={6}
                        value={draft.prompt}
                        aria-invalid={Boolean(draft.prompt && errors.prompt)}
                        onChange={(e) => change({ prompt: e.target.value })}
                    />
                </label>
                {draft.prompt && errors.prompt
                    ? <em className="accessFieldError">{errors.prompt}</em>
                    : <em className="accessFieldHint">{draft.prompt.trim().length} characters.</em>}
            </div>
            <div className="accessField">
                <label><span>Model</span>
                    <input
                        value={draft.model}
                        placeholder="the project’s default"
                        aria-invalid={Boolean(errors.model)}
                        onChange={(e) => change({ model: e.target.value })}
                    />
                </label>
                {errors.model
                    ? <em className="accessFieldError">{errors.model}</em>
                    : <em className="accessFieldHint">Leave empty to use whatever the project runs.</em>}
            </div>
        </div>

        <div className="formStep">
            <span className="formStepNo">3</span>
            <h4>When it runs</h4>
            <p>After the reply costs the conversation nothing. Before it delays the first token, and
                is only worth it when the agent itself reads the labels.</p>
            <label className="checkRow">
                <input
                    type="radio"
                    name="phase"
                    checked={draft.phase === 'after'}
                    onChange={() => change({ phase: 'after' })}
                />
                <span>After the reply</span>
            </label>
            <label className="checkRow">
                <input
                    type="radio"
                    name="phase"
                    checked={draft.phase === 'before'}
                    onChange={() => change({ phase: 'before' })}
                />
                <span>Before the reply — the agent can read the labels</span>
            </label>
            <label className="checkRow">
                <input
                    type="checkbox"
                    checked={draft.input === 'conversation'}
                    onChange={(e) => change({ input: e.target.checked ? 'conversation' : 'message' })}
                />
                <span>Classify the whole conversation rather than the latest message</span>
            </label>
        </div>

        {willBump ? <em className="accessFieldHint">
            Saving starts taxonomy version {nextVersion(stored, draft)} — labels already stored keep
            version {stored?.version}, and are not reclassified.
        </em> : null}
        <div className="accessActions">
            <button
                disabled={busy || Object.keys(errors).length > 0}
                onClick={() => onSave(draft)}
            >{busy ? 'Saving…' : stored ? 'Save' : 'Create'}</button>
            <button disabled={busy} onClick={onCancel}>Cancel</button>
        </div>
    </section>
}
