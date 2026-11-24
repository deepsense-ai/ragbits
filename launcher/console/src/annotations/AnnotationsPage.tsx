/**
 * One project's annotation dimensions: the closed label sets an LLM picks from as each turn
 * persists (ADR 0010, ADR 0078).
 *
 * Two lists, and the difference between them is the whole shape of the page. Dimensions **declared**
 * in the agent's code are read-only here — the agent function may read their labels, so the console
 * must not be able to redefine them — and are listed first, greyed, from the project's live feature
 * config (ADR 0173). Dimensions **configured** here are the launcher's record, and every instance of the
 * project picks a change up within half a minute.
 *
 * The document saves whole: leaving a dimension out is how one is deleted, and merging two
 * concurrent edits of a set would silently resurrect what the other operator removed. A save
 * therefore carries the revision it read, and a conflict comes back with the document that won.
 *
 * Above both lists sits the module's Insights readiness (`ragbits.insights.v1` §4) as the running
 * instance reports it, and every card carries its effective source and taxonomy version. A card's
 * numbers drill into Analytics over the native `annotations` facts with the contract's link
 * (`analyticsHref`), restricted to current labels; a conversation link is offered only to an
 * operator who may read conversations.
 */
import { useCallback, useEffect, useRef, useState } from 'react'

import { conversationHref } from '../conversation/conversationState'
import { INSIGHTS_FEATURES, type ModuleReadiness } from '../insights/contract'
import { analyticsPath } from '../launcherAnalytics'
import { ANNOTATIONS_MANAGE, CONVERSATIONS_READ, allows, type Permissions } from '../permissions'
import {
    DIMENSION_EXAMPLES,
    type EffectiveDimension,
    type AnnotationsDocument,
    type AnnotationsStatus,
    type DimensionTally,
    type FactsPayload,
    type DeclaredDimension,
    MAX_DIMENSIONS,
    type Dimension,
    type DimensionDraft,
    type DimensionStatus,
    type PreviewResult,
    STATE_LABEL,
    annotationsUrl,
    asFacts,
    asStatus,
    bumpsVersion,
    describePhase,
    dimensionAnalyticsHref,
    dimensionFromDraft,
    documentBody,
    draftFromDimension,
    effectiveOf,
    emptyDimensionDraft,
    labelsFromText,
    nextVersion,
    previewBody,
    previewUrl,
    stateTone,
    statusOf,
    statusUrl,
    tally,
    toggled,
    validateDimensionDraft,
    withDimension,
    withoutDimension,
} from './annotationsState'
import './annotations.css'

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

/** The permission the Analytics page needs — the contract's, so a drill-in link is never offered to an
 *  operator the page would turn away. */
const ANALYTICS_READ = INSIGHTS_FEATURES.find((feature) => feature.id === 'analytics')!.permission

/** What a card links to, decided once per page from the operator's permissions. */
interface Links {
    analytics: boolean
    conversations: boolean
    project: string
}

export function AnnotationsPage({ project, held }: {
    project: string
    held: Permissions | undefined
}) {
    const [doc, setDoc] = useState<AnnotationsDocument | null>(null)
    /** The dimensions the agent's own code declares, or null when the project is not running and
     *  cannot be asked. Absent is not empty: saying "none declared" for a stopped project would be
     *  a claim the console cannot make. */
    const [declared, setDeclared] = useState<DeclaredDimension[] | DeclaredUnavailable>('not-running')
    /** What the running instance says it is doing, or null when it could not be asked — a stopped
     *  project, or a launcher that could not reach one. Never merged into `doc`: the document is the
     *  record and always readable, this is a live reading of one instance and often is not. */
    const [status, setStatus] = useState<AnnotationsStatus | null>(null)
    /** The launcher's annotation fact rows, or null when they could not be read — this endpoint is
     *  gated on `conversations.read`, which a role holding only annotation permissions need not have.
     *  Absent means "no numbers", never an error: the record and its health are unaffected. */
    const [facts, setFacts] = useState<FactsPayload | null>(null)
    /** Which dimension has its statistics open. One at a time: the panel is tall, and two open at
     *  once turns a list of cards into a page nobody can scan. */
    const [detailed, setDetailed] = useState('')
    const [error, setError] = useState('')
    const [notice, setNotice] = useState('')
    const [busy, setBusy] = useState(false)
    const [editing, setEditing] = useState<string>('')
    const [deleting, setDeleting] = useState<string>('')
    const mayManage = allows(held, ANNOTATIONS_MANAGE)
    const links: Links = {
        analytics: allows(held, ANALYTICS_READ),
        conversations: allows(held, CONVERSATIONS_READ),
        project,
    }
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
            // The project's own feature config, relayed by the launcher. `live` is null whenever the
            // project is not running, which is why this is a second, separately-failing read: the
            // record is the launcher's and stays editable either way.
            const detail = await send<{ live?: { features?: { annotations?: { declared?: DeclaredDimension[] } } } }>(
                `/api/agents/${encodeURIComponent(project)}`,
            )
            setDeclared(detail.live?.features?.annotations?.declared ?? 'not-running')
        } catch (e) { setDeclared(e instanceof HttpError && e.status === 403 ? 'forbidden' : 'not-running') }
        try {
            // The launcher's own analytics endpoint, through the one function that builds its URL —
            // it already folds each conversation's labels into fact rows, so this page counts rather
            // than computing anything the read model does not already know.
            setFacts(asFacts(await send<unknown>(analyticsPath(project, 'facts'))))
        } catch {
            setFacts(null)
        }
        try {
            setStatus(asStatus(await send<unknown>(statusUrl(project))))
        } catch {
            // A third separately-failing read, for the reason the second one is: the record stays
            // editable whether or not an instance is up to answer for it.
            setStatus(null)
        }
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
            // The saved revision reaches an instance on its own schedule, so this reads what is
            // running *now* — which is deliberately still the old revision for the next half minute.
            void send<unknown>(statusUrl(project))
                .then((body) => setStatus(asStatus(body)))
                .catch(() => setStatus(null))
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

    /** The one bound that is the document's rather than a draft's, so `validateDimensionDraft` has
     *  no way to name it: the launcher refuses a document past `MAX_DIMENSIONS`, and without this
     *  the 65th dimension was a filled-in form and a round trip to find that out. */
    const atCapacity = configured.length >= MAX_DIMENSIONS

    /** The one "Add a dimension" button on the page: in the header once there is something to list,
     *  in the empty state before then — never both, so the empty state's call to action is not a
     *  duplicate of a button already in view. */
    const canAdd = mayManage && doc !== null && !editing && !atCapacity
    const addButton = <button className="btn primary dimAdd" onClick={() => setEditing(NEW)}>Add a dimension</button>

    return <main>
        <header>
            <div>
                <p className="eyebrow">Project · {project}</p>
                <h1>Annotation dimensions</h1>
                <p>
                    A dimension is a closed set of labels a small model picks from on every turn — labels,
                    never quotes, so they outlive the conversation they describe. Changes reach every
                    running instance within about half a minute.
                </p>
            </div>
            {canAdd && configured.length > 0 ? addButton : null}
            {mayManage && atCapacity && !editing
                ? <p className="dimNote dimCap">
                    This project is at the limit of {MAX_DIMENSIONS} dimensions. Delete one to add another —
                    every dimension is a model call on every turn.
                </p>
                : null}
        </header>
        <div className="accessScreen dimScreen">
            {error ? <div className="error accessNotice" role="alert">{error}</div> : null}
            {notice ? <div className="panel accessNotice" role="status">{notice}</div> : null}

            <Readiness readiness={status?.insights ?? null} known={status !== null} mayManage={mayManage} />

            <section className="panel">
                <div className="panelHead">
                    <div>
                        <h2>Declared in code</h2>
                        <p>
                            Registered by the agent’s own code with <code>app.use(annotations(…))</code>. Its
                            code may read these labels while it answers, so they are edited there, not here.
                        </p>
                    </div>
                    <span className="accessState">read-only</span>
                </div>
                {typeof declared === 'string'
                    ? <p className="dimNote">{DECLARED_NOTE[declared]}</p>
                    : declared.length === 0
                        ? <p className="dimNote">This project’s code declares no dimensions.</p>
                        : <div className="dimGrid">
                            {declared.map((dimension) => {
                                const running = effectiveOf(status, dimension.name)
                                return <article key={dimension.name} className="dimCard is-declared">
                                    <div className="dimCardTop">
                                        <div>
                                            <h3>{dimension.name}</h3>
                                            <p>{dimension.labels.length} labels · {describePhase(dimension.phase)}</p>
                                        </div>
                                        <div className="dimCardTags">
                                            {running ? <span className="accessState">v{running.version}</span> : null}
                                            <span className="accessState">code</span>
                                        </div>
                                    </div>
                                    <Labels labels={dimension.labels} />
                                    <SourceLine name={dimension.name} running={running} known={status !== null} />
                                    <Distribution
                                        name={dimension.name}
                                        links={links}
                                        tally={facts ? tally(facts.annotations, dimension.name, dimension.labels) : null}
                                        open={detailed === dimension.name}
                                        onToggle={() => setDetailed(detailed === dimension.name ? '' : dimension.name)}
                                        scanned={facts?.stats?.returned_conversations}
                                        truncated={facts?.stats?.truncated === true}
                                    />
                                    <em className="dimCardHint">
                                        Declared in this project’s code, {describePhase(dimension.phase)} — edit it there.
                                    </em>
                                </article>
                            })}
                        </div>}
            </section>

            <section className="panel">
                <div className="panelHead">
                    <div>
                        <h2>Configured here</h2>
                        <p>
                            Held by the launcher and read by every instance of this project — including one
                            that starts later, and while the project is stopped. A code-declared name always
                            wins a clash.
                        </p>
                    </div>
                    {doc ? <span className="accessState">{configured.length} configured</span> : null}
                </div>
                {doc && status && status.revision !== doc.revision ? <p className="dimNote">
                    This project is still running revision {status.revision}; you have saved {doc.revision}.
                    Instances pick a change up within about half a minute.
                </p> : null}
                {doc === null
                    ? (error ? null : <p className="dimNote">Loading…</p>)
                    : configured.length === 0
                        ? <div className="dimEmpty">
                            <b>No dimensions configured yet.</b>
                            <p>
                                Add one with a name, a closed label set and a prompt — say, an <code>intent</code>
                                with <code>question</code>, <code>complaint</code>, <code>other</code>. Every running
                                instance starts classifying with it within half a minute; nothing restarts.
                            </p>
                            {canAdd ? addButton : null}
                        </div>
                        : <div className="dimGrid">
                            {configured.map((dimension) => <article
                                key={dimension.name}
                                className={dimension.enabled ? 'dimCard' : 'dimCard is-off'}
                            >
                                <div className="dimCardTop">
                                    <div>
                                        <h3>{dimension.display_name || dimension.name}</h3>
                                        <p>{dimension.display_name ? `${dimension.name} · ` : ''}{describePhase(dimension.phase)}</p>
                                    </div>
                                    <div className="dimCardTags">
                                        <span className="accessState">v{dimension.version}</span>
                                        {dimension.enabled
                                            ? <StateBadge status={statusOf(status, dimension.name)} known={status !== null} />
                                            : <span className="accessState disabled">off</span>}
                                    </div>
                                </div>
                                <Labels labels={dimension.labels} />
                                <p className="dimCardPrompt" title={dimension.prompt}>{dimension.prompt}</p>
                                <StateNote status={statusOf(status, dimension.name)} enabled={dimension.enabled} />
                                {dimension.enabled
                                    ? <SourceLine name={dimension.name} running={effectiveOf(status, dimension.name)} known={status !== null} />
                                    : <p className="dimCardNote">Switched off — saved and kept, but no turn is classified with it. Labels it already wrote stay.</p>}
                                <Distribution
                                    name={dimension.name}
                                    links={links}
                                    tally={facts ? tally(facts.annotations, dimension.name, dimension.labels) : null}
                                    open={detailed === dimension.name}
                                    onToggle={() => setDetailed(detailed === dimension.name ? '' : dimension.name)}
                                    scanned={facts?.stats?.returned_conversations}
                                    truncated={facts?.stats?.truncated === true}
                                />
                                <div className="dimCardMeta">
                                    <span>{dimension.input === 'conversation' ? 'whole conversation' : 'latest message'}</span>
                                    <span>{dimension.multi_label ? 'several labels' : 'one label'}</span>
                                    <span>{dimension.model ?? 'project’s default model'}</span>
                                </div>
                                {mayManage ? <div className="dimCardFoot">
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
                            </article>)}
                        </div>}
            </section>

            {mayManage && editing ? <DimensionForm
                key={editing}
                project={project}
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
        </div>
    </main>
}

/** What a dimension is observed to be doing, as one pill.
 *
 * `known` distinguishes the two ways there can be no reading: an instance answered and said nothing
 * about this dimension (it was never asked to run — disabled when the document was applied), and no
 * instance could be reached at all. Only the second is worth a word on every card, and it is a
 * property of the project rather than of the dimension, so it reads as "unknown" rather than as a
 * complaint about this one.
 */
function StateBadge({ status, known }: { status: DimensionStatus | undefined; known: boolean }) {
    if (!known) return <span className="accessState" title="No running instance answered.">on · unverified</span>
    if (!status) return <span className="accessState active">on</span>
    return <span className={`accessState ${stateTone(status.state)}`}>{STATE_LABEL[status.state]}</span>
}

/** The reason a dimension is not classifying, in the operator's own view rather than a server log.
 *
 * This is the whole point of reporting status at all: before it, a dimension whose model client
 * could not be built looked saved, enabled and healthy while classifying nothing, for as long as the
 * key stayed missing. `idle` gets a line too — it is not a fault, but "nothing has asked it yet" is
 * what an operator needs to hear instead of assuming silence means working.
 */
function StateNote({ status, enabled }: { status: DimensionStatus | undefined; enabled: boolean }) {
    if (!enabled || !status || status.state === 'running') return null
    return <p className={status.state === 'idle' ? 'dimCardNote' : 'dimCardNote is-bad'}>
        {status.state === 'idle'
            ? 'No turn has used this yet — Test it from Edit to check the prompt now.'
            : status.detail || STATE_LABEL[status.state]}
    </p>
}

/**
 * The module's readiness as the running instance reports it (`ragbits.insights.v1` §4): one state, one
 * summary, one check per dimension a turn classifies with — and the failures, named. The same block
 * the Insights shell reads; shown here because this is the page that fixes what it complains about.
 */
function Readiness({ readiness, known, mayManage }: {
    readiness: ModuleReadiness | null
    known: boolean
    mayManage: boolean
}) {
    if (!known) return null
    if (!readiness) {
        return <p className="dimNote">
            The running instance does not report readiness — its image predates the Insights contract.
        </p>
    }
    const failing = readiness.checks.filter((check) => !check.ok)
    const STATE: Record<ModuleReadiness['state'], string> = {
        ready: 'ready',
        no_data: 'no labels yet',
        unconfigured: 'not configured',
    }
    return <section className="panel dimReadiness" aria-label="Annotation readiness">
        <div className="panelHead">
            <div>
                <h2>Readiness</h2>
                <p>{readiness.summary}.</p>
            </div>
            <span className={`accessState ${readiness.state === 'ready' ? 'ok' : 'warn'}`}>{STATE[readiness.state]}</span>
        </div>
        {readiness.checks.length ? <ul className="dimChecks">
            {readiness.checks.map((check) => <li key={check.id} className={check.ok ? undefined : 'is-bad'}>
                <span>{check.ok ? '✓' : '✕'}</span> {check.label}
                {check.detail ? <em> — {check.detail}</em> : null}
            </li>)}
        </ul> : null}
        {failing.length === 0 && readiness.next_action && mayManage
            ? <p className="dimNote">Next: {readiness.next_action.label.toLowerCase()} — use Test in a dimension’s form.</p>
            : null}
    </section>
}

/** Where this dimension's labels come from in the running instance, in one line. */
function SourceLine({ name, running, known }: {
    name: string
    running: EffectiveDimension | undefined
    known: boolean
}) {
    if (!known) return null
    if (!running) {
        return <p className="dimCardNote is-bad">The running instance does not classify with {name}.</p>
    }
    return <p className="dimCardNote">
        Active · {running.source === 'declared' ? 'declared in code' : 'configured here'} · taxonomy v{running.version}
    </p>
}

/** How many labels the compact bar shows before the rest need the panel. */
const BARS_SHOWN = 4

const percent = (share: number): string => `${Math.round(share * 100)}%`

/**
 * What this dimension has actually been labelling.
 *
 * Status answers "does the classifier work"; this answers "is the taxonomy any good", and they are
 * different questions with different failure modes. A dimension can be perfectly `running` and still
 * be useless — every conversation landing on one label means the prompt is not discriminating, and a
 * label nothing ever lands on is dead weight. Neither is visible from a list of labels, and neither
 * is visible from a chart that only plots what occurred, which is why the zero rows are kept.
 *
 * Compact by default because a card is a summary; the panel is for when a number looks wrong. Both
 * link into Analytics over the current labels when the operator may read it.
 */
function Distribution({ name, links, tally: counts, open, onToggle, scanned, truncated }: {
    name: string
    links: Links
    tally: DimensionTally | null
    open: boolean
    onToggle: () => void
    scanned: number | undefined
    truncated: boolean
}) {
    // No numbers at all: reading them needs `conversations.read`, which a role may hold none of. A
    // card without bars is the right outcome, not an error — the record and its health still show.
    if (!counts) return null
    if (!counts.conversations) {
        return <p className="dimCardNote">No conversation carries this label yet.</p>
    }
    const shown = counts.labels.filter((label) => label.main > 0).slice(0, BARS_SHOWN)
    return <div className="dimStats">
        <div className="dimStatsHead">
            <small>{counts.conversations} conversation{counts.conversations === 1 ? '' : 's'} labelled</small>
            {links.analytics
                ? <a className="dimStatsMore" href={dimensionAnalyticsHref(name)}>Open in Analytics</a>
                : null}
            <button className="dimStatsMore" onClick={onToggle} aria-expanded={open}>
                {open ? 'Hide statistics' : 'Statistics'}
            </button>
        </div>
        {shown.map((label) => <div key={label.label} className="dimBar">
            <span className="dimBarLabel">{label.label}</span>
            <span className="dimBarTrack"><i style={{ width: percent(label.share) }} /></span>
            <span className="dimBarCount">{label.main}</span>
        </div>)}
        {open ? <DistributionDetail name={name} links={links} counts={counts} scanned={scanned} truncated={truncated} /> : null}
    </div>
}

/**
 * Every label, including the ones nothing landed on, plus the taxonomy versions in the data.
 *
 * Three roles, counted apart and explained in place, because they are three populations: *leading*
 * (`main`) and *also current* (`additional`) are what the conversations carry now, written by their
 * latest classified turn; *earlier only* (`seen_only`) is what they carried once and no longer do —
 * kept by the sticky `seen` set, and undatable. That last column is never given a date or a link to
 * a time chart: it is not history, only a record that the label happened.
 *
 * The version split is here rather than on the card because it is the thing that makes a stored label
 * readable a year later: rows under `v1` were judged by a different prompt than rows under `v2`, and
 * comparing them as though they mean the same thing is the mistake the version exists to prevent.
 */
function DistributionDetail({ name, links, counts, scanned, truncated }: {
    name: string
    links: Links
    counts: DimensionTally
    scanned: number | undefined
    truncated: boolean
}) {
    const unused = counts.labels.filter((label) => !label.retired && label.current === 0 && label.seenOnly === 0)
    return <div className="dimStatsPanel">
        <table className="dimStatsTable">
            <thead>
                <tr>
                    <th>Label</th>
                    <th title="Role main: the label the latest classified turn led with">Leading</th>
                    <th>Share</th>
                    <th title="Role additional: another label the latest classified turn gave">Also current</th>
                    <th title="Role seen_only: carried at an earlier turn and no longer — undated">Earlier only</th>
                    {links.analytics || links.conversations ? <th>Drill in</th> : null}
                </tr>
            </thead>
            <tbody>
                {counts.labels.map((label) => <tr
                    key={label.label}
                    className={label.current === 0 && label.seenOnly === 0 ? 'is-unused' : undefined}
                >
                    <td>
                        {label.label}
                        {label.retired ? <em title="Not in the current label set — written under an older version"> retired</em> : null}
                    </td>
                    <td>{label.main}</td>
                    <td>{label.main ? percent(label.share) : '—'}</td>
                    <td>{label.additional || '—'}</td>
                    <td>{label.seenOnly || '—'}</td>
                    {links.analytics || links.conversations ? <td className="dimDrill">
                        {links.analytics && label.current
                            ? <a href={dimensionAnalyticsHref(name, label.label)} title={`Conversations currently labelled ${label.label}, in Analytics`}>Analytics</a>
                            : null}
                        {links.conversations
                            ? label.examples.map((example, index) => <a
                                key={`${example.tenantId}/${example.conversationId}`}
                                href={conversationHref({ agent: links.project, tenantId: example.tenantId, conversationId: example.conversationId })}
                                title={`Labelled ${example.at.replace('T', ' ').replace('Z', ' UTC')}`}
                            >#{index + 1}</a>)
                            : null}
                    </td> : null}
                </tr>)}
            </tbody>
        </table>
        <p className="dimStatsNote">
            <b>Leading</b> and <b>also current</b> are what these conversations carry now, written by their
            latest classified turn. <b>Earlier only</b> is a label a conversation carried at some earlier turn
            and no longer does: it is kept so nothing a conversation touched is forgotten, but which turn wrote
            it is not recorded, so it has no date and is never charted over time.
        </p>
        {counts.versions.length > 1 ? <p className="dimStatsNote">
            Written under {counts.versions.map((v) => `v${v.version} (${v.conversations})`).join(', ')} —
            labels from different versions were judged by different instructions and do not compare
            directly.
        </p> : null}
        {unused.length ? <p className="dimStatsNote">
            Nothing has ever been labelled {unused.map((label) => label.label).join(', ')}. A label the
            model never picks is either unnecessary or unexplained by the prompt.
        </p> : null}
        <p className="dimStatsNote">
            {truncated
                ? `Counted over the most recent ${scanned ?? 0} conversations — the scan was capped, so older ones are not included.`
                : `Counted over ${scanned ?? counts.conversations} conversations.`}
            {counts.lastAt ? ` Last classified ${counts.lastAt.replace('T', ' ').replace('Z', ' UTC')}.` : ''}
        </p>
    </div>
}

/** A label set as chips, the long tail folded into a count so a 40-label card stays a card. */
function Labels({ labels }: { labels: string[] }) {
    return <div className="chips">
        {labels.slice(0, LABELS_SHOWN).map((label) => <span key={label} className="accessState">{label}</span>)}
        {labels.length > LABELS_SHOWN
            ? <span className="accessState" title={labels.slice(LABELS_SHOWN).join(', ')}>+{labels.length - LABELS_SHOWN} more</span>
            : null}
    </div>
}

function DimensionForm({ project, panel, stored, taken, declared, busy, onCancel, onSave }: {
    project: string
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
    /** Examples whose name is free — one already configured or declared is not offered again. */
    const examples = stored
        ? []
        : DIMENSION_EXAMPLES.filter((example) => !taken.includes(example.draft.name) && !declared.includes(example.draft.name))
    const errors = validateDimensionDraft(draft, taken, declared)
    const change = (fields: Partial<DimensionDraft>) => setDraft({ ...draft, ...fields })
    const willBump = bumpsVersion(stored, draft)

    return <section className="panel dimForm" ref={panel}>
        <div className="panelHead">
            <div>
                <h3>{stored ? `Edit ${stored.name}` : 'New dimension'}</h3>
                <p>{stored
                    ? 'Saved whole, with the revision you read — if someone else saved first, the page reloads theirs.'
                    : 'Three steps: what the labels are, how the model chooses, and when it runs.'}</p>
            </div>
        </div>

        {examples.length ? <div className="dimExamples" role="group" aria-label="Start from an example">
            <small>Start from an example</small>
            {examples.map((example) => <button
                key={example.id}
                type="button"
                title={example.hint}
                onClick={() => setDraft({ ...example.draft })}
            >{example.title}</button>)}
        </div> : null}

        <div className="formStep">
            <span className="formStepNo">1</span>
            <div className="formStepBody">
            <h4>Name and labels</h4>
            <p>The name becomes a column in Analytics. The labels are the only values that can ever
                be stored — anything else the model says is dropped.</p>
            <div className="dimFields">
                <div className="accessField">
                    <label><span>Name</span>
                        <input
                            value={draft.name}
                            disabled={Boolean(stored)}
                            placeholder="intent"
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
                        <input
                            value={draft.displayName}
                            placeholder="Traveller intent"
                            onChange={(e) => change({ displayName: e.target.value })}
                        />
                    </label>
                    {errors.displayName
                        ? <em className="accessFieldError">{errors.displayName}</em>
                        : <em className="accessFieldHint">Optional — how it reads on this page.</em>}
                </div>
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
        </div>

        <div className="formStep">
            <span className="formStepNo">2</span>
            <div className="formStepBody">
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
            <TryIt project={project} draft={draft} ready={Object.keys(errors).length === 0} />
            <div className="accessField">
                <label><span>Model</span>
                    <input
                        value={draft.model}
                        placeholder="openai:gpt-4o-mini"
                        aria-invalid={Boolean(errors.model)}
                        onChange={(e) => change({ model: e.target.value })}
                    />
                </label>
                {errors.model
                    ? <em className="accessFieldError">{errors.model}</em>
                    : <em className="accessFieldHint">Leave empty to use whatever the project runs.</em>}
            </div>
            </div>
        </div>

        <div className="formStep">
            <span className="formStepNo">3</span>
            <div className="formStepBody">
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
            <label className="checkRow">
                <input
                    type="checkbox"
                    checked={draft.enabled}
                    onChange={(e) => change({ enabled: e.target.checked })}
                />
                <span>Active — classify new turns with it once saved</span>
            </label>
            {!draft.enabled
                ? <em className="accessFieldHint">
                    Saved switched off: Test it above, then switch it on from its card. Nothing is classified until then.
                </em>
                : null}
            </div>
        </div>

        {willBump ? <p className="dimBump" role="status">
            Saving starts taxonomy version {nextVersion(stored, draft)} — labels already stored keep
            version {stored?.version}, and are not reclassified.
        </p> : null}
        <div className="accessActions dimFormActions">
            <button disabled={busy} onClick={onCancel}>Cancel</button>
            <button
                className="is-primary"
                disabled={busy || Object.keys(errors).length > 0}
                onClick={() => onSave(draft)}
            >{busy ? 'Saving…' : stored ? 'Save' : 'Create'}</button>
        </div>
    </section>
}

/**
 * Run this draft on one sample, before it is saved.
 *
 * The reason this exists at all: whatever is typed above reaches a model on **every turn of every
 * conversation** once saved, and until now the only way to find out whether it worked was to save it
 * and read the analytics the next day. One click here answers the prompt, the label set, the model
 * and the project's credentials at once — and it is the only way to learn that this project cannot
 * reach a model at all without waiting for a real conversation to fail quietly.
 *
 * It classifies a *draft*, never the stored dimension, and changes nothing: the instance builds a
 * throwaway classifier and drops it. So this is safe to press on a half-written prompt, which is
 * exactly when it is worth pressing.
 */
function TryIt({ project, draft, ready }: { project: string; draft: DimensionDraft; ready: boolean }) {
    const [text, setText] = useState('')
    const [busy, setBusy] = useState(false)
    const [result, setResult] = useState<PreviewResult | null>(null)
    const [failed, setFailed] = useState('')

    const run = async () => {
        setBusy(true)
        setResult(null)
        setFailed('')
        try {
            setResult(await send<PreviewResult>(previewUrl(project), {
                method: 'POST',
                body: JSON.stringify(previewBody(draft, text)),
            }))
        } catch (e) {
            // The instance's own words: "no API key", "model not found", a provider's refusal. Which
            // one it is decides what the operator does next, so none of it is summarized away.
            setFailed(String(e instanceof Error ? e.message : e))
        } finally { setBusy(false) }
    }

    return <div className="dimTry">
        <div className="accessField">
            <label><span>Try it on a message</span>
                <textarea
                    rows={2}
                    value={text}
                    placeholder="Paste something a user might actually send"
                    onChange={(e) => setText(e.target.value)}
                />
            </label>
            <em className="accessFieldHint">
                Runs in this project, on its model and its credentials. Nothing is saved.
            </em>
        </div>
        <div className="accessActions">
            <button disabled={busy || !ready || !text.trim()} onClick={() => void run()}>
                {busy ? 'Testing…' : 'Test'}
            </button>
            {!ready ? <em className="accessFieldHint">Fix the fields above first.</em> : null}
        </div>
        {failed ? <p className="dimTryOut is-bad" role="status">{failed}</p> : null}
        {result ? <p className="dimTryOut" role="status">
            {result.labels.length
                ? <>Classified as <b>{result.labels.join(', ')}</b> in {result.duration_ms} ms.</>
                : <>{result.detail}</>}
        </p> : null}
    </div>
}
