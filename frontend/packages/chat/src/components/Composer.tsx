import { useRef, useState, type DragEvent } from 'react'
import type { UserAttachment } from '@ragbits/agui'
import { Icon } from '@ragbits/agui-react'

/** Uploads ride the request body as base64, so keep them small. */
const MAX_UPLOAD_BYTES = 5 * 1024 * 1024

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
    placeholder = 'Message the agent — try "make a plan"',
}: {
    streaming: boolean
    onSend: (text: string, attachments?: UserAttachment[]) => void
    onStop: () => void
    /** Whether the server allows uploading files to the agent (`supports_upload`). */
    allowUploads?: boolean
    placeholder?: string
}) {
    const [text, setText] = useState('')
    const [attachments, setAttachments] = useState<UserAttachment[]>([])
    const [error, setError] = useState<string | null>(null)
    const textareaRef = useRef<HTMLTextAreaElement>(null)
    const fileInputRef = useRef<HTMLInputElement>(null)

    const canSend = text.trim() !== '' || attachments.length > 0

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
        if (!files?.length) return
        setError(null)
        const next: UserAttachment[] = []
        for (const file of Array.from(files)) {
            if (file.size > MAX_UPLOAD_BYTES) {
                setError(`${file.name} is larger than 5 MB.`)
                continue
            }
            try {
                next.push({
                    name: file.name,
                    mimeType: file.type || 'application/octet-stream',
                    kind: attachmentKind(file.type),
                    data: await readAsBase64(file),
                })
            } catch {
                setError(`Could not read ${file.name}.`)
            }
        }
        if (next.length) setAttachments((current) => [...current, ...next])
        if (fileInputRef.current) fileInputRef.current.value = ''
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
                            <Icon name="paperclip" />
                            <span className="max-w-40 truncate">{att.name}</span>
                            <button
                                type="button"
                                aria-label={`Remove ${att.name}`}
                                onClick={() => removeAttachment(index)}
                                className="flex items-center text-ink-faint hover:text-alert"
                            >
                                <Icon name="x" />
                            </button>
                        </li>
                    ))}
                </ul>
            )}
            {error && <p className="text-xs text-alert">{error}</p>}
            <form
                className={`flex items-end gap-1.5 rounded-agui-lg border p-1.5 transition-colors ${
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
                {allowUploads && (
                    <>
                        <input
                            ref={fileInputRef}
                            type="file"
                            multiple
                            className="hidden"
                            onChange={(event) => void addFiles(event.target.files)}
                        />
                        <button
                            type="button"
                            aria-label="Attach files"
                            title="Attach files"
                            onClick={() => fileInputRef.current?.click()}
                            className="agui-button"
                            data-variant="light"
                            data-icon-only
                            data-round
                        >
                            <Icon name="paperclip" />
                        </button>
                    </>
                )}
                <textarea
                    ref={textareaRef}
                    value={text}
                    rows={1}
                    placeholder={placeholder}
                    aria-label="Message the agent"
                    className="max-h-40 min-h-8 flex-1 resize-none bg-transparent px-2 py-1.5 text-[15px] leading-6 outline-none placeholder:text-ink-faint"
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
                        data-round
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
                        data-round
                    >
                        <Icon name="arrow-up" />
                    </button>
                )}
            </form>
        </div>
    )
}
