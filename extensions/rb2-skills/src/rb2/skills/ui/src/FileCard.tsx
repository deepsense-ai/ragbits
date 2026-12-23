/**
 * The file cards of a skill's Files section: a collapsible card with buttons on its header, the
 * read-only card the skill page shows, and a button that copies a file's text, for editable cards.
 */
import { useEffect, useId, useRef, useState, type ReactNode } from 'react'
import { Icon } from '@ragbits/agui-react'
import type { SkillFile } from './api'
import { FOCUS_RING } from './controls'

const COPIED_FOR_MS = 2000

/** One file, collapsed or open; the header button says which with `aria-expanded`, `actions` sit beside it. */
export function FileCard({
    path,
    open,
    onToggle,
    actions,
    dirty,
    error,
    children,
    testId = `file-${path}`,
}: {
    path: string
    open: boolean
    onToggle: () => void
    actions?: ReactNode
    /** A dot after the path: the file has changes that are not saved. */
    dirty?: boolean
    error?: string | null
    children?: ReactNode
    testId?: string
}) {
    const bodyId = useId()
    return (
        <div className="overflow-hidden rounded-lg border border-line" data-testid={testId}>
            <div className="flex items-center gap-2 pr-2 hover:bg-surface-sunken">
                <button
                    type="button"
                    aria-expanded={open}
                    aria-controls={bodyId}
                    onClick={onToggle}
                    className={`flex min-w-0 flex-1 items-center gap-2 px-3 py-2 text-left font-mono text-xs ${FOCUS_RING}`}
                >
                    <Icon name={open ? 'chevron-down' : 'chevron-right'} />
                    <span className="truncate">{path}</span>
                    {dirty && (
                        <span className="size-2 shrink-0 rounded-full bg-accent" title="Unsaved changes" data-testid={`${testId}-dirty`}>
                            <span className="sr-only">Unsaved changes</span>
                        </span>
                    )}
                </button>
                {actions}
            </div>
            {error && (
                <p role="alert" className="border-t border-line bg-alert-soft px-4 py-2 text-xs text-alert">
                    {error}
                </p>
            )}
            {open && (
                <div id={bodyId} className="border-t border-line bg-surface-sunken">
                    {children}
                </div>
            )}
        </div>
    )
}

/**
 * Copies a file's text to the clipboard. `text` may load the file first; `null` means there is
 * nothing to copy. The label says "Copied" for a moment and a live region tells screen readers.
 */
export function CopyButton({ name, text }: { name: string; text: () => Promise<string | null> | string | null }) {
    const [result, setResult] = useState<'copied' | 'failed' | null>(null)
    // The reset timer, held so it can be cleared on unmount (no setState after).
    const timer = useRef<ReturnType<typeof setTimeout> | null>(null)
    useEffect(
        () => () => {
            if (timer.current) clearTimeout(timer.current)
        },
        []
    )
    const show = (next: 'copied' | 'failed') => {
        setResult(next)
        if (timer.current) clearTimeout(timer.current)
        timer.current = setTimeout(() => setResult(null), COPIED_FOR_MS)
    }
    const copy = async () => {
        try {
            const value = await text()
            if (value === null) return
            await navigator.clipboard.writeText(value)
            show('copied')
        } catch {
            show('failed')
        }
    }
    return (
        <>
            <button
                type="button"
                onClick={() => void copy()}
                aria-label={`Copy ${name}`}
                className={`agui-button min-w-20 ${FOCUS_RING}`}
                data-variant="light"
                data-size="sm"
                data-copied={result === 'copied' || undefined}
            >
                <Icon name={result === 'copied' ? 'check' : 'copy'} />
                {result === 'copied' ? 'Copied' : result === 'failed' ? 'Not copied' : 'Copy'}
            </button>
            <span role="status" className="sr-only">
                {result === 'copied' ? `Copied ${name}` : result === 'failed' ? `Could not copy ${name}` : ''}
            </span>
        </>
    )
}

/**
 * A file on the skill page, read-only, with no Copy. `text` is known up front (SKILL.md); otherwise
 * `load` fetches it when the card opens. `note` replaces the text for a file that cannot be shown.
 */
export function FileBlock({ path, defaultOpen = false, text, load, note }: { path: string; defaultOpen?: boolean; text?: string | null; load?: () => Promise<SkillFile>; note?: string }) {
    const [open, setOpen] = useState(defaultOpen)
    const [loaded, setLoaded] = useState<string | null>(null)
    const [failed, setFailed] = useState<string | null>(null)
    const shown = text ?? loaded

    const fetchText = (): Promise<string | null> => {
        if (shown !== null) return Promise.resolve(shown)
        if (!load || note) return Promise.resolve(null)
        setFailed(null)
        return load().then(
            (file) => {
                setLoaded(file.text)
                return file.text
            },
            (caught: unknown) => {
                setFailed(caught instanceof Error ? caught.message : String(caught))
                return null
            }
        )
    }
    // Only the first render decides: a card that starts open has no click to load it.
    useEffect(() => {
        if (defaultOpen) void fetchText()
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [])
    const toggle = () => {
        const next = !open
        setOpen(next)
        if (next) void fetchText()
    }
    return (
        <FileCard path={path} open={open} onToggle={toggle}>
            {note ? (
                <p className="px-4 py-3 text-xs text-ink-muted">{note}</p>
            ) : failed ? (
                <p role="alert" className="px-4 py-3 text-xs text-alert">
                    {failed}
                </p>
            ) : shown === null ? (
                <p className="px-4 py-3 text-xs text-ink-faint">Loading…</p>
            ) : (
                <pre className="whitespace-pre-wrap break-words px-4 py-3 font-mono text-xs text-ink" data-testid={`file-text-${path}`}>
                    {shown}
                </pre>
            )}
        </FileCard>
    )
}
