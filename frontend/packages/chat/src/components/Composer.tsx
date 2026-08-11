import { useRef, useState } from 'react'
import type { UserAttachment } from '@ragbits/agui'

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

    return (
        <div className="space-y-1.5">
            {attachments.length > 0 && (
                <ul className="flex flex-wrap gap-1.5">
                    {attachments.map((att, index) => (
                        <li
                            key={`${att.name}-${index}`}
                            className="inline-flex items-center gap-1 rounded border border-line bg-surface px-2 py-0.5 text-xs text-ink-muted"
                        >
                            <span aria-hidden>📎</span>
                            <span className="max-w-40 truncate">{att.name}</span>
                            <button
                                type="button"
                                aria-label={`Remove ${att.name}`}
                                onClick={() => removeAttachment(index)}
                                className="text-ink-faint hover:text-alert"
                            >
                                ✕
                            </button>
                        </li>
                    ))}
                </ul>
            )}
            {error && <p className="text-xs text-alert">{error}</p>}
            <form
                className="flex items-end gap-2 rounded-lg border border-line bg-surface p-2 shadow-sm focus-within:border-accent/60"
                onSubmit={(event) => {
                    event.preventDefault()
                    send()
                }}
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
                            className="pb-1 pl-1 text-[15px] text-ink-faint select-none hover:text-accent"
                        >
                            📎
                        </button>
                    </>
                )}
                <span
                    aria-hidden
                    className="pb-1.5 pl-1 font-mono text-[15px] text-accent select-none"
                >
                    ❯
                </span>
                <textarea
                    ref={textareaRef}
                    value={text}
                    rows={1}
                    placeholder={placeholder}
                    aria-label="Message the agent"
                    className="max-h-40 min-h-7 flex-1 resize-none bg-transparent py-1 font-mono text-[14px] leading-6 outline-none placeholder:text-ink-faint"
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
                {streaming ? (
                    <button
                        type="button"
                        onClick={onStop}
                        className="rounded-md border border-line px-3 py-1.5 text-sm font-medium text-ink-muted hover:border-alert hover:text-alert focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
                    >
                        Stop
                    </button>
                ) : (
                    <button
                        type="submit"
                        disabled={!canSend}
                        className="rounded-md bg-ink px-3.5 py-1.5 text-sm font-medium text-surface hover:bg-ink/85 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent disabled:opacity-40"
                    >
                        Send
                    </button>
                )}
            </form>
        </div>
    )
}
