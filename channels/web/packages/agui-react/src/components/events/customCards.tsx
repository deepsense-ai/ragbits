/**
 * Bodies for CUSTOM events: one per reserved `ragbits.*` name, with the
 * labeled-JSON fallback for foreign names. Reuses the timeline blocks so the
 * catalog shows exactly what the chat renders.
 *
 * Confirmation and escalation are NOT here on purpose: AG-UI carries them as
 * RUN_FINISHED interrupt outcomes, not custom events.
 */
import type {
    AnnotationsPayload,
    ArtifactPayload,
    CompactionItem,
    CustomEvent,
    FollowupMessagesPayload,
    ImagePayload,
    ModelUsage,
    ReferencePayload,
    UsagePayload,
} from '@ragbits/agui'
import { RAGBITS_CUSTOM, emptyConversation, reduceEntry } from '@ragbits/agui'
import {
    AnnotationsBlock,
    ArtifactBlock,
    CompactionBlock,
    ContextGauge,
    FollowupChips,
    ImageBlock,
    ReferenceBlock,
    UsageLine,
} from '../timeline/blocks'
import { Line, Mono } from './EventCard'

export function CustomEventBody({ event }: { event: CustomEvent }) {
    const value = (event.value ?? {}) as Record<string, unknown>
    switch (event.name) {
        case RAGBITS_CUSTOM.reference: {
            const payload = value as ReferencePayload
            return (
                <ReferenceBlock
                    item={{
                        kind: 'reference',
                        key: 'preview',
                        title: payload.title ?? 'Reference',
                        content: payload.content ?? '',
                        url: payload.url ?? null,
                    }}
                />
            )
        }
        case RAGBITS_CUSTOM.usage: {
            const payload = value as UsagePayload
            return (
                <>
                    <Line>Token usage and cost per model for this run.</Line>
                    <UsageLine
                        usage={
                            (payload.usage as Record<string, ModelUsage>) ??
                            null
                        }
                    />
                </>
            )
        }
        case RAGBITS_CUSTOM.followupMessages: {
            const payload = value as FollowupMessagesPayload
            return (
                <>
                    <Line>
                        Suggested next messages, offered as one-tap chips.
                    </Line>
                    <FollowupChips suggestions={payload.messages ?? []} />
                </>
            )
        }
        case RAGBITS_CUSTOM.conversationSummary:
            return (
                <Line>
                    Server-generated conversation title:{' '}
                    <Mono>
                        {String(
                            (value as { summary?: unknown }).summary ?? '—'
                        )}
                    </Mono>
                </Line>
            )
        case RAGBITS_CUSTOM.image: {
            const payload = value as ImagePayload
            return payload.url ? (
                <ImageBlock
                    item={{
                        kind: 'image',
                        key: 'preview',
                        id: payload.id ?? 'preview',
                        url: payload.url,
                    }}
                />
            ) : (
                <Line>No image URL.</Line>
            )
        }
        case RAGBITS_CUSTOM.artifact: {
            const payload = value as ArtifactPayload
            return payload.url ? (
                <ArtifactBlock
                    item={{
                        kind: 'artifact',
                        key: 'preview',
                        id: payload.id ?? 'preview',
                        name: payload.name ?? 'artifact',
                        mimeType: payload.mimeType ?? 'application/octet-stream',
                        url: payload.url,
                    }}
                />
            ) : (
                <Line>No artifact URL.</Line>
            )
        }
        case RAGBITS_CUSTOM.annotations: {
            const payload = value as AnnotationsPayload
            return (
                <>
                    <Line>Write-time classification labels for the turn.</Line>
                    <AnnotationsBlock
                        item={{
                            kind: 'annotations',
                            key: 'preview',
                            annotations: payload.annotations ?? {},
                        }}
                    />
                </>
            )
        }
        case RAGBITS_CUSTOM.contextUsage: {
            // Through the reducer, so the catalog validates the payload exactly as the chat does.
            const usage = reduceEntry(emptyConversation(), event).contextUsage
            return usage ? (
                <>
                    <Line>
                        The context gauge: used tokens against the compaction budget.
                    </Line>
                    <ContextGauge usage={usage} />
                </>
            ) : (
                <Line>Not a gauge reading: kept visible as an event.</Line>
            )
        }
        case RAGBITS_CUSTOM.subagent: {
            const inner = value.event as { type?: unknown } | undefined
            return (
                <Line>
                    Sub-agent <Mono>{String(value.name ?? '?')}</Mono> run{' '}
                    <Mono>{String(value.runId ?? '?')}</Mono>:{' '}
                    <Mono>{typeof inner?.type === 'string' ? inner.type : 'no event'}</Mono>
                </Line>
            )
        }
        case RAGBITS_CUSTOM.compaction: {
            const item = reduceEntry(emptyConversation(), event).items.find(
                (entry): entry is CompactionItem => entry.kind === 'compaction'
            )
            return item ? (
                <CompactionBlock item={item} />
            ) : (
                <Line>Not a compaction phase: kept visible as an event.</Line>
            )
        }
        default:
            return (
                <Line>
                    Application-defined event outside the{' '}
                    <Mono>ragbits.*</Mono> namespace — kept visible, never
                    dropped. Register a renderer via{' '}
                    <Mono>AguiProvider</Mono> to give it a custom component.
                </Line>
            )
    }
}
