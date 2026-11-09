import { useState, type FormEvent, type KeyboardEvent, type ReactNode } from 'react'
import { Markdown } from '@ragbits/agui-react'
import {
    STATUSES,
    STATUS_LABEL,
    type ConversationPlan,
    type PlanFields,
    type SectionFields,
    type Status,
    type Workstream,
} from './api'
import { PlanIcon } from './PlanCard'

/** How a canvas edit ended: saved, refused because the plan moved on meanwhile, or failed. */
export type SaveResult = 'saved' | 'conflict' | 'failed'

export interface CanvasActions {
    /** Start a deep dive: a new conversation focused on the section, writing back into it. */
    deepDive: (workstream: Workstream) => void
    /** Open a conversation from history (a section's deep dive, or the plan's home). */
    openConversation: (conversationId: string) => void
    setStatus: (workstream: Workstream, status: Status) => void
    editPlan: (fields: PlanFields) => Promise<SaveResult>
    editSection: (workstream: Workstream, fields: SectionFields) => Promise<SaveResult>
    addSection: (title: string, brief: string) => Promise<SaveResult>
    removeSection: (workstream: Workstream) => Promise<SaveResult>
    close: () => void
}

/**
 * The plan canvas: the plan's goal and summary, then a card per section with its status and content.
 * The plan's conversation fills the sections as the person talks with it; the person edits any of it
 * here, and a section that needs more gets a deep dive — a conversation of its own. Docked beside the
 * transcript (an overlay when narrow).
 */
export function PlanCanvas({
    data,
    openConversationId,
    busy,
    readOnly,
    overlay,
    actions,
}: {
    data: ConversationPlan
    openConversationId: string | null
    busy: boolean
    readOnly: boolean
    overlay: boolean
    actions: CanvasActions
}) {
    const { plan, role, workstream_id } = data
    const done = plan.workstreams.filter((w) => w.status === 'done').length
    const total = plan.workstreams.length
    const current = role === 'workstream' ? plan.workstreams.find((w) => w.id === workstream_id) : undefined
    const [editing, setEditing] = useState<'goal' | 'summary' | 'add' | null>(null)
    const stop = () => setEditing(null)
    return (
        <aside className={`planner-canvas${overlay ? ' is-overlay' : ''}`} aria-label="Plan" data-testid="planner-canvas">
            <header className="planner-head">
                <span className="planner-head-mark" aria-hidden="true">
                    <PlanIcon />
                </span>
                <span className="planner-head-text">
                    <span className="planner-title">{plan.title}</span>
                    <span className="planner-muted">
                        {current ? `Deep dive: ${current.title}` : 'Plan'} · {done}/{total} done
                    </span>
                </span>
                <span className="planner-spacer" />
                {role === 'workstream' && plan.home_conversation_id !== openConversationId && (
                    <button
                        type="button"
                        className="planner-button"
                        onClick={() => actions.openConversation(plan.home_conversation_id)}
                        title="Open the conversation this plan was made in"
                    >
                        Plan home
                    </button>
                )}
                <button type="button" className="planner-icon" onClick={actions.close} aria-label="Close the plan">
                    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                        <path d="M6 6l12 12M18 6L6 18" strokeLinecap="round" />
                    </svg>
                </button>
            </header>
            <div className="planner-progress" aria-hidden="true">
                <span style={{ width: total ? `${(100 * done) / total}%` : 0 }} />
            </div>
            <div className="planner-body">
                <section className="planner-section">
                    <SectionHead title="Goal" onEdit={readOnly || editing === 'goal' ? undefined : () => setEditing('goal')} />
                    {editing === 'goal' ? (
                        <PlanForm
                            fields={{ title: plan.title, goal: plan.goal }}
                            onSave={(fields) => actions.editPlan(fields)}
                            onDone={stop}
                        />
                    ) : plan.goal ? (
                        <p className="planner-goal">{plan.goal}</p>
                    ) : (
                        <p className="planner-muted">No goal yet.</p>
                    )}
                </section>
                <section className="planner-section">
                    <SectionHead
                        title="Summary"
                        note={plan.summary && plan.summary_edited_by === 'user' ? 'Your edit' : undefined}
                        onEdit={readOnly || editing === 'summary' ? undefined : () => setEditing('summary')}
                    />
                    {editing === 'summary' ? (
                        <SummaryForm summary={plan.summary} onSave={(summary) => actions.editPlan({ summary })} onDone={stop} />
                    ) : plan.summary ? (
                        <Markdown className="planner-md" text={plan.summary} />
                    ) : (
                        <p className="planner-muted">
                            Nothing summarized yet. Ask in the plan's conversation to sum up what is decided.
                        </p>
                    )}
                </section>
                <section className="planner-section">
                    <SectionHead title="Sections" />
                    <ol className="planner-workstreams">
                        {plan.workstreams.map((workstream) => (
                            <SectionCard
                                key={workstream.id}
                                workstream={workstream}
                                current={workstream.id === current?.id}
                                openConversationId={openConversationId}
                                busy={busy}
                                readOnly={readOnly}
                                actions={actions}
                            />
                        ))}
                    </ol>
                    {!readOnly &&
                        (editing === 'add' ? (
                            <AddSectionForm onSave={actions.addSection} onDone={stop} />
                        ) : (
                            <button
                                type="button"
                                className="planner-button planner-add"
                                onClick={() => setEditing('add')}
                                data-testid="planner-add-section"
                            >
                                + Add section
                            </button>
                        ))}
                </section>
            </div>
        </aside>
    )
}

function SectionHead({ title, note, onEdit }: { title: string; note?: string; onEdit?: () => void }) {
    return (
        <div className="planner-section-head">
            <h3 className="planner-section-title">{title}</h3>
            {note && <span className="planner-muted">{note}</span>}
            <span className="planner-spacer" />
            {onEdit && (
                <button type="button" className="planner-link" onClick={onEdit}>
                    Edit
                </button>
            )}
        </div>
    )
}

function SectionCard({
    workstream,
    current,
    openConversationId,
    busy,
    readOnly,
    actions,
}: {
    workstream: Workstream
    current: boolean
    openConversationId: string | null
    busy: boolean
    readOnly: boolean
    actions: CanvasActions
}) {
    const [briefShown, setBriefShown] = useState(false)
    const [editing, setEditing] = useState(false)
    const latest = workstream.conversations[workstream.conversations.length - 1]
    const elsewhere = latest && latest !== openConversationId
    const edit = readOnly ? undefined : () => setEditing(true)
    return (
        <li
            className={`planner-workstream${current ? ' is-current' : ''}`}
            data-status={workstream.status}
            data-testid="planner-section"
        >
            <div className="planner-workstream-head">
                <span className="planner-workstream-title">{workstream.title}</span>
                {workstream.specialist && (
                    <span className="planner-chip" title={workstream.specialist.description}>
                        {workstream.specialist.title}
                    </span>
                )}
                <span className="planner-spacer" />
                <select
                    className="planner-status"
                    data-status={workstream.status}
                    value={workstream.status}
                    disabled={readOnly}
                    aria-label={`Status of ${workstream.title}`}
                    onChange={(event) => actions.setStatus(workstream, event.target.value as Status)}
                >
                    {STATUSES.map((status) => (
                        <option key={status} value={status}>
                            {STATUS_LABEL[status]}
                        </option>
                    ))}
                </select>
            </div>
            {editing ? (
                <SectionForm
                    workstream={workstream}
                    onSave={(fields) => actions.editSection(workstream, fields)}
                    onRemove={() => actions.removeSection(workstream)}
                    onDone={() => setEditing(false)}
                />
            ) : (
                <>
                    {workstream.findings ? (
                        <div onDoubleClick={edit} title={edit ? 'Double-click to edit' : undefined}>
                            <Markdown className="planner-md planner-findings" text={workstream.findings} />
                        </div>
                    ) : (
                        <p className="planner-muted">
                            Empty. Tell the assistant about it in the plan's conversation, write it here, or deep dive.
                        </p>
                    )}
                    {briefShown && <p className="planner-brief">{workstream.brief}</p>}
                    <div className="planner-workstream-actions">
                        <button type="button" className="planner-link" onClick={() => setBriefShown(!briefShown)}>
                            {briefShown ? 'Hide focus' : 'Focus'}
                        </button>
                        {edit && (
                            <button type="button" className="planner-link" onClick={edit} data-testid="planner-edit-section">
                                Edit
                            </button>
                        )}
                        {workstream.findings && workstream.edited_by === 'user' && (
                            <span className="planner-muted">Your edit</span>
                        )}
                        <span className="planner-spacer" />
                        {current && <span className="planner-muted">This deep dive</span>}
                        {elsewhere && (
                            <button type="button" className="planner-button" onClick={() => actions.openConversation(latest)}>
                                Open deep dive
                            </button>
                        )}
                        {!readOnly && (
                            <button
                                type="button"
                                className="planner-button"
                                disabled={busy}
                                onClick={() => actions.deepDive(workstream)}
                                title="Open a conversation focused on this section; what it finds is written back here"
                            >
                                {latest ? 'New deep dive' : 'Deep dive'}
                            </button>
                        )}
                    </div>
                </>
            )}
        </li>
    )
}

// --- the edit forms -------------------------------------------------------------------------------

/**
 * Save / Cancel around a form's fields. A refused save keeps what the person typed: on a conflict the
 * plan is read again behind the form, so saving once more applies their text to the newest version.
 */
function EditForm({
    onSave,
    onDone,
    onRemove,
    removeLabel,
    children,
}: {
    onSave: () => Promise<SaveResult>
    onDone: () => void
    onRemove?: () => Promise<SaveResult>
    removeLabel?: string
    children: ReactNode
}) {
    const [state, setState] = useState<'idle' | 'saving' | 'conflict' | 'failed'>('idle')
    const run = async (action: () => Promise<SaveResult>) => {
        setState('saving')
        const result = await action()
        if (result === 'saved') onDone()
        else setState(result)
    }
    const submit = (event: FormEvent) => {
        event.preventDefault()
        void run(onSave)
    }
    const keys = (event: KeyboardEvent<HTMLFormElement>) => {
        if (event.key === 'Escape') onDone()
        if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) event.currentTarget.requestSubmit()
    }
    return (
        <form className="planner-edit" onSubmit={submit} onKeyDown={keys}>
            {children}
            {state === 'conflict' && (
                <p className="planner-notice" role="alert">
                    The plan changed while you were editing — the assistant may have updated it. Your text is kept;
                    check the plan and save again to use it.
                </p>
            )}
            {state === 'failed' && (
                <p className="planner-notice" role="alert">
                    Could not save. Try again.
                </p>
            )}
            <div className="planner-edit-actions">
                {onRemove && (
                    <button
                        type="button"
                        className="planner-link is-danger"
                        disabled={state === 'saving'}
                        onClick={() => {
                            if (window.confirm(removeLabel ?? 'Remove?')) void run(onRemove)
                        }}
                    >
                        Remove section
                    </button>
                )}
                <span className="planner-spacer" />
                <button type="button" className="planner-button" onClick={onDone}>
                    Cancel
                </button>
                <button type="submit" className="planner-button is-primary" disabled={state === 'saving'}>
                    {state === 'saving' ? 'Saving…' : 'Save'}
                </button>
            </div>
        </form>
    )
}

function Field({ label, children }: { label: string; children: ReactNode }) {
    return (
        <label className="planner-field">
            <span className="planner-field-label">{label}</span>
            {children}
        </label>
    )
}

function PlanForm({
    fields,
    onSave,
    onDone,
}: {
    fields: { title: string; goal: string }
    onSave: (fields: PlanFields) => Promise<SaveResult>
    onDone: () => void
}) {
    const [title, setTitle] = useState(fields.title)
    const [goal, setGoal] = useState(fields.goal)
    return (
        <EditForm onSave={() => onSave({ title: title.trim() || fields.title, goal })} onDone={onDone}>
            <Field label="Title">
                <input className="planner-input" value={title} onChange={(e) => setTitle(e.target.value)} autoFocus />
            </Field>
            <Field label="Goal">
                <textarea className="planner-input" rows={3} value={goal} onChange={(e) => setGoal(e.target.value)} />
            </Field>
        </EditForm>
    )
}

function SummaryForm({
    summary,
    onSave,
    onDone,
}: {
    summary: string
    onSave: (summary: string) => Promise<SaveResult>
    onDone: () => void
}) {
    const [text, setText] = useState(summary)
    return (
        <EditForm onSave={() => onSave(text)} onDone={onDone}>
            <Field label="Summary (markdown)">
                <textarea className="planner-input is-content" rows={8} value={text} onChange={(e) => setText(e.target.value)} autoFocus />
            </Field>
        </EditForm>
    )
}

function SectionForm({
    workstream,
    onSave,
    onRemove,
    onDone,
}: {
    workstream: Workstream
    onSave: (fields: SectionFields) => Promise<SaveResult>
    onRemove: () => Promise<SaveResult>
    onDone: () => void
}) {
    const [title, setTitle] = useState(workstream.title)
    const [brief, setBrief] = useState(workstream.brief)
    const [findings, setFindings] = useState(workstream.findings)
    const save = () => {
        // Only what changed: an untouched field is not the person's edit, and keeps who wrote it.
        const fields: SectionFields = {}
        if (title.trim() && title !== workstream.title) fields.title = title
        if (brief !== workstream.brief) fields.brief = brief
        if (findings !== workstream.findings) fields.findings = findings
        return Object.keys(fields).length ? onSave(fields) : Promise.resolve<SaveResult>('saved')
    }
    return (
        <EditForm
            onSave={save}
            onDone={onDone}
            onRemove={onRemove}
            removeLabel={`Remove “${workstream.title}” from the plan? Its content is deleted; its deep-dive conversations stay in your history.`}
        >
            <Field label="Title">
                <input className="planner-input" value={title} onChange={(e) => setTitle(e.target.value)} />
            </Field>
            <Field label="Focus — what this section should cover">
                <textarea className="planner-input" rows={3} value={brief} onChange={(e) => setBrief(e.target.value)} />
            </Field>
            <Field label="Content (markdown)">
                <textarea
                    className="planner-input is-content"
                    rows={10}
                    value={findings}
                    onChange={(e) => setFindings(e.target.value)}
                    autoFocus
                />
            </Field>
        </EditForm>
    )
}

function AddSectionForm({
    onSave,
    onDone,
}: {
    onSave: (title: string, brief: string) => Promise<SaveResult>
    onDone: () => void
}) {
    const [title, setTitle] = useState('')
    const [brief, setBrief] = useState('')
    return (
        <div className="planner-workstream">
            <EditForm onSave={() => (title.trim() ? onSave(title.trim(), brief) : Promise.resolve('failed'))} onDone={onDone}>
                <Field label="New section">
                    <input
                        className="planner-input"
                        placeholder="e.g. Restaurants"
                        value={title}
                        onChange={(e) => setTitle(e.target.value)}
                        autoFocus
                    />
                </Field>
                <Field label="Focus — what it should cover">
                    <textarea className="planner-input" rows={3} value={brief} onChange={(e) => setBrief(e.target.value)} />
                </Field>
            </EditForm>
        </div>
    )
}
