import { useState, type FormEvent, type KeyboardEvent, type ReactNode } from 'react'
import { JsonView, Markdown, useCustomRenderer } from '@ragbits/agui-react'
import {
    STATUSES,
    STATUS_LABEL,
    type BreakdownFields,
    type ConversationBreakdown,
    type Section,
    type SectionFields,
    type Status,
} from './api'
import { BreakdownIcon } from './BreakdownCard'

/**
 * How a canvas edit ended: saved, refused because the breakdown moved on meanwhile (`conflict`), refused
 * with a reason (data that does not fit a section's shape, a template's section), or failed.
 */
export type SaveResult = 'saved' | 'conflict' | 'failed' | { refused: string }

export interface CanvasActions {
    /** Start a deep dive: a new conversation focused on the section, writing back into it. */
    deepDive: (section: Section) => void
    /** Open a conversation from history (a section's deep dive, or the breakdown's home). */
    openConversation: (conversationId: string) => void
    setStatus: (section: Section, status: Status) => void
    editBreakdown: (fields: BreakdownFields) => Promise<SaveResult>
    editSection: (section: Section, fields: SectionFields) => Promise<SaveResult>
    addSection: (title: string, brief: string) => Promise<SaveResult>
    removeSection: (section: Section) => Promise<SaveResult>
    close: () => void
}

/**
 * The breakdown canvas: its goal and summary, then a card per section with its status and content.
 * The breakdown's home conversation fills the sections as the person talks with it; the person edits any of it
 * here, and a section that needs more gets a deep dive — a conversation of its own. Docked beside the
 * transcript (an overlay when narrow).
 */
export function BreakdownCanvas({
    data,
    openConversationId,
    busy,
    readOnly,
    overlay,
    actions,
}: {
    data: ConversationBreakdown
    openConversationId: string | null
    busy: boolean
    readOnly: boolean
    overlay: boolean
    actions: CanvasActions
}) {
    const { breakdown, role, section_id } = data
    const done = breakdown.sections.filter((w) => w.status === 'done').length
    const total = breakdown.sections.length
    const current = role === 'deep_dive' ? breakdown.sections.find((w) => w.id === section_id) : undefined
    const [editing, setEditing] = useState<'goal' | 'summary' | 'add' | null>(null)
    const stop = () => setEditing(null)
    return (
        <aside className={`breakdown-canvas${overlay ? ' is-overlay' : ''}`} aria-label="Breakdown" data-testid="breakdown-canvas">
            <header className="breakdown-head">
                <span className="breakdown-head-mark" aria-hidden="true">
                    <BreakdownIcon />
                </span>
                <span className="breakdown-head-text">
                    <span className="breakdown-title">{breakdown.title}</span>
                    <span className="breakdown-muted">
                        {current ? `Deep dive: ${current.title}` : breakdown.template ? breakdown.template.title : 'Breakdown'} · {done}/{total} done
                    </span>
                </span>
                <span className="breakdown-spacer" />
                {role === 'deep_dive' && breakdown.home_conversation_id !== openConversationId && (
                    <button
                        type="button"
                        className="breakdown-button"
                        onClick={() => actions.openConversation(breakdown.home_conversation_id)}
                        title="Open the conversation this breakdown was made in"
                    >
                        Breakdown home
                    </button>
                )}
                <button type="button" className="breakdown-icon" onClick={actions.close} aria-label="Close the breakdown">
                    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                        <path d="M6 6l12 12M18 6L6 18" strokeLinecap="round" />
                    </svg>
                </button>
            </header>
            <div className="breakdown-progress" aria-hidden="true">
                <span style={{ width: total ? `${(100 * done) / total}%` : 0 }} />
            </div>
            <div className="breakdown-body">
                <section className="breakdown-area">
                    <SectionHead title="Goal" onEdit={readOnly || editing === 'goal' ? undefined : () => setEditing('goal')} />
                    {editing === 'goal' ? (
                        <HeadForm
                            fields={{ title: breakdown.title, goal: breakdown.goal }}
                            onSave={(fields) => actions.editBreakdown(fields)}
                            onDone={stop}
                        />
                    ) : breakdown.goal ? (
                        <p className="breakdown-goal">{breakdown.goal}</p>
                    ) : (
                        <p className="breakdown-muted">No goal yet.</p>
                    )}
                </section>
                <section className="breakdown-area">
                    <SectionHead
                        title="Summary"
                        note={breakdown.summary && breakdown.summary_edited_by === 'user' ? 'Your edit' : undefined}
                        onEdit={readOnly || editing === 'summary' ? undefined : () => setEditing('summary')}
                    />
                    {editing === 'summary' ? (
                        <SummaryForm summary={breakdown.summary} onSave={(summary) => actions.editBreakdown({ summary })} onDone={stop} />
                    ) : breakdown.summary ? (
                        <Markdown className="breakdown-md" text={breakdown.summary} />
                    ) : (
                        <p className="breakdown-muted">
                            Nothing summarized yet. Ask in the breakdown's conversation to sum up what is decided.
                        </p>
                    )}
                </section>
                <section className="breakdown-area">
                    <SectionHead title="Sections" />
                    <ol className="breakdown-sections">
                        {breakdown.sections.map((section) => (
                            <SectionCard
                                key={section.id}
                                section={section}
                                current={section.id === current?.id}
                                openConversationId={openConversationId}
                                busy={busy}
                                readOnly={readOnly}
                                actions={actions}
                            />
                        ))}
                    </ol>
                    {!readOnly &&
                        breakdown.extensible &&
                        (editing === 'add' ? (
                            <AddSectionForm onSave={actions.addSection} onDone={stop} />
                        ) : (
                            <button
                                type="button"
                                className="breakdown-button breakdown-add"
                                onClick={() => setEditing('add')}
                                data-testid="breakdown-add-section"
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
        <div className="breakdown-area-head">
            <h3 className="breakdown-area-title">{title}</h3>
            {note && <span className="breakdown-muted">{note}</span>}
            <span className="breakdown-spacer" />
            {onEdit && (
                <button type="button" className="breakdown-link" onClick={onEdit}>
                    Edit
                </button>
            )}
        </div>
    )
}

function SectionCard({
    section,
    current,
    openConversationId,
    busy,
    readOnly,
    actions,
}: {
    section: Section
    current: boolean
    openConversationId: string | null
    busy: boolean
    readOnly: boolean
    actions: CanvasActions
}) {
    const [briefShown, setBriefShown] = useState(false)
    const [editing, setEditing] = useState(false)
    const latest = section.conversations[section.conversations.length - 1]
    const elsewhere = latest && latest !== openConversationId
    const edit = readOnly ? undefined : () => setEditing(true)
    return (
        <li
            className={`breakdown-section${current ? ' is-current' : ''}`}
            data-status={section.status}
            data-testid="breakdown-section"
        >
            <div className="breakdown-section-head">
                <span className="breakdown-section-title">{section.title}</span>
                {section.specialist && (
                    <span className="breakdown-chip" title={section.specialist.description}>
                        {section.specialist.title}
                    </span>
                )}
                <span className="breakdown-spacer" />
                <select
                    className="breakdown-status"
                    data-status={section.status}
                    value={section.status}
                    disabled={readOnly}
                    aria-label={`Status of ${section.title}`}
                    onChange={(event) => actions.setStatus(section, event.target.value as Status)}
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
                    section={section}
                    onSave={(fields) => actions.editSection(section, fields)}
                    onRemove={section.fixed ? undefined : () => actions.removeSection(section)}
                    onDone={() => setEditing(false)}
                />
            ) : (
                <>
                    {section.structure && section.data ? (
                        <div onDoubleClick={edit} title={edit ? 'Double-click to edit' : undefined}>
                            <SectionData section={section} />
                        </div>
                    ) : !section.structure && section.content ? (
                        <div onDoubleClick={edit} title={edit ? 'Double-click to edit' : undefined}>
                            <Markdown className="breakdown-md breakdown-content" text={section.content} />
                        </div>
                    ) : (
                        <p className="breakdown-muted">
                            Empty. Tell the assistant about it in the breakdown's conversation, write it here, or deep dive.
                        </p>
                    )}
                    {briefShown && <p className="breakdown-brief">{section.brief}</p>}
                    <div className="breakdown-section-actions">
                        <button type="button" className="breakdown-link" onClick={() => setBriefShown(!briefShown)}>
                            {briefShown ? 'Hide focus' : 'Focus'}
                        </button>
                        {edit && (
                            <button type="button" className="breakdown-link" onClick={edit} data-testid="breakdown-edit-section">
                                Edit
                            </button>
                        )}
                        {section.content && section.edited_by === 'user' && (
                            <span className="breakdown-muted">Your edit</span>
                        )}
                        <span className="breakdown-spacer" />
                        {current && <span className="breakdown-muted">This deep dive</span>}
                        {elsewhere && (
                            <button type="button" className="breakdown-button" onClick={() => actions.openConversation(latest)}>
                                Open deep dive
                            </button>
                        )}
                        {!readOnly && (
                            <button
                                type="button"
                                className="breakdown-button"
                                disabled={busy}
                                onClick={() => actions.deepDive(section)}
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
 * breakdown is read again behind the form, so saving once more applies their text to the newest version.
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
    const [state, setState] = useState<'idle' | 'saving' | 'conflict' | 'failed' | { refused: string }>('idle')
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
        <form className="breakdown-edit" onSubmit={submit} onKeyDown={keys}>
            {children}
            {state === 'conflict' && (
                <p className="breakdown-notice" role="alert">
                    The breakdown changed while you were editing — the assistant may have updated it. Your text is kept;
                    check the breakdown and save again to use it.
                </p>
            )}
            {typeof state === 'object' && (
                <p className="breakdown-notice" role="alert">
                    {state.refused}
                </p>
            )}
            {state === 'failed' && (
                <p className="breakdown-notice" role="alert">
                    Could not save. Try again.
                </p>
            )}
            <div className="breakdown-edit-actions">
                {onRemove && (
                    <button
                        type="button"
                        className="breakdown-link is-danger"
                        disabled={state === 'saving'}
                        onClick={() => {
                            if (window.confirm(removeLabel ?? 'Remove?')) void run(onRemove)
                        }}
                    >
                        Remove section
                    </button>
                )}
                <span className="breakdown-spacer" />
                <button type="button" className="breakdown-button" onClick={onDone}>
                    Cancel
                </button>
                <button type="submit" className="breakdown-button is-primary" disabled={state === 'saving'}>
                    {state === 'saving' ? 'Saving…' : 'Save'}
                </button>
            </div>
        </form>
    )
}

function Field({ label, children }: { label: string; children: ReactNode }) {
    return (
        <label className="breakdown-field">
            <span className="breakdown-field-label">{label}</span>
            {children}
        </label>
    )
}

function HeadForm({
    fields,
    onSave,
    onDone,
}: {
    fields: { title: string; goal: string }
    onSave: (fields: BreakdownFields) => Promise<SaveResult>
    onDone: () => void
}) {
    const [title, setTitle] = useState(fields.title)
    const [goal, setGoal] = useState(fields.goal)
    return (
        <EditForm onSave={() => onSave({ title: title.trim() || fields.title, goal })} onDone={onDone}>
            <Field label="Title">
                <input className="breakdown-input" value={title} onChange={(e) => setTitle(e.target.value)} autoFocus />
            </Field>
            <Field label="Goal">
                <textarea className="breakdown-input" rows={3} value={goal} onChange={(e) => setGoal(e.target.value)} />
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
                <textarea className="breakdown-input is-content" rows={8} value={text} onChange={(e) => setText(e.target.value)} autoFocus />
            </Field>
        </EditForm>
    )
}

function SectionForm({
    section,
    onSave,
    onRemove,
    onDone,
}: {
    section: Section
    onSave: (fields: SectionFields) => Promise<SaveResult>
    /** Absent for one of the template's own sections, which is never removed. */
    onRemove?: () => Promise<SaveResult>
    onDone: () => void
}) {
    const structured = section.structure !== null
    const [title, setTitle] = useState(section.title)
    const [brief, setBrief] = useState(section.brief)
    const [content, setContent] = useState(structured ? asJson(section.data) : section.content)
    const save = (): Promise<SaveResult> => {
        // Only what changed: an untouched field is not the person's edit, and keeps who wrote it.
        const fields: SectionFields = {}
        if (title.trim() && title !== section.title) fields.title = title
        if (brief !== section.brief) fields.brief = brief
        if (structured) {
            if (content !== asJson(section.data)) {
                let data: unknown
                try {
                    data = JSON.parse(content)
                } catch {
                    return Promise.resolve({ refused: 'The data is not valid JSON.' })
                }
                if (typeof data !== 'object' || data === null || Array.isArray(data)) {
                    return Promise.resolve({ refused: 'The data must be a JSON object.' })
                }
                fields.data = data as Record<string, unknown>
            }
        } else if (content !== section.content) fields.content = content
        return Object.keys(fields).length ? onSave(fields) : Promise.resolve<SaveResult>('saved')
    }
    return (
        <EditForm
            onSave={save}
            onDone={onDone}
            onRemove={onRemove}
            removeLabel={`Remove “${section.title}” from the breakdown? Its content is deleted; its deep-dive conversations stay in your history.`}
        >
            <Field label="Title">
                <input className="breakdown-input" value={title} onChange={(e) => setTitle(e.target.value)} />
            </Field>
            <Field label="Focus — what this section should cover">
                <textarea className="breakdown-input" rows={3} value={brief} onChange={(e) => setBrief(e.target.value)} />
            </Field>
            <Field label={structured ? 'Data (JSON, in the section’s shape)' : 'Content (markdown)'}>
                <textarea
                    className="breakdown-input is-content"
                    rows={10}
                    value={content}
                    onChange={(e) => setContent(e.target.value)}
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
        <div className="breakdown-section">
            <EditForm onSave={() => (title.trim() ? onSave(title.trim(), brief) : Promise.resolve('failed'))} onDone={onDone}>
                <Field label="New section">
                    <input
                        className="breakdown-input"
                        placeholder="e.g. Restaurants"
                        value={title}
                        onChange={(e) => setTitle(e.target.value)}
                        autoFocus
                    />
                </Field>
                <Field label="Focus — what it should cover">
                    <textarea className="breakdown-input" rows={3} value={brief} onChange={(e) => setBrief(e.target.value)} />
                </Field>
            </EditForm>
        </div>
    )
}

// --- structured sections ------------------------------------------------------------------------

function asJson(value: unknown): string {
    return value === null || value === undefined ? '' : JSON.stringify(value, null, 2)
}

/**
 * A structured section's data: drawn by the AG-UI widget its template section names (a plugin's
 * `renderers.custom[widget]`, handed the data as a custom item), or, without one, as fields.
 */
function SectionData({ section }: { section: Section }) {
    const name = section.structure?.widget ?? undefined
    const Widget = useCustomRenderer(name)
    if (Widget && name) {
        return (
            <div className="breakdown-widget">
                <Widget item={{ kind: 'custom', key: `breakdown-section:${section.id}`, name, data: section.data }} />
            </div>
        )
    }
    return <DataFields value={section.data} schema={section.structure?.schema} />
}

type JsonSchema = { title?: string; properties?: Record<string, JsonSchema> }

function DataFields({ value, schema }: { value: unknown; schema?: JsonSchema }) {
    if (typeof value !== 'object' || value === null || Array.isArray(value)) return <DataValue value={value} />
    return (
        <dl className="breakdown-fields">
            {Object.entries(value as Record<string, unknown>).map(([key, item]) => (
                <div key={key} className="breakdown-fields-row">
                    <dt>{schema?.properties?.[key]?.title ?? key}</dt>
                    <dd>
                        <DataValue value={item} />
                    </dd>
                </div>
            ))}
        </dl>
    )
}

function DataValue({ value }: { value: unknown }) {
    if (value === null || value === undefined || value === '') return <span className="breakdown-muted">—</span>
    if (typeof value !== 'object') return <span>{String(value)}</span>
    const rows = Array.isArray(value) ? value : null
    if (rows && rows.length && rows.every((row) => typeof row === 'object' && row !== null && !Array.isArray(row))) {
        const columns = [...new Set(rows.flatMap((row) => Object.keys(row as object)))]
        return (
            <table className="breakdown-table">
                <thead>
                    <tr>
                        {columns.map((column) => (
                            <th key={column}>{column}</th>
                        ))}
                    </tr>
                </thead>
                <tbody>
                    {rows.map((row, index) => (
                        <tr key={index}>
                            {columns.map((column) => (
                                <td key={column}>
                                    <DataValue value={(row as Record<string, unknown>)[column]} />
                                </td>
                            ))}
                        </tr>
                    ))}
                </tbody>
            </table>
        )
    }
    if (rows && rows.every((row) => typeof row !== 'object' || row === null)) return <span>{rows.join(', ')}</span>
    return <JsonView value={value} />
}
