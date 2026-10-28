/**
 * MemoryPanel — the shell panel behind the "Memory" workspace entry: what the assistant remembers
 * about this user across conversations, in the sections the app's other settings panels use.
 * "Settings" holds the user's own switch and, when the deployment offers both, the choice between
 * being asked first and saving at once (ADR 0191); "Waiting for your answer" lists the proposals;
 * "Memories" lists the entries with their category, sharing, priority, edit and delete; the footer
 * adds an entry and wipes them all after naming how many go.
 *
 * The panel owns the *state* (the listing, the changes on their way, the error line); the overlay,
 * its title, Escape and focus are `ShellSurface`'s (ADR 0105), and the sections draw themselves.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { ShellSurface, type ShellSurfaces } from '@ragbits/chat'
import {
    switchConsent,
    type Category,
    type ConsentMode,
    type Memory,
    type MemoryClient,
    type MemoryPatch,
    type MemoryProposal,
    type MemoryType,
} from './api'
import { DangerButton } from './controls'
import { COPY } from './copy'
import { MemoryList } from './MemoryList'
import { MemorySettings } from './MemorySettings'
import { ProposalStore } from './pending'
import { byPriority } from './priority'
import { WaitingList } from './WaitingList'

/** What a hand-written entry is unless the person picks otherwise: kept until they delete it. */
const DEFAULT_TYPE: MemoryType = 'fact'

const message = (error: unknown, fallback: string): string =>
    error instanceof Error && error.message ? error.message : fallback

/** `null` once `work` succeeded, else the message to show for its failure. */
async function failureOf(work: () => Promise<void>, fallback: string): Promise<string | null> {
    try {
        await work()
        return null
    } catch (failure) {
        return message(failure, fallback)
    }
}

export function MemoryPanel({
    client,
    pending: suppliedPending,
    maxContentChars,
    categories,
    consentModes = ['auto'],
    defaultConsent = consentModes[0] ?? 'auto',
    shell,
    open,
    onClose,
}: {
    client: MemoryClient
    /** The widget's pending-proposals store, so an answer here settles the same card elsewhere. */
    pending?: ProposalStore
    maxContentChars: number
    /** The categories a person picks, with their lifetimes, as the deployment announces them. */
    categories: Category[]
    /** The consent modes the deployment offers; the choice shows only when there are two. */
    consentModes?: ConsentMode[]
    /** The deployment's starting consent mode, for a server that does not report the user's own. */
    defaultConsent?: ConsentMode
    /** The widget's surface registry (`ctx.shell`), which arbitrates this panel against others. */
    shell: ShellSurfaces
    open: boolean
    onClose: () => void
}) {
    const [memories, setMemories] = useState<Memory[]>([])
    const [proposals, setProposals] = useState<MemoryProposal[]>([])
    // Null until the listing answered: the switch renders disabled rather than asserting a state
    // nobody confirmed.
    const [enabled, setEnabled] = useState<boolean | null>(null)
    const [consent, setConsent] = useState<ConsentMode | null>(null)
    const [loading, setLoading] = useState(true)
    const [error, setError] = useState<string | null>(null)
    const [adding, setAdding] = useState(false)
    const [confirmingWipe, setConfirmingWipe] = useState(false)
    const changing = useRef(new Set<string>())
    const [busy, setBusy] = useState<ReadonlySet<string>>(new Set())
    const pending = useMemo(() => suppliedPending ?? new ProposalStore(client), [suppliedPending, client])
    // Only a deployment that can ask first has proposals to list.
    const asks = consentModes.includes('ask')

    // Listed afresh each time the panel opens — and never while it is shut, so a closed panel
    // costs no request. Closing also drops the transient forms, the last error and the stale
    // list, so reopening starts clean rather than flashing the previous visit under "Loading…".
    useEffect(() => {
        if (!open) {
            setAdding(false)
            setConfirmingWipe(false)
            setError(null)
            setMemories([])
            setProposals([])
            return
        }
        setLoading(true)
        const controller = new AbortController()
        client
            .list(controller.signal)
            .then((listing) => {
                setMemories(listing.memories)
                setEnabled(listing.enabled)
                setConsent(switchConsent(listing, defaultConsent))
                setError(null)
            })
            .catch((failure: unknown) => {
                if (!controller.signal.aborted) setError(message(failure, COPY.panel.failed.load))
            })
            .finally(() => {
                if (!controller.signal.aborted) setLoading(false)
            })
        // Loaded on its own, so a failed list of proposals never hides the memories.
        if (asks) {
            client
                .proposals(undefined, controller.signal)
                .then(setProposals)
                .catch(() => {
                    // The cards under each reply and above the composer still offer the answer.
                })
        }
        return () => controller.abort()
    }, [client, open, asks, defaultConsent])

    const attempt = useCallback(async (work: () => Promise<void>, fallback: string): Promise<boolean> => {
        const failure = await failureOf(work, fallback)
        setError(failure)
        return failure === null
    }, [])

    const ordered = useMemo(() => [...memories].sort(byPriority), [memories])

    const replace = (updated: Memory) =>
        setMemories((current) => current.map((m) => (m.id === updated.id ? updated : m)))

    // One change per entry at a time: a second change before the answer would act on what the row
    // showed before the first one landed. The row disables its controls while one is on its way.
    const change = async (memory: Memory, work: () => Promise<void>, fallback: string): Promise<string | null> => {
        if (changing.current.has(memory.id)) return COPY.panel.busy
        changing.current.add(memory.id)
        setBusy(new Set(changing.current))
        try {
            return await failureOf(work, fallback)
        } finally {
            changing.current.delete(memory.id)
            setBusy(new Set(changing.current))
        }
    }

    const add = (content: string, type: MemoryType) =>
        failureOf(async () => {
            const created = await client.create(content, type)
            setMemories((current) => [created, ...current])
            setAdding(false)
        }, COPY.panel.failed.save)

    const edit = (memory: Memory, content: string) =>
        change(memory, async () => replace(await client.update(memory.id, { content })), COPY.panel.failed.update)

    const remove = (memory: Memory) =>
        void change(
            memory,
            async () => {
                await client.remove(memory.id)
                setMemories((current) => current.filter((m) => m.id !== memory.id))
            },
            COPY.panel.failed.delete
        ).then(setError)

    const patch = (memory: Memory, fields: MemoryPatch) => {
        if (changing.current.has(memory.id)) return
        void change(memory, async () => replace(await client.update(memory.id, fields)), COPY.panel.failed.update).then(
            setError
        )
    }

    // Both switches show what the server answered, which is also the consent mode that applies
    // once memory is back on — the user's own choice or the deployment default.
    const toggle = (next: boolean) => {
        const previous = enabled
        setEnabled(next)
        void attempt(async () => {
            const state = await client.setEnabled(next)
            setEnabled(state.enabled)
            setConsent(switchConsent(state, defaultConsent))
        }, COPY.panel.failed.setting).then((ok) => {
            // Roll the switch back, so it never shows a state the server rejected.
            if (!ok) setEnabled(previous)
        })
    }

    const chooseConsent = (next: ConsentMode) => {
        const previous = consent
        setConsent(next)
        void attempt(async () => {
            setConsent(switchConsent(await client.setConsent(next), defaultConsent))
        }, COPY.panel.failed.setting).then((ok) => {
            if (!ok) setConsent(previous)
        })
    }

    const answered = (saved: Memory | null) => {
        if (saved) setMemories((current) => [saved, ...current.filter((m) => m.id !== saved.id)])
    }

    const wipe = () =>
        void attempt(async () => {
            await client.clear()
            setMemories([])
            setProposals([])
            setConfirmingWipe(false)
        }, COPY.panel.failed.clear)

    // Names the count rather than asking "delete everything?": the list scrolls, so the footer may
    // be the only place the size of what is about to go is visible.
    const footer = confirmingWipe ? (
        <div className="flex w-full items-center gap-2">
            <span className="text-[13px] font-medium text-ink">{COPY.panel.forgetAll(memories.length)}</span>
            <span className="flex-1" />
            <DangerButton filled label={undefined} disabled={false} onClick={wipe}>
                {COPY.panel.deleteAll}
            </DangerButton>
            <button
                type="button"
                className="agui-button"
                data-variant="bordered"
                data-size="sm"
                onClick={() => setConfirmingWipe(false)}
            >
                {COPY.panel.cancel}
            </button>
        </div>
    ) : (
        <div className="flex w-full items-center gap-2">
            {memories.length > 0 && (
                <DangerButton filled={false} label={undefined} disabled={false} onClick={() => setConfirmingWipe(true)}>
                    {COPY.panel.deleteAll}
                </DangerButton>
            )}
            <span className="flex-1" />
            <button
                type="button"
                className="agui-button"
                data-variant="solid"
                data-size="sm"
                disabled={adding}
                onClick={() => setAdding(true)}
            >
                {COPY.panel.addMemory}
            </button>
        </div>
    )

    return (
        <ShellSurface
            shell={shell}
            kind="panel"
            id="memory.panel"
            open={open}
            onClose={onClose}
            title={COPY.panel.title}
            subtitle={COPY.panel.subtitle}
            footer={footer}
            testId="memory-panel"
        >
            <div className="flex flex-col gap-7">
                <MemorySettings
                    enabled={enabled}
                    consent={consent}
                    consentModes={consentModes}
                    onToggle={toggle}
                    onConsent={chooseConsent}
                />
                {error && (
                    <p role="alert" className="-mt-3 rounded-md border border-alert bg-alert-soft px-3 py-2 text-[13px] text-ink">
                        {error}
                    </p>
                )}
                {proposals.length > 0 && <WaitingList pending={pending} proposals={proposals} onAnswered={answered} />}
                <MemoryList
                    memories={ordered}
                    loading={loading}
                    adding={adding}
                    defaultCategory={DEFAULT_TYPE}
                    maxChars={maxContentChars}
                    categories={categories}
                    busy={busy}
                    onAdd={add}
                    onCancelAdd={() => setAdding(false)}
                    onEdit={edit}
                    onDelete={remove}
                    onPatch={patch}
                />
            </div>
        </ShellSurface>
    )
}
