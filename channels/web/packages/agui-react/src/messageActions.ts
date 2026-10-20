/**
 * The per-message actions seam ConversationView renders against.
 *
 * A host (or a widget plugin) that wants one more button beside the thumbs under a finished
 * assistant answer — "report this", "copy as markdown", "pin" — passes `messageActions`. Unlike
 * feedback it is a list, so any number of features can add theirs, and it needs no feedback
 * wiring: the area renders when there is either.
 *
 * Keep each action's identity stable across renders (build the items once, not on every
 * render): a row re-renders only when the actions visible on ITS answer change — a different
 * object, or `isVisible` answering differently — so a change to one message re-renders that row
 * and not the transcript. The array around them may be rebuilt freely.
 */
import type { ReactElement } from 'react'
import type { IconName } from './components/Icon'

export interface MessageActionItem {
    /** Stable, and unique within the array the view is given (the widget namespaces each plugin's). */
    id: string
    /** The accessible name and the tooltip. Also the button's text when there is no icon. */
    label: string
    /** An icon of the library's own set (`IconName`), or an element to draw instead. */
    icon?: IconName | ReactElement
    /** The reader pressed the action on the answer with this assistant message id. */
    onSelect: (messageId: string) => void
    /** `false` hides the action on that answer. Called for every finished answer on every render
     *  of the view: keep it a cheap (O(1)) pure function of the id. Default: visible. */
    isVisible?: (messageId: string) => boolean
}
