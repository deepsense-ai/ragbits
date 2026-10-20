import { useMemo, useRef, useState } from 'react'
import type { LogEntry } from '@ragbits/agui'
import { foldLog, groupTurns, turnOfMessage } from '@ragbits/agui'
import {
    ConversationView,
    type FeedbackApi,
    type MessageActionItem,
    type TurnSelectionApi,
} from '@ragbits/agui-react'
import { scenarioByKey } from '@ragbits/agui/fixtures'

const SCENARIOS = ['text', 'planning', 'thinking', 'demo']
/** The turn the demo treats as one the server cannot address (a legacy turn without a stored id). */
const LEGACY_INDEX = 1

/** Several scenarios as one conversation: the fixtures reuse user ids, so each turn gets its own. */
function conversationLog(): LogEntry[] {
    return SCENARIOS.flatMap((key, index) =>
        (scenarioByKey(key)?.log ?? []).map((entry) =>
            entry.type === 'USER_MESSAGE' ? { ...entry, id: `${entry.id}-${index}` } : entry
        )
    )
}

/** Thumbs that rate nothing: they are only here to show the action beside them. */
const THUMBS: FeedbackApi = { allowUp: true, allowDown: true, categories: [], onRate: () => {} }

/**
 * The turn-selection seam with nothing else around it: the host owns the set, the anchor of a
 * range and the rules (here, one turn that cannot be picked); the timeline draws the checkboxes.
 * The per-answer action starts selection from one answer: `turnOfMessage` names the turn the
 * answer belongs to, so that answer and the request it answers are picked together; a turn the
 * server does not know (`stored: false`) is left alone, like its disabled checkbox.
 */
export function SelectionPage() {
    const items = useMemo(() => foldLog(conversationLog()).items, [])
    const turns = useMemo(() => groupTurns(items), [items])
    const [active, setActive] = useState(true)
    const [thumbs, setThumbs] = useState(true)
    const [selected, setSelected] = useState<ReadonlySet<string>>(() => new Set([turns[turns.length - 1]?.id]))
    const anchor = useRef<string | undefined>(undefined)
    const legacyId = turns[LEGACY_INDEX]?.id

    const api = useMemo<TurnSelectionApi>(() => {
        const selectable = (id: string) => id !== legacyId
        return {
            active,
            isSelectable: selectable,
            describe: (id) =>
                `Include turn ${turns.findIndex((turn) => turn.id === id) + 1} in the selection`,
            onToggle: (id, options) => {
                const ids = turns.map((turn) => turn.id)
                setSelected((held) => {
                    const next = new Set(held)
                    const from = anchor.current === undefined ? -1 : ids.indexOf(anchor.current)
                    const to = ids.indexOf(id)
                    const adding = !held.has(id)
                    const span = options?.range && from >= 0 ? ids.slice(Math.min(from, to), Math.max(from, to) + 1) : [id]
                    for (const turn of span.filter(selectable)) {
                        if (adding) next.add(turn)
                        else next.delete(turn)
                    }
                    return next
                })
                anchor.current = id
            },
        }
    }, [active, legacyId, turns])

    // The answers of the legacy turn, so `isVisible` (asked per answer per render) is a set lookup.
    const legacyMessageIds = useMemo(
        () =>
            new Set(
                (turns[LEGACY_INDEX]?.items ?? []).flatMap((item) =>
                    item.kind === 'text' ? [item.messageId] : []
                )
            ),
        [turns]
    )

    const messageActions = useMemo<MessageActionItem[]>(
        () => [
            {
                id: 'select-turn',
                label: 'Select this turn',
                icon: 'check',
                onSelect: (messageId) => {
                    const turn = turnOfMessage(items, messageId)
                    if (turn === null || !turn.stored || turn.id === legacyId) return
                    anchor.current = turn.id
                    setSelected(new Set([turn.id]))
                    setActive(true)
                },
                isVisible: (messageId) => !legacyMessageIds.has(messageId),
            },
        ],
        [items, legacyId, legacyMessageIds]
    )

    const pick = (ids: string[]) => setSelected(new Set(ids.filter((id) => id !== legacyId)))

    return (
        <article>
            <p className="font-mono text-xs tracking-[0.08em] text-ink-faint uppercase">seam · turn selection</p>
            <h1 className="mt-2 font-serif text-3xl leading-tight font-semibold">Selecting turns</h1>
            <p className="mt-3 max-w-2xl leading-7 text-ink-muted">
                <code className="font-mono text-[13px]">ConversationView</code> draws a checkbox per turn and
                marks the selected turns with the run that answers them; the host owns the set. Shift-click
                extends from the last toggled turn. Turn {LEGACY_INDEX + 1} stands in for a legacy turn the
                server cannot address, so its checkbox is disabled and its answer offers no action. Hover an
                answer: <em>Select this turn</em> beside the thumbs starts selection from that answer, with
                its request.
            </p>
            <div className="mt-6 flex flex-wrap items-center gap-2 text-sm">
                <button type="button" className="rounded-md bg-ink px-3 py-1.5 text-surface" onClick={() => setActive((on) => !on)}>
                    {active ? 'Leave selection mode' : 'Enter selection mode'}
                </button>
                <button type="button" className="rounded-md border border-line px-3 py-1.5" onClick={() => pick(turns.map((turn) => turn.id))}>
                    All
                </button>
                <button type="button" className="rounded-md border border-line px-3 py-1.5" onClick={() => pick(turns.slice(-1).map((turn) => turn.id))}>
                    Last
                </button>
                <button type="button" className="rounded-md border border-line px-3 py-1.5" onClick={() => pick([])}>
                    None
                </button>
                <label className="flex items-center gap-1.5">
                    <input type="checkbox" checked={thumbs} onChange={(event) => setThumbs(event.target.checked)} />
                    Show thumbs
                </label>
                <p className="font-mono text-xs text-ink-faint" aria-live="polite">
                    {selected.size} of {turns.length} turns selected
                </p>
            </div>
            <div className="mt-6 rounded-lg border border-line bg-surface/60 p-4 sm:p-6">
                <ConversationView
                    items={items}
                    selection={api}
                    selected={selected}
                    feedback={thumbs ? THUMBS : undefined}
                    messageActions={messageActions}
                />
            </div>
        </article>
    )
}
