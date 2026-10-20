/**
 * Catalog prose: what each event type (and each reserved ragbits.* CUSTOM
 * name) means and how the client is expected to react to it.
 */
import { RAGBITS_CUSTOM } from '@ragbits/agui'

export const EVENT_DOCS: Record<string, string> = {
    RUN_STARTED:
        'Opens an agent run on a thread. Everything that follows, up to RUN_FINISHED or RUN_ERROR, belongs to this run. The threadId is the conversation id; a client keeps it and sends it back on the next RunAgentInput.',
    RUN_FINISHED:
        'Closes the run. It may carry an outcome — with type "interrupt" the run paused instead of completing, and each interrupt (a tool confirmation, an escalation) asks the client to do something before starting a follow-up run.',
    RUN_ERROR:
        'The run failed. The message is human-readable; code is machine-readable. The client surfaces it and stops all streaming indicators.',
    STEP_STARTED:
        'Marks the beginning of a named step inside the run — useful for progress display in multi-stage agents.',
    STEP_FINISHED: 'Closes the step opened by STEP_STARTED with the same name.',
    TEXT_MESSAGE_START:
        'Opens a streaming assistant message. The messageId keys every following CONTENT delta to this message.',
    TEXT_MESSAGE_CONTENT:
        'A text delta. Appended (never replaces) to the message with the same messageId. This is the hot-path event: hundreds arrive per reply, so clients batch them before rendering.',
    TEXT_MESSAGE_END:
        'Closes the streaming message; the caret stops and the text is final.',
    TEXT_MESSAGE_CHUNK:
        'A self-contained alternative to START/CONTENT: one event that both ensures the message exists and appends its delta.',
    REASONING_START:
        'Opens a reasoning (thinking) phase, rendered separately from the final answer.',
    REASONING_END: 'Closes the reasoning phase; the thinking panel folds shut.',
    REASONING_MESSAGE_START:
        'Opens a streaming reasoning message inside the reasoning phase.',
    REASONING_MESSAGE_CONTENT:
        'A reasoning text delta, accumulated into the thinking panel.',
    REASONING_MESSAGE_END: 'Closes the streaming reasoning message.',
    THINKING_START:
        'Legacy alias for REASONING_START, kept for older backends.',
    THINKING_END: 'Legacy alias for REASONING_END.',
    THINKING_TEXT_MESSAGE_START: 'Legacy alias for REASONING_MESSAGE_START.',
    THINKING_TEXT_MESSAGE_CONTENT:
        'Legacy alias for REASONING_MESSAGE_CONTENT — treated as the same reasoning stream.',
    THINKING_TEXT_MESSAGE_END: 'Legacy alias for REASONING_MESSAGE_END.',
    TOOL_CALL_START:
        'The agent invokes a tool. toolCallId keys the whole lifecycle; toolCallName is what to show while it runs.',
    TOOL_CALL_ARGS:
        'A delta of the tool-call arguments — a JSON string streamed in pieces and accumulated per toolCallId.',
    TOOL_CALL_END:
        'The arguments are complete; the tool is now executing on the backend.',
    TOOL_CALL_RESULT:
        'The tool returned. content carries the (stringified) result for the call with this toolCallId.',
    ACTIVITY_SNAPSHOT:
        'A full replacement of a named activity. activityType "PLAN" carries a tasks array (id, description, status, order, dependencies) — each snapshot replaces the plan, so re-sending it updates task states idempotently.',
    ACTIVITY_DELTA:
        'A JSON Patch (RFC 6902) against the current activity content — the incremental form of ACTIVITY_SNAPSHOT.',
    STATE_SNAPSHOT:
        'Replaces the shared conversation state object. The client echoes this state back in the next RunAgentInput, so the backend can keep context between runs.',
    STATE_DELTA:
        'A JSON Patch (RFC 6902) against the shared state — cheaper than re-sending the whole snapshot.',
    MESSAGES_SNAPSHOT:
        'The canonical message history for the thread. Replaces the client timeline — this is how a persisted conversation is restored when the backend replays it.',
    RAW: 'A provider-native event passed through unmodified, for debugging or provider-specific extensions.',
    CUSTOM:
        'The extension point: anything the base protocol does not cover rides on a namespaced CUSTOM event. ragbits reserves the ragbits.* namespace (see the entries below) — and only for concerns AG-UI has no event for. Unknown names must stay visible instead of being dropped; applications fold them with EventPlugins and render them with AguiProvider renderers.',
}

export const CUSTOM_DOCS: Record<string, string> = {
    [RAGBITS_CUSTOM.reference]:
        'A source citation for the answer: title, snippet and optional URL. A run collects its references into one Sources card at its end.',
    [RAGBITS_CUSTOM.usage]:
        'Token usage and estimated cost per model for the run. Shown as a quiet footer line, not part of the conversation.',
    [RAGBITS_CUSTOM.followupMessages]:
        'Suggested next user messages. Offered as one-tap chips; cleared as soon as the next run starts.',
    [RAGBITS_CUSTOM.conversationSummary]:
        'A server-generated title for the conversation, used for history lists.',
    [RAGBITS_CUSTOM.image]:
        'An outbound image (AG-UI multimodal is input-only, so images ride on a custom event). url may be a data URI.',
    [RAGBITS_CUSTOM.contextUsage]:
        'How full the model context is against the compaction budget: used, budget and window tokens, and whether the window is known. Sent before every model request and after every run; the last one is the context gauge.',
    [RAGBITS_CUSTOM.toolDisplay]:
        'How to show a tool call, sent once it has started: a readable label in place of the function name, what the call was asked, whether it failed, and the call it runs under (parentToolCallId: a sub-agent call under its delegation, shown nested in it). Merged into the call of that toolCallId; a display for a call the timeline has not seen is dropped.',
    [RAGBITS_CUSTOM.compaction]:
        'A compaction of the conversation history: phase "started" while it runs (a live status in the timeline), then phase "done" with the token counts either side and the summary, which turns the status into a divider.',
}

/**
 * Concerns that used to be ragbits.* custom events but are AG-UI-native now:
 * documented here so the catalog explains where they went.
 */
export const RETIRED_CUSTOM_DOCS: Record<string, string> = {
    'ragbits.confirmation_request':
        'Retired — tool confirmation is a RUN_FINISHED interrupt outcome (reason "tool_call") in AG-UI; see RUN_FINISHED.',
    'ragbits.escalation':
        'Retired — escalation is a RUN_FINISHED interrupt outcome (reason "escalation") in AG-UI; see RUN_FINISHED.',
    'ragbits.clear_message':
        'Retired — replaceable progress content is what ACTIVITY_SNAPSHOT / ACTIVITY_DELTA are for.',
}
