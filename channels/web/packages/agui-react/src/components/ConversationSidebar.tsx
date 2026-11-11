/**
 * ConversationSidebar — opt-in, self-contained history panel.
 *
 * Purely additive: apps that don't render it lose nothing. Give it a
 * HistoryClient and it lists the server's conversations (latest first),
 * highlights the active one, and reports selection upward — loading the
 * picked conversation into a store stays the host's job:
 *
 *   <ConversationSidebar
 *       client={new HistoryClient({ baseUrl })}
 *       activeId={threadId}
 *       refreshKey={`${threadId}:${status}`}   // refetch when a turn lands
 *       onSelect={(id) => …}
 *       onNew={() => …}
 *   />
 *
 * Styling follows the library contract: semantic `agui-sidebar-*` classes,
 * all visuals in styles/base.css, overridable by themes.
 */
import {
    Fragment,
    useCallback,
    useEffect,
    useId,
    useLayoutEffect,
    useRef,
    useState,
    type CSSProperties,
    type ReactNode,
} from 'react'
import { createPortal } from 'react-dom'
import { HoverTip, useHoverTip } from './HoverTip'
import { Icon } from './Icon'
import { defaultDependentsCopy, type DependentsCopy } from './dependentsCopy'
import {
    MAX_THREAD_INDENT,
    nestedCount,
    parentIds,
    threadHolds,
    threadRows,
    type ConversationThread,
} from './conversationThreads'
import type { ConversationTitleRenderer } from '../registry'
import {
    HistoryApiError,
    MAX_TITLE_LENGTH,
    SECTION_ACTIONS,
    type ConversationListing,
    type ConversationSection,
    type ConversationSummary,
    type DependentConversation,
    type DependentsListing,
    type HistoryClient,
    type SectionAction,
} from '@ragbits/agui'

/** What a row's menu may offer, and what its delete confirmation says. The owned list may do all
 *  three; a server-contributed section only what its `actions` name. */
interface RowScope {
    actions: ReadonlySet<SectionAction>
    deleteHint: string | null
}

const OWNED_SCOPE: RowScope = { actions: new Set(SECTION_ACTIONS), deleteHint: null }

/** How many dependents' titles the confirmation lists before saying "and N more". */
const LISTED_DEPENDENTS = 3

/** How long the armed delete waits for the server to say what it would take along before the plain
 *  delete stands. An answer that arrives later still brings the question back. */
const DEPENDENTS_PATIENCE_MS = 5000

/** A refused erase whose reason the server did not give. Nothing was deleted. */
const ERASE_REFUSED = 'Nothing was deleted: a related conversation cannot be deleted together with this one.'

/** A refused erase because the dependents changed since the owner was shown them. Nothing was
 *  deleted; the confirmation now lists the new set, unticked. */
const DEPENDENTS_CHANGED = 'Nothing was deleted: the related conversations changed. Check the list and confirm again.'

/** What the server said the armed delete would also take along. While `asking`, the confirmation
 *  waits for the answer; `none` (no dependents, asking failed, or it took too long) leaves the plain
 *  delete. */
type DependentsAnswer =
    | { id: string; status: 'asking' }
    | { id: string; status: 'ready'; listing: DependentsListing }
    | { id: string; status: 'none' }

/** Which row to ask about, and, when asking again after a refused erase, the set that was refused. */
interface DependentsQuestion {
    id: string
    refused?: DependentsListing
}

/** Where a reader's choice to fold a collapsible section is remembered, per section id. Every
 *  access is guarded: storage can be absent or throw (a sandboxed iframe, a private window), and
 *  the sidebar must then simply forget the choice when it unmounts. */
const sectionKey = (id: string): string => `agui.sidebarSection.${id}.collapsed`

function readSectionChoice(id: string): boolean | null {
    try {
        const stored = localStorage.getItem(sectionKey(id))
        return stored === '1' ? true : stored === '0' ? false : null
    } catch {
        return null
    }
}

function writeSectionChoice(id: string, collapsed: boolean): void {
    try {
        localStorage.setItem(sectionKey(id), collapsed ? '1' : '0')
    } catch {
        /* not persisted; the in-memory choice still holds for this mount */
    }
}

/** What storage remembers for each collapsible section that has a remembered choice. */
function storedFolds(sections: ConversationSection[]): Record<string, boolean> {
    const stored: Record<string, boolean> = {}
    for (const section of sections) {
        if (!section.collapsible) continue
        const choice = readSectionChoice(section.id)
        if (choice !== null) stored[section.id] = choice
    }
    return stored
}

/** Where a reader's choice to fold the conversations nested under a parent is remembered (ADR 0261),
 *  per parent id; guarded like a section's. Unremembered, a parent shows its children. */
const threadKey = (id: string): string => `agui.sidebarThread.${id}.collapsed`

function readThreadChoice(id: string): boolean | null {
    try {
        const stored = localStorage.getItem(threadKey(id))
        return stored === '1' ? true : stored === '0' ? false : null
    } catch {
        return null
    }
}

function writeThreadChoice(id: string, collapsed: boolean): void {
    try {
        localStorage.setItem(threadKey(id), collapsed ? '1' : '0')
    } catch {
        /* not persisted; the in-memory choice still holds for this mount */
    }
}

/** What storage remembers for each parent in the listing, wherever it is listed. */
function storedThreadFolds(listing: ConversationListing): Record<string, boolean> {
    const stored: Record<string, boolean> = {}
    const lists = [listing.conversations, ...listing.sections.map((section) => section.conversations)]
    for (const id of lists.flatMap(parentIds)) {
        const choice = readThreadChoice(id)
        if (choice !== null) stored[id] = choice
    }
    return stored
}

/** Where a row sits in its list's threads: how deep, and — for a row with rows nested under it —
 *  its fold. `threaded` is whether the list nests at all, so its rows keep one title column. */
interface RowNesting {
    depth: number
    threaded: boolean
    fold: { collapsed: boolean; held: boolean; count: number } | null
}

const TOP_LEVEL: RowNesting = { depth: 0, threaded: false, fold: null }

const NO_LISTING: ConversationListing = { conversations: [], sections: [] }

/** The two lists the sidebar always has, foldable like a server section and remembered the same
 *  way; prefixed so a server section can never share their storage key. */
const OWNED_FOLD = 'agui:owned'
const SHARED_FOLD = 'agui:shared'
const builtInFolds = (): Record<string, boolean> => {
    const stored: Record<string, boolean> = {}
    for (const id of [OWNED_FOLD, SHARED_FOLD]) {
        const choice = readSectionChoice(id)
        if (choice !== null) stored[id] = choice
    }
    return stored
}

/** A row still answering, in the same register as the shared mark: a mark, not a word. The label
 *  carries the fact for a reader who cannot see the animation. */
const answeringMark = (
    <span className="agui-sidebar-answering" aria-label="still answering" role="img">
        &#9679;
    </span>
)

export interface ConversationSidebarProps {
    client: HistoryClient
    /** The conversation currently open (threadId), if any. */
    activeId?: string | null
    /** Change to trigger a refetch (e.g. when a run finishes). */
    refreshKey?: string
    /** Conversations answering right now somewhere other than the screen, marked so a writer who
     *  started several can see which are still working. The host owns the set; the bar only shows it. */
    busyIds?: readonly string[]
    onSelect: (conversationId: string) => void
    onNew?: () => void
    /**
     * Enables the per-item delete action (opt-in, like `onNew`). Called after the
     * server confirmed the erasure — the host resets its store when the deleted
     * conversation is the open one.
     */
    onDeleted?: (conversationId: string) => void
    /**
     * Enables the per-item rename action (opt-in, like `onDeleted`). Called after the
     * server confirmed the rename, in case the host wants to sync the title elsewhere
     * (e.g. the browser tab title).
     */
    onRenamed?: (conversationId: string, title: string) => void
    /**
     * Enables the per-item share action on conversations the caller OWNS (opt-in, like `onRenamed`).
     * The host opens its own share UI for the conversation — the sidebar only surfaces the button.
     * Conversations shared *with* the caller never get it: they are read-only, and the split below
     * lists them separately without any management affordance.
     */
    onShare?: (conversationId: string, title: string | null) => void
    /**
     * Words the "also delete the related conversations?" question shown when the conversation being
     * deleted has dependents (conversations an extension derived from it, such as report excerpts).
     * Defaults to `defaultDependentsCopy`, which words the kinds the lib ships and is generic
     * otherwise; a product passes its own to say who it is shared with.
     */
    describeDependents?: (dependents: readonly DependentConversation[]) => DependentsCopy
    /** How a title reads (`AguiRenderers.conversationTitle`); plain text when absent. */
    Title?: ConversationTitleRenderer
}

/** Where an open actions menu is pinned, in viewport coordinates. */
interface MenuState {
    id: string
    /** Set when the menu hangs below its trigger, `bottom` when it flips above. */
    top: number | null
    bottom: number | null
    /** Distance from the viewport's right edge, so the menu stays right-aligned to the trigger. */
    right: number
}

/** Roughly what the menu occupies: three items and its padding. Only used to decide which way it
 *  opens — a wrong guess costs a flip, never a clipped menu. */
const MENU_HEIGHT_ESTIMATE = 120

/** Whether two pins put the menu in the same place — so a repin that moved nothing renders
 *  nothing. */
const samePin = (a: MenuState, b: MenuState): boolean =>
    a.id === b.id &&
    a.top === b.top &&
    a.bottom === b.bottom &&
    a.right === b.right

/** Pin the menu to the trigger, flipping above it when the space below is too small.
 *
 *  Viewport coordinates and a portal, rather than `position: absolute` inside the row: the rail's
 *  list is an `overflow-y: auto` scroll container, so a menu laid out inside it is clipped by the
 *  list's own height — with a single conversation the list is one row tall, and the menu became a
 *  thing you had to scroll to reach. */
function pinnedTo(trigger: HTMLElement, id: string): MenuState {
    const rect = trigger.getBoundingClientRect()
    const spaceBelow = window.innerHeight - rect.bottom
    const flip = spaceBelow < MENU_HEIGHT_ESTIMATE && rect.top > spaceBelow
    return {
        id,
        top: flip ? null : rect.bottom + 4,
        bottom: flip ? window.innerHeight - rect.top + 4 : null,
        right: Math.max(8, window.innerWidth - rect.right),
    }
}

export function ConversationSidebar({
    client,
    activeId,
    refreshKey,
    busyIds,
    onSelect,
    onNew,
    onDeleted,
    onRenamed,
    onShare,
    describeDependents = defaultDependentsCopy,
    Title,
}: ConversationSidebarProps) {
    const [listing, setListing] = useState<ConversationListing>(NO_LISTING)
    const { conversations, sections } = listing
    // The reader's folds, ahead of the server's default: what storage remembers, read once when the
    // listing loads rather than on every render, overlaid by what they choose in this mount
    // (`writeSectionChoice` makes that outlive it).
    const [folds, setFolds] = useState<Record<string, boolean>>(builtInFolds)
    // The same for each parent's nested rows (ADR 0261): remembered choices, read when the listing
    // loads, under the ones made in this mount.
    const [threadFolds, setThreadFolds] = useState<Record<string, boolean>>({})
    // Section and conversation ids are the server's and the client's strings, so DOM ids for
    // `aria-controls`/`aria-describedby` are built from this instance's own prefix instead: a
    // section's by its position, the delete confirmation's texts by being the only ones (one row is
    // armed at a time).
    const domId = useId()
    const deleteHintId = `${domId}-delete-hint`
    const deleteAskingId = `${domId}-delete-asking`
    const deleteRelatedId = `${domId}-delete-related`
    const deleteConsequenceId = `${domId}-delete-consequence`
    // A row change applies to the owned list and to every section, so a section's rows are edited
    // by the same code as any other row.
    const mapRows = (
        change: (rows: ConversationSummary[]) => ConversationSummary[]
    ) =>
        setListing((current) => ({
            conversations: change(current.conversations),
            sections: current.sections.map((section) => ({
                ...section,
                conversations: change(section.conversations),
            })),
        }))
    const [error, setError] = useState<string | null>(null)
    // Two-step confirm: the first click arms this id, the second deletes.
    // Closing the menu disarms, so a stray click never destroys anything.
    const [confirmingId, setConfirmingId] = useState<string | null>(null)
    // Arming a delete asks the server what it would also take along (the effect below); a refused
    // erase asks again. Keyed by id so an answer is never shown against another row.
    const [question, setQuestion] = useState<DependentsQuestion | null>(null)
    const [dependents, setDependents] = useState<DependentsAnswer | null>(null)
    // The owner's answer to "also delete them?"; always starts unticked.
    const [alsoDelete, setAlsoDelete] = useState(false)
    // The delete in flight, so a second click cannot send it twice.
    const [deletingId, setDeletingId] = useState<string | null>(null)
    // Bumped to reload the listing through the effect that loads it, so every load shares its guard.
    const [reloads, setReloads] = useState(0)
    // Rename has no confirm step (not destructive) — editingId just tracks which row's
    // title is currently an editable input, draftTitle its in-progress value.
    const [editingId, setEditingId] = useState<string | null>(null)
    const [draftTitle, setDraftTitle] = useState('')
    // The open actions menu: which row it belongs to, and where on the viewport to pin it. At most
    // one, so opening a second closes the first. Share/rename/delete used to sit in the row itself,
    // three glyphs wide, and left the title almost nothing to be read in; behind one trigger they
    // cost a single glyph.
    const [menu, setMenu] = useState<MenuState | null>(null)
    const menuId = menu?.id ?? null
    // Two nodes make up "inside the menu": the trigger's wrapper, and the panel — which is
    // portalled onto document.body, so DOM containment has to be asked of both.
    const menuRef = useRef<HTMLDivElement | null>(null)
    const menuPanelRef = useRef<HTMLDivElement | null>(null)
    // Per-row trigger elements: closing a menu with Escape must put focus back on the button
    // that opened it, not drop it to the document.
    const triggerRefs = useRef(new Map<string, HTMLButtonElement>())
    // "Alice · 27 Oct" opens beside the row on hover, the same way a connection's description
    // does in the panel below — see HoverTip for why it is a portal and not an in-row line.
    const { tip, bind: bindTip, close: closeTip } = useHoverTip()

    // Stable, so the dismiss listener below can depend on it without being rebound each render.
    const closeMenu = useCallback(() => {
        setMenu(null)
        // A menu that closes abandons any delete it had armed: a confirmation must not
        // survive out of sight and fire on the next visit to the row.
        setConfirmingId(null)
    }, [])

    // Anywhere outside the open menu dismisses it — pointerdown rather than click, so the menu
    // is gone before whatever was pressed reacts, and in the capture phase, so it still fires
    // for a target whose own handler stops propagation.
    useEffect(() => {
        if (menuId === null) return
        const dismiss = (event: Event) => {
            const target = event.target as Node
            if (
                !menuRef.current?.contains(target) &&
                !menuPanelRef.current?.contains(target)
            ) {
                closeMenu()
            }
        }
        // The panel is pinned to viewport coordinates taken when it opened, so anything that moves
        // its row — the list scrolling under it, the window resizing — would leave it stranded
        // beside the wrong row. Closing is the honest answer, and the cheap one.
        //
        // Only a scroll that actually moves *this* row counts, though. The listener is
        // capture-phase because scroll does not bubble, which means it hears every scroll in the
        // page — including the transcript scrolling itself down as a reply streams, which closed
        // the menu the moment the agent said anything. So it asks whether the scrolled node
        // contains the trigger: the document does (it contains everything), the message list
        // does not.
        const closeIfItMoved = (event: Event) => {
            const trigger = triggerRefs.current.get(menuId)
            if (trigger === undefined) return closeMenu() // the row is gone; so is its menu
            if (event.target instanceof Node && event.target.contains(trigger)) {
                closeMenu()
            }
        }
        document.addEventListener('pointerdown', dismiss, true)
        window.addEventListener('scroll', closeIfItMoved, true)
        window.addEventListener('resize', closeMenu)
        return () => {
            document.removeEventListener('pointerdown', dismiss, true)
            window.removeEventListener('scroll', closeIfItMoved, true)
            window.removeEventListener('resize', closeMenu)
        }
    }, [menuId, closeMenu])

    // A refresh re-sorts the list — a reply lands and its conversation jumps to the top — and the
    // open panel's coordinates were taken before the move. Left alone it sits beside whichever row
    // slid under it while its actions still target the conversation it was opened for: the worst
    // shape this can take, because the menu then looks right and is wrong. Repinned rather than
    // closed — the writer opened it on purpose and the row is still there to point at; when it is
    // not (deleted elsewhere, or paged out) its trigger is gone from the map and the menu goes with
    // it. A layout effect, so the panel never paints at the stale position.
    useLayoutEffect(() => {
        if (menuId === null) return
        const trigger = triggerRefs.current.get(menuId)
        if (trigger === undefined || !trigger.isConnected) {
            closeMenu()
            return
        }
        const pinned = pinnedTo(trigger, menuId)
        setMenu((current) =>
            current === null ||
            current.id !== menuId ||
            samePin(current, pinned)
                ? current
                : pinned
        )
    }, [listing, menuId, closeMenu])

    const startEditing = (conversation: ConversationSummary) => {
        closeMenu() // starting a rename closes the menu and abandons any pending delete
        setEditingId(conversation.conversationId)
        setDraftTitle(conversation.title ?? '')
    }

    const commitRename = async (conversationId: string) => {
        const trimmed = draftTitle.trim()
        const current = [
            ...conversations,
            ...sections.flatMap((section) => section.conversations),
        ].find((row) => row.conversationId === conversationId)?.title
        // Blank or unchanged: drop silently, no round trip — nothing was optimistically
        // changed, so the row already shows the untouched title.
        if (!trimmed || trimmed === (current ?? '')) {
            setEditingId(null)
            return
        }
        try {
            const { title } = await client.rename(conversationId, trimmed)
            setEditingId(null)
            setError(null)
            mapRows((rows) =>
                rows.map((row) =>
                    row.conversationId === conversationId
                        ? { ...row, title }
                        : row
                )
            )
            onRenamed?.(conversationId, title)
        } catch (err: unknown) {
            if (err instanceof HistoryApiError && err.status === 404) {
                // The conversation was deleted elsewhere while being renamed — treat it like
                // delete does: it's gone, drop the row rather than erroring on a dead one.
                setEditingId(null)
                setError(null)
                mapRows((rows) =>
                    rows.filter((row) => row.conversationId !== conversationId)
                )
                return
            }
            // Any other failure (e.g. over the length cap): keep the editor open with the
            // typed value intact so the user can fix it instead of retyping from scratch.
            setError(err instanceof Error ? err.message : String(err))
        }
    }

    // Closes the menu if it is still this row's: the owner may have opened another while the delete
    // was in flight.
    const disarm = (conversationId: string) => {
        setMenu((current) => (current?.id === conversationId ? null : current))
        setConfirmingId((current) => (current === conversationId ? null : current))
    }

    const handleDelete = async (conversationId: string) => {
        if (confirmingId !== conversationId) {
            setConfirmingId(conversationId)
            setAlsoDelete(false)
            // Any owned row may have dependents, whichever list it sits in; for one that has none
            // the server's answer is empty and the confirmation stays the plain one.
            if (typeof client.dependentsListing === 'function') {
                setDependents({ id: conversationId, status: 'asking' })
                setQuestion({ id: conversationId })
            } else {
                setDependents(null)
            }
            return
        }
        const answer = dependents?.id === conversationId ? dependents : null
        // The owner sees the question before the delete can go, and one confirmation sends one delete.
        if (answer?.status === 'asking' || deletingId !== null) return
        // What the owner was shown is what the erase may take: the server refuses (409) if the set
        // changed since.
        const chosen = answer?.status === 'ready' && alsoDelete ? answer.listing : null
        const alsoErased = chosen?.dependents ?? []
        setDeletingId(conversationId)
        try {
            if (chosen !== null) await client.delete(conversationId, { withDependents: chosen })
            else await client.delete(conversationId)
            disarm(conversationId)
            // A success must also retire any banner from an earlier failed attempt —
            // same contract as commitRename above.
            setError(null)
            const gone = new Set([conversationId, ...alsoErased.map((d) => d.conversation_id)])
            mapRows((rows) => rows.filter((row) => !gone.has(row.conversationId)))
            for (const id of gone) onDeleted?.(id)
            // Sections are the server's: after an erase that took dependents along, reload the
            // listing rather than guess what each section now holds.
            if (alsoErased.length > 0) setReloads((count) => count + 1)
        } catch (err: unknown) {
            if (chosen !== null && err instanceof HistoryApiError && err.status === 409) {
                // Refused, and nothing was erased. The confirmation stays, unticked, and asks again:
                // the new answer tells a changed set (listed anew) from one that cannot go along.
                setAlsoDelete(false)
                setDependents({ id: conversationId, status: 'asking' })
                setQuestion({ id: conversationId, refused: chosen })
            } else {
                disarm(conversationId)
                setError(err instanceof Error ? err.message : String(err))
            }
        } finally {
            setDeletingId(null)
        }
    }

    // Asks what the armed delete would also take along, once per arm and again after a refused
    // erase. A new question cancels the last, so a slow answer about one row never lands on another.
    useEffect(() => {
        if (question === null) return
        const { id, refused } = question
        let cancelled = false
        const settle = (answer: DependentsAnswer) => {
            if (!cancelled) setDependents(answer)
        }
        // A server that never answers must not hold the confirmation: past this the plain delete
        // stands, unless the answer still comes.
        const patience = setTimeout(() => {
            setDependents((current) =>
                current?.id === id && current.status === 'asking' ? { id, status: 'none' } : current
            )
        }, DEPENDENTS_PATIENCE_MS)
        client
            .dependentsListing(id)
            .then((listing) => {
                if (cancelled) return
                if (refused !== undefined) {
                    setError(listing.fingerprint !== refused.fingerprint ? DEPENDENTS_CHANGED : ERASE_REFUSED)
                }
                settle(listing.dependents.length > 0 ? { id, status: 'ready', listing } : { id, status: 'none' })
            })
            .catch((err: unknown) => {
                if (cancelled) return
                // After a refused erase, a listing the server refuses as well says why: a dependent of
                // another owner, or more than one erase takes along.
                if (refused !== undefined) {
                    setError(
                        err instanceof HistoryApiError && err.status === 409
                            ? `Nothing was deleted: ${err.message}.`
                            : ERASE_REFUSED
                    )
                }
                settle({ id, status: 'none' })
            })
        return () => {
            cancelled = true
            clearTimeout(patience)
        }
    }, [client, question])

    useEffect(() => {
        let cancelled = false
        client.listWithSections()
            .then((loaded) => {
                if (!cancelled) {
                    setListing(loaded)
                    setError(null)
                    // Stored folds under this mount's own, which already went to storage.
                    setFolds((current) => ({
                        ...storedFolds(loaded.sections),
                        ...current,
                    }))
                    setThreadFolds((current) => ({
                        ...storedThreadFolds(loaded),
                        ...current,
                    }))
                }
            })
            .catch((err: unknown) => {
                if (!cancelled) {
                    setError(err instanceof Error ? err.message : String(err))
                }
            })
        return () => {
            cancelled = true
        }
    }, [client, refreshKey, reloads])

    // Split what the caller owns from what's shared with them: the two get different affordances —
    // owned rows can be renamed/deleted/shared, shared rows cannot (any management action on them
    // would 404 server-side, so the UI must not offer it). Note that a shared row may still be
    // *writable* — ADR 0017 separated "can reply" from "owns"; only management follows ownership.
    const owned = conversations.filter((c) => c.owned)
    const shared = conversations.filter((c) => !c.owned)
    // Shares addressed to this person that they have never opened. Conversations merely reachable
    // through the org link never count — the server leaves `unseen` false for those, because an
    // org-wide door is a standing affordance, not something addressed to anyone.
    const unseenCount = shared.filter((c) => c.unseen).length

    // What an owner's row says about its own reach, or null when it has none. "2 people" counts
    // invites not yet claimed alongside live grants — someone invited yesterday holds it as surely
    // as someone who has signed in, and the owner must not read the row as private until they do.
    const reachOf = (conversation: ConversationSummary): string | null => {
        const people = conversation.sharedWith
        const parts: string[] = []
        if (people > 0) {
            parts.push(`shared with ${people} ${people === 1 ? 'person' : 'people'}`)
        }
        // Named separately, because it is a different kind of door: everyone in the organisation
        // who has the URL, rather than the people the owner picked.
        if (conversation.orgLink) parts.push('link open to your organisation')
        return parts.length > 0 ? parts.join(' \u00b7 ') : null
    }

    const busy = (id: string): boolean => busyIds?.includes(id) ?? false

    // A list's rows in thread order (ADR 0261): each child directly under its parent, indented by
    // depth, the rows under a folded parent left out. A parent the open conversation is nested under
    // stays open — its fold does nothing meanwhile, as a section holding it does — so the open
    // conversation is never hidden.
    const threaded = (
        rows: ConversationSummary[],
        render: (row: ConversationSummary, nesting: RowNesting) => ReactNode
    ): ReactNode[] => {
        const threads = threadRows(rows)
        const nests = threads.some((thread) => thread.children.length > 0)
        const out: ReactNode[] = []
        const walk = (thread: ConversationThread, depth: number) => {
            const id = thread.row.conversationId
            const parent = thread.children.length > 0
            const held = parent && activeId != null && threadHolds(thread, activeId)
            const collapsed = parent && !held && (threadFolds[id] ?? false)
            out.push(
                render(thread.row, {
                    depth,
                    threaded: nests,
                    fold: parent ? { collapsed, held, count: nestedCount(thread) } : null,
                })
            )
            if (!collapsed) for (const child of thread.children) walk(child, depth + 1)
        }
        for (const thread of threads) walk(thread, 0)
        return out
    }

    // What a row carries for its place in the threads: the depth it is indented by (capped), and the
    // fold of the rows under it — or, in a list that nests, an empty slot of the fold's width, so
    // every title in the list starts in the same column.
    const nestingProps = (nesting: RowNesting) =>
        nesting.depth > 0
            ? {
                  'data-depth': nesting.depth,
                  style: { '--agui-sidebar-depth': Math.min(nesting.depth, MAX_THREAD_INDENT) } as CSSProperties,
              }
            : {}

    const threadFold = (conversation: ConversationSummary, nesting: RowNesting) => {
        const { fold } = nesting
        if (fold === null) {
            return nesting.threaded ? <span className="agui-sidebar-thread-spacer" aria-hidden="true" /> : null
        }
        const id = conversation.conversationId
        const label = conversation.title ?? id
        const nested = `${fold.count} conversation${fold.count === 1 ? '' : 's'} started from ${label}`
        return (
            <button
                type="button"
                className="agui-sidebar-thread-toggle"
                aria-expanded={!fold.collapsed}
                aria-label={fold.collapsed ? `Show ${nested}` : `Hide ${nested}`}
                aria-disabled={fold.held || undefined}
                title={fold.collapsed ? `Show ${nested}` : `Hide ${nested}`}
                onClick={() => {
                    if (fold.held) return // held open by the conversation nested inside it
                    setThreadFolds((current) => ({ ...current, [id]: !fold.collapsed }))
                    writeThreadChoice(id, !fold.collapsed)
                }}
            >
                <Icon name={fold.collapsed ? 'chevron-right' : 'chevron-down'} />
            </button>
        )
    }

    const renderOwnedRow = (
        conversation: ConversationSummary,
        scope: RowScope = OWNED_SCOPE,
        nesting: RowNesting = TOP_LEVEL
    ) => {
        const id = conversation.conversationId
        const label = conversation.title ?? id
        const shownTitle = conversation.title !== null && Title ? <Title title={conversation.title} /> : label
        const reach = reachOf(conversation)
        const menuOpen = menuId === id
        const editing = editingId === id
        // No callback enabled means no actions to offer — and then no trigger either. A section
        // narrows what the host enabled to what the server allows for its rows.
        const share = scope.actions.has('share') ? onShare : undefined
        const rename = scope.actions.has('rename') ? onRenamed : undefined
        const remove = scope.actions.has('delete') ? onDeleted : undefined
        const hasActions = Boolean(share || rename || remove)
        const confirming = confirmingId === id
        // Only a row that has dependents gets the question. While the server is asked the confirm
        // waits; when it has none, or cannot say, the confirmation is the plain one.
        const answer = confirming && dependents?.id === id ? dependents : null
        const asking = answer?.status === 'asking'
        const related = answer?.status === 'ready' ? answer.listing.dependents : null
        const relatedCopy = related !== null ? describeDependents(related) : null
        const describedBy = [
            confirming && scope.deleteHint ? deleteHintId : null,
            asking ? deleteAskingId : relatedCopy !== null ? deleteConsequenceId : null,
        ].filter((part) => part !== null).join(' ') || undefined
        return (
            <li key={id} className="agui-sidebar-row" {...nestingProps(nesting)}>
                {threadFold(conversation, nesting)}
                {editing ? (
                    <input
                        className="agui-sidebar-item-input"
                        autoFocus
                        aria-label={`Rename ${label}`}
                        maxLength={MAX_TITLE_LENGTH}
                        value={draftTitle}
                        placeholder={id}
                        onChange={(e) => setDraftTitle(e.target.value)}
                        onBlur={() => void commitRename(id)}
                        onKeyDown={(e) => {
                            if (e.key === 'Enter') {
                                e.currentTarget.blur()
                            } else if (e.key === 'Escape') {
                                // Just close — unmounting a focused input via a React
                                // state update does not fire onBlur (verified: it does
                                // not follow the same path as an imperative DOM removal),
                                // so there's no follow-up commit to guard against here.
                                e.stopPropagation()
                                setEditingId(null)
                            }
                        }}
                    />
                ) : (
                    <button
                        type="button"
                        className="agui-sidebar-item"
                        data-active={id === activeId || undefined}
                        // On the button rather than the `<li>`: the actions menu portals into this
                        // row, and React propagates its synthetic focus up its own tree — so a
                        // binding on the row opened a tip whenever the menu's `autoFocus` landed on
                        // a row nobody had pointed at. The menu is this button's sibling.
                        {...bindTip(reach)}
                        onClick={() => {
                            // The row is about to be replaced by what it opens, and a tip pinned to
                            // where it used to be would outlive it.
                            closeTip()
                            onSelect(id)
                        }}
                        title={conversation.title ?? id}
                    >
                        <span className="agui-sidebar-item-title">
                            {busy(id) && answeringMark}
                            {reach !== null && (
                                // A mark, not a word: the row's width belongs to the title, and
                                // the fact behind it is one hover away like every other detail
                                // in this bar.
                                <span
                                    className="agui-sidebar-shared-mark"
                                    aria-label={reach}
                                    role="img"
                                >
                                    <Icon name="users" />
                                </span>
                            )}
                            {shownTitle}
                        </span>
                        {conversation.updatedAt && (
                            <span className="agui-sidebar-item-date">
                                {new Date(
                                    conversation.updatedAt
                                ).toLocaleDateString()}
                            </span>
                        )}
                    </button>
                )}
                {hasActions && !editing && (
                    <div
                        className="agui-sidebar-actions"
                        ref={menuOpen ? menuRef : undefined}
                        onKeyDown={(e) => {
                            if (e.key === 'Escape' && menuOpen) {
                                e.stopPropagation()
                                closeMenu()
                                triggerRefs.current.get(id)?.focus()
                            }
                        }}
                    >
                        <button
                            type="button"
                            className="agui-sidebar-menu-button"
                            ref={(el) => {
                                if (el) triggerRefs.current.set(id, el)
                                else triggerRefs.current.delete(id)
                            }}
                            aria-label={`Actions for ${label}`}
                            aria-haspopup="menu"
                            aria-expanded={menuOpen}
                            data-open={menuOpen || undefined}
                            onClick={(e) =>
                                menuOpen
                                    ? closeMenu()
                                    : setMenu(pinnedTo(e.currentTarget, id))
                            }
                        >
                            <Icon name="ellipsis" />
                        </button>
                        {menuOpen &&
                            menu !== null &&
                            typeof document !== 'undefined' &&
                            createPortal(
                            <div
                                className="agui-sidebar-menu"
                                role="menu"
                                aria-label={`Actions for ${label}`}
                                ref={menuPanelRef}
                                style={{
                                    top: menu.top ?? undefined,
                                    bottom: menu.bottom ?? undefined,
                                    right: menu.right,
                                }}
                            >
                                {share && (
                                    <button
                                        type="button"
                                        role="menuitem"
                                        className="agui-sidebar-menu-item"
                                        // Focus lands in the menu on open, so the keyboard
                                        // can walk it and Escape has something to return.
                                        autoFocus
                                        aria-label={`Share ${label}`}
                                        onClick={() => {
                                            closeMenu()
                                            share(id, conversation.title)
                                        }}
                                    >
                                        <Icon name="share" />
                                        Share
                                    </button>
                                )}
                                {rename && (
                                    <button
                                        type="button"
                                        role="menuitem"
                                        className="agui-sidebar-menu-item"
                                        autoFocus={!share}
                                        aria-label={`Rename ${label}`}
                                        onClick={() =>
                                            startEditing(conversation)
                                        }
                                    >
                                        <Icon name="pencil" />
                                        Rename
                                    </button>
                                )}
                                {remove && (
                                    <>
                                    {/* A menu owns only its items, so the texts around them are
                                        presentational and reach a screen reader through the
                                        `aria-describedby` of the item they explain. */}
                                    {confirming && scope.deleteHint && (
                                        <p
                                            id={deleteHintId}
                                            role="none"
                                            className="agui-sidebar-menu-hint"
                                        >
                                            {scope.deleteHint}
                                        </p>
                                    )}
                                    {asking && (
                                        <p
                                            id={deleteAskingId}
                                            role="none"
                                            className="agui-sidebar-menu-hint"
                                        >
                                            Checking for related conversations…
                                        </p>
                                    )}
                                    {related !== null && relatedCopy !== null && (
                                        <>
                                            <button
                                                type="button"
                                                role="menuitemcheckbox"
                                                aria-checked={alsoDelete}
                                                aria-describedby={deleteRelatedId}
                                                className="agui-sidebar-menu-item agui-sidebar-menu-check"
                                                onClick={() => setAlsoDelete(!alsoDelete)}
                                            >
                                                <span className="agui-sidebar-check" aria-hidden="true">
                                                    {alsoDelete && <Icon name="check" />}
                                                </span>
                                                {relatedCopy.question}
                                            </button>
                                            <ul
                                                id={deleteRelatedId}
                                                role="none"
                                                className="agui-sidebar-menu-hint agui-sidebar-menu-related"
                                            >
                                                {related.slice(0, LISTED_DEPENDENTS).map((item) => (
                                                    <li key={item.conversation_id} role="none" title={item.title ?? undefined}>
                                                        {item.title ?? item.conversation_id}
                                                    </li>
                                                ))}
                                                {related.length > LISTED_DEPENDENTS && (
                                                    <li role="none">and {related.length - LISTED_DEPENDENTS} more</li>
                                                )}
                                            </ul>
                                            <p
                                                id={deleteConsequenceId}
                                                role="none"
                                                className="agui-sidebar-menu-hint"
                                            >
                                                {alsoDelete ? relatedCopy.ifDeleted : relatedCopy.ifKept}
                                            </p>
                                        </>
                                    )}
                                    <button
                                        type="button"
                                        role="menuitem"
                                        className="agui-sidebar-menu-item agui-sidebar-menu-danger"
                                        autoFocus={!share && !rename}
                                        aria-describedby={describedBy}
                                        // Waiting for the question, or for the delete already sent.
                                        aria-disabled={asking || deletingId === id || undefined}
                                        data-confirming={confirming || undefined}
                                        aria-label={
                                            confirming
                                                ? `Confirm deleting ${label}`
                                                : `Delete ${label}`
                                        }
                                        onClick={() => void handleDelete(id)}
                                    >
                                        <Icon name="trash" />
                                        {confirming
                                            ? 'Delete \u2014 sure?'
                                            : 'Delete'}
                                    </button>
                                    </>
                                )}
                            </div>,
                            document.body
                        )}
                    </div>
                )}
            </li>
        )
    }

    // "Alice · 27 Oct · you can reply" — what a recipient needs before opening: who gave it to
    // them, when, and whether they can do more than read. A second line under the title, in the
    // rail too: the section header already says these are shares, and the sharer is the one fact
    // that tells two of them apart.
    const sharedSubtitle = (conversation: ConversationSummary) => {
        const parts = [conversation.sharedBy ?? 'shared']
        if (conversation.sharedAt) {
            const at = new Date(conversation.sharedAt)
            parts.push(
                at.toLocaleDateString(undefined, {
                    day: 'numeric',
                    month: 'short',
                    ...(at.getFullYear() === new Date().getFullYear() ? {} : { year: 'numeric' }),
                })
            )
        }
        if (conversation.permission === 'write') parts.push('you can reply')
        return parts.join(' \u00b7 ')
    }

    const renderSharedRow = (conversation: ConversationSummary, nesting: RowNesting = TOP_LEVEL) => {
        const subtitle = sharedSubtitle(conversation)
        return (
            <li key={conversation.conversationId} className="agui-sidebar-row" {...nestingProps(nesting)}>
                {threadFold(conversation, nesting)}
                <button
                    type="button"
                    className="agui-sidebar-item"
                    data-shared=""
                    data-active={
                        conversation.conversationId === activeId || undefined
                    }
                    data-unseen={conversation.unseen || undefined}
                    // On the button, not the `<li>` — see the owned row above for why.
                    {...bindTip(subtitle)}
                    onClick={() => {
                        // The row is about to be replaced by the conversation it opens; a tip left
                        // pinned to where it used to be would outlive its own row.
                        closeTip()
                        onSelect(conversation.conversationId)
                    }}
                    title={conversation.title ?? conversation.conversationId}
                >
                    <span className="agui-sidebar-item-title">
                        {busy(conversation.conversationId) && answeringMark}
                        {conversation.unseen && (
                            // A dot rather than a count: the row IS the one thing that is new, so a
                            // number here would only ever read "1".
                            <span
                                className="agui-sidebar-unseen"
                                aria-label="new share"
                                role="img"
                            >
                                &#9679;
                            </span>
                        )}
                        {conversation.title !== null && Title ? (
                            <Title title={conversation.title} />
                        ) : (
                            (conversation.title ?? conversation.conversationId)
                        )}
                    </span>
                    <span className="agui-sidebar-item-subtitle">{subtitle}</span>
                </button>
            </li>
        )
    }

    // A section with no rows is not rendered — and neither is one whose last row was just deleted.
    // Keyed by position, not by the server's id: two extensions may well both call theirs "reports".
    const renderSection = (section: ConversationSection, index: number) => {
        if (section.conversations.length === 0) return null
        const scope: RowScope = {
            actions: new Set(section.actions),
            deleteHint: section.deleteHint,
        }
        // A section narrows the owner's actions; it never grants them. A row shared with the caller
        // keeps the shared row's look and its lack of management actions, which would 404.
        const rows = (
            <ul className="agui-sidebar-list" aria-label={section.title}>
                {threaded(section.conversations, (row, nesting) =>
                    row.owned ? renderOwnedRow(row, scope, nesting) : renderSharedRow(row, nesting)
                )}
            </ul>
        )
        if (!section.collapsible) {
            return (
                <Fragment key={index}>
                    <span className="agui-eyebrow agui-sidebar-section">
                        <span className="agui-sidebar-section-title">
                            {section.title}
                        </span>
                    </span>
                    {rows}
                </Fragment>
            )
        }
        return (
            <Fragment key={index}>
                {renderFold({
                    id: section.id,
                    listId: `${domId}-section-${index}`,
                    title: section.title,
                    rows: section.conversations,
                    defaultCollapsed: section.collapsed,
                    list: rows,
                })}
            </Fragment>
        )
    }

    // The open conversation is never hidden: its list opens for as long as it is open, without
    // touching what the reader chose — and its heading does nothing meanwhile, so a click can never
    // store a fold the reader does not see take effect.
    const holdsActive = (rows: ConversationSummary[]) => rows.some((row) => row.conversationId === activeId)
    // The two built-in lists fold at the reader's word even with the open conversation inside:
    // folding them is a choice about the whole list, not a server section that could hide it.
    const isFolded = (id: string, rows: ConversationSummary[], defaultCollapsed: boolean, holdOpen = true) =>
        (folds[id] ?? defaultCollapsed) && !(holdOpen && holdsActive(rows))

    // A foldable list: a disclosure heading with the count, and the rows under it (`list: null` when
    // the caller places the rows itself, as the header's fold of the owned list does).
    const renderFold = ({
        id,
        listId,
        title,
        rows,
        defaultCollapsed,
        list,
        badge,
        scroll = false,
        holdOpen = true,
    }: {
        id: string
        listId: string
        title: string
        rows: ConversationSummary[]
        defaultCollapsed: boolean
        list: ReactNode
        badge?: ReactNode
        scroll?: boolean
        holdOpen?: boolean
    }) => {
        const held = holdOpen && holdsActive(rows)
        const collapsed = isFolded(id, rows, defaultCollapsed, holdOpen)
        return (
            <>
                <button
                    type="button"
                    className="agui-eyebrow agui-sidebar-section agui-sidebar-section-toggle"
                    aria-expanded={!collapsed}
                    aria-controls={listId}
                    aria-disabled={held || undefined}
                    onClick={() => {
                        if (held) return // held open by the conversation inside it
                        setFolds((current) => ({ ...current, [id]: !collapsed }))
                        writeSectionChoice(id, !collapsed)
                    }}
                >
                    <Icon name={collapsed ? 'chevron-right' : 'chevron-down'} />
                    <span className="agui-sidebar-section-title">{title}</span>
                    <span className="agui-sidebar-section-count">{rows.length}</span>
                    {badge}
                </button>
                {list !== null && (
                    <div
                        id={listId}
                        className="agui-sidebar-section-rows"
                        data-scroll={scroll || undefined}
                    >
                        {!collapsed && list}
                    </div>
                )}
            </>
        )
    }
    const sectionsAt = (placement: ConversationSection['placement']) =>
        sections.map((section, index) =>
            section.placement === placement
                ? renderSection(section, index)
                : null
        )
    const sectionRows = sections.reduce(
        (count, section) => count + section.conversations.length,
        0
    )

    return (
        <nav className="agui-sidebar" aria-label="Conversations">
            {/* Two stacked blocks, never one over the other: everything else scrolls in the first,
                and "Shared with you" stays below it, in reach however long the list is. */}
            <div className="agui-sidebar-scroll">
            <div className="agui-sidebar-header">
                {owned.length > 0 ? (
                    renderFold({
                        id: OWNED_FOLD,
                        listId: `${domId}-owned`,
                        title: 'conversations',
                        rows: owned,
                        defaultCollapsed: false,
                        list: null,
                        holdOpen: false,
                    })
                ) : (
                    <span className="agui-eyebrow">conversations</span>
                )}
                {onNew && (
                    <button
                        type="button"
                        onClick={onNew}
                        className="agui-sidebar-new"
                    >
                        + New
                    </button>
                )}
            </div>
            {error !== null && <p className="agui-sidebar-error">{error}</p>}
            {error === null && conversations.length === 0 && sectionRows === 0 && (
                <p className="agui-sidebar-empty">No conversations yet.</p>
            )}
            {owned.length > 0 && !isFolded(OWNED_FOLD, owned, false, false) && (
                <ul id={`${domId}-owned`} className="agui-sidebar-list">
                    {threaded(owned, (row, nesting) => renderOwnedRow(row, OWNED_SCOPE, nesting))}
                </ul>
            )}
            {sectionsAt('after_owned')}
            {sectionsAt('after_shared')}
            </div>
            {shared.length > 0 && (
                <div className="agui-sidebar-shared">
                {renderFold({
                    id: SHARED_FOLD,
                    listId: `${domId}-shared`,
                    title: 'shared with you',
                    rows: shared,
                    defaultCollapsed: false,
                    scroll: true,
                    holdOpen: false,
                    badge:
                        unseenCount > 0 ? (
                            <span className="agui-sidebar-unseen-count" aria-label={`${unseenCount} new`}>
                                {unseenCount}
                            </span>
                        ) : undefined,
                    list: (
                        <ul className="agui-sidebar-list" aria-label="Shared with you">
                            {threaded(shared, renderSharedRow)}
                        </ul>
                    ),
                })}
                </div>
            )}
            <HoverTip tip={tip} />
        </nav>
    )
}
