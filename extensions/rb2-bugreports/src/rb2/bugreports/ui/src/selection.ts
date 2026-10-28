/**
 * Picking the turns a report shares: which turns of the open conversation can be named to the
 * server, and the range rules of the gutter checkboxes (L1's `TurnSelectionApi`).
 *
 * The plugin owns the selected set (it lives in the report's draft), so this module only turns
 * a toggle into the next set and hands the transcript an api whose identity holds while the mode
 * lasts.
 */
import { useMemo, useRef } from 'react'
import { groupTurns, type TimelineItem } from '@ragbits/agui'
import type { TurnSelectionApi } from '@ragbits/agui-react'

/** The most messages one report may name (the server's `message_ids` cap). */
export const MAX_SELECTED = 100

const LABEL_CHARS = 60

/** One turn of the open conversation, as the report flow sees it. */
export interface ReportTurn {
    /** The user message's id, which is what the server stores it under. */
    id: string
    /** 1-based position in the conversation, for "Turn 3". */
    number: number
    /** The user's words, for an accessible name. */
    text: string
    /** `false` for a turn the server cannot name (recorded before it kept message ids). */
    selectable: boolean
}

export function reportTurns(items: readonly TimelineItem[]): ReportTurn[] {
    return groupTurns(items).map((turn, index) => {
        const user = turn.items[0]
        const isUser = user.kind === 'user'
        return {
            id: turn.id,
            number: index + 1,
            text: isUser ? user.text : '',
            selectable: !isUser || user.stored !== false,
        }
    })
}

/**
 * The set after the reader toggled `id`. A range (Shift-click) extends from `anchor` to `id`,
 * adding or removing the whole span as `id` itself would change. Only turns in `order` (the
 * selectable ones, oldest first) can be in the set; a change that would pass `MAX_SELECTED` is
 * refused.
 */
export function toggled(
    order: readonly string[],
    selected: ReadonlySet<string>,
    id: string,
    anchor: string | undefined,
    range: boolean
): ReadonlySet<string> {
    const to = order.indexOf(id)
    if (to < 0) return selected
    const from = anchor === undefined ? -1 : order.indexOf(anchor)
    const span = range && from >= 0 ? order.slice(Math.min(from, to), Math.max(from, to) + 1) : [id]
    const adding = !selected.has(id)
    const next = new Set(selected)
    for (const turn of span) {
        if (adding) next.add(turn)
        else next.delete(turn)
    }
    return next.size > MAX_SELECTED ? selected : next
}

/** The selected ids that still name a selectable turn, oldest first: what a request carries. */
export function orderedSelection(order: readonly string[], selected: ReadonlySet<string>): string[] {
    return order.filter((id) => selected.has(id))
}

export interface TurnSelectionOptions {
    items: readonly TimelineItem[]
    active: boolean
    selected: ReadonlySet<string>
    onChange: (next: ReadonlySet<string>) => void
}

export interface TurnSelection {
    turns: ReportTurn[]
    /** Selectable turn ids, oldest first. */
    order: string[]
    api: TurnSelectionApi
}

/** The gutter api for the open conversation. Its identity holds while `active` and the turns do. */
export function useTurnSelection({ items, active, selected, onChange }: TurnSelectionOptions): TurnSelection {
    const turns = useMemo(() => reportTurns(items), [items])
    const order = useMemo(() => turns.filter((turn) => turn.selectable).map((turn) => turn.id), [turns])
    // The api reads the latest set and callback through refs, so it need not be rebuilt (and every
    // row re-rendered) on each toggle.
    const latest = useRef({ selected, onChange })
    latest.current = { selected, onChange }
    const anchor = useRef<string | undefined>(undefined)
    const api = useMemo<TurnSelectionApi>(() => {
        const byId = new Map(turns.map((turn) => [turn.id, turn]))
        return {
            active,
            isSelectable: (id) => byId.get(id)?.selectable === true,
            describe: (id) => {
                const turn = byId.get(id)
                if (turn === undefined) return 'Include this turn in the report'
                if (!turn.selectable) {
                    return `Turn ${turn.number} cannot be included: it was sent before reports could include messages`
                }
                const words = turn.text.slice(0, LABEL_CHARS)
                return `Include turn ${turn.number} in the report: ${words}`
            },
            onToggle: (id, options) => {
                const next = toggled(order, latest.current.selected, id, anchor.current, options?.range === true)
                anchor.current = id
                if (next !== latest.current.selected) latest.current.onChange(next)
            },
        }
    }, [active, turns, order])
    return { turns, order, api }
}
