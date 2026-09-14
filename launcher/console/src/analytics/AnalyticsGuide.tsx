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
                    the project's own conversation records. The <strong>historical and channel tables</strong>{' '}
                    are measurements kept for older chat and for exchanges that never had a chat transcript —
                    messaging channels, scheduled tasks and tool integrations.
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
                </Section>

                <hr />

                <Section title="Historical and channel tables: four views, one grain">
                    <p>
                        Everything here is recorded per exchange. The four tables are views of that, and a panel
                        shows one of them.
                    </p>
                    <Term name="Historical and channel turns">
                        One row per question-and-answer, with its timings, cost and labels. The main table, and
                        where you group to get anything coarser — one row per conversation, per person, per day.
                    </Term>
                    <Term name="Historical and channel model calls">
                        One row per model used in an exchange. The only place <code>model</code> appears, so
                        "what does each model cost" lives here.
                    </Term>
                    <Term name="Historical and channel tool calls">
                        One row per tool used in an exchange. Turns only count how many ran; this says which.
                        Group by <code>tool_group</code> to roll the individual tools up into the system they
                        queried — every <code>crm-*</code> call under <code>crm</code> — or by{' '}
                        <code>tool_category</code> for the coarser internal / external / utility split.
                    </Term>
                    <Term name="Historical and channel annotations">
                        One row per label per exchange. Useful for looking at all the label dimensions at once,
                        and it keeps labels whose conversation has since been deleted.
                    </Term>
                    <p className="analytics-guide-note">
                        Model calls, tool calls and annotations carry no cost or token columns on purpose: an
                        exchange that used three tools would otherwise count its spend three times.
                    </p>
                </Section>

                <hr />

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
                    <p className="analytics-guide-example">Example — one row per conversation, with its main topic</p>
                    <ol>
                        <li>
                            <strong>Add panel → Historical and channel turns</strong>. You get a copy of the
                            turns table, one row per question.
                        </li>
                        <li>
                            Set <strong>group by</strong> to <code>conversation_id</code> — the rows collapse to
                            one per conversation.
                        </li>
                        <li>
                            In the sidebar, keep only the columns you want, such as <code>ann_topic</code>,{' '}
                            <code>estimated_cost</code> and <code>total_tokens</code>.
                        </li>
                        <li>
                            Set <code>ann_topic</code> to be summarised as <em>dominant</em> — the topic most of
                            that conversation's turns were about. Costs and tokens add up on their own.
                        </li>
                        <li>
                            Sort by <code>estimated_cost</code> descending, <strong>rename</strong> the panel, and{' '}
                            <strong>Layout → save as mine</strong>.
                        </li>
                    </ol>
                </Section>

                <hr />

                <Section title="Every historical and channel column">
                    <p className="analytics-guide-note">
                        These are the turn columns. The other three tables carry the identity ones plus a few of
                        their own: <code>model</code> on model calls; <code>tool</code>, <code>tool_group</code>,{' '}
                        <code>tool_category</code>, <code>calls</code> and <code>turn_tool_calls</code> on tool
                        calls — the last being the exchange's total, so you can see one tool's share of it; and
                        on annotations <code>dimension</code>, <code>label</code>, <code>version</code> (which
                        taxonomy produced it) and <code>orphaned</code> (its conversation has since been deleted).
                    </p>
                    <Term name="Who and where">
                        <code>surface</code> is where the exchange happened — the chat UI, a messaging channel or
                        a scheduled task. <code>session_key</code> is the conversation whatever the surface calls
                        it, and <code>conversation_id</code> the chat one — set only for chat.{' '}
                        <code>message_id</code> identifies the single exchange. <code>user_email</code> is who
                        asked. <code>role</code> is their main role for grouping and <code>roles</code> every role
                        they held at the time.
                    </Term>
                    <Term name="When and how long">
                        <code>at</code> is when the question was asked. <code>duration_ms</code> is the whole
                        answer, start to finish. <code>ttft_ms</code> is how long until the first words appeared —
                        usually the number people actually feel. It is blank when an answer produced no text.
                    </Term>
                    <Term name="Size">
                        <code>prompt_tokens</code> is everything sent to the model, including the conversation
                        so far and any tool results, so it grows through a conversation.{' '}
                        <code>completion_tokens</code> is what came back and <code>total_tokens</code> the sum.{' '}
                        <code>cache_read_input_tokens</code> is prompt the provider served from cache — cheaper,
                        and a sign the conversation is reusing context. <code>cache_creation_input_tokens</code>{' '}
                        is what it cost to put context there. <code>reasoning_tokens</code> is private thinking
                        on models that do it, billed but never shown.
                    </Term>
                    <Term name="Cost">
                        <code>estimated_cost</code> is the spend, from the provider's published prices — an
                        estimate, not an invoice. <code>n_requests</code> is how many model calls one exchange
                        took; anything above one means the agent went round again, usually to use a tool.{' '}
                        <code>priced_calls</code> and <code>unpriced_calls</code> split those by whether a price
                        was known, so you can see how much of the cost is guesswork.
                    </Term>
                    <Term name="Tools and labels">
                        <code>tool_call_count</code> is how many tools ran, sub-agents included.{' '}
                        <code>ann_*</code> columns are the exchange's labels, one per dimension the project
                        declared, each from a fixed list.
                    </Term>
                    <Term name="Position and feedback">
                        <code>turn_index</code> is the exchange's place in its conversation, counting from zero,
                        and <code>conv_turns</code> how many it has in total — so <code>turn_index</code> 0 is
                        an opening question. <code>feedback</code> is the rating someone left on that answer, and
                        is blank far more often than not.
                    </Term>
                    <Term name="Its conversation">
                        <code>conv_turns</code> is how many turns the conversation has,{' '}
                        <code>conv_created_at</code> when it was opened, <code>conv_last_interaction_at</code>{' '}
                        when it was last touched, and <code>conv_hidden</code> whether the owner archived it.
                        These describe the conversation, not the turn, so they repeat on every one of its rows —
                        group or filter by them, never add them up. All blank for channel exchanges, which have
                        no conversation record of this kind.
                    </Term>
                </Section>
            </div>
        </dialog>
    )
}
