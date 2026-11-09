/** The planner's routes (`ragbits_planner.router`) and the shapes they answer with. */
import type { ChatPluginUiContext } from '@ragbits/chat'

export type Status = 'todo' | 'in_progress' | 'blocked' | 'done'

export const STATUSES: readonly Status[] = ['todo', 'in_progress', 'blocked', 'done']

export const STATUS_LABEL: Record<Status, string> = {
    todo: 'To do',
    in_progress: 'In progress',
    blocked: 'Blocked',
    done: 'Done',
}

export interface SpecialistInfo {
    id: string
    title: string
    description: string
}

export interface Workstream {
    id: string
    title: string
    brief: string
    status: Status
    findings: string
    /** Who wrote the content last: the person on the canvas, or the assistant. */
    edited_by: 'user' | 'assistant' | null
    updated_at: string | null
    conversations: string[]
    specialist: SpecialistInfo | null
}

export interface Plan {
    plan_id: string
    title: string
    goal: string
    summary: string
    summary_edited_by: 'user' | 'assistant' | null
    revision: number
    home_conversation_id: string
    created_at: string | null
    updated_at: string | null
    workstreams: Workstream[]
}

/** What a conversation is to a plan: its home, or the conversation working one workstream. */
export interface ConversationPlan {
    plan: Plan
    role: 'home' | 'workstream'
    workstream_id: string | null
}

/** The `planner.plan` event every change emits (`ragbits_planner.capability.PLAN_EVENT`). */
export interface PlanEvent {
    plan_id: string
    title: string
    revision: number
    change: string
    home_conversation_id: string
}

export const PLAN_EVENT = 'planner.plan'

export function asPlanEvent(value: unknown): PlanEvent | null {
    const event = value as Partial<PlanEvent> | null
    return event && typeof event.plan_id === 'string' && typeof event.title === 'string'
        ? (event as PlanEvent)
        : null
}

type Ctx = Pick<ChatPluginUiContext, 'apiUrl' | 'authHeaders' | 'onAuthError'>

/** An edit refused because the plan changed since the canvas read it (the model rewrote it meanwhile). */
export class PlanConflict extends Error {
    constructor() {
        super('The plan changed since it was read')
        this.name = 'PlanConflict'
    }
}

async function request<T>(ctx: Ctx, path: string, init?: RequestInit): Promise<T> {
    const response = await fetch(`${ctx.apiUrl.replace(/\/$/, '')}/api/planner${path}`, {
        ...init,
        credentials: 'include',
        headers: { 'Content-Type': 'application/json', ...ctx.authHeaders, ...init?.headers },
    })
    if (response.status === 401) ctx.onAuthError()
    if (response.status === 409) throw new PlanConflict()
    if (!response.ok) throw new Error(`The planner answered ${response.status}`)
    return (await response.json()) as T
}

/** The plan the conversation is tied to, or null when it is tied to none of the caller's plans. */
export async function readConversationPlan(ctx: Ctx, conversationId: string): Promise<ConversationPlan | null> {
    const body = await request<Partial<ConversationPlan> & { plan: Plan | null }>(
        ctx,
        `/conversations/${encodeURIComponent(conversationId)}`
    )
    return body.plan ? { plan: body.plan, role: body.role ?? 'home', workstream_id: body.workstream_id ?? null } : null
}

/** The first message of a workstream's conversation (`/workstream <id>` and its brief). */
export async function launchMessage(ctx: Ctx, planId: string, workstreamId: string): Promise<string> {
    const body = await request<{ message: string }>(
        ctx,
        `/plans/${encodeURIComponent(planId)}/workstreams/${encodeURIComponent(workstreamId)}/launch`,
        { method: 'POST' }
    )
    return body.message
}

export async function setStatus(ctx: Ctx, planId: string, workstreamId: string, status: Status): Promise<Plan> {
    const body = await request<{ plan: Plan }>(
        ctx,
        `/plans/${encodeURIComponent(planId)}/workstreams/${encodeURIComponent(workstreamId)}/status`,
        { method: 'PUT', body: JSON.stringify({ status }) }
    )
    return body.plan
}

export interface PlanFields {
    title?: string
    goal?: string
    summary?: string
}

export interface SectionFields {
    title?: string
    brief?: string
    findings?: string
    status?: Status
}

const planPath = (planId: string) => `/plans/${encodeURIComponent(planId)}`
const sectionPath = (planId: string, workstreamId: string) =>
    `${planPath(planId)}/workstreams/${encodeURIComponent(workstreamId)}`

/** The person's edit of the plan's title, goal or summary. Throws `PlanConflict` on a stale `revision`. */
export async function editPlan(ctx: Ctx, plan: Plan, fields: PlanFields): Promise<Plan> {
    const body = await request<{ plan: Plan }>(ctx, planPath(plan.plan_id), {
        method: 'PATCH',
        body: JSON.stringify({ revision: plan.revision, ...fields }),
    })
    return body.plan
}

/** The person's edit of one section. Throws `PlanConflict` on a stale `revision`. */
export async function editSection(ctx: Ctx, plan: Plan, workstreamId: string, fields: SectionFields): Promise<Plan> {
    const body = await request<{ plan: Plan }>(ctx, sectionPath(plan.plan_id, workstreamId), {
        method: 'PATCH',
        body: JSON.stringify({ revision: plan.revision, ...fields }),
    })
    return body.plan
}

export async function addSection(ctx: Ctx, plan: Plan, title: string, brief: string): Promise<Plan> {
    const body = await request<{ plan: Plan }>(ctx, `${planPath(plan.plan_id)}/workstreams`, {
        method: 'POST',
        body: JSON.stringify({ revision: plan.revision, title, brief }),
    })
    return body.plan
}

export async function removeSection(ctx: Ctx, plan: Plan, workstreamId: string): Promise<Plan> {
    const body = await request<{ plan: Plan }>(ctx, `${sectionPath(plan.plan_id, workstreamId)}/remove`, {
        method: 'POST',
        body: JSON.stringify({ revision: plan.revision }),
    })
    return body.plan
}
