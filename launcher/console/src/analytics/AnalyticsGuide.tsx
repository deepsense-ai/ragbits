/**
 * "About this data": what the analytics page measures, in the reader's terms.
 *
 * Deliberately not a schema dump — the page has eight tables and well over a hundred columns, and a
 * list of all of them helps nobody. It covers what is collected (and what is not), the grains, the
 * columns people actually reach for, and the things that reliably get misread. Anything else is
 * discoverable by opening a panel.
 *
 * A native `<dialog>`, shown modally where the platform can (`showModal` puts it in the top layer
 * with a backdrop and keeps focus inside) and by its `open` attribute where it cannot. The focus
 * hook covers the second case and returns focus to the trigger in both. Escape and a click on the
 * backdrop both close it; those decisions stay here, with the state.
 */
import { useEffect, type ReactNode, type RefObject } from 'react'
import { useDialogFocus } from '../console/useDialogFocus'
import { describedDatasets } from './datasets'

function Section({ title, children }: { title: string; children: ReactNode }) {
    return (
        <section className="analytics-guide-section">
            <h3>{title}</h3>
            {children}
        </section>
    )
}

function Term({ name, children }: { name: string; children: ReactNode }) {
    return (
        <p className="analytics-guide-term">
            <span>{name}</span> — {children}
        </p>
    )
}

/**
 * The loaded project's application datasets, as the application describes them. Read when the guide
 * renders, so it follows whichever project the dashboard last loaded — nothing here names a dataset.
 */
function DatasetsSection() {
    const datasets = describedDatasets()
    if (datasets.length === 0) {
        return (
            <Section title="Application datasets">
                <p>This project declares no datasets of its own.</p>
            </Section>
        )
    }
    return (
        <Section title="Application datasets">
            <p>Each is answered by the project's application, bounded by what it declares.</p>
            {datasets.map((dataset) => (
                <div key={dataset.id} className="analytics-guide-dataset">
                    <Term name={dataset.title}>{dataset.description || <code>{dataset.id}</code>}</Term>
                    {dataset.columns.some((column) => column.description) && (
                        <ul>
                            {dataset.columns
                                .filter((column) => column.description)
                                .map((column) => (
                                    <li key={column.name}>
                                        <code>{column.name}</code> — {column.description}
                                    </li>
                                ))}
                        </ul>
                    )}
                </div>
            ))}
        </Section>
    )
}

export function AnalyticsGuide({ open, onClose }: { open: boolean; onClose: () => void }) {
    const focus = useDialogFocus(open)
    useEffect(() => {
        const dialog = focus.current as HTMLDialogElement | null
        if (!dialog) return
        if (open) {
            if (typeof dialog.showModal === 'function') {
                if (!dialog.open) dialog.showModal()
            } else dialog.open = true
        } else if (dialog.open) {
            if (typeof dialog.close === 'function') dialog.close()
            else dialog.open = false
        }
    }, [open, focus])
    return (
        <dialog
            ref={focus as RefObject<HTMLDialogElement | null>}
            className="analytics-guide"
            aria-label="About this data"
            tabIndex={-1}
            // The platform's own Escape on a modal dialog.
            onCancel={(event) => {
                event.preventDefault()
                onClose()
            }}
            // Escape where the dialog is not modal, and so gets no `cancel`.
            onKeyDown={(event) => {
                if (event.key === 'Escape') {
                    event.stopPropagation()
                    onClose()
                }
            }}
            // A click that lands on the dialog element itself is on the backdrop: the content box
            // below is what receives every click inside.
            onClick={(event) => {
                if (event.target === event.currentTarget) onClose()
            }}
        >
            <div className="analytics-guide-body">
                <div className="analytics-guide-head">
                    <h2>About this data</h2>
                    <button type="button" className="btn" onClick={onClose}>
                        Close
                    </button>
                </div>
                <p className="analytics-guide-lead">
                    Two kinds of data share this page. The <strong>project tables</strong> are read live from
                    the project's own conversation records. <strong>Application datasets</strong> are tables
                    the project's application declares and answers itself — described below in its own words.
                </p>

                <Section title="What is measured">
                    <p>
                        Every table holds <strong>measurements about an exchange</strong>: how long it took, how
                        many tokens it used, what it cost, which tools ran, and which labels it was given.
                    </p>
                    <p>
                        No message text reaches this page — only numbers, identifiers and labels from a fixed
                        list. Labels come from annotation dimensions the project's developer declared, and each
                        appears as an <code>ann_&lt;dimension&gt;</code> column.
                    </p>
                </Section>

                <hr />

                <Section title="Project tables">
                    <p>These are read from the project's live records on every load. Each has its own grain.</p>
                    <Term name="Conversations">
                        One row per conversation. The grain to open on for money and volume: every measure —{' '}
                        <code>cost_usd</code>, <code>total_tokens</code>, <code>turns</code>,{' '}
                        <code>tool_calls</code> — is additive, so grouping cannot double-count. Each dimension's
                        primary label is its own <code>ann_*</code> column, which is enough for "cost by topic".
                    </Term>
                    <Term name="Conversation turns">
                        One row per turn: reported and billed token counts, messages, cost and{' '}
                        <code>duration_ms</code> on one grain. <code>failed</code> counts a turn that errored;{' '}
                        <code>unharvested</code> a turn whose reply was delivered but whose usage was never
                        captured — kept apart because the user saw a fine answer.
                    </Term>
                    <Term name="Annotations">
                        One row per label of one dimension of one conversation. <code>role</code> says whether
                        the label is the dimension's <code>main</code> one, an <code>additional</code> one, or{' '}
                        <code>seen_only</code> — carried at some earlier turn and no longer. Filter by role to
                        choose a population; "ever touched" is strictly larger than "currently". The{' '}
                        <code>conv_*</code> and <code>dim_*</code> columns describe the conversation and repeat
                        on every one of its rows: group or filter by them, never add them up.
                    </Term>
                    <Term name="Subagent activity">
                        One row per sub-agent invoked in a turn, unique per conversation, turn and sub-agent.
                        Count rows to see which sub-agents do the work.
                    </Term>
                    <Term name="Sub-agent runs">
                        One row per run of a declared sub-agent, nested runs included (<code>depth</code> 1 and
                        deeper). <code>outcome</code> is <code>completed</code>, <code>failed</code> or{' '}
                        <code>cancelled</code> — the turn ended with the run still going. Average{' '}
                        <code>failed</code> for a failure rate and <code>duration_ms</code> for latency; a
                        cancelled run, or one recorded before runs were timed, has no duration.
                    </Term>
                    <Term name="Spend by purpose">
                        One row per turn and call purpose: the model calls a turn made, split by what each was
                        for. <code>answer</code> is the agent's own run; <code>compaction</code>, a title or a
                        sub-agent are what the turn cost besides it. Sum <code>cost_usd</code> by{' '}
                        <code>purpose</code> to see where the money goes.
                    </Term>
                </Section>

                <hr />

                <DatasetsSection />

                <Section title="Things that look like bugs but are not">
                    <Term name="A blank cost is not free">
                        It means no price was available for that model, so the spend is unknown. The{' '}
                        <code>unpriced_calls</code> column counts those; the status line says how many.
                    </Term>
                    <Term name="Reported and billed tokens differ">
                        <code>input_tokens</code> and <code>output_tokens</code> are what the model reported;{' '}
                        <code>billed_*</code> are what the provider charged, which separates cached and
                        cache-write tokens. Neither is wrong.
                    </Term>
                    <Term name="Latency ships as two numbers">
                        <code>latency_ms_total</code> and <code>latency_samples</code>, never a mean, so a
                        panel grouped by anything can compute the correctly weighted average as{' '}
                        <em>sum of total ÷ sum of samples</em>. An average of stored averages is wrong whenever
                        the groups did different amounts of work.
                    </Term>
                    <Term name="A blank label or role means not measured">
                        Not "none". A label is missing whenever the classifier could not reach a confident
                        answer, and roles were only recorded from the day they started being kept.
                    </Term>
                    <Term name="An inexact time is a stand-in">
                        On annotations, <code>time_exact</code> is 0 when <code>at</code> is the dimension's
                        last-write time standing in for an earlier turn that can no longer be identified.
                        Filter those out when charting a trend; keep them when measuring drift.
                    </Term>
                    <Term name="History starts when collection was switched on">
                        Anything before that is missing by design, not lost. The status line at the top says how
                        much is covered, and warns when a scan was truncated.
                    </Term>
                </Section>

                <hr />

                <Section title="Making it your own">
                    <p>
                        Drag, resize and remove panels freely, add another with <strong>Add panel</strong>, and{' '}
                        <strong>rename</strong> one from its heading. Nothing you do here changes the data.{' '}
                        <strong>Discard changes</strong> puts the layout you started from back.
                    </p>
                    <p>
                        Under <strong>Layout</strong>, <strong>save as mine</strong> keeps the arrangement for
                        you alone (Ctrl/Cmd-S does the same), and <strong>save for the project</strong> publishes
                        it as the starting point for every operator without a layout of their own. The{' '}
                        <strong>layout</strong> selector switches between yours, the project's and the shipped
                        panels without saving anything.
                    </p>
                    <p>
                        To change what a panel plots, open its configuration sidebar from the panel's own
                        control, or use the <strong>group by</strong> and <strong>split by</strong> fields above
                        it. The sidebar is where you choose which columns show, how each is summarised, and how
                        to sort and filter.
                    </p>
                    <p className="analytics-guide-example">Example — one row per conversation, most expensive first</p>
                    <ol>
                        <li>
                            <strong>Add panel → Conversation turns</strong>. You get a copy of the turns table,
                            one row per turn.
                        </li>
                        <li>
                            Set <strong>group by</strong> to <code>conversation_id</code> — the rows collapse to
                            one per conversation.
                        </li>
                        <li>
                            In the sidebar, keep only the columns you want, such as <code>cost_usd</code>,{' '}
                            <code>total_tokens</code> and <code>duration_ms</code>. Costs and tokens add up on
                            their own.
                        </li>
                        <li>
                            Sort by <code>cost_usd</code> descending, <strong>rename</strong> the panel, and{' '}
                            <strong>Layout → save as mine</strong>.
                        </li>
                    </ol>
                </Section>

            </div>
        </dialog>
    )
}
