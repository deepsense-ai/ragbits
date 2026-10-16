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
    useCallback,
    useEffect,
    useLayoutEffect,
    useRef,
    useState,
} from 'react'
import { createPortal } from 'react-dom'
import { HoverTip, useHoverTip } from './HoverTip'
import { Icon } from './Icon'
import type { ConversationTitleRenderer } from '../registry'
import {
    HistoryApiError,
    MAX_TITLE_LENGTH,
    type ConversationSummary,
    type HistoryClient,
} from '@ragbits/agui'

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
    Title,
}: ConversationSidebarProps) {
    const [conversations, setConversations] = useState<ConversationSummary[]>(
        []
    )
    const [error, setError] = useState<string | null>(null)
    // Two-step confirm: the first click arms this id, the second deletes.
    // Closing the menu disarms, so a stray click never destroys anything.
    const [confirmingId, setConfirmingId] = useState<string | null>(null)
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
    // "shared by Alice" opens beside the row on hover, the same way a connection's description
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
    }, [conversations, menuId, closeMenu])

    const startEditing = (conversation: ConversationSummary) => {
        closeMenu() // starting a rename closes the menu and abandons any pending delete
        setEditingId(conversation.conversationId)
        setDraftTitle(conversation.title ?? '')
    }

    const commitRename = async (conversationId: string) => {
        const trimmed = draftTitle.trim()
        const current = conversations.find(
            (row) => row.conversationId === conversationId
        )?.title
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
            setConversations((rows) =>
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
                setConversations((rows) =>
                    rows.filter((row) => row.conversationId !== conversationId)
                )
                return
            }
            // Any other failure (e.g. over the length cap): keep the editor open with the
            // typed value intact so the user can fix it instead of retyping from scratch.
            setError(err instanceof Error ? err.message : String(err))
        }
    }

    const handleDelete = async (conversationId: string) => {
        if (confirmingId !== conversationId) {
            setConfirmingId(conversationId)
            return
        }
        setConfirmingId(null)
        setMenu(null)
        try {
            await client.delete(conversationId)
            // A success must also retire any banner from an earlier failed attempt —
            // same contract as commitRename above.
            setError(null)
            setConversations((rows) =>
                rows.filter((row) => row.conversationId !== conversationId)
            )
            onDeleted?.(conversationId)
        } catch (err: unknown) {
            setError(err instanceof Error ? err.message : String(err))
        }
    }

    useEffect(() => {
        let cancelled = false
        client
            .list()
            .then((rows) => {
                if (!cancelled) {
                    setConversations(rows)
                    setError(null)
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
    }, [client, refreshKey])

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

    const renderOwnedRow = (conversation: ConversationSummary) => {
        const id = conversation.conversationId
        const label = conversation.title ?? id
        const shownTitle = conversation.title !== null && Title ? <Title title={conversation.title} /> : label
        const reach = reachOf(conversation)
        const menuOpen = menuId === id
        const editing = editingId === id
        // No callback enabled means no actions to offer — and then no trigger either.
        const hasActions = Boolean(onShare || onRenamed || onDeleted)
        return (
            <li key={id} className="agui-sidebar-row">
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
                                    <Icon name="share" />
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
                                {onShare && (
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
                                            onShare(id, conversation.title)
                                        }}
                                    >
                                        <Icon name="share" />
                                        Share
                                    </button>
                                )}
                                {onRenamed && (
                                    <button
                                        type="button"
                                        role="menuitem"
                                        className="agui-sidebar-menu-item"
                                        autoFocus={!onShare}
                                        aria-label={`Rename ${label}`}
                                        onClick={() =>
                                            startEditing(conversation)
                                        }
                                    >
                                        <Icon name="pencil" />
                                        Rename
                                    </button>
                                )}
                                {onDeleted && (
                                    <button
                                        type="button"
                                        role="menuitem"
                                        className="agui-sidebar-menu-item agui-sidebar-menu-danger"
                                        autoFocus={!onShare && !onRenamed}
                                        data-confirming={
                                            confirmingId === id || undefined
                                        }
                                        aria-label={
                                            confirmingId === id
                                                ? `Confirm deleting ${label}`
                                                : `Delete ${label}`
                                        }
                                        onClick={() => void handleDelete(id)}
                                    >
                                        <Icon name="trash" />
                                        {confirmingId === id
                                            ? 'Delete \u2014 sure?'
                                            : 'Delete'}
                                    </button>
                                )}
                            </div>,
                            document.body
                        )}
                    </div>
                )}
            </li>
        )
    }

    // "shared by Alice · you can reply" — both facts a recipient needs before opening: who gave it
    // to them, and whether they can do more than read. On the row, and so in its accessible name;
    // the stylesheet hides it *visually* inside the narrow rail, where the conversation's own name
    // has the stronger claim on 16rem and the hover tip stands in. It is not the tip's to carry
    // alone — the compact panel renders this same list on a device with no hover (see HoverTip).
    const sharedSubtitle = (conversation: ConversationSummary) => {
        const by = conversation.sharedBy
            ? `shared by ${conversation.sharedBy}`
            : 'shared'
        return conversation.permission === 'write' ? `${by} \u00b7 you can reply` : by
    }

    const renderSharedRow = (conversation: ConversationSummary) => {
        const subtitle = sharedSubtitle(conversation)
        return (
            <li key={conversation.conversationId} className="agui-sidebar-row">
                <button
                    type="button"
                    className="agui-sidebar-item"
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

    return (
        <nav className="agui-sidebar" aria-label="Conversations">
            <div className="agui-sidebar-header">
                <span className="agui-eyebrow">conversations</span>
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
            {error === null && conversations.length === 0 && (
                <p className="agui-sidebar-empty">No conversations yet.</p>
            )}
            {owned.length > 0 && (
                <ul className="agui-sidebar-list">
                    {owned.map(renderOwnedRow)}
                </ul>
            )}
            {shared.length > 0 && (
                <>
                    <span className="agui-eyebrow agui-sidebar-section">
                        shared with you
                        {unseenCount > 0 && (
                            <span className="agui-sidebar-unseen-count">
                                {unseenCount}
                            </span>
                        )}
                    </span>
                    <ul className="agui-sidebar-list">
                        {shared.map(renderSharedRow)}
                    </ul>
                </>
            )}
            <HoverTip tip={tip} />
        </nav>
    )
}
