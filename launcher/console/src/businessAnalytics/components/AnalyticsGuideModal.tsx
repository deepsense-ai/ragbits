import { useEffect, useRef } from 'react'
import type { ReactNode } from 'react'

/**
 * What the dashboard measures, in the reader's terms.
 *
 * Deliberately not a schema dump — the payload has five tables and sixty-odd
 * columns, and a list of all of them helps nobody. It covers what is collected
 * (and what is not), the two grains, the columns people actually reach for, and
 * the four things that reliably get misread. Anything else is discoverable by
 * opening a panel.
 */

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="flex flex-col gap-1.5">
      <h3 className="text-sm font-semibold">{title}</h3>
      {children}
    </section>
  )
}

function Term({ name, children }: { name: string; children: ReactNode }) {
  return (
    <p className="text-default-600 text-sm">
      <span className="text-default-800 font-medium">{name}</span> — {children}
    </p>
  )
}

export default function AnalyticsGuideModal({
  isOpen,
  onClose,
}: {
  isOpen: boolean
  onClose: () => void
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    if (isOpen) dialog.current?.showModal()
    else dialog.current?.close()
  }, [isOpen])
  return (
    <dialog
      ref={dialog}
      className="analytics-guide"
      aria-label="About this data"
      onCancel={onClose}
    >
      <button onClick={onClose}>Close</button>
      <h2>About this data</h2>
      <p>
        Historical HostApp chat and ongoing Slack, scheduled-task and MCP
        activity. New Ragbits chat conversations are measured on the console
        Analytics page.
      </p>
      <div>
        <Section title="What is measured">
          <p className="text-default-600 text-sm">
            For retained historical chat and measured Slack, scheduled-task and
            MCP exchanges, this view shows{' '}
            <strong>measurements about that exchange</strong>: how long it took,
            how many tokens it used, what it cost, which tools ran, and a topic
            label.
          </p>
          <p className="text-default-600 text-sm">
            We do <strong>not</strong> store the question or the answer here. No
            message text reaches this dashboard — only numbers and labels from a
            fixed list. Topic labels come from a small model that reads one
            message at a time and picks a single category.
          </p>
        </Section>

        <hr />

        <Section title="Four tables, one grain">
          <p className="text-default-600 text-sm">
            Everything is recorded per exchange. The tables are four views of
            that, and a panel shows one of them.
          </p>
          <Term name="Turns">
            One row per question-and-answer, with its timings, cost and labels.
            The main table, and where you group to get anything coarser — one
            row per conversation, per person, per day.
          </Term>
          <Term name="LLM calls">
            One row per model used in an exchange. The only place{' '}
            <code>model</code> appears, so &quot;what does each model cost
            us&quot; lives here.
          </Term>
          <Term name="Tools">
            One row per tool used in an exchange. Turns only count how many ran;
            this says which. Group by <code>tool_group</code> to roll the
            individual tools up into the system they queried — every{' '}
            <code>hubspot-*</code> call under <code>hubspot</code>, every Slack
            tool under <code>slack</code> — or by <code>tool_category</code> for
            the coarser internal / external / utility split.
          </Term>
          <Term name="Labels">
            One row per label per exchange. Useful for looking at all the label
            dimensions at once, and it keeps labels whose conversation has since
            been deleted.
          </Term>
          <p className="text-default-500 text-sm">
            LLM calls, tools and labels carry no cost or token columns on
            purpose: an exchange that used three tools would otherwise count its
            spend three times.
          </p>
        </Section>

        <hr />

        <hr />

        <Section title="Four things that look like bugs but are not">
          <Term name="A blank cost is not free">
            It means that model had no price available, so the spend is unknown.
            The <code>unpriced_calls</code> column counts those.
          </Term>
          <Term name="A blank label or role means not measured">
            Not &quot;none&quot;. Roles were only recorded from the day we
            started keeping them, and a label is missing whenever the classifier
            could not reach a confident answer. The bar charts hide these rows;
            the tables still show them.
          </Term>
          <Term name="Sensitivity is a chat-only label">
            It is derived from the redaction step, which runs when a chat turn
            is saved and nowhere else — so Slack and scheduled tasks get topic
            and language but never a sensitivity label. Blank there means the
            check never ran, not that nothing was found.
          </Term>
          <Term name="History starts when collection was switched on">
            Anything before that is missing by design, not lost. The status line
            at the top says how much is covered.
          </Term>
        </Section>

        <hr />

        <Section title="Making it your own">
          <p className="text-default-600 text-sm">
            Drag, resize and remove panels freely, add another with{' '}
            <strong>+ Add panel</strong>, rename one by double-clicking its
            title, then <strong>Save</strong> to keep the arrangement for
            yourself. Nothing you do here changes the data — and{' '}
            <strong>Discard changes</strong> puts the layout back.
          </p>
          <p className="text-default-600 text-sm">
            To change what a panel plots, open its <strong>configure</strong>{' '}
            button in the panel&apos;s top-right corner. That is where you
            choose which columns show, what to group or split by, how each
            column is summarised, and how to sort and filter.
          </p>
          <p className="text-default-700 mt-1 text-sm font-medium">
            Example — one row per conversation, with its main topic
          </p>
          <ol className="text-default-600 list-decimal space-y-1 pl-5 text-sm">
            <li>
              <strong>+ Add panel → Turns</strong>. You get a copy of the turns
              table, one row per question.
            </li>
            <li>
              Open <strong>configure</strong> in its top-right corner and{' '}
              <strong>group by</strong> <code>conversation_id</code> — the rows
              collapse to one per conversation.
            </li>
            <li>
              Keep only the columns you want, such as <code>ann_topic</code>,{' '}
              <code>estimated_cost</code> and <code>total_tokens</code>.
            </li>
            <li>
              Set <code>ann_topic</code> to be summarised as <em>dominant</em> —
              the topic most of that conversation&apos;s turns were about. Costs
              and tokens add up on their own.
            </li>
            <li>
              Sort by <code>estimated_cost</code> descending, double-click the
              title to rename it, and <strong>Save</strong>.
            </li>
          </ol>
        </Section>

        <hr />

        <Section title="Every column">
          <p className="text-default-500 text-sm">
            These are the turn columns. The other three tables carry the
            identity ones plus a few of their own: <code>model</code> on LLM
            calls; <code>tool</code>, <code>tool_group</code>,{' '}
            <code>tool_category</code>, <code>calls</code> and{' '}
            <code>turn_tool_calls</code> on tools — the last being the
            exchange&apos;s total, so you can see one tool&apos;s share of it;
            and on labels <code>dimension</code>, <code>label</code>,{' '}
            <code>version</code> (which taxonomy produced it) and{' '}
            <code>orphaned</code> (its conversation has since been deleted).
          </p>
          <Term name="Who and where">
            <code>surface</code> is the chat UI, Slack or a scheduled task.{' '}
            <code>session_key</code> is the conversation whatever the surface
            calls it, and <code>conversation_id</code> the chat one — set only
            for chat. <code>message_id</code> identifies the single exchange.{' '}
            <code>user_email</code> is who asked. <code>role</code> is their
            main role for grouping and <code>roles</code> every role they held
            at the time, including the ones their main role covers.
          </Term>
          <Term name="When and how long">
            <code>at</code> is when the question was asked.{' '}
            <code>duration_ms</code> is the whole answer, start to finish.{' '}
            <code>ttft_ms</code> is how long until the first words appeared —
            usually the number people actually feel. It is blank when an answer
            produced no text at all.
          </Term>
          <Term name="Size">
            <code>prompt_tokens</code> is everything sent to the model,
            including the conversation so far and any tool results, so it grows
            through a conversation. <code>completion_tokens</code> is what came
            back and <code>total_tokens</code> the sum.{' '}
            <code>cache_read_input_tokens</code> is prompt the provider served
            from cache — cheaper, and a sign the conversation is reusing
            context. <code>cache_creation_input_tokens</code> is what it cost to
            put context there. <code>reasoning_tokens</code> is private thinking
            on models that do it, billed but never shown.
          </Term>
          <Term name="Cost">
            <code>estimated_cost</code> is the spend, from the provider&apos;s
            published prices — an estimate, not an invoice.{' '}
            <code>n_requests</code> is how many model calls one exchange took;
            anything above one means the agent went round again, usually to use
            a tool. <code>priced_calls</code> and <code>unpriced_calls</code>{' '}
            split those by whether a price was known, so you can see how much of
            the cost is guesswork.
          </Term>
          <Term name="Tools and labels">
            <code>tool_call_count</code> is how many tools ran, sub-agents
            included. <code>ann_topic</code> is what the exchange was about,
            from a fixed list; <code>ann_language</code> the language it was in;{' '}
            <code>ann_sensitive</code> whether anything was masked before
            storage. Every surface gets topic and language; only chat gets
            sensitivity, for the reason above.
          </Term>
          <Term name="Sensitivity as a number">
            <code>is_sensitive</code> is the same fact you can count: 1
            sensitive, 0 clean, blank when nothing was checked. Summing it
            counts sensitive turns; taking the <em>max</em> over a group answers
            &quot;did anything here touch sensitive data&quot; — which is how a
            conversation gets its own value, and how you can work it out for any
            grouping of your own.
          </Term>
          <Term name="Position and feedback">
            <code>turn_index</code> is the exchange&apos;s place in its
            conversation, counting from zero, and <code>conv_turns</code> how
            many it has in total — so <code>turn_index</code> 0 is an opening
            question. <code>feedback</code> is the thumb someone left on that
            answer, and is blank far more often than not.
          </Term>
          <Term name="Its conversation">
            <code>conv_turns</code> is how many turns the conversation has,{' '}
            <code>conv_created_at</code> when it was opened,{' '}
            <code>conv_last_interaction_at</code> when it was last touched,{' '}
            <code>conv_hidden</code> whether the owner archived it, and{' '}
            <code>conv_has_redacted_turn</code> whether anything in it was
            masked. These describe the conversation, not the turn, so they
            repeat on every one of its rows — group or filter by them, never add
            them up. All blank for Slack and scheduled tasks, which have no
            conversation record of this kind.
          </Term>
        </Section>
      </div>
    </dialog>
  )
}
