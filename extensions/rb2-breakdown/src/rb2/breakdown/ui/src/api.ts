/** The breakdown's routes (`ragbits_breakdown.router`) and the shapes they answer with. */
import { ApiError, apiErrorDetail, requireApiSuccess } from '@ragbits/agui'
import type { ChatPluginUiContext } from '@ragbits/chat'

export type Status = 'todo' | 'in_progress' | 'blocked' | 'done'

export const STATUSES: readonly Status[] = ['todo', 'in_progress', 'blocked', 'done']

export const STATUS_LABEL: Record<Status, string> = {
    todo: 'To do',
    in_progress: 'In progress',
    blocked: 'Blocked',
    done: 'Done',
}

/** Who may start a breakdown of one mode: the model, the person (`/breakdown`), or both. */
export type Invocation = 'agent' | 'user' | 'both'

export interface SpecialistInfo {
    id: string
    title: string
    description: string
}

export interface TemplateInfo {
    id: string
    title: string
    description: string
    invocation: Invocation
    extensible: boolean
}

/** A structured section's shape: the JSON schema its data follows, and the AG-UI widget that draws it. */
export interface SectionStructure {
    schema: Record<string, unknown>
    /** A `renderers.custom` name; null → the canvas shows the data as fields. */
    widget: string | null
}

export interface Section {
    id: string
    /** The template section it stands for; null for a free section. */
    key: string | null
    title: string
    brief: string
    status: Status
    /** A free section's markdown. */
    content: string
    /** A structured section's data. */
    data: Record<string, unknown> | null
    /** One of the template's own sections: never removed. */
    fixed: boolean
    structure: SectionStructure | null
    /** Who wrote the content last: the person on the canvas, or the assistant. */
    edited_by: 'user' | 'assistant' | null
    updated_at: string | null
    conversations: string[]
    specialist: SpecialistInfo | null
}

export interface Breakdown {
    breakdown_id: string
    title: string
    goal: string
    summary: string
    summary_edited_by: 'user' | 'assistant' | null
    revision: number
    template: TemplateInfo | null
    /** Whether sections can be added beyond the template's own. */
    extensible: boolean
    home_conversation_id: string
    created_at: string | null
    updated_at: string | null
    sections: Section[]
}

/** What a conversation is to a breakdown: its home, or a deep dive into one section. */
export interface ConversationBreakdown {
    breakdown: Breakdown
    role: 'home' | 'deep_dive'
    section_id: string | null
}

/** The `breakdown.changed` event every change emits (`ragbits_breakdown.capability.BREAKDOWN_EVENT`). */
export interface BreakdownEvent {
    breakdown_id: string
    title: string
    revision: number
    change: string
    home_conversation_id: string
}

export const BREAKDOWN_EVENT = 'breakdown.changed'

export function asBreakdownEvent(value: unknown): BreakdownEvent | null {
    const event = value as Partial<BreakdownEvent> | null
    return event && typeof event.breakdown_id === 'string' && typeof event.title === 'string'
        ? (event as BreakdownEvent)
        : null
}

type Ctx = Pick<ChatPluginUiContext, 'apiUrl' | 'authHeaders' | 'onAuthError'>

/** An edit refused because the breakdown changed since the canvas read it (the model rewrote it meanwhile). */
export class BreakdownConflict extends ApiError {
    constructor(response?: Response, detail: string | null = null) {
        super('The breakdown changed since it was read', 409, response, detail)
        this.name = 'BreakdownConflict'
    }
}

/** An edit the breakdown refused, with the reason (data that does not fit, a template's section). */
export class BreakdownRefused extends ApiError {
    constructor(message: string, response?: Response, detail: string | null = null) {
        super(message, 422, response, detail)
        this.name = 'BreakdownRefused'
    }
}

async function request<T>(ctx: Ctx, path: string, init?: RequestInit): Promise<T> {
    const response = await fetch(`${ctx.apiUrl.replace(/\/$/, '')}/api/breakdown${path}`, {
        ...init,
        credentials: 'include',
        headers: { 'Content-Type': 'application/json', ...ctx.authHeaders, ...init?.headers },
    })
    if (response.status === 401) ctx.onAuthError()
    if (response.status === 409) throw new BreakdownConflict(response, await apiErrorDetail(response))
    if (response.status === 422) {
        const detail = await apiErrorDetail(response)
        throw new BreakdownRefused(detail ?? 'The change does not fit.', response, detail)
    }
    await requireApiSuccess(response, `The breakdown answered ${response.status}`)
    return (await response.json()) as T
}

/** The breakdown the conversation is tied to, or null when it is tied to none of the caller's. */
export async function readConversationBreakdown(ctx: Ctx, conversationId: string): Promise<ConversationBreakdown | null> {
    const body = await request<Partial<ConversationBreakdown> & { breakdown: Breakdown | null }>(
        ctx,
        `/conversations/${encodeURIComponent(conversationId)}`
    )
    return body.breakdown
        ? { breakdown: body.breakdown, role: body.role ?? 'home', section_id: body.section_id ?? null }
        : null
}

const breakdownPath = (id: string) => `/breakdowns/${encodeURIComponent(id)}`
const sectionPath = (id: string, sectionId: string) => `${breakdownPath(id)}/sections/${encodeURIComponent(sectionId)}`

/** A deep dive's first message (`/deep-dive <id>` and its brief), and the conversation it nests under. */
export async function launchDeepDive(
    ctx: Ctx,
    breakdownId: string,
    sectionId: string
): Promise<{ message: string; parentConversationId: string }> {
    const body = await request<{ message: string; parent_conversation_id: string }>(
        ctx,
        `${sectionPath(breakdownId, sectionId)}/launch`,
        { method: 'POST' }
    )
    return { message: body.message, parentConversationId: body.parent_conversation_id }
}

export async function setStatus(ctx: Ctx, breakdownId: string, sectionId: string, status: Status): Promise<Breakdown> {
    const body = await request<{ breakdown: Breakdown }>(ctx, `${sectionPath(breakdownId, sectionId)}/status`, {
        method: 'PUT',
        body: JSON.stringify({ status }),
    })
    return body.breakdown
}

export interface BreakdownFields {
    title?: string
    goal?: string
    summary?: string
}

export interface SectionFields {
    title?: string
    brief?: string
    content?: string
    data?: Record<string, unknown>
    status?: Status
}

/** The person's edit of the title, goal or summary. Throws `BreakdownConflict` on a stale `revision`. */
export async function editBreakdown(ctx: Ctx, breakdown: Breakdown, fields: BreakdownFields): Promise<Breakdown> {
    const body = await request<{ breakdown: Breakdown }>(ctx, breakdownPath(breakdown.breakdown_id), {
        method: 'PATCH',
        body: JSON.stringify({ revision: breakdown.revision, ...fields }),
    })
    return body.breakdown
}

/** The person's edit of one section. Throws `BreakdownConflict` on a stale `revision`, `BreakdownRefused` on data that does not fit. */
export async function editSection(
    ctx: Ctx,
    breakdown: Breakdown,
    sectionId: string,
    fields: SectionFields
): Promise<Breakdown> {
    const body = await request<{ breakdown: Breakdown }>(ctx, sectionPath(breakdown.breakdown_id, sectionId), {
        method: 'PATCH',
        body: JSON.stringify({ revision: breakdown.revision, ...fields }),
    })
    return body.breakdown
}

export async function addSection(ctx: Ctx, breakdown: Breakdown, title: string, brief: string): Promise<Breakdown> {
    const body = await request<{ breakdown: Breakdown }>(ctx, `${breakdownPath(breakdown.breakdown_id)}/sections`, {
        method: 'POST',
        body: JSON.stringify({ revision: breakdown.revision, title, brief }),
    })
    return body.breakdown
}

export async function removeSection(ctx: Ctx, breakdown: Breakdown, sectionId: string): Promise<Breakdown> {
    const body = await request<{ breakdown: Breakdown }>(ctx, `${sectionPath(breakdown.breakdown_id, sectionId)}/remove`, {
        method: 'POST',
        body: JSON.stringify({ revision: breakdown.revision }),
    })
    return body.breakdown
}
