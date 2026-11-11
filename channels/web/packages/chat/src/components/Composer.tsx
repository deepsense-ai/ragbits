import { useCallback, useEffect, useId, useRef, useState, type DragEvent, type KeyboardEvent } from 'react'
import type { UploadLimits, UserAttachment } from '@ragbits/agui'
import { Icon } from '@ragbits/agui-react'
import type { SlashCommand } from '../plugins'
import { useHasScope } from '../scopes'
import { ComposerPicker, ComposerToggle, type PickerOption } from './ComposerPicker'
import { acceptList, declaredType } from './fileType'
import { PREVIEW_SCOPE } from './Placeholders'
import { useToast } from './Toast'

export type { UploadLimits }

/** Uploads ride the request body as base64, so keep them small. */
const DEFAULT_UPLOAD_LIMITS: UploadLimits = {
    maxSizeBytes: 5 * 1024 * 1024,
    maxAttachments: 5,
    allowedMimeTypes: [],
}

/* PROTOTYPE — the turn controls (ADR 0142) drawn with stand-in choices, for callers holding the
   preview scope. Nothing here reaches the send yet: the seam that carries a choice with the run
   comes with the first real one. */
type ModelChoice = 'opus' | 'sonnet' | 'gpt' | 'gemini'
const MODELS: readonly PickerOption<ModelChoice>[] = [
    { value: 'opus', label: 'Claude Opus 5', hint: 'Most capable' },
    { value: 'sonnet', label: 'Claude Sonnet 5', hint: 'Fast and balanced' },
    { value: 'gpt', label: 'GPT-5' },
    { value: 'gemini', label: 'Gemini 3 Pro' },
]
type Reasoning = 'low' | 'medium' | 'high'
const REASONING: readonly PickerOption<Reasoning>[] = [
    { value: 'low', label: 'Low', hint: 'Quick answers' },
    { value: 'medium', label: 'Medium', hint: 'The default' },
    { value: 'high', label: 'High', hint: 'Thinks longer' },
]
const TURN_CONTROLS_SOON = 'Model and reasoning choices are not wired yet — coming soon'

/** The stand-in turn controls: UI state only, plus a notice that the choice goes nowhere yet. */
function TurnControls() {
    const { notify } = useToast()
    const [model, setModel] = useState<ModelChoice>('opus')
    const [reasoning, setReasoning] = useState<Reasoning>('medium')
    const [deepThinking, setDeepThinking] = useState(false)
    return (
        <>
            <ComposerPicker
                icon="cpu"
                name="Model"
                value={model}
                options={MODELS}
                testId="composer-model"
                onChange={(next) => {
                    setModel(next)
                    notify(TURN_CONTROLS_SOON)
                }}
            />
            <ComposerPicker
                icon="gauge"
                name="Reasoning"
                value={reasoning}
                options={REASONING}
                align="end"
                testId="composer-reasoning"
                onChange={(next) => {
                    setReasoning(next)
                    notify(TURN_CONTROLS_SOON)
                }}
            />
            <ComposerToggle
                icon="brain"
                label="Deep thinking"
                pressed={deepThinking}
                testId="composer-deep-thinking"
                onToggle={() => {
                    setDeepThinking((on) => !on)
                    notify(TURN_CONTROLS_SOON)
                }}
            />
        </>
    )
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

/**
 * The word being typed is a command name: `/we`, `please tell me about /re` — never a name already
 * followed by a space (`/weekly-status team`), nor prose. Group 1 is the prose before it, group 2
 * the partial name.
 */
const COMMAND_AT_END = /^([\s\S]*?)(?:^|\s)\/(\S*)$/

/**
 * The commands the writer's partial name still matches (ADR 0124): name prefixes first, then —
 * once there are two characters to go on — names containing it, so `/status` finds
 * `weekly-status`. Descriptions are shown, not searched: two letters match too much prose.
 */
export function matchSlashCommands(commands: readonly SlashCommand[], text: string): SlashCommand[] {
    const typed = COMMAND_AT_END.exec(text)?.[2].toLowerCase()
    if (typed === undefined) return []
    const names = commands.map((command) => command.name.toLowerCase())
    const byPrefix = commands.filter((_, index) => names[index].startsWith(typed))
    if (typed.length < 2) return byPrefix
    const within = commands.filter((command, index) => !byPrefix.includes(command) && names[index].includes(typed))
    const matched = [...byPrefix, ...within]
    // Commands above skills, as the menu lists them, with the divider between the two.
    return [...matched.filter((command) => !command.skill), ...matched.filter((command) => command.skill)]
}

export function Composer({
    sendBlocked,
    finishing = false,
    onSend,
    onStop,
    allowUploads = false,
    uploadLimits = DEFAULT_UPLOAD_LIMITS,
    placeholder = 'Message the agent — try "make a plan"',
    draft = null,
    restoreNonce,
    onDraftRestored,
    slashCommands,
    barSlotRef,
}: {
    /**
     * A run is open that a send would interrupt: sending and attaching are blocked. False again
     * once the run's `RUN_FINISHED` has folded, even though its stream may still be open — the
     * store closes that stream before it sends (`ChatState.replyFinished`).
     */
    sendBlocked: boolean
    /**
     * The turn has ended but its run is still open while the server commits it.
     *
     * The Stop key goes away: there is no reply left to stop, and stopping here would only
     * abort the server's own bookkeeping for a turn the writer watched finish. Whether sending
     * is allowed is `sendBlocked`'s to say.
     */
    finishing?: boolean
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
    /** The slash menu's entries (ADR 0124); none, and a leading `/` is just text. */
    slashCommands?: readonly SlashCommand[]
    /** Receives the bar's plugin slot (`ctx.slots.composerBar`), beside Attach and before Send. */
    barSlotRef?: (element: HTMLElement | null) => void
}) {
    const [text, setText] = useState('')
    const [attachments, setAttachments] = useState<UserAttachment[]>([])
    const [error, setError] = useState<string | null>(null)
    const textareaRef = useRef<HTMLTextAreaElement>(null)
    const fileInputRef = useRef<HTMLInputElement>(null)

    const [reading, setReading] = useState(false)
    const readingRef = useRef(false)
    const canSend =
        !reading && !sendBlocked && (text.trim() !== '' || attachments.length > 0)
    const preview = useHasScope(PREVIEW_SCOPE)

    // The slash menu: open while the message is still a command name and something matches, closed
    // by Escape until the text changes again. The highlight is an index into the current matches.
    const suggestions = slashCommands?.length ? matchSlashCommands(slashCommands, text) : []
    const [menuDismissed, setMenuDismissed] = useState(false)
    const [highlight, setHighlight] = useState(0)
    const menuOpen = suggestions.length > 0 && !menuDismissed
    const menuId = useId()
    // The server reads a slash invocation only at the start of the message (ADR 0118), so a pick
    // made after prose moves the command to the front and keeps the prose as its arguments.
    const pick = (command: SlashCommand) => {
        const rest = COMMAND_AT_END.exec(text)?.[1].trim() ?? ''
        setText(rest ? `/${command.name} ${rest} ` : `/${command.name} `)
        setMenuDismissed(true)
        textareaRef.current?.focus()
    }
    const onMenuKey = (event: KeyboardEvent<HTMLTextAreaElement>): boolean => {
        if (!menuOpen) return false
        switch (event.key) {
            case 'ArrowDown':
                setHighlight((index) => (index + 1) % suggestions.length)
                break
            case 'ArrowUp':
                setHighlight((index) => (index + suggestions.length - 1) % suggestions.length)
                break
            case 'Enter':
            case 'Tab':
                pick(suggestions[Math.min(highlight, suggestions.length - 1)])
                break
            case 'Escape':
                setMenuDismissed(true)
                break
            default:
                return false
        }
        event.preventDefault()
        return true
    }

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
        if (sendBlocked || !canSend) return
        onSend(text, attachments.length ? attachments : undefined)
        setText('')
        setAttachments([])
        setError(null)
        const textarea = textareaRef.current
        if (textarea) textarea.style.height = 'auto'
    }

    const addFiles = async (files: FileList | null) => {
        if (!files?.length || readingRef.current || sendBlocked) return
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
            const mimeType = declaredType(file, uploadLimits.allowedMimeTypes)
            if (mimeType === null) {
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
                    mimeType,
                    kind: attachmentKind(mimeType),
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
                {menuOpen && (
                    <ul
                        id={menuId}
                        role="listbox"
                        aria-label="Slash commands"
                        className="agui-slash-menu mb-1 max-h-56 overflow-y-auto rounded-agui border border-line bg-paper p-1 text-sm shadow-md"
                    >
                        {suggestions.map((command, index) => [
                            command.skill && index > 0 && !suggestions[index - 1].skill && (
                                <li
                                    key="skills"
                                    role="presentation"
                                    aria-hidden
                                    className="flex items-center gap-2 px-2 pt-2 pb-1 text-xs text-ink-faint"
                                >
                                    Skills
                                    <span className="h-px flex-1 bg-line" />
                                </li>
                            ),
                            <li
                                key={command.name}
                                role="option"
                                aria-selected={index === Math.min(highlight, suggestions.length - 1)}
                                className={`flex cursor-pointer flex-col gap-0.5 rounded px-2 py-1.5 ${
                                    index === Math.min(highlight, suggestions.length - 1) ? 'bg-surface' : 'hover:bg-surface'
                                }`}
                                onMouseEnter={() => setHighlight(index)}
                                onMouseDown={(event) => {
                                    // Before the textarea loses focus, so picking never blurs the box.
                                    event.preventDefault()
                                    pick(command)
                                }}
                            >
                                <span className="font-mono">
                                    /{command.name}
                                    {command.hint && <span className="ml-1.5 text-ink-faint">{command.hint}</span>}
                                </span>
                                <span className="text-xs text-ink-muted">{command.description}</span>
                            </li>,
                        ])}
                    </ul>
                )}
                <textarea
                    ref={textareaRef}
                    value={text}
                    rows={1}
                    placeholder={placeholder}
                    aria-label="Message the agent"
                    className="max-h-40 min-h-12 w-full resize-none bg-transparent px-1 py-1 text-[15px] leading-6 outline-none placeholder:text-ink-faint"
                    aria-autocomplete={slashCommands?.length ? 'list' : undefined}
                    aria-controls={menuOpen ? menuId : undefined}
                    aria-expanded={slashCommands?.length ? menuOpen : undefined}
                    onChange={(event) => {
                        setText(event.target.value)
                        setMenuDismissed(false)
                        setHighlight(0)
                        const el = event.target
                        el.style.height = 'auto'
                        el.style.height = `${el.scrollHeight}px`
                    }}
                    onKeyDown={(event) => {
                        if (onMenuKey(event)) return
                        if (event.key === 'Enter' && !event.shiftKey) {
                            event.preventDefault()
                            send()
                        }
                    }}
                />
                <div className="agui-composer-bar flex flex-wrap items-center gap-1.5">
                    {allowUploads && (
                        <>
                            <input
                                ref={fileInputRef}
                                type="file"
                                multiple
                                accept={acceptList(uploadLimits.allowedMimeTypes)}
                                disabled={reading || sendBlocked}
                                className="hidden"
                                onChange={(event) => void addFiles(event.target.files)}
                            />
                            <button
                                type="button"
                                disabled={reading || sendBlocked}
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
                    {preview && <TurnControls />}
                    {/* Plugins' turn controls; `contents` so what is portalled joins the bar's row. */}
                    {barSlotRef && <div ref={barSlotRef} data-chat-slot="composer-bar" className="contents" />}
                {/* One key in one place: send while idle, stop while streaming. The accessible
                    name carries the verb the glyph implies, so nothing is lost by dropping the
                    visible label. `ml-auto` (not a spacer) keeps it at the row's end when the bar
                    wraps: a spacer would stay on the first line and strand it at the left. */}
                {sendBlocked && !finishing ? (
                    <button
                        type="button"
                        onClick={onStop}
                        aria-label="Stop"
                        title="Stop generating"
                        className="agui-button ml-auto"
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
                        className="agui-button ml-auto"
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
