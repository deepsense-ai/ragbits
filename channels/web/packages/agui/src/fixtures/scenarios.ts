/**
 * Full recorded event logs, one per demo-server scenario. Each log is exactly
 * the sequence `server/server.py` streams for that flow (plus the local
 * USER_MESSAGE / CONFIRMATION_RESPONSE entries the client adds), so
 * `foldLog(scenario.log)` renders the same conversation the live demo does.
 */
import type { LogEntry } from '../reducer'
import { RAGBITS_CUSTOM } from '../events'
import { DEMO_IMAGE_URL } from './examples'

export interface ScenarioFixture {
    key: string
    title: string
    /** The chat message that triggers this flow on the demo server. */
    prompt: string
    description: string
    log: LogEntry[]
}

function streamed(messageId: string, text: string, chunk = 24): LogEntry[] {
    const entries: LogEntry[] = [
        { type: 'TEXT_MESSAGE_START', messageId, role: 'assistant' },
    ]
    for (let i = 0; i < text.length; i += chunk) {
        entries.push({
            type: 'TEXT_MESSAGE_CONTENT',
            messageId,
            delta: text.slice(i, i + chunk),
        })
    }
    entries.push({ type: 'TEXT_MESSAGE_END', messageId })
    return entries
}

function runFrame(
    scenario: string,
    userText: string,
    body: LogEntry[],
    runId = 'run-1'
): LogEntry[] {
    return [
        { type: 'USER_MESSAGE', id: `user-${runId}`, content: userText },
        { type: 'RUN_STARTED', threadId: 'thread-demo', runId },
        { type: 'STATE_SNAPSHOT', snapshot: { last_scenario: scenario } },
        ...body,
        { type: 'RUN_FINISHED', threadId: 'thread-demo', runId },
    ]
}

const PLAN_TASKS = (statuses: Record<string, string>) => ({
    tasks: [
        {
            id: 't1',
            description: 'Gather requirements',
            status: statuses.t1 ?? 'pending',
            order: 0,
            dependencies: [],
        },
        {
            id: 't2',
            description: 'Draft the implementation',
            status: statuses.t2 ?? 'pending',
            order: 1,
            dependencies: ['t1'],
        },
        {
            id: 't3',
            description: 'Run the tests',
            status: statuses.t3 ?? 'pending',
            order: 2,
            dependencies: ['t2'],
        },
    ],
})

const toolCall = (
    id: string,
    name: string,
    args: string,
    result: string
): LogEntry[] => [
    { type: 'TOOL_CALL_START', toolCallId: id, toolCallName: name },
    { type: 'TOOL_CALL_ARGS', toolCallId: id, delta: args },
    { type: 'TOOL_CALL_END', toolCallId: id },
    {
        type: 'TOOL_CALL_RESULT',
        messageId: `${id}-result`,
        toolCallId: id,
        content: result,
    },
]

const REASONING_SENTENCES = [
    'Let me think about this carefully. ',
    "First, I'll restate what the user is actually asking for. ",
    'There seem to be a few distinct sub-questions bundled together here. ',
    'I should separate the factual parts from the parts that need judgement. ',
    "Next, I'll recall the relevant constraints and any edge cases that apply. ",
    "It's worth double-checking my assumptions before I commit to an approach. ",
    "Now I'll sketch the candidate solutions and weigh their trade-offs. ",
    'One option is simpler but less general; the other is more robust. ',
    "Given the context, I'll favour the approach that's easiest to verify. ",
    "Finally, I'll summarise the conclusion and give a clear, actionable answer.",
]

function reasoningBlock(reasoningId: string): LogEntry[] {
    return [
        { type: 'REASONING_START', messageId: reasoningId },
        {
            type: 'REASONING_MESSAGE_START',
            messageId: reasoningId,
            role: 'reasoning',
        },
        ...REASONING_SENTENCES.map(
            (delta): LogEntry => ({
                type: 'REASONING_MESSAGE_CONTENT',
                messageId: reasoningId,
                delta,
            })
        ),
        { type: 'REASONING_MESSAGE_END', messageId: reasoningId },
        { type: 'REASONING_END', messageId: reasoningId },
    ]
}

function planningBlock(planId: string, suffix = ''): LogEntry[] {
    return [
        {
            type: 'ACTIVITY_SNAPSHOT',
            messageId: planId,
            activityType: 'PLAN',
            content: PLAN_TASKS({}),
        },
        {
            type: 'ACTIVITY_SNAPSHOT',
            messageId: planId,
            activityType: 'PLAN',
            content: PLAN_TASKS({ t1: 'completed', t2: 'in_progress' }),
        },
        ...toolCall(
            `tc-search${suffix}`,
            'search_docs',
            '{"query": "ag-ui events"}',
            'Found 3 matching documents.'
        ),
        ...toolCall(
            `tc-fetch${suffix}`,
            'fetch_page',
            '{"doc_id": "doc-1"}',
            'Fetched 1,204 words from doc-1.'
        ),
        ...toolCall(
            `tc-extract${suffix}`,
            'extract_facts',
            '{"doc_id": "doc-1"}',
            'Extracted 7 candidate facts.'
        ),
        ...toolCall(
            `tc-rank${suffix}`,
            'rank_results',
            '{"strategy": "relevance"}',
            'Re-ranked 7 facts by relevance.'
        ),
        ...toolCall(
            `tc-sum${suffix}`,
            'summarize',
            '{"max_tokens": 200}',
            'Produced a 3-sentence summary.'
        ),
        {
            type: 'ACTIVITY_SNAPSHOT',
            messageId: planId,
            activityType: 'PLAN',
            content: PLAN_TASKS({
                t1: 'completed',
                t2: 'completed',
                t3: 'completed',
            }),
        },
    ]
}

function imageBlock(): LogEntry[] {
    return [
        {
            type: 'CUSTOM',
            name: RAGBITS_CUSTOM.image,
            value: { id: 'img-1', url: DEMO_IMAGE_URL },
        },
        {
            type: 'CUSTOM',
            name: RAGBITS_CUSTOM.reference,
            value: {
                title: 'Q4 revenue dataset',
                content: 'Source rows used to build the chart.',
                url: 'https://example.com/q4',
            },
        },
    ]
}

function artifactBlock(): LogEntry[] {
    return [
        {
            type: 'CUSTOM',
            name: RAGBITS_CUSTOM.artifact,
            value: {
                id: 'artifact-1',
                name: 'q4-report.md',
                mimeType: 'text/markdown',
                url: '/blobs/demo-report',
            },
        },
    ]
}

/** RUN_FINISHED that pauses on an escalation interrupt (AG-UI-native handoff). */
function escalationFinish(runId: string): LogEntry {
    return {
        type: 'RUN_FINISHED',
        threadId: 'thread-demo',
        runId,
        outcome: {
            type: 'interrupt',
            interrupts: [
                {
                    id: `esc-${runId}`,
                    reason: 'escalation',
                    message: 'Handing off to a human specialist.',
                    metadata: {
                        reason: 'low_confidence',
                        target: { queue: 'tier2-support', skill: 'billing' },
                        priority: 'high',
                        summary:
                            'User disputes a charge the agent cannot verify; routing to billing tier-2.',
                    },
                },
            ],
        },
    }
}

export const SCENARIOS: ScenarioFixture[] = [
    {
        key: 'text',
        title: 'Streaming text',
        prompt: 'Tell me about the AG-UI protocol',
        description:
            'The default flow: a reply streamed token-by-token (TEXT_MESSAGE_START / CONTENT / END), closed out with token usage and follow-up suggestions on ragbits.* custom events.',
        log: runFrame('text', 'Tell me about the AG-UI protocol', [
            ...streamed(
                'msg-text',
                'Sure! This reply is being streamed token-by-token over the AG-UI protocol (TEXT_MESSAGE_START / CONTENT / END) and rendered live in the React UI.'
            ),
            {
                type: 'CUSTOM',
                name: RAGBITS_CUSTOM.usage,
                value: {
                    usage: {
                        'gpt-4o': {
                            n_requests: 1,
                            estimated_cost: 0.0021,
                            prompt_tokens: 312,
                            completion_tokens: 64,
                            total_tokens: 376,
                        },
                    },
                },
            },
            {
                type: 'CUSTOM',
                name: RAGBITS_CUSTOM.followupMessages,
                value: {
                    messages: [
                        'Show me an image',
                        'Walk me through your reasoning',
                        'Make a plan',
                    ],
                },
            },
        ]),
    },
    {
        key: 'image',
        title: 'Outbound image',
        prompt: 'Show me an image',
        description:
            'AG-UI multimodal is input-only, so an outbound image rides on CUSTOM ragbits.image, followed by a ragbits.reference source citation.',
        log: runFrame('image', 'Show me an image', [
            ...streamed('msg-image', 'Here is the chart you asked for:'),
            ...imageBlock(),
        ]),
    },
    {
        key: 'artifact',
        title: 'Produced artifact',
        prompt: 'Write me a short report',
        description:
            'AG-UI multimodal is input-only, so a file the agent produces rides on CUSTOM ragbits.artifact; its url points at the GET /blobs/{id} download endpoint (the bytes never enter the event log).',
        log: runFrame('artifact', 'Write me a short report', [
            ...streamed('msg-artifact', "I've written up the report — download it below:"),
            ...artifactBlock(),
        ]),
    },
    {
        key: 'upload',
        title: 'Uploaded attachment',
        prompt: 'Summarize the attached notes',
        description:
            'A user-uploaded file rides native AG-UI multimodal content on the trailing user message; on replay it renders as a chip on the user bubble, its bytes dehydrated to a /blobs reference.',
        log: [
            {
                type: 'USER_MESSAGE',
                id: 'user-upload',
                content: 'Summarize the attached notes',
                attachments: [
                    {
                        name: 'notes.md',
                        mimeType: 'text/markdown',
                        kind: 'document',
                        url: '/blobs/demo-notes',
                    },
                ],
            },
            { type: 'RUN_STARTED', threadId: 'thread-demo', runId: 'run-1' },
            ...streamed('msg-upload', 'Your notes cover three themes: scope, risks, and next steps.'),
            { type: 'RUN_FINISHED', threadId: 'thread-demo', runId: 'run-1' },
        ],
    },
    {
        key: 'thinking',
        title: 'Reasoning',
        prompt: 'Think about it first',
        description:
            'A reasoning phase streamed over REASONING_* events (rendered in a collapsible thinking panel), then the final answer as regular text.',
        log: runFrame('thinking', 'Think about it first', [
            ...reasoningBlock('rsn-1'),
            ...streamed(
                'msg-think',
                "Here's my answer: the reasoning above streamed via REASONING_* events and renders in the thinking panel, separate from this final text."
            ),
        ]),
    },
    {
        key: 'planning',
        title: 'Plan + tool calls',
        prompt: 'Make a plan',
        description:
            'A live plan (ACTIVITY_SNAPSHOT with activityType "PLAN" — each snapshot replaces the task list) interleaved with five TOOL_CALL_* lifecycles.',
        log: runFrame('planning', 'Make a plan', [
            ...planningBlock('plan-1'),
            ...streamed('msg-plan', 'Plan complete - all three tasks finished.'),
        ]),
    },
    {
        key: 'confirmation',
        title: 'Tool confirmation',
        prompt: 'Confirm before you act',
        description:
            'Human-in-the-loop the AG-UI way: the first run pauses with a RUN_FINISHED interrupt outcome (reason "tool_call"); the approval round-trips and a second run executes the tool.',
        log: [
            {
                type: 'USER_MESSAGE',
                id: 'user-run-1',
                content: 'Confirm before you act',
            },
            { type: 'RUN_STARTED', threadId: 'thread-demo', runId: 'run-1' },
            {
                type: 'STATE_SNAPSHOT',
                snapshot: { last_scenario: 'confirmation' },
            },
            ...streamed(
                'msg-conf-1',
                'This action needs your confirmation before I proceed:'
            ),
            {
                type: 'RUN_FINISHED',
                threadId: 'thread-demo',
                runId: 'run-1',
                outcome: {
                    type: 'interrupt',
                    interrupts: [
                        {
                            id: 'conf-1',
                            reason: 'tool_call',
                            message: 'delete_file needs approval',
                            metadata: {
                                tool_name: 'delete_file',
                                tool_description:
                                    'Permanently delete the selected file.',
                                arguments: { path: 'reports/q4-revenue.csv' },
                            },
                        },
                    ],
                },
            },
            {
                type: 'CONFIRMATION_RESPONSE',
                confirmationId: 'conf-1',
                confirmed: true,
            },
            { type: 'RUN_STARTED', threadId: 'thread-demo', runId: 'run-2' },
            {
                type: 'STATE_SNAPSHOT',
                snapshot: { last_scenario: 'confirmation' },
            },
            {
                type: 'TOOL_CALL_START',
                toolCallId: 'tc-del',
                toolCallName: 'delete_file',
            },
            { type: 'TOOL_CALL_END', toolCallId: 'tc-del' },
            {
                type: 'TOOL_CALL_RESULT',
                messageId: 'tc-del-result',
                toolCallId: 'tc-del',
                content: 'Tool executed after confirmation.',
            },
            ...streamed(
                'msg-conf-2',
                'Done - the confirmed action has been carried out.'
            ),
            { type: 'RUN_FINISHED', threadId: 'thread-demo', runId: 'run-2' },
        ],
    },
    {
        key: 'escalation',
        title: 'Escalation',
        prompt: 'Escalate this to a human',
        description:
            'A structured handoff the AG-UI way: the run pauses with a RUN_FINISHED interrupt outcome (reason "escalation") carrying target queue/skill, priority and a summary — never a string heuristic.',
        log: [
            {
                type: 'USER_MESSAGE',
                id: 'user-run-esc',
                content: 'Escalate this to a human',
            },
            {
                type: 'RUN_STARTED',
                threadId: 'thread-demo',
                runId: 'run-esc',
            },
            {
                type: 'STATE_SNAPSHOT',
                snapshot: { last_scenario: 'escalation' },
            },
            ...streamed(
                'msg-esc',
                'This looks like it needs a human specialist. Escalating now.'
            ),
            escalationFinish('run-esc'),
        ],
    },
    {
        key: 'demo',
        title: 'Full demo',
        prompt: 'Run the full demo',
        description:
            'Several flows in one run: reasoning, a plan with tool calls, an image with a reference, and a final escalation.',
        log: [
            {
                type: 'USER_MESSAGE',
                id: 'user-run-demo',
                content: 'Run the full demo',
            },
            {
                type: 'RUN_STARTED',
                threadId: 'thread-demo',
                runId: 'run-demo',
            },
            { type: 'STATE_SNAPSHOT', snapshot: { last_scenario: 'demo' } },
            ...reasoningBlock('rsn-demo'),
            ...streamed(
                'msg-demo-think',
                "Here's my answer: the reasoning above streamed via REASONING_* events and renders in the thinking panel, separate from this final text."
            ),
            ...planningBlock('plan-demo', '-demo'),
            ...streamed(
                'msg-demo-plan',
                'Plan complete - all three tasks finished.'
            ),
            ...streamed('msg-demo-img', 'Here is the chart you asked for:'),
            ...imageBlock(),
            ...streamed(
                'msg-demo-esc',
                'This looks like it needs a human specialist. Escalating now.'
            ),
            escalationFinish('run-demo'),
        ],
    },
    {
        key: 'error',
        title: 'Run error',
        prompt: '(any prompt, when the backend fails)',
        description:
            'A run that dies mid-stream: RUN_ERROR carries the message and code, the conversation surfaces it and stops streaming.',
        log: [
            { type: 'USER_MESSAGE', id: 'user-err', content: 'Summarise the report' },
            { type: 'RUN_STARTED', threadId: 'thread-demo', runId: 'run-err' },
            ...streamed('msg-err', 'Working on the summary').slice(0, 2),
            {
                type: 'RUN_ERROR',
                message: 'The model provider timed out after 30 s.',
                code: 'provider_timeout',
            },
        ],
    },
    {
        key: 'restore',
        title: 'History restore',
        prompt: '(server-side replay)',
        description:
            'How a persisted conversation comes back: a MESSAGES_SNAPSHOT rebuilds the message timeline in one event — the companion backend stores conversations as AG-UI events and replays them this way.',
        log: [
            { type: 'RUN_STARTED', threadId: 'thread-demo', runId: 'run-restore' },
            {
                type: 'MESSAGES_SNAPSHOT',
                messages: [
                    { id: 'u1', role: 'user', content: 'make a plan' },
                    {
                        id: 'a1',
                        role: 'assistant',
                        content: 'Plan complete - all three tasks finished.',
                    },
                    { id: 'u2', role: 'user', content: 'now show me an image' },
                    {
                        id: 'a2',
                        role: 'assistant',
                        content: 'Here is the chart you asked for:',
                    },
                ],
            },
            {
                type: 'RUN_FINISHED',
                threadId: 'thread-demo',
                runId: 'run-restore',
            },
        ],
    },
]

export function scenarioByKey(key: string): ScenarioFixture | undefined {
    return SCENARIOS.find((scenario) => scenario.key === key)
}
