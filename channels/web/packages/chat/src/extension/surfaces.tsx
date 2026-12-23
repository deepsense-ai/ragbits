/**
 * Shell surfaces: the one overlay shell for everything an extension opens over the conversation.
 *
 * Three kinds, one component:
 *
 * - `panel` — a wide sheet from the right, full height, the conversation still visible beside it:
 *   a feature's primary view (skills, memory, files, the permissions admin).
 * - `drawer` — a narrow sheet from the right (`wide` for a wider form): a form opened from a panel or a header action
 *   (file a report, edit one skill), so a panel underneath still shows.
 * - `modal` — a centred dialog for a short confirmation or a single form.
 *
 * The widget holds one `ShellSurfaces` registry per mount and hands it to every plugin as
 * `ctx.shell`. A surface *claims* its kind when it opens; the surface that held it is asked to
 * close. So two features can never show two panels side by side, whichever order the user
 * clicked in, and no plugin has to know another exists. The plugin still owns the open/closed
 * state — `open` and `onClose` are its props — the registry only arbitrates.
 *
 * Something other than the owner can still ask a surface to open by its id: the owner answers
 * `useOpenRequest(shell, id, open)` and anyone with the registry calls `shell.requestOpen(id)`
 * (a connect card in the conversation opening the Connections panel).
 *
 * The component renders where `Ui` mounts: inside the widget root, which is positioned, so the
 * overlay is scoped to the widget and never the host page. Esc closes, focus is trapped while
 * open and returned to the opener on close — unless another surface took over, which keeps it.
 * It slides in and out (a modal pops) through `Presence`, like every other overlay.
 */
import {
    useCallback,
    useEffect,
    useId,
    useRef,
    useState,
    useSyncExternalStore,
    type ReactNode,
} from 'react'
import { Icon, Presence, useLeaving } from '@ragbits/agui-react'

export type SurfaceKind = 'panel' | 'drawer' | 'modal'

interface Claim {
    id: string
    close: () => void
}

/** One widget's arbitration of open surfaces: at most one of each kind. */
export class ShellSurfaces {
    private readonly held = new Map<SurfaceKind, Claim>()
    /** Claims in the order they were made — the last one is the topmost surface. */
    private readonly stack: Claim[] = []
    private readonly listeners = new Set<() => void>()
    /** What opens each surface on request, by surface id — registered by the plugin that owns it. */
    private readonly openers = new Map<string, (detail?: unknown) => void>()

    /**
     * Ask the surface `id` to open, from anywhere holding `ctx.shell`: a card in the conversation
     * opening a feature's panel, one plugin pointing at another's. `detail` is passed through to
     * the owner, which decides what it means (e.g. which row to show). Returns whether anything
     * answers for `id`: false when its plugin is not active, so the caller can hide its link.
     */
    requestOpen(id: string, detail?: unknown): boolean {
        const open = this.openers.get(id)
        if (!open) return false
        open(detail)
        return true
    }

    /** Whether a plugin answers `requestOpen(id)` right now. */
    canOpen(id: string): boolean {
        return this.openers.has(id)
    }

    /**
     * Answer `requestOpen(id)` — the owner sets its own `open` state here, the registry stays an
     * arbiter. Returns the unregister; a later registration for the same id replaces this one.
     */
    onOpenRequest(id: string, open: (detail?: unknown) => void): () => void {
        this.openers.set(id, open)
        this.notify()
        return () => {
            if (this.openers.get(id) === open) {
                this.openers.delete(id)
                this.notify()
            }
        }
    }

    /**
     * Claim `kind` for `id`. A different holder is closed first (its `close` runs). Returns the
     * release; releasing a claim someone else took over is a no-op.
     */
    claim(kind: SurfaceKind, id: string, close: () => void): () => void {
        const current = this.held.get(kind)
        if (current && current.id !== id) current.close()
        const claim: Claim = { id, close }
        this.held.set(kind, claim)
        this.stack.push(claim)
        this.notify()
        return () => {
            const at = this.stack.indexOf(claim)
            if (at >= 0) this.stack.splice(at, 1)
            if (this.held.get(kind) === claim) {
                this.held.delete(kind)
                this.notify()
            }
        }
    }

    /** The id holding `kind`, or null. */
    current(kind: SurfaceKind): string | null {
        return this.held.get(kind)?.id ?? null
    }

    /** The most recently opened surface still open — the one that owns the keyboard. */
    top(): string | null {
        return this.stack[this.stack.length - 1]?.id ?? null
    }

    /** Ask every open surface to close — a session reset, a conversation switch the host decides on. */
    closeAll(): void {
        for (const claim of Array.from(this.held.values())) claim.close()
    }

    subscribe = (listener: () => void): (() => void) => {
        this.listeners.add(listener)
        return () => this.listeners.delete(listener)
    }

    private notify(): void {
        for (const listener of this.listeners) listener()
    }
}

/** Which surface id holds `kind` right now — re-renders as claims change. */
export function useOpenSurface(shell: ShellSurfaces, kind: SurfaceKind): string | null {
    const read = useCallback(() => shell.current(kind), [shell, kind])
    return useSyncExternalStore(shell.subscribe, read, read)
}

/**
 * Answer `shell.requestOpen(id)` while mounted: `open` runs with the request's `detail`. Read
 * through a ref, so a new callback each render never re-registers. A `null` id answers nothing —
 * for a plugin whose surface is not offered right now (wrong variant, feature off).
 */
export function useOpenRequest(shell: ShellSurfaces, id: string | null, open: (detail?: unknown) => void): void {
    const openRef = useRef(open)
    openRef.current = open
    useEffect(() => (id === null ? undefined : shell.onOpenRequest(id, (detail) => openRef.current(detail))), [shell, id])
}

/** Whether a plugin answers `shell.requestOpen(id)` — re-renders as owners mount and unmount. */
export function useCanOpen(shell: ShellSurfaces, id: string): boolean {
    const read = useCallback(() => shell.canOpen(id), [shell, id])
    return useSyncExternalStore(shell.subscribe, read, read)
}

const FOCUSABLE =
    'button:not(:disabled), [href], input:not(:disabled), select:not(:disabled), textarea:not(:disabled), [tabindex]:not([tabindex="-1"])'

const LAYER: Record<SurfaceKind, string> = {
    panel: 'z-10',
    drawer: 'z-20',
    modal: 'z-30',
}

export interface ShellSurfaceProps {
    /** The widget's registry, `ctx.shell`. */
    shell: ShellSurfaces
    kind: SurfaceKind
    /** Unique per feature and surface: `skills.panel`, `reports.form`. */
    id: string
    open: boolean
    onClose: () => void
    title: ReactNode
    subtitle?: ReactNode
    footer?: ReactNode
    /** Clicking the backdrop or pressing Esc closes; off for a form mid-submit. */
    dismissable?: boolean
    /**
     * `wide` lets a panel grow to 1040px, for a table with several columns, and a drawer to 1088px,
     * for a form with fields side by side; a modal ignores it.
     */
    size?: 'default' | 'wide'
    testId?: string
    children: ReactNode
}

export function ShellSurface({
    shell,
    kind,
    id,
    open,
    onClose,
    title,
    subtitle,
    footer,
    dismissable = true,
    size = 'default',
    testId,
    children,
}: ShellSurfaceProps) {
    // The claim follows `open`: opening evicts whoever held this kind, closing releases it.
    // `onClose` is read through a ref so a re-render with a new callback never re-claims.
    const closeRef = useRef(onClose)
    closeRef.current = onClose
    useEffect(() => {
        if (!open) return
        return shell.claim(kind, id, () => closeRef.current())
    }, [shell, kind, id, open])

    return (
        <Presence show={open}>
            <Overlay
                shell={shell}
                id={id}
                kind={kind}
                onClose={onClose}
                dismissable={dismissable}
                title={title}
                subtitle={subtitle}
                footer={footer}
                size={size}
                testId={testId}
            >
                {children}
            </Overlay>
        </Presence>
    )
}

function Overlay({
    shell,
    id,
    kind,
    onClose,
    dismissable,
    title,
    subtitle,
    footer,
    size,
    testId,
    children,
}: Omit<ShellSurfaceProps, 'open' | 'dismissable'> & { dismissable: boolean }) {
    const backdropRef = useRef<HTMLDivElement>(null)
    const dialogRef = useRef<HTMLDivElement>(null)
    const bodyRef = useRef<HTMLDivElement>(null)
    const titleId = useId()
    // The opener is read while rendering, before any effect runs: content that focuses its own
    // field on mount (a report's textarea) would otherwise be mistaken for the opener.
    const [opener] = useState(() => typeof document === 'undefined' ? null : document.activeElement as HTMLElement | null)
    // Whether focus has reached the content yet — content still loading gets it once it arrives —
    // and whether it was parked on the dialog meanwhile.
    const settled = useRef(false)
    const parked = useRef(false)
    // Closed and only playing its exit: focus goes back now, not when the exit ends.
    const leaving = useLeaving()

    // Focus moves in on open — to the content's first control, not the Close button in the
    // header — and back to the opener on close. A sheet a keyboard user cannot reach, or cannot
    // leave, is a sheet they cannot finish.
    useEffect(() => {
        if (leaving) return
        const dialog = dialogRef.current
        return () => {
            // A remount (StrictMode) places focus afresh.
            settled.current = false
            parked.current = false
            // Only when focus went down with this surface: a surface evicted because another one
            // opened must not pull focus back out of its replacement.
            const active = document.activeElement
            if (!active || active === document.body || dialog?.contains(active)) opener?.focus?.()
        }
    }, [opener, leaving])

    useEffect(() => {
        if (leaving || settled.current) return
        const dialog = dialogRef.current
        if (!dialog) return
        const active = document.activeElement
        const waiting = parked.current
        parked.current = true
        // Content that placed focus itself keeps it; so does a user who moved it while waiting.
        if (active && active !== dialog && (dialog.contains(active) || waiting)) {
            settled.current = true
            return
        }
        const first = bodyRef.current?.querySelector<HTMLElement>(FOCUSABLE)
        if (first) {
            first.focus()
            settled.current = true
        } else if (!waiting) {
            dialog.focus()
        }
    })

    useEffect(() => {
        const onKeyDown = (event: KeyboardEvent) => {
            // Every open surface listens on the document; only the topmost one owns the keys —
            // Esc closes a drawer over a panel, not both. A key pressed inside another widget's
            // surface belongs to that widget's registry, not this one.
            if (shell.top() !== id) return
            const within = event.target instanceof Element ? event.target.closest('[data-surface]') : null
            if (within && within !== backdropRef.current) return
            if (event.key === 'Escape') {
                if (!dismissable) return
                event.stopPropagation()
                onClose()
                return
            }
            if (event.key !== 'Tab' || !dialogRef.current) return
            const focusable = Array.from(dialogRef.current.querySelectorAll<HTMLElement>(FOCUSABLE))
            if (focusable.length === 0) return
            const first = focusable[0]
            const last = focusable[focusable.length - 1]
            if (event.shiftKey && document.activeElement === first) {
                event.preventDefault()
                last.focus()
            } else if (!event.shiftKey && document.activeElement === last) {
                event.preventDefault()
                first.focus()
            }
        }
        // Capture phase, so the composer beneath never sees the key.
        document.addEventListener('keydown', onKeyDown, true)
        return () => document.removeEventListener('keydown', onKeyDown, true)
    }, [shell, id, onClose, dismissable])

    const centred = kind === 'modal'
    return (
        <div
            ref={backdropRef}
            className={`agui-scrim absolute inset-0 ${LAYER[kind]} flex bg-ink/30 ${
                centred ? 'items-center justify-center p-4' : 'justify-end'
            }`}
            onClick={(event) => {
                if (dismissable && event.target === event.currentTarget) onClose()
            }}
            data-surface={kind}
        >
            <div
                ref={dialogRef}
                role="dialog"
                aria-modal="true"
                aria-labelledby={titleId}
                tabIndex={-1}
                data-testid={testId}
                className={
                    centred
                        ? 'agui-pop flex max-h-full w-full max-w-lg flex-col rounded-lg border border-line bg-paper shadow-lg'
                        : `agui-sheet flex h-full w-full flex-col border-l border-line bg-paper shadow-2xl ${
                              kind === 'panel'
                                  ? size === 'wide'
                                      ? 'max-w-[1040px]'
                                      : 'max-w-3xl'
                                  : size === 'wide'
                                    ? 'max-w-[1088px]'
                                    : 'max-w-xl'
                          }`
                }
            >
                <div className="flex items-start justify-between gap-3 border-b border-line px-5 py-4">
                    <div className="flex min-w-0 flex-col gap-0.5">
                        <h2 id={titleId} className="text-base font-semibold tracking-tight">
                            {title}
                        </h2>
                        {subtitle && <p className="text-sm text-ink-muted">{subtitle}</p>}
                    </div>
                    <button
                        type="button"
                        onClick={onClose}
                        aria-label="Close"
                        className="agui-button"
                        data-variant="light"
                        data-size="sm"
                        data-icon-only
                    >
                        <Icon name="x" />
                    </button>
                </div>
                <div ref={bodyRef} className="min-h-0 flex-1 overflow-y-auto [scrollbar-gutter:stable] px-5 py-4">
                    {children}
                </div>
                {footer && <div className="border-t border-line px-5 py-3">{footer}</div>}
            </div>
        </div>
    )
}
