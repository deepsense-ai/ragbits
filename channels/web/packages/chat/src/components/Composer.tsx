import { useCallback, useEffect, useRef, useState, type DragEvent } from 'react'
import type { UploadLimits, UserAttachment } from '@ragbits/agui'
import { Icon } from '@ragbits/agui-react'

export type { UploadLimits }

/** Uploads ride the request body as base64, so keep them small. */
const DEFAULT_UPLOAD_LIMITS: UploadLimits = {
    maxSizeBytes: 5 * 1024 * 1024,
    maxAttachments: 5,
    allowedMimeTypes: [],
}

/** Read a File into a raw base64 string (no `data:` prefix). */
function readAsBase64(file: File): Promise<string> {
    return new Promise((resolve, reject) => {
        const reader = new FileReader()
        reader.onerror = () => reject(reader.error ?? new Error('read failed'))
        reader.onload = () => {
            const result = String(reader.result)
            const comma = result.indexOf(';base64,')
            resolve(comma === -1 ? result : result.slice(comma + ';base64,'.length))
        }
        reader.readAsDataURL(file)
    })
}

const attachmentKind = (mimeType: string): UserAttachment['kind'] =>
    mimeType.startsWith('image/')
        ? 'image'
        : mimeType.startsWith('audio/')
          ? 'audio'
          : mimeType.startsWith('video/')
            ? 'video'
            : 'document'

export function Composer({
    streaming,
    onSend,
    onStop,
    allowUploads = false,
    uploadLimits = DEFAULT_UPLOAD_LIMITS,
    placeholder = 'Message the agent — try "make a plan"',
    draft = null,
    restoreNonce,
    onDraftRestored,
}: {
    streaming: boolean
    onSend: (text: string, attachments?: UserAttachment[]) => void
    onStop: () => void
    /** Whether the server allows uploading files to the agent (`supports_upload`). */
    allowUploads?: boolean
    uploadLimits?: UploadLimits
    placeholder?: string
    /**
     * A message the server refused, offered back to the writer (ADR 0056).
     *
     * Taken automatically **only into an empty composer**. If the writer has started typing it is
     * held, not dropped and not forced in — see the effects below.
     */
    draft?: { text: string; attachments?: UserAttachment[] } | null
    /** Bump to take a held `draft` on the writer's explicit request (the notice's "Restore it"). */
    restoreNonce?: number
    /** Called when a `draft` has actually been taken, by either route. */
    onDraftRestored?: () => void
}) {
    const [text, setText] = useState('')
    const [attachments, setAttachments] = useState<UserAttachment[]>([])
    const [error, setError] = useState<string | null>(null)
    const textareaRef = useRef<HTMLTextAreaElement>(null)
    const fileInputRef = useRef<HTMLInputElement>(null)

    const [reading, setReading] = useState(false)
    const readingRef = useRef(false)
    const canSend = !reading && (text.trim() !== '' || attachments.length > 0)

    // This ref exists so the arrival effect below can read `text` WITHOUT listing it as a dep.
    // That is not a lint workaround — the missing dep IS the behaviour: with `text` in the dep list
    // the effect re-runs every time the composer empties, and a held draft would land under the
    // cursor of someone who just cleared the box to retype. Adding a dep here silently removes the
    // no-auto-restore-later property that `still does not land the held draft when the composer
    // later goes empty` exists to defend. Same for the callback, whose identity changes per render.
    const latest = useRef({ text, draft, onDraftRestored })
    latest.current = { text, draft, onDraftRestored }

    const takeDraft = useCallback(() => {
        const { draft: offered, onDraftRestored: restored } = latest.current
        if (!offered) return
        setText(offered.text)
        setAttachments(offered.attachments ?? [])
        setError(null)
        restored?.()
    }, [])

    // Arrival: take it only if there is nothing to destroy. Deps are `[draft]` alone — never
    // `[draft, text]`. A composer goes empty most often because someone selected all and started
    // retyping, and landing the old message under their cursor is the same data loss this whole
    // change exists to prevent, arriving a second later. A held draft waits to be asked for.
    useEffect(() => {
        if (draft && latest.current.text.trim() === '') takeDraft()
    }, [draft, takeDraft])

    // On request: the notice's "Restore it". Unconditional — the writer asked for it, so overwriting
    // what they typed is the instruction, not an accident. Skips its own first render so mounting
    // with a nonce already set is not a restore nobody asked for.
    const seenNonce = useRef(restoreNonce)
    useEffect(() => {
        if (restoreNonce === seenNonce.current) return
        seenNonce.current = restoreNonce
        takeDraft()
    }, [restoreNonce, takeDraft])

    const send = () => {
        if (streaming || !canSend) return
        onSend(text, attachments.length ? attachments : undefined)
        setText('')
        setAttachments([])
        setError(null)
        const textarea = textareaRef.current
        if (textarea) textarea.style.height = 'auto'
    }

    const addFiles = async (files: FileList | null) => {
        if (!files?.length || readingRef.current || streaming) return
        readingRef.current = true
        setReading(true)
        setError(null)
        const next: UserAttachment[] = []
        // Base64 is 4/3 of the bytes, so the decoded size is recovered from what is already held.
        const decodedBytes = ({ data = '' }: UserAttachment) =>
            Math.floor((data.length * 3) / 4) - (data.match(/=+$/)?.[0].length ?? 0)
        let totalBytes = attachments.reduce((sum, attachment) => sum + decodedBytes(attachment), 0)
        for (const file of Array.from(files)) {
            if (attachments.length + next.length >= uploadLimits.maxAttachments) {
                setError(`Attach at most ${uploadLimits.maxAttachments} files per message.`)
                break
            }
            if (uploadLimits.allowedMimeTypes.length && !uploadLimits.allowedMimeTypes.includes(file.type)) {
                setError(`${file.name}: this file type is not supported.`)
                continue
            }
            if (file.size > uploadLimits.maxSizeBytes) {
                setError(`${file.name} is larger than ${uploadLimits.maxSizeBytes / 1024 / 1024} MB.`)
                continue
            }
            if (uploadLimits.maxTotalBytes !== undefined && totalBytes + file.size > uploadLimits.maxTotalBytes) {
                setError(`Attachments in one message may total at most ${uploadLimits.maxTotalBytes / 1024 / 1024} MB.`)
                continue
            }
            try {
                next.push({
                    name: file.name,
                    mimeType: file.type || 'application/octet-stream',
                    kind: attachmentKind(file.type),
                    data: await readAsBase64(file),
                })
                totalBytes += file.size
            } catch {
                setError(`Could not read ${file.name}.`)
            }
        }
        if (next.length) setAttachments((current) => [...current, ...next])
        if (fileInputRef.current) fileInputRef.current.value = ''
        readingRef.current = false
        setReading(false)
    }

    const removeAttachment = (index: number) => {
        setAttachments((current) => current.filter((_, i) => i !== index))
    }

    // Drag-and-drop, but only where the server actually accepts uploads. Without `allowUploads`
    // nothing here fires, so a dropped file falls through to the browser's own handling (open it)
    // rather than being swallowed by a composer that would then silently discard it.
    const [dragging, setDragging] = useState(false)

    const hasFiles = (event: DragEvent) =>
        Array.from(event.dataTransfer.types).includes('Files')

    const onDragOver = (event: DragEvent<HTMLFormElement>) => {
        if (!allowUploads || !hasFiles(event)) return
        event.preventDefault() // required, or the drop event never fires
        setDragging(true)
    }

    const onDragLeave = (event: DragEvent<HTMLFormElement>) => {
        // Dragging across a child fires dragleave on the parent; only a leave that actually exits
        // the form should clear the highlight.
        if (event.currentTarget.contains(event.relatedTarget as Node | null)) return
        setDragging(false)
    }

    const onDrop = (event: DragEvent<HTMLFormElement>) => {
        if (!allowUploads || !hasFiles(event)) return
        event.preventDefault()
        setDragging(false)
        void addFiles(event.dataTransfer.files)
    }

    return (
        <div className="space-y-1.5">
            {attachments.length > 0 && (
                <ul className="flex flex-wrap gap-1.5">
                    {attachments.map((att, index) => (
                        <li
                            key={`${att.name}-${index}`}
                            className="rounded-agui inline-flex items-center gap-1.5 border border-line bg-surface px-2 py-1 text-xs text-ink-muted"
                        >
                            {att.kind === 'image' && ['image/png', 'image/jpeg', 'image/webp'].includes(att.mimeType) ? (
                                <img src={`data:${att.mimeType};base64,${att.data}`} alt={att.name} className="size-12 rounded object-cover" />
                            ) : <Icon name="paperclip" />}
                            <span className="max-w-40 truncate">{att.name}</span>
                            <button
                                type="button"
                                aria-label={`Remove ${att.name}`}
                                disabled={reading}
                                onClick={() => removeAttachment(index)}
                                className="flex items-center text-ink-faint hover:text-alert"
                            >
                                <Icon name="x" />
                            </button>
                        </li>
                    ))}
                </ul>
            )}
            {error && <p role="alert" className="text-xs text-alert">{error}</p>}
            <form
                className={`agui-composer flex flex-col gap-1 rounded-agui-lg border px-2.5 pt-2 pb-1.5 transition-colors ${
                    dragging
                        ? 'border-accent bg-accent-soft'
                        : 'border-line bg-surface-sunken focus-within:border-accent/60'
                }`}
                onSubmit={(event) => {
                    event.preventDefault()
                    send()
                }}
                onDragOver={onDragOver}
                onDragLeave={onDragLeave}
                onDrop={onDrop}
            >
                <textarea
                    ref={textareaRef}
                    value={text}
                    rows={1}
                    placeholder={placeholder}
                    aria-label="Message the agent"
                    className="max-h-40 min-h-12 w-full resize-none bg-transparent px-1 py-1 text-[15px] leading-6 outline-none placeholder:text-ink-faint"
                    onChange={(event) => {
                        setText(event.target.value)
                        const el = event.target
                        el.style.height = 'auto'
                        el.style.height = `${el.scrollHeight}px`
                    }}
                    onKeyDown={(event) => {
                        if (event.key === 'Enter' && !event.shiftKey) {
                            event.preventDefault()
                            send()
                        }
                    }}
                />
                <div className="agui-composer-bar flex items-center gap-1.5">
                    {allowUploads && (
                        <>
                            <input
                                ref={fileInputRef}
                                type="file"
                                multiple
                                accept={uploadLimits.allowedMimeTypes.join(",")}
                                disabled={reading || streaming}
                                className="hidden"
                                onChange={(event) => void addFiles(event.target.files)}
                            />
                            <button
                                type="button"
                                disabled={reading || streaming}
                                aria-label="Attach files"
                                title="Attach files"
                                onClick={() => fileInputRef.current?.click()}
                                className="agui-button agui-composer-attach"
                                data-variant="bordered"
                                data-size="sm"
                            >
                                <Icon name="paperclip" />
                                Attach
                            </button>
                        </>
                    )}
                    <span className="flex-1" />
                {/* One key in one place: send while idle, stop while streaming. The accessible
                    name carries the verb the glyph implies, so nothing is lost by dropping the
                    visible label. */}
                {streaming ? (
                    <button
                        type="button"
                        onClick={onStop}
                        aria-label="Stop"
                        title="Stop generating"
                        className="agui-button"
                        data-variant="bordered"
                        data-tone="danger"
                        data-icon-only
                    >
                        <Icon name="stop" />
                    </button>
                ) : (
                    <button
                        type="submit"
                        disabled={!canSend}
                        aria-label="Send"
                        title="Send"
                        className="agui-button"
                        data-variant="solid"
                        data-icon-only
                    >
                        <Icon name="arrow-up" />
                    </button>
                )}
                </div>
            </form>
        </div>
    )
}
