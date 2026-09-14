/**
 * SettingsModal — the header gear's modal: the form this server declared, filled with whatever
 * this user saved last.
 *
 * The values are the *user's*, not the conversation's: they are stored per user and apply to every
 * chat, which is what ragbits v1 did by keeping them in the browser and resending them per request.
 *
 * The overlay is the widget's shell surface (a `modal`), so Esc, the focus trap, returning focus to
 * the gear and the one-modal-at-a-time rule are the shell's, not this file's.
 */
import { type ReactNode, useId, useState } from 'react'
import { ShellSurface, ShellSurfaces } from '@ragbits/chat'
import { initialValue, type SettingsField, type SettingsForm } from './schema'

function Field({
    field,
    value,
    onChange,
}: {
    field: SettingsField
    value: unknown
    onChange: (next: unknown) => void
}) {
    const id = useId()
    const describedBy = field.description ? `${id}-hint` : undefined

    const control = () => {
        if (field.type === 'array') {
            const items = Array.isArray(value) ? value as string[] : []
            return (
                <div id={id} role="group" aria-label={field.label} aria-describedby={describedBy}>
                    {items.map((item, index) => (
                        <div key={index} className="flex gap-2 py-1">
                            <textarea
                                rows={1}
                                aria-label={`${field.label} ${index + 1}`}
                                value={item}
                                onChange={(event) => onChange(items.map((entry, i) => i === index ? event.target.value : entry))}
                                className="min-w-0 flex-1 rounded-md border border-line bg-surface px-2 py-1 text-sm"
                            />
                            <button type="button" aria-label={`Remove ${field.label} ${index + 1}`} onClick={() => onChange(items.filter((_, i) => i !== index))}>Remove</button>
                        </div>
                    ))}
                    <button type="button" onClick={() => onChange([...items, ''])}>Add {field.label}</button>
                </div>
            )
        }
        if (field.type === 'boolean') {
            return (
                <input
                    id={id}
                    type="checkbox"
                    checked={value === true}
                    aria-describedby={describedBy}
                    onChange={(event) => onChange(event.target.checked)}
                    className="size-4 accent-accent"
                />
            )
        }
        if (field.options) {
            return (
                <select
                    id={id}
                    value={typeof value === 'string' ? value : ''}
                    aria-describedby={describedBy}
                    onChange={(event) => onChange(event.target.value)}
                    className="w-full rounded-md border border-line bg-surface px-2 py-1 text-sm"
                >
                    {field.options.map((option) => (
                        <option key={option} value={option}>
                            {option}
                        </option>
                    ))}
                </select>
            )
        }
        if (field.type === 'string') {
            return (
                <input
                    id={id}
                    type="text"
                    value={typeof value === 'string' ? value : ''}
                    aria-describedby={describedBy}
                    onChange={(event) => onChange(event.target.value)}
                    className="w-full rounded-md border border-line bg-surface px-2 py-1 text-sm"
                />
            )
        }
        return (
            <input
                id={id}
                type="number"
                value={typeof value === 'number' ? value : ''}
                aria-describedby={describedBy}
                step={field.type === 'integer' ? 1 : 'any'}
                onChange={(event) => {
                    // An empty box is not 0 — it is "nothing typed yet". Coercing it to 0 would
                    // silently save a number the user never chose.
                    if (event.target.value === '') return onChange('')
                    const parsed =
                        field.type === 'integer'
                            ? Number.parseInt(event.target.value, 10)
                            : Number.parseFloat(event.target.value)
                    onChange(Number.isNaN(parsed) ? '' : parsed)
                }}
                className="w-full rounded-md border border-line bg-surface px-2 py-1 text-sm"
            />
        )
    }

    const inline = field.type === 'boolean'
    return (
        <div className={inline ? 'flex items-start gap-2' : 'space-y-1'}>
            {inline && control()}
            <div className="min-w-0 flex-1">
                <label htmlFor={id} className="text-sm font-medium">
                    {field.label}
                </label>
                {field.description && (
                    <p id={describedBy} className="text-xs text-ink-muted">
                        {field.description}
                    </p>
                )}
            </div>
            {!inline && control()}
        </div>
    )
}

/**
 * The form alone — fields, the note about unrenderable ones, the error line and the Cancel/Save
 * row — for hosts that supply their own shell (a side drawer, a settings page). `SettingsModal`
 * is this inside the widget's shell surface.
 */
export function SettingsForm({
    form,
    saved,
    onSave,
    onClose,
    renderField,
    actions,
    disabled = false,
}: {
    disabled?: boolean
    renderField?: (field: SettingsField, value: unknown, onChange: (next: unknown) => void) => ReactNode
    actions?: ReactNode
    form: SettingsForm
    saved: Record<string, unknown>
    onSave: (values: Record<string, unknown>) => Promise<void>
    /** Cancel, and what a successful save ends with. */
    onClose: () => void
}) {
    const [values, setValues] = useState<Record<string, unknown>>(() =>
        Object.fromEntries(form.fields.map((field) => [field.name, initialValue(field, saved)]))
    )
    const [saving, setSaving] = useState(false)
    const [error, setError] = useState<string | null>(null)

    const save = async () => {
        if (saving || disabled) return
        setSaving(true)
        setError(null)
        try {
            // A number field left blank is omitted rather than sent as "": the server validates
            // types, and "" is not a number. Omitting is what "leave this unset" means.
            const payload = Object.fromEntries(
                Object.entries(values).filter(([, value]) => value !== '')
            )
            await onSave(payload)
            onClose()
        } catch (cause) {
            setError(
                cause instanceof Error && cause.message
                    ? cause.message
                    : "Couldn't save those settings. Try again in a moment."
            )
            setSaving(false)
        }
    }

    return (
        <div className="agui-settings-form">
            <div className="space-y-4">
                {form.fields.map((field) => (
                    <div key={field.name}>{renderField?.(field, values[field.name], (next) => setValues(current => ({ ...current, [field.name]: next }))) ?? <Field
                        key={field.name}
                        field={field}
                        value={values[field.name]}
                        onChange={(next) =>
                            setValues((current) => ({ ...current, [field.name]: next }))
                        }
                    />}</div>
                ))}
            </div>

            {form.unsupported.length > 0 && (
                // Shown, not swallowed: the app author is the only one who can fix a field
                // shape this panel cannot render, and they cannot fix what they cannot see.
                <p className="mt-4 border-t border-line pt-3 text-xs text-ink-muted">
                    Not shown here: <code>{form.unsupported.join(', ')}</code> — this panel
                    renders flat boolean, text, choice, number and string-list fields.
                </p>
            )}

            {error && <p role="alert" className="mt-3 text-xs text-alert">{error}</p>}

            <div className="agui-settings-actions mt-5 flex flex-wrap justify-end gap-2">
                {actions}
                <button
                    type="button"
                    onClick={onClose}
                    className="agui-button"
                    data-variant="bordered"
                    data-size="sm"
                >
                    {form.fields.length === 0 ? 'Close' : 'Cancel'}
                </button>
                {/* With nothing renderable the dialog exists only to explain why. Offering
                    Save would PUT an empty object over whatever the user has stored. */}
                {form.fields.length > 0 && (
                    <button
                        type="button"
                        onClick={save}
                        disabled={saving || disabled}
                        className="agui-button"
                        data-variant="solid"
                        data-size="sm"
                    >
                        {saving ? 'Saving…' : 'Save'}
                    </button>
                )}
            </div>
        </div>
    )
}

export type SettingsModalProps = Parameters<typeof SettingsForm>[0] & {
    /** The widget's surface registry, `ctx.shell`. Without one (a host mounting the modal outside a
     *  widget) the modal arbitrates only itself. */
    shell?: ShellSurfaces
    /** Defaults to open while mounted. */
    open?: boolean
    /** The user's saved values are still being read: the form waits for them, or its initial state
     *  would snapshot the schema defaults and Save would write those over what is stored. */
    loading?: boolean
}

export function SettingsModal({ shell, open = true, loading = false, ...form }: SettingsModalProps) {
    const [local] = useState(() => new ShellSurfaces())
    return (
        <ShellSurface
            shell={shell ?? local}
            kind="modal"
            id="settings.form"
            open={open}
            onClose={form.onClose}
            title="Settings"
            subtitle="These apply to every conversation."
            testId="settings-modal"
        >
            {loading ? (
                <p role="status" aria-busy="true" className="text-sm text-ink-muted">
                    Loading your settings…
                </p>
            ) : (
                <SettingsForm {...form} />
            )}
        </ShellSurface>
    )
}
