/**
 * The turn-selection seam ConversationView renders against.
 *
 * A host that wants the reader to pick turns of the transcript (to share, export, report, quote)
 * passes `selection` and `selected`: a checkbox appears at the head of every turn, a click anywhere
 * in a turn (its question or the run that answers it, outside the controls in them) toggles it as
 * the checkbox does, the selected turns are marked together with that run, and the host owns the
 * set.
 * A turn is named by its user item's id (`groupTurns` in `@ragbits/agui`).
 *
 * Like `FeedbackApi`, this holds only what is stable for the life of the host's selection mode —
 * keep the object's identity across renders, and read the set from `selected`, which travels
 * separately and is indexed per row: toggling one turn re-renders that turn, not the transcript.
 * Omit it, or set `active` false, and the timeline renders exactly as it does without the seam.
 */
export interface TurnSelectionApi {
    /** The gutter checkboxes render. */
    active: boolean
    /**
     * The reader toggled a turn. `range` is set for a Shift-click (on the checkbox or anywhere in
     * the turn) or Shift+Space: extend from the last toggled turn. The host owns the set and the range logic (it knows the order).
     */
    onToggle: (turnId: string, options?: { range?: boolean }) => void
    /** `false` shows a disabled checkbox, and a click in the turn picks nothing (a turn the server
     *  cannot address). A turn whose id the
     *  client made up (`Turn.stored` false in `groupTurns`) is never selectable, whatever this says;
     *  this narrows the rest. Default: every stored turn. Read per row, so keep it a pure function
     *  of the id. */
    isSelectable?: (turnId: string) => boolean
    /** The checkbox's accessible name. Default: the turn's own words. */
    describe?: (turnId: string) => string
}
