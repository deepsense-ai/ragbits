/**
 * The onboarding extension's widget (ADR 0149): the tour for someone who has not finished it, and
 * the release notes for someone coming back after a release — never to a newcomer, whose first
 * visit only records the current note as seen, and never both at once.
 *
 * Where each "seen" lives follows what it is: finishing the tour is a milestone of the person, kept
 * by the server so it follows them across devices; having seen a release note is a cheap marker of
 * this browser, kept in local storage.
 *
 * The entries portal into whichever workspace home is up; the tour and the drawer render here, at
 * the plugin's mount inside the widget, so closing the header menu never takes an open drawer with
 * it.
 */
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { createApiTransport } from '@ragbits/agui'
import { Markdown } from '@ragbits/agui-react'
import { safeStorage, ShellSurface, WorkspaceItem, WorkspacePortal, type ChatPluginUiContext } from '@ragbits/chat'
import {
    buildTourSteps,
    fetchLatestReleaseNotes,
    fetchTourCompleted,
    markTourCompleted,
    workspaceMenu,
    type ReleaseNotes,
    type TourStep,
} from './onboarding'
import { Tour, type TourOutcome } from './Tour'

/** The key the newest release note this browser has seen is kept under — one per application, so
 *  two apps served from one origin never take each other's notes for seen (or unseen). */
export function seenNotesKey(apiUrl: string): string {
    return `rb2-onboarding:release-notes-seen:${new URL(apiUrl || '/', window.location.href).href}`
}

/** Whether `latest` is a release after `seen`. Ids are ISO-date file stems, so they order as text;
 *  a note removed or rolled back leaves an *older* latest, which is not news. */
export function isNewer(latest: string, seen: string): boolean {
    return latest > seen
}

/**
 * The widget the plugin is mounted in: the nearest positioned ancestor of its own anchor — the
 * element its overlay is positioned against — so the tour measures, dims and searches one widget,
 * never the host page or a second widget on it.
 */
export function widgetRoot(anchor: HTMLElement): HTMLElement | null {
    for (let element = anchor.parentElement; element; element = element.parentElement) {
        const { position } = getComputedStyle(element)
        if (position && position !== 'static') return element
    }
    return null
}

/** What the application declared (`features.onboarding`); `{}` — nothing — turns the plugin off. */
export function parseOnboardingConfig(config: unknown): { tour: boolean; releaseNotes: boolean } {
    const raw = (typeof config === 'object' && config !== null ? config : {}) as Record<string, unknown>
    return { tour: raw.tour === true, releaseNotes: raw.release_notes === true }
}

/** `loading` until the milestone is read; `unavailable` when that read failed (a Retry entry). */
type TourPhase = 'loading' | 'idle' | 'running' | 'unavailable'

export function OnboardingUi({ ctx }: { ctx: ChatPluginUiContext }) {
    const { tour: tourOn, releaseNotes: notesOn } = useMemo(() => parseOnboardingConfig(ctx.featureConfig), [ctx.featureConfig])
    // Only the full page offers anything unprompted; an embedded widget replays from its entries.
    const autoStart = ctx.variant === 'full'
    // No `onAuthError`: these reads are optional, and a 401 on one means "nobody to remember this
    // for", never "your session expired" — they must not start the widget's sign-in flow.
    const request = useMemo(
        () => createApiTransport({ apiUrl: ctx.apiUrl, headers: ctx.authHeaders }),
        [ctx.apiUrl, ctx.authHeaders]
    )
    const seenKey = useMemo(() => seenNotesKey(ctx.apiUrl), [ctx.apiUrl])
    const anchorRef = useRef<HTMLSpanElement>(null)
    // `undefined` until measured; `null` when the plugin sits in no positioned widget, where the
    // tour has nothing to run in but the release notes must still arrive.
    const [root, setRoot] = useState<HTMLElement | null | undefined>(undefined)
    useLayoutEffect(() => setRoot(anchorRef.current ? widgetRoot(anchorRef.current) : null), [])

    const [notes, setNotes] = useState<ReleaseNotes | null>(null)
    // The tour waits for this: its What's new stop exists only once the note has arrived.
    const [notesSettled, setNotesSettled] = useState(!notesOn)
    const [notesOpen, setNotesOpen] = useState(false)
    // In memory as well as in storage: a browser that refuses storage must still not reopen the
    // drawer once the reader closed it.
    const [seenId, setSeenId] = useState<string | null>(() => safeStorage.get(seenKey))
    const [phase, setPhase] = useState<TourPhase>(tourOn && autoStart ? 'loading' : 'idle')
    const [steps, setSteps] = useState<TourStep[] | null>(null)
    const [attempt, setAttempt] = useState(0)

    useEffect(() => {
        if (!notesOn) return
        const controller = new AbortController()
        fetchLatestReleaseNotes(request, controller.signal)
            .then((latest) => !controller.signal.aborted && setNotes(latest))
            .catch((error: unknown) => {
                if (!controller.signal.aborted) console.warn('release notes unavailable', error)
            })
            .finally(() => !controller.signal.aborted && setNotesSettled(true))
        return () => controller.abort()
    }, [notesOn, request])

    const start = useCallback(() => {
        if (!root) return
        // A collapsed layout keeps the workspace entries in the header's menu: open it first, so
        // their stops are on screen, and build the steps once it has rendered open.
        const menu = workspaceMenu(root)
        if (menu) menu.open = true
        requestAnimationFrame(() => {
            setNotesOpen(false)
            setSteps(buildTourSteps(root))
            setPhase('running')
        })
    }, [root])

    useEffect(() => {
        // Only the auto-start needs the milestone; the entry replays the tour without asking.
        if (!tourOn || !autoStart) {
            setPhase('idle')
            return
        }
        if (root === undefined || !notesSettled) return
        if (root === null) {
            setPhase('idle')
            return
        }
        const controller = new AbortController()
        setPhase('loading')
        fetchTourCompleted(request, controller.signal)
            .then((completed) => {
                if (controller.signal.aborted) return
                if (completed === false) start()
                else setPhase('idle')
            })
            .catch((error: unknown) => {
                if (controller.signal.aborted) return
                console.warn('tour milestone unavailable', error)
                setPhase('unavailable')
            })
        return () => controller.abort()
    }, [tourOn, autoStart, root, notesSettled, request, start, attempt])

    // A note is news only to a browser that saw an older one: a first visit has nothing to catch
    // up on, so it records the current note as its starting point and shows nothing.
    useEffect(() => {
        if (!notes || seenId !== null) return
        safeStorage.set(seenKey, notes.id)
        setSeenId(notes.id)
    }, [notes, seenId, seenKey])

    const unseen = notes !== null && seenId !== null && isNewer(notes.id, seenId)

    // A release added since the last visit opens itself — never over the tour or before the tour
    // is decided.
    useEffect(() => {
        if (autoStart && unseen && phase === 'idle') setNotesOpen(true)
    }, [autoStart, unseen, phase])

    const closeNotes = useCallback(() => {
        setNotesOpen(false)
        if (!notes || (seenId !== null && !isNewer(notes.id, seenId))) return
        safeStorage.set(seenKey, notes.id)
        setSeenId(notes.id)
    }, [notes, seenId, seenKey])

    const onFinish = useCallback(
        (outcome: TourOutcome) => {
            setSteps(null)
            setPhase('idle')
            if (root) workspaceMenu(root)?.removeAttribute('open')
            if (outcome !== 'lost') void markTourCompleted(request)
        },
        [request, root]
    )

    if (!tourOn && !notesOn) return null
    return (
        <>
            <span ref={anchorRef} hidden />
            <WorkspacePortal ctx={ctx}>
                {notes && (
                    <WorkspaceItem
                        icon="megaphone"
                        label="What's new"
                        testId="whats-new"
                        badge={unseen ? 'New' : undefined}
                        onPress={() => setNotesOpen(true)}
                    />
                )}
                {tourOn &&
                    (phase === 'unavailable' ? (
                        <WorkspaceItem icon="flag" label="Retry tour" testId="tour-retry" onPress={() => setAttempt((n) => n + 1)} />
                    ) : (
                        <WorkspaceItem
                            icon="flag"
                            label="Take a tour"
                            testId="take-tour"
                            disabled={phase === 'loading' || phase === 'running' || !root}
                            onPress={start}
                        />
                    ))}
            </WorkspacePortal>
            {notes && (
                <ShellSurface
                    shell={ctx.shell}
                    kind="drawer"
                    id="onboarding.whats-new"
                    open={notesOpen}
                    onClose={closeNotes}
                    title={notes.title}
                    subtitle="What's new"
                    testId="whats-new-drawer"
                >
                    <Markdown text={notes.markdown} />
                </ShellSurface>
            )}
            {phase === 'running' && steps && root && <Tour steps={steps} scope={root} onFinish={onFinish} />}
        </>
    )
}
