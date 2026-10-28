/**
 * The `memory.withheld` CUSTOM event's face: why a turn kept a memory nowhere (ADR 0192), so the
 * person learns the reply did not save it. It shows the reason the server wrote for the person,
 * and never the memory's text, which the event leaves out. It wears the alert colors of a refused
 * save in the panel, so it reads apart from the "Saved to your memory" notice.
 */
import type { CustomItem } from '@ragbits/agui'
import { COPY } from './copy'

export function MemoryWithheldNotice({ item }: { item: CustomItem }) {
    const value = (item.data ?? {}) as { reason?: unknown }
    if (typeof value.reason !== 'string' || !value.reason) return null
    return (
        <div
            role="status"
            data-testid="memory-withheld-notice"
            className="my-1 flex w-full items-center gap-2 rounded-md border border-alert bg-alert-soft px-2 py-1 text-xs text-ink"
        >
            <span className="shrink-0 font-medium text-alert">{COPY.withheld}:</span>
            <span className="min-w-0 flex-1 break-words">{value.reason}</span>
        </div>
    )
}
