/**
 * One worked example (or a few) for every AG-UI event type and every
 * `ragbits.*` CUSTOM name. These drive the event browser catalog and the
 * "every event renders" test. Payloads mirror what the demo server
 * (`server/server.py`) actually emits.
 */
import type { AguiEvent } from '../events'
import { RAGBITS_CUSTOM } from '../events'

export const DEMO_IMAGE_URL =
    'data:image/svg+xml;utf8,' +
    "<svg xmlns='http://www.w3.org/2000/svg' width='480' height='240'>" +
    "<rect width='480' height='240' fill='%234f46e5'/>" +
    "<text x='240' y='130' font-family='sans-serif' font-size='28' fill='white' " +
    "text-anchor='middle'>AG-UI demo image</text></svg>"

/** Examples per wire event type. */
export const EVENT_EXAMPLES: Record<string, AguiEvent[]> = {
    RUN_STARTED: [{ type: 'RUN_STARTED', threadId: 'thread-1', runId: 'run-1' }],
    RUN_FINISHED: [
        { type: 'RUN_FINISHED', threadId: 'thread-1', runId: 'run-1' },
        {
            type: 'RUN_FINISHED',
            threadId: 'thread-1',
            runId: 'run-2',
            outcome: {
                type: 'interrupt',
                interrupts: [
                    {
                        id: 'int-1',
                        reason: 'tool_call',
                        message: 'delete_file needs approval',
                        toolCallId: 'tc-9',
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
            type: 'RUN_FINISHED',
            threadId: 'thread-1',
            runId: 'run-3',
            outcome: {
                type: 'interrupt',
                interrupts: [
                    {
                        id: 'int-2',
                        reason: 'escalation',
                        message: 'Handing off to a human specialist',
                        metadata: {
                            reason: 'low_confidence',
                            target: {
                                queue: 'tier2-support',
                                skill: 'billing',
                            },
                            priority: 'high',
                            summary:
                                'User disputes a charge the agent cannot verify; routing to billing tier-2.',
                        },
                    },
                ],
            },
        },
    ],
    RUN_ERROR: [
        {
            type: 'RUN_ERROR',
            message: 'The model provider timed out after 30 s.',
            code: 'provider_timeout',
        },
    ],
    STEP_STARTED: [{ type: 'STEP_STARTED', stepName: 'retrieve-context' }],
    STEP_FINISHED: [{ type: 'STEP_FINISHED', stepName: 'retrieve-context' }],

    TEXT_MESSAGE_START: [
        { type: 'TEXT_MESSAGE_START', messageId: 'msg-1', role: 'assistant' },
    ],
    TEXT_MESSAGE_CONTENT: [
        { type: 'TEXT_MESSAGE_CONTENT', messageId: 'msg-1', delta: 'Sure! ' },
        {
            type: 'TEXT_MESSAGE_CONTENT',
            messageId: 'msg-1',
            delta: 'This reply is being streamed ',
        },
    ],
    TEXT_MESSAGE_END: [{ type: 'TEXT_MESSAGE_END', messageId: 'msg-1' }],
    TEXT_MESSAGE_CHUNK: [
        {
            type: 'TEXT_MESSAGE_CHUNK',
            messageId: 'msg-2',
            role: 'assistant',
            delta: 'A self-contained chunk of text.',
        },
    ],

    REASONING_START: [{ type: 'REASONING_START', messageId: 'rsn-1' }],
    REASONING_END: [{ type: 'REASONING_END', messageId: 'rsn-1' }],
    REASONING_MESSAGE_START: [
        {
            type: 'REASONING_MESSAGE_START',
            messageId: 'rsn-1',
            role: 'reasoning',
        },
    ],
    REASONING_MESSAGE_CONTENT: [
        {
            type: 'REASONING_MESSAGE_CONTENT',
            messageId: 'rsn-1',
            delta: 'Let me think about this carefully. ',
        },
    ],
    REASONING_MESSAGE_END: [
        { type: 'REASONING_MESSAGE_END', messageId: 'rsn-1' },
    ],

    THINKING_START: [{ type: 'THINKING_START', title: 'Working it out' }],
    THINKING_END: [{ type: 'THINKING_END' }],
    THINKING_TEXT_MESSAGE_START: [{ type: 'THINKING_TEXT_MESSAGE_START' }],
    THINKING_TEXT_MESSAGE_CONTENT: [
        {
            type: 'THINKING_TEXT_MESSAGE_CONTENT',
            delta: 'Legacy alias for reasoning content.',
        },
    ],
    THINKING_TEXT_MESSAGE_END: [{ type: 'THINKING_TEXT_MESSAGE_END' }],

    TOOL_CALL_START: [
        {
            type: 'TOOL_CALL_START',
            toolCallId: 'tc-1',
            toolCallName: 'search_docs',
        },
    ],
    TOOL_CALL_ARGS: [
        {
            type: 'TOOL_CALL_ARGS',
            toolCallId: 'tc-1',
            delta: '{"query": "ag-ui events"}',
        },
    ],
    TOOL_CALL_END: [{ type: 'TOOL_CALL_END', toolCallId: 'tc-1' }],
    TOOL_CALL_RESULT: [
        {
            type: 'TOOL_CALL_RESULT',
            messageId: 'msg-3',
            toolCallId: 'tc-1',
            content: 'Found 3 matching documents.',
        },
    ],

    ACTIVITY_SNAPSHOT: [
        {
            type: 'ACTIVITY_SNAPSHOT',
            messageId: 'plan-1',
            activityType: 'PLAN',
            content: {
                tasks: [
                    {
                        id: 't1',
                        description: 'Gather requirements',
                        status: 'completed',
                        order: 0,
                        dependencies: [],
                    },
                    {
                        id: 't2',
                        description: 'Draft the implementation',
                        status: 'in_progress',
                        order: 1,
                        dependencies: ['t1'],
                    },
                    {
                        id: 't3',
                        description: 'Run the tests',
                        status: 'pending',
                        order: 2,
                        dependencies: ['t2'],
                    },
                ],
            },
        },
    ],
    ACTIVITY_DELTA: [
        {
            type: 'ACTIVITY_DELTA',
            messageId: 'plan-1',
            activityType: 'PLAN',
            patch: [
                { op: 'replace', path: '/tasks/2/status', value: 'completed' },
            ],
        },
    ],
    STATE_SNAPSHOT: [
        { type: 'STATE_SNAPSHOT', snapshot: { last_scenario: 'planning' } },
    ],
    STATE_DELTA: [
        {
            type: 'STATE_DELTA',
            delta: [{ op: 'replace', path: '/last_scenario', value: 'text' }],
        },
    ],
    MESSAGES_SNAPSHOT: [
        {
            type: 'MESSAGES_SNAPSHOT',
            messages: [
                { id: 'u1', role: 'user', content: 'make a plan' },
                {
                    id: 'a1',
                    role: 'assistant',
                    content: 'Plan complete - all three tasks finished.',
                },
            ],
        },
    ],
    RAW: [
        {
            type: 'RAW',
            source: 'openai',
            event: { object: 'chat.completion.chunk', choices: [] },
        },
    ],
    CUSTOM: [
        {
            type: 'CUSTOM',
            name: 'acme.telemetry',
            value: { spans: 3, sampled: true },
        },
    ],
}

/** Examples per reserved `ragbits.*` CUSTOM name. */
export const CUSTOM_EXAMPLES: Record<string, AguiEvent[]> = {
    [RAGBITS_CUSTOM.reference]: [
        {
            type: 'CUSTOM',
            name: RAGBITS_CUSTOM.reference,
            value: {
                title: 'Q4 revenue dataset',
                content: 'Source rows used to build the chart.',
                url: 'https://example.com/q4',
            },
        },
    ],
    [RAGBITS_CUSTOM.usage]: [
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
    ],
    [RAGBITS_CUSTOM.followupMessages]: [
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
    ],
    [RAGBITS_CUSTOM.conversationSummary]: [
        {
            type: 'CUSTOM',
            name: RAGBITS_CUSTOM.conversationSummary,
            value: { summary: 'Planning a Q4 revenue analysis' },
        },
    ],
    [RAGBITS_CUSTOM.image]: [
        {
            type: 'CUSTOM',
            name: RAGBITS_CUSTOM.image,
            value: { id: 'img-1', url: DEMO_IMAGE_URL },
        },
    ],
    [RAGBITS_CUSTOM.artifact]: [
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
    ],
    [RAGBITS_CUSTOM.documentSource]: [
        {
            type: 'CUSTOM',
            name: RAGBITS_CUSTOM.documentSource,
            value: { id: 'handbook', messageId: 'answer-1', title: 'Employee handbook', metadata: { page: 12 } },
        },
    ],
    [RAGBITS_CUSTOM.contextUsage]: [
        {
            type: 'CUSTOM',
            name: RAGBITS_CUSTOM.contextUsage,
            value: {
                used_tokens: 148_000,
                budget_tokens: 180_000,
                window_tokens: 200_000,
                resolved: true,
            },
        },
    ],
    [RAGBITS_CUSTOM.compaction]: [
        {
            type: 'CUSTOM',
            name: RAGBITS_CUSTOM.compaction,
            value: { phase: 'started', reason: 'auto' },
        },
        {
            type: 'CUSTOM',
            name: RAGBITS_CUSTOM.compaction,
            value: {
                phase: 'done',
                reason: 'auto',
                before_tokens: 182_000,
                after_tokens: 41_000,
                summary:
                    '**Goal:** a Q4 revenue analysis.\n\n- Revenue rose 12% quarter on quarter.\n- The chart and the source dataset were shared.',
                prepared: true,
            },
        },
    ],
    [RAGBITS_CUSTOM.toolDisplay]: [
        {
            type: 'CUSTOM',
            name: RAGBITS_CUSTOM.toolDisplay,
            value: {
                toolCallId: 'call-drive-1',
                label: 'Google Drive',
                detail: 'Searching Drive: Open Forum',
            },
        },
        {
            type: 'CUSTOM',
            name: RAGBITS_CUSTOM.toolDisplay,
            value: { toolCallId: 'call-gmail-1', failed: true },
        },
        {
            type: 'CUSTOM',
            name: RAGBITS_CUSTOM.toolDisplay,
            value: {
                toolCallId: 'call-crm-search-1',
                label: 'HubSpot: Search objects',
                detail: 'Searching deals: Acme',
                parentToolCallId: 'call-query-hubspot-1',
            },
        },
    ],
    [RAGBITS_CUSTOM.subagent]: [
        {
            type: 'CUSTOM',
            name: RAGBITS_CUSTOM.subagent,
            value: {
                runId: 'sub-run-1',
                name: 'researcher',
                label: 'Researcher',
                framework: 'pydantic_ai',
                parentToolCallId: 'call-research-1',
                input: { task: 'Find the best time of year to visit Lisbon' },
                event: { type: 'RUN_STARTED', threadId: 'thread-demo', runId: 'sub-run-1' },
            },
        },
        {
            type: 'CUSTOM',
            name: RAGBITS_CUSTOM.subagent,
            value: {
                runId: 'sub-run-1',
                name: 'researcher',
                event: {
                    type: 'RUN_FINISHED',
                    threadId: 'thread-demo',
                    runId: 'sub-run-1',
                    result: { headline: 'Late spring and early autumn are best' },
                },
            },
        },
    ],
    [RAGBITS_CUSTOM.annotations]: [
        {
            type: 'CUSTOM',
            name: RAGBITS_CUSTOM.annotations,
            value: {
                annotations: {
                    topic: ['revenue analysis'],
                    language: ['en'],
                },
            },
        },
    ],
}
