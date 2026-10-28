/**
 * What the reviewers will receive: the server's excerpt of the selected turns, drawn with the
 * app's own renderers so redaction chips and custom blocks look as they do in the conversation.
 * Each turn can be taken out of the report with its "x".
 */
import { Icon, AguiProvider, ConversationView, type AguiRenderers } from '@ragbits/agui-react'
import type { Turn } from '@ragbits/agui'
import type { ReportTurn } from './selection'

export interface ExcerptPreviewProps {
    turns: readonly Turn[]
    /** The conversation's turns, for the number a turn is called by. */
    labels: readonly ReportTurn[]
    renderers: AguiRenderers | undefined
    assetBaseUrl?: string
    assetHeaders?: Record<string, string>
    onRemove: (turnId: string) => void
}

export function ExcerptPreview({ turns, labels, renderers, assetBaseUrl, assetHeaders, onRemove }: ExcerptPreviewProps) {
    const numbers = new Map(labels.map((turn) => [turn.id, turn.number]))
    return (
        <AguiProvider renderers={renderers} assetBaseUrl={assetBaseUrl} assetHeaders={assetHeaders}>
            <ol className="mt-3 flex flex-col gap-3" aria-label="What will be shared" data-testid="bugreports-preview">
                {turns.map((turn, index) => {
                    const number = numbers.get(turn.id) ?? index + 1
                    return (
                        <li key={turn.id} className="rounded-md border border-line bg-surface">
                            <div className="flex items-center justify-between border-b border-line px-3 py-1.5">
                                <span className="text-xs font-medium text-ink-muted">Turn {number}</span>
                                <button
                                    type="button"
                                    onClick={() => onRemove(turn.id)}
                                    aria-label={`Remove turn ${number} from the report`}
                                    className="agui-button"
                                    data-variant="light"
                                    data-size="sm"
                                    data-icon-only
                                >
                                    <Icon name="x" />
                                </button>
                            </div>
                            <div className="max-h-72 overflow-y-auto px-3 py-2">
                                <ConversationView items={turn.items} />
                            </div>
                        </li>
                    )
                })}
            </ol>
        </AguiProvider>
    )
}
