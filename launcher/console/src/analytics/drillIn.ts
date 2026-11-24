/**
 * The Analytics drill-in (`/admin/analytics?dataset=…&filter=[column,op,value]…`, contract §5),
 * planned against the table this load has.
 *
 * Each filter goes where it can be honoured: **server-side** when the dataset declares that operator
 * on that column, so the provider narrows the population and its metrics describe it; otherwise as a
 * **pivot filter** on the panel, over the rows the page loaded; and when the table has no such
 * column at all it is **unsupported** — shown with the reason, never silently dropped, so a link
 * never claims a narrower view than the one on screen.
 */
import type { LinkFilter, LinkValue } from '../insights/contract'
import type { LoadedTable } from './sources'

export type PivotFilter = [column: string, op: string, value: LinkValue | LinkValue[]]

export interface DrillInPlan {
    server: LinkFilter[]
    /** Each as the link said it, and as the pivot engine takes it. */
    pivot: { filter: LinkFilter; config: PivotFilter }[]
    unsupported: { filter: LinkFilter; reason: string }[]
}

/** The pivot engine's spelling of a link operator. */
const PIVOT_OP: Record<LinkFilter[1], string> = { eq: '==', in: 'in', gte: '>=', lt: '<' }

function columns(table: LoadedTable): Set<string> {
    return new Set([...Object.keys(table.schema), ...table.rows.flatMap((row) => Object.keys(row))])
}

export function planDrillIn(filters: readonly LinkFilter[], table: LoadedTable): DrillInPlan {
    const known = columns(table)
    const plan: DrillInPlan = { server: [], pivot: [], unsupported: [] }
    for (const filter of filters) {
        const [column, op, value] = filter
        if (!known.has(column)) {
            plan.unsupported.push({ filter, reason: `${table.title} has no column ${column}` })
            continue
        }
        if (table.requery && table.serverFilters?.[column]?.includes(op)) {
            plan.server.push(filter)
            continue
        }
        // `in` over a pivot takes strings only; a numeric or boolean list is not one it can apply.
        if (op === 'in' && Array.isArray(value) && value.some((item) => typeof item !== 'string')) {
            plan.unsupported.push({ filter, reason: `${column} cannot be matched against a non-text list in the browser` })
            continue
        }
        plan.pivot.push({ filter, config: [column, PIVOT_OP[op], value] })
    }
    return plan
}

function show(value: LinkValue | LinkValue[]): string {
    return Array.isArray(value) ? value.map(String).join(', ') : String(value)
}

const WORDS: Record<LinkFilter[1], string> = { eq: '=', in: 'in', gte: '≥', lt: '<' }

export function describeFilter([column, op, value]: LinkFilter): string {
    return `${column} ${WORDS[op]} ${show(value)}`
}

/** One line for the status and the panel: where each filter went. */
export function describePlan(dataset: string, plan: DrillInPlan): string {
    const parts = [`Drill-in on ${dataset}`]
    if (plan.server.length) parts.push(`by the provider: ${plan.server.map(describeFilter).join(', ')}`)
    if (plan.pivot.length) parts.push(`over the loaded rows: ${plan.pivot.map((item) => describeFilter(item.filter)).join(', ')}`)
    if (plan.unsupported.length) parts.push(`NOT APPLIED: ${plan.unsupported.map((item) => `${describeFilter(item.filter)} (${item.reason})`).join(', ')}`)
    if (!plan.server.length && !plan.pivot.length && !plan.unsupported.length) parts.push('no filters')
    return parts.join(' · ')
}
