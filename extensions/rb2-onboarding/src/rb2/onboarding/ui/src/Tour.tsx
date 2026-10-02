/**
 * The guided tour (ADR 0149): a spotlight on one control at a time and a card that says what it
 * is for. The steps come from `buildTourSteps` when the tour starts; this component only walks
 * them, inside one widget (`scope`) — the veil, the card and the keys never reach the host page.
 *
 * How it ends is the caller's business, told through `onFinish`:
 *
 * - `completed` — the reader reached the last card;
 * - `dismissed` — Skip or Esc. Counted as done, so the tour never nags;
 * - `lost` — the next control is gone from the page (a panel closed, the layout changed). Ended
 *   quietly and *not* counted as done, so it runs again next time.
 */
import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import { isShown, type TourStep } from './onboarding'

export type TourOutcome = 'completed' | 'dismissed' | 'lost'

interface Rect {
    top: number
    left: number
    width: number
    height: number
}

/** Room around the spotlit control, and between it and the card. */
const PAD = 6
const GAP = 12
const CARD_WIDTH = 300

/** Where `element` sits inside `scope`, padded — the overlay is positioned in the scope, not the page. */
function rectIn(scope: HTMLElement, element: HTMLElement): Rect {
    const outer = scope.getBoundingClientRect()
    const r = element.getBoundingClientRect()
    return { top: r.top - outer.top - PAD, left: r.left - outer.left - PAD, width: r.width + 2 * PAD, height: r.height + 2 * PAD }
}

/** Below the control when it fits, above otherwise; always inside the widget horizontally. */
function cardPosition(scope: HTMLElement, target: Rect | null, cardHeight: number): { top: number; left: number } {
    const { width, height } = scope.getBoundingClientRect()
    const centredLeft = Math.max(GAP, (width - CARD_WIDTH) / 2)
    if (!target) return { top: Math.max(GAP, (height - cardHeight) / 2), left: centredLeft }
    const below = target.top + target.height + GAP
    const top = below + cardHeight <= height ? below : Math.max(GAP, target.top - GAP - cardHeight)
    const left = Math.min(Math.max(GAP, target.left), Math.max(GAP, width - CARD_WIDTH - GAP))
    return { top, left }
}

export function Tour({
    steps,
    scope,
    onFinish,
}: {
    steps: TourStep[]
    /** The widget the tour walks: positions are measured in it, and its keys drive the tour. */
    scope: HTMLElement
    onFinish: (outcome: TourOutcome) => void
}) {
    const [index, setIndex] = useState(0)
    // Which way the reader is walking, so a stop that is no longer shown is skipped in that direction.
    const direction = useRef<1 | -1>(1)
    const [spot, setSpot] = useState<Rect | null>(null)
    const [cardHeight, setCardHeight] = useState(0)
    const cardRef = useRef<HTMLDivElement>(null)
    const nextRef = useRef<HTMLButtonElement>(null)
    const titleId = useId()
    // One outcome per tour: a key press and a click landing together must not report twice.
    const finished = useRef(false)
    const finish = useCallback(
        (outcome: TourOutcome) => {
            if (finished.current) return
            finished.current = true
            onFinish(outcome)
        },
        [onFinish]
    )

    const step = steps[index]
    const last = index === steps.length - 1

    // Track the spotlit control through scrolling and resizing. A control that left the page ends
    // the tour; one still on the page but no longer shown is skipped rather than pointed at.
    useLayoutEffect(() => {
        const target = step?.target
        if (!target) {
            setSpot(null)
            return
        }
        if (!target.isConnected) {
            finish('lost')
            return
        }
        if (!isShown(target)) {
            const after = index + direction.current
            if (after < 0 || after >= steps.length) finish('lost')
            else setIndex(after)
            return
        }
        target.scrollIntoView?.({ block: 'nearest', inline: 'nearest' })
        const measure = () => setSpot(rectIn(scope, target))
        measure()
        window.addEventListener('resize', measure)
        window.addEventListener('scroll', measure, true)
        return () => {
            window.removeEventListener('resize', measure)
            window.removeEventListener('scroll', measure, true)
        }
    }, [step, index, steps.length, scope, finish])

    useLayoutEffect(() => {
        setCardHeight(cardRef.current?.offsetHeight ?? 0)
    }, [index, spot])

    useEffect(() => {
        nextRef.current?.focus()
    }, [index])

    const next = useCallback(() => {
        direction.current = 1
        if (last) finish('completed')
        else setIndex((i) => i + 1)
    }, [last, finish])
    const back = useCallback(() => {
        direction.current = -1
        setIndex((i) => Math.max(0, i - 1))
    }, [])

    // The widget's keys only: an arrow typed into the host page never moves the tour.
    useEffect(() => {
        const onKey = (event: KeyboardEvent) => {
            if (event.key === 'Escape') finish('dismissed')
            else if (event.key === 'ArrowRight') next()
            else if (event.key === 'ArrowLeft') back()
        }
        scope.addEventListener('keydown', onKey)
        return () => scope.removeEventListener('keydown', onKey)
    }, [scope, finish, next, back])

    if (!step) return null
    const position = cardPosition(scope, spot, cardHeight)

    return (
        <div
            className="absolute inset-0 z-40"
            data-testid="tour"
            // A press on the tour is not a press outside the header's menu: the menu holds the
            // workspace stops, and its outside-click close would hide them mid-tour.
            onPointerDown={(event) => event.stopPropagation()}
        >
            {/* The dimmed widget: a spotlight's shadow when a control is lit, a plain veil otherwise.
                It swallows clicks, so the tour is walked from its own buttons. */}
            {spot ? (
                <div className="absolute inset-0 overflow-hidden">
                    <div
                        className="pointer-events-none absolute rounded-agui-lg transition-all duration-200"
                        style={{ ...spot, boxShadow: '0 0 0 9999px color-mix(in srgb, var(--agui-ink) 30%, transparent)' }}
                        data-testid="tour-spotlight"
                    />
                </div>
            ) : (
                <div className="absolute inset-0 bg-ink/30" />
            )}
            <div
                ref={cardRef}
                role="dialog"
                aria-modal="true"
                aria-labelledby={titleId}
                className="absolute flex flex-col gap-3 rounded-agui-lg border border-line bg-paper p-4 text-ink shadow-lg"
                style={{ ...position, width: CARD_WIDTH, maxWidth: `calc(100% - ${2 * GAP}px)` }}
            >
                <div className="flex items-start justify-between gap-2">
                    <h2 id={titleId} className="text-base font-semibold">
                        {step.title}
                    </h2>
                    <span className="shrink-0 text-xs text-ink-faint" aria-label={`Step ${index + 1} of ${steps.length}`}>
                        {index + 1} / {steps.length}
                    </span>
                </div>
                <p className="text-sm">{step.content}</p>
                <div className="flex items-center justify-between gap-2">
                    <button type="button" className="agui-button" data-variant="light" onClick={() => finish('dismissed')}>
                        Skip
                    </button>
                    <div className="flex gap-2">
                        {index > 0 && (
                            <button type="button" className="agui-button" data-variant="light" onClick={back}>
                                Back
                            </button>
                        )}
                        <button ref={nextRef} type="button" className="agui-button" data-variant="solid" onClick={next}>
                            {last ? 'Done' : 'Next'}
                        </button>
                    </div>
                </div>
            </div>
        </div>
    )
}
