/**
 * UiConfig — what the server tells the frontend to render around the chat.
 *
 * `GET /api/config` carries a `ui` section written by the backend's
 * `WebChannel` setters: the title and logo, the welcome header, the conversation
 * starters, which themes the switcher offers, and which frontend event
 * plugins the chat store should enable. `fetchUiConfig` only normalizes the
 * payload (all fields are optional server-side); `@ragbits/chat` owns plugin
 * registration and resolves these names because a chat plugin may contribute
 * both event folding and React renderers.
 */

export interface UiConfig {
    /** What the chat header calls this deployment — the name the agent is served under, unless the
     *  app set its own. `null` on a server that publishes none, and the header keeps its default. */
    title: string | null
    /** The product mark (`ui.logo_url`), already resolved against the API root so a relative
     *  `brand/logo.svg` loads from the agent's server, not the host page. `null` → no mark. */
    logoUrl: string | null
    welcome: { title: string | null; message: string | null }
    /** Prompt chips under the welcome message; empty → keep the app's own defaults. */
    conversationStarters: string[]
    /** Theme switcher cycle order; empty → keep the app's own defaults. */
    themes: string[]
    defaultTheme: string | null
    /** The theme extensions the server added (`ui.themes.custom`, ADR 0272), by id: a switcher
     *  name whose base is one of these wears that theme's generated stylesheet over its `extends`. */
    customThemes: Record<string, CustomTheme>
    /** Enabled frontend plugins — the ids of the server's installed extensions that ship UI,
     * derived server-side (never hand-authored). Resolved by `@ragbits/chat`. */
    plugins: string[]
    /** Whether the composer offers a file picker for uploading artifacts to the agent. */
    supportsUpload: boolean
    /** The request gate's attachment caps (`ui.upload_limits`, ADR 0102), for the composer to
     *  refuse the same files first. `null` when uploads are off or the payload is missing or
     *  malformed — the widget then offers no uploads rather than guessing limits. */
    uploadLimits: UploadLimits | null
    /** Where the deployment's admin console lives (`ui.console_url`, ADR 0142) — relative to the
     *  page (`/admin/`) or absolute. `null` when the application published none; the widget
     *  then offers no console link. */
    consoleUrl: string | null
    /** Whether the server can sign anyone in at all — the full variant's sign-in gate checks this
     * before ever showing a "Sign in" screen (`authentication.enabled` at the top level of
     * `/api/config`, a sibling of `ui`, not nested under it). */
    accountLinksUrl?: string
    authEnabled: boolean
    /** Which sign-in flows the server offers (`authentication.auth_types`): `'oauth2'` for the
     * Google redirect, `'password'` for a local username/password form. A server may offer both,
     * so the gate renders per entry rather than choosing one. Empty while config is unresolved,
     * and empty when `authEnabled` is false.
     *
     * Superseded by {@link authProviders}, which names each provider rather than its flow — a
     * server offering two redirect providers reports `['oauth2']` here and both of them there.
     * Kept because a server may predate `authentication.providers`. */
    authTypes: string[]
    /** Every sign-in provider the server serves (`authentication.providers`), in the order it
     * offers them. The gate renders one button per `'redirect'` provider and a form when any
     * `'credentials'` provider is present. Empty against a server that predates the field — the
     * gate falls back to {@link authTypes} there. */
    authProviders: AuthProvider[]
    /** The raw `features` map (`/api/config`, a sibling of `ui`): key presence per extension id
     * says the feature is on; each extension's UI parses its own payload. */
    features: Record<string, unknown>
    /** Catalog only (id/name/description) of the connections this server declares — a sibling of
     * `ui`/`authentication`. Per-user connected status comes from `ConnectionsClient.list()`, not
     * here (this endpoint is unauthenticated). Empty → the widget shows no connections affordance. */
    connections: ConnectionCatalogEntry[]
}

/** One added theme, as the switcher needs it. */
export interface CustomTheme {
    label: string
    /** The built-in token set it lays its tokens over — the `data-agui-theme` value, `null` for
     *  the base palette (`default`). */
    extends: string | null
    /** Whether it has a dark half (`<id>-dark`, `<id>-system`). */
    dark: boolean
    /** Its generated stylesheet, resolved against the API root. */
    stylesheet: string
}

/** Attachment caps in the composer's terms. `allowedMimeTypes` empty accepts any declared type. */
export interface UploadLimits {
    maxSizeBytes: number
    maxAttachments: number
    /** Combined size of one message's attachments; absent means only the per-file cap applies. */
    maxTotalBytes?: number
    allowedMimeTypes: string[]
}

export interface ConnectionCatalogEntry {
    id: string
    displayName: string
    description: string | null
}

/** One sign-in provider as the server describes it. `kind` is what the gate renders from: a
 * `'redirect'` provider becomes a button that asks `/api/auth/authorize/{name}` for a URL, a
 * `'credentials'` one becomes the username/password form. */
export interface AuthProvider {
    name: string
    displayName: string
    kind: 'redirect' | 'credentials'
}

export const EMPTY_UI_CONFIG: UiConfig = {
    title: null,
    logoUrl: null,
    welcome: { title: null, message: null },
    conversationStarters: [],
    themes: [],
    defaultTheme: null,
    customThemes: {},
    plugins: [],
    supportsUpload: false,
    uploadLimits: null,
    consoleUrl: null,
    authEnabled: false,
    authTypes: [],
    authProviders: [],
    features: {},
    connections: [],
}

const stringList = (value: unknown): string[] =>
    Array.isArray(value)
        ? value.filter((item): item is string => typeof item === 'string')
        : []

/** `authentication.providers`, keeping only entries the gate could actually render. An unknown
 * `kind` is dropped rather than guessed: a provider this client does not understand is one it
 * cannot draw a working control for, and a button that goes nowhere is worse than no button. */
function parseAuthProviders(value: unknown): AuthProvider[] {
    if (!Array.isArray(value)) return []
    return value.flatMap((entry) => {
        if (typeof entry !== 'object' || entry === null) return []
        const { name, display_name: displayName, kind } = entry as Record<string, unknown>
        if (typeof name !== 'string' || !name) return []
        if (kind !== 'redirect' && kind !== 'credentials') return []
        return [
            {
                name,
                displayName: typeof displayName === 'string' && displayName ? displayName : name,
                kind,
            },
        ]
    })
}

/** A server-published URL as the browser should load it: absolute ones (and `data:`) unchanged, a
 *  relative one against the API root — the agent's own directory, which is what the server meant
 *  by it whether the widget is the stock app behind a path prefix or embedded on another origin.
 *  Unresolvable → `null`, so the widget draws no mark rather than a broken image. */
export function resolveAgainstApi(value: unknown, baseUrl: string): string | null {
    if (typeof value !== 'string' || !value.trim()) return null
    try {
        const page = typeof document !== 'undefined' ? document.baseURI : undefined
        const root = new URL(`${baseUrl.replace(/\/$/, '')}/`, page)
        return new URL(value, root).href
    } catch {
        return null
    }
}

const THEME_ID = /^[a-z][a-z0-9_]*$/

/** `ui.themes.custom` → the added themes, dropping any entry the widget could not wear. */
function parseCustomThemes(value: unknown, baseUrl: string): Record<string, CustomTheme> {
    if (typeof value !== 'object' || value === null || Array.isArray(value)) return {}
    return Object.fromEntries(
        Object.entries(value as Record<string, unknown>).flatMap(([id, raw]) => {
            if (!THEME_ID.test(id) || typeof raw !== 'object' || raw === null) return []
            const entry = raw as Record<string, unknown>
            const stylesheet = resolveAgainstApi(entry.stylesheet, baseUrl)
            if (stylesheet === null) return []
            const base = typeof entry.extends === 'string' ? entry.extends : 'deepsense'
            const theme: CustomTheme = {
                label: typeof entry.label === 'string' && entry.label ? entry.label : id,
                extends: base === 'default' ? null : base,
                dark: entry.dark === true,
                stylesheet,
            }
            return [[id, theme]]
        })
    )
}

const positiveInteger = (value: unknown): value is number =>
    typeof value === 'number' && Number.isSafeInteger(value) && value > 0

/** `ui.upload_limits` → composer limits. Anything malformed is `null`: the gate is the contract,
 *  and a composer that cannot pre-validate with the server's caps offers no uploads. */
function parseUploadLimits(value: unknown): UploadLimits | null {
    if (typeof value !== 'object' || value === null || Array.isArray(value)) return null
    const raw = value as Record<string, unknown>
    const types = raw.allowed_mime_types
    if (!positiveInteger(raw.max_bytes) || !positiveInteger(raw.max_count) || !positiveInteger(raw.max_total_bytes))
        return null
    if (types !== null && !(Array.isArray(types) && types.length > 0 && types.every((t) => typeof t === 'string')))
        return null
    return {
        maxSizeBytes: raw.max_bytes,
        maxAttachments: raw.max_count,
        maxTotalBytes: raw.max_total_bytes,
        allowedMimeTypes: types === null ? [] : [...(types as string[])],
    }
}

/** The raw `features` map: extension id → public feature config. Malformed → empty (off). */
function parseFeatures(features: unknown): Record<string, unknown> {
    if (typeof features !== 'object' || features === null || Array.isArray(features)) return {}
    return features as Record<string, unknown>
}

/** Normalize `/api/config`'s `connections.available` into typed catalog entries; anything
 * malformed is dropped rather than blocking config. */
const connectionCatalog = (value: unknown): ConnectionCatalogEntry[] => {
    if (!Array.isArray(value)) return []
    const entries: ConnectionCatalogEntry[] = []
    for (const item of value) {
        if (typeof item !== 'object' || item === null) continue
        const row = item as {
            id?: unknown
            display_name?: unknown
            description?: unknown
        }
        if (typeof row.id !== 'string') continue
        entries.push({
            id: row.id,
            displayName:
                typeof row.display_name === 'string'
                    ? row.display_name
                    : row.id,
            description:
                typeof row.description === 'string' ? row.description : null,
        })
    }
    return entries
}

/**
 * Fetch and normalize `/api/config`'s `ui` section. Only a **404/410** — a genuine "older server /
 * no `ui` section configured" answer — resolves to `EMPTY_UI_CONFIG`. Any other non-`ok` status
 * (a transient 5xx from a proxy, an unexpected 4xx) *rejects*, together with network/parse
 * failures: whether the server has auth configured is exactly what's unknown then, so it must not
 * be silently reported as `authEnabled: false` (which would boot the widget with no sign-in gate
 * until a full reload). Callers that gate on `authEnabled` keep treating a reject as unresolved
 * (e.g. retry) rather than fail open.
 */
export async function fetchUiConfig(
    baseUrl: string,
    headers?: Record<string, string>
): Promise<UiConfig> {
    const response = await fetch(
        `${baseUrl.replace(/\/$/, '')}/api/config`,
        { credentials: 'include', headers }
    )
    if (!response.ok) {
        if (response.status === 404 || response.status === 410) {
            return EMPTY_UI_CONFIG
        }
        throw new Error(
            `/api/config responded ${response.status} ${response.statusText}`
        )
    }
    const payload = (await response.json()) as {
        ui?: {
            title?: unknown
            logo_url?: unknown
            welcome?: { title?: unknown; message?: unknown }
            conversation_starters?: unknown
            themes?: { available?: unknown; default?: unknown; custom?: unknown }
            plugins?: unknown
            supports_upload?: unknown
            upload_limits?: unknown
            console_url?: unknown
        }
        supports_upload?: unknown
        authentication?: { enabled?: unknown; auth_types?: unknown; providers?: unknown; account_links_url?: unknown }
        features?: unknown
        connections?: { available?: unknown }
    }
    // `authentication`, `features`, and `connections` are siblings of `ui`, not nested under it —
    // read them independently so none depends on whether the server also configured any `ui`.
    const authEnabled = payload.authentication?.enabled === true
    // Only when sign-in is on. A server that reports `enabled: false` has no flow to offer, so
    // carrying its `auth_types` (or its `providers`) forward would let the gate render a form
    // nothing answers.
    const accountLinksUrl = authEnabled && payload.authentication?.account_links_url === '/admin/sign-ins' ? '/admin/sign-ins' : undefined
    const authTypes = authEnabled ? stringList(payload.authentication?.auth_types) : []
    const authProviders = authEnabled ? parseAuthProviders(payload.authentication?.providers) : []
    const features = parseFeatures(payload.features)
    const connections = connectionCatalog(payload.connections?.available)
    // `supports_upload` is mirrored to the top level by the server; the `ui` copy is the source.
    const supportsUpload =
        payload.ui?.supports_upload === true || payload.supports_upload === true
    const uploadLimits = supportsUpload ? parseUploadLimits(payload.ui?.upload_limits) : null
    const ui = payload.ui
    if (ui === undefined)
        return {
            ...EMPTY_UI_CONFIG,
            authEnabled,
            authTypes,
            authProviders,
            accountLinksUrl,
            features,
            connections,
            supportsUpload,
            uploadLimits,
        }
    return {
        title: typeof ui.title === 'string' && ui.title ? ui.title : null,
        logoUrl: resolveAgainstApi(ui.logo_url, baseUrl),
        welcome: {
            title:
                typeof ui.welcome?.title === 'string'
                    ? ui.welcome.title
                    : null,
            message:
                typeof ui.welcome?.message === 'string'
                    ? ui.welcome.message
                    : null,
        },
        conversationStarters: stringList(ui.conversation_starters),
        themes: stringList(ui.themes?.available),
        defaultTheme:
            typeof ui.themes?.default === 'string'
                ? ui.themes.default
                : null,
        customThemes: parseCustomThemes(ui.themes?.custom, baseUrl),
        plugins: stringList(ui.plugins),
        supportsUpload,
        uploadLimits,
        consoleUrl: typeof ui.console_url === 'string' && ui.console_url !== '' ? ui.console_url : null,
        authEnabled,
        authTypes,
        authProviders,
        accountLinksUrl,
        features,
        connections,
    }
}
