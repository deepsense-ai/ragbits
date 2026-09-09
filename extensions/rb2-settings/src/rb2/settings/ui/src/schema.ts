/**
 * The JSON Schema subset the settings panel renders.
 *
 * The server publishes only the fields it can validate (`ragbits_settings.schema.supported_fields`),
 * so this parser and that module describe one contract from two sides — keep them in step. Anything
 * the server could not support arrives separately in `unsupported`, to be *shown* rather than
 * dropped: a field that silently never renders is indistinguishable from a bug in the app's model.
 */

export type SettingsFieldType = 'boolean' | 'string' | 'number' | 'integer' | 'array'

export interface SettingsField {
    name: string
    type: SettingsFieldType
    /** The schema's `title`, else the raw property name. */
    label: string
    description: string | null
    /** Present only for a string with an `enum` — renders a select rather than a text input. */
    options: string[] | null
    default: unknown
}

export interface SettingsForm {
    fields: SettingsField[]
    /** Declared field names the server could not publish (nested objects, non-string arrays, `$ref`). */
    unsupported: string[]
}

const TYPES = new Set<string>(['boolean', 'string', 'number', 'integer'])

/** `features.settings` → a form, or `null` when this server declares none (the feature is off). */
export function parseSettingsConfig(featureConfig: unknown): SettingsForm | null {
    const raw = (featureConfig ?? {}) as { form?: unknown; unsupported?: unknown }
    const form = raw.form as { properties?: unknown } | undefined
    if (typeof form !== 'object' || form === null) return null

    const properties = form.properties
    if (typeof properties !== 'object' || properties === null) return null

    const fields: SettingsField[] = []
    for (const [name, value] of Object.entries(properties as Record<string, unknown>)) {
        if (typeof value !== 'object' || value === null) continue
        const spec = value as {
            type?: unknown
            title?: unknown
            description?: unknown
            items?: { type?: unknown }
            enum?: unknown
            default?: unknown
        }
        if (typeof spec.type !== 'string') continue
        if (!TYPES.has(spec.type) && !(spec.type === 'array' && spec.items?.type === 'string')) continue
        const options =
            spec.type === 'string' && Array.isArray(spec.enum)
                ? spec.enum.filter((o): o is string => typeof o === 'string')
                : null
        fields.push({
            name,
            type: spec.type as SettingsFieldType,
            label: typeof spec.title === 'string' ? spec.title : name,
            description: typeof spec.description === 'string' ? spec.description : null,
            options: options && options.length > 0 ? options : null,
            default: spec.default,
        })
    }

    const unsupported = Array.isArray(raw.unsupported)
        ? raw.unsupported.filter((n): n is string => typeof n === 'string')
        : []

    // Nothing renderable AND nothing to explain is the same as no form: a gear that opens an empty
    // dialog is worse than not offering one.
    //
    // But a form whose fields are *all* unsupported is the opposite case, and dropping it here broke
    // this module's own contract — `unsupported` exists "to be *shown* rather than dropped", and
    // returning null took the gear away, so the one user who most needed that list (their entire
    // settings model failed to publish) was the only one who could never see it. The panel renders
    // the explanation and offers nothing to save.
    if (fields.length === 0 && unsupported.length === 0) return null

    return { fields, unsupported }
}

/** The value a field starts at: what the user saved, else the schema's default, else a type zero. */
export function initialValue(field: SettingsField, saved: Record<string, unknown>): unknown {
    if (Object.hasOwn(saved, field.name)) return saved[field.name]
    if (field.default !== undefined) return field.default
    if (field.type === 'array') return []
    if (field.type === 'boolean') return false
    if (field.type === 'string') return field.options ? field.options[0] : ''
    return 0
}
