# Public API conventions

Use these rules when adding or changing a Ragbits interface. The [context map](CONTEXT-MAP.md)
defines the vocabulary. The [integration guide](website/pages/docs.md) explains where a new
adapter, extension, channel, theme, provider or app hook belongs.

## Imports and names

| Audience | Public entry point |
| --- | --- |
| App authors | `rb2` for app construction, tools, sub-agents and turn context |
| Adapter authors | `rb2.adapter` for `AgentAdapter`, `AgentFunction` and shared helpers |
| Extension authors | `rb2.ext` and its topic modules, including `rb2.ext.identity` for `AccessPolicy`, `ScopeSource` and `LinkedIdentities` |
| SDK users | `rb2.adapters.<sdk>` for framework-specific types and helpers |
| Feature users | `from rb2.<feature> import <feature>` for a configured factory |
| Web clients | The package root or a subpath in the npm package's `exports` map |

- Declare Python exports in `__all__` and TypeScript exports in the package entry module. Keep
  implementation modules private. Re-export a shared implementation when several SDKs promise
  the same behavior.
- Export every type a public signature names from a public namespace, aliases included. Import
  those names at runtime in the defining module, not under `TYPE_CHECKING`, so
  `typing.get_type_hints` resolves the signature. Keep `rb2` itself lazy and keep HTTP types
  out of `rb2.core`.
- Use Python snake_case and TypeScript camelCase. Keep existing wire keys and event names stable.
  Translate names at the client boundary. Do not rename an extension id or adapter `sdk` casually.
  Deployments use them for configuration, stored state and conversation routing.
- Publish named factories such as `pets()`, `annotations()` and `otel()`. Keep existing entry-point
  factories and documented imports working. Discovery calls the zero-argument factory.
- Resolve entry points by group and name with `unique_entry_points`. Identical targets can arise
  from overlapping installations. Conflicting targets must fail before loading either factory.
  A returned extension, channel, theme or named sign-in provider must match its registered id.

## Python calls and validation

- Return the app or channel from a fluent configuration method. A decorator returns the decorated
  function. A declaration or lookup returns the object it names. Use keyword-only options for new
  settings and keep existing positional arguments working.
- Validate declarations before mutating a registry. Use `TypeError` for incompatible call shapes
  and `ValueError` for invalid values or conflicting declarations. Include the relevant id or
  parameter in the error. A collection of names requires a collection, even for one item.
  Resolve a whole `configure()` batch before applying any entry. An invalid item or failing
  iterator must leave the app's declarations unchanged.
- Preserve omitted settings in partial updates. In `set_uploads()`, omitted or `None` limits
  retain the previous caps. The separate `enabled` switch defaults to true.
  `reset_upload_limits()` restores all caps without changing that switch.
- Register SDK objects with `app.add_agent(agent, name=...)`. For a fresh agent per turn,
  pass a synchronous `factory=` instead. It takes no arguments or declares `user_context` and
  `settings` by keyword, like a handler. Validate the object at registration
  or when the factory returns. Both forms use the selected adapter's `agent_runner`
  (`rb2.adapter.AgentRunner`) and share the function adapter's memory and channel routing.
- Register functions with `app.agent`, or imperatively with `app.add_agent(handler=fn, name=...)`,
  and ready-made adapters with `app.add_adapter`. `add_agent` takes exactly one of an SDK
  object, `factory=` or `handler=`. An adapter
  needs an `sdk` name and a callable `stream`. Check both at `add_adapter` and wherever an
  adapter map is injected, without calling `stream`. `inspect_features()` checks each agent
  function's `framework` against adapter entry-point metadata without importing the adapter. A handler
  declares only the inputs it uses from `user_input`, `agui_history`, `agent_history`, `user_context`
  and `settings`. Supply them by name. A handler with `**kwargs` receives all five. Adapters pass
  `settings` as a dict. A handler that annotates `settings` with a pydantic model class receives
  that model instead; a field the model refuses falls back to its default. Adapters can
  still call `registration.fn` with all five keywords or use `rb2.adapter.FunctionAdapter`.
- A regular function returns an async iterator. An async generator yields native events.
  Close the iterator before leaving the turn. Pydantic AI, OpenAI Agents and Ragbits v1
  offer `stream_run(run)` to forward the SDK events and final result. LangGraph's `astream`
  already carries both. OpenAI `build_input` returns the new content by default. With
  `agent_history=`, including an empty list, it returns the complete input list.
- All SDKs use `build_context(placement=None, capability=None)`.
  Render system blocks before turn blocks. Export `build_tools(capability=...)` from the same
  package. Use `rb2.adapter.resolve_capability` so an explicitly empty capability stays empty.
  Only `None` selects the current turn. Keep the SDK's native result shape.
- Validate each tool or sub-agent invocation once. Pass the validated model through to consumers
  that accept a model so aliases and validators retain their meaning. Omitting `output_type`
  infers the output schema. Passing `rb2.UNSPECIFIED` explicitly suppresses it.
- A driver that accepts a validated model may implement `TypedSubagentDriver.stream_input`.
  Returning `None` selects the text path. An explicit `prompt=` always uses `stream`.
- Await `Database.aread` and `Database.awrite` with synchronous callbacks. Finish work on the
  view inside the callback. Never keep a write view across an await or open another write
  transaction from inside it. A callback returning an awaitable or generator must fail before
  commit. A nested write raises `RuntimeError`. A post-commit hook may open a new transaction.
  A cancelled write or schema upgrade joins the worker before releasing the database, even
  during event loop shutdown.

## Features and lifecycle

Run the same declaration checks during `inspect_features()` and HTTP construction. Resolve
identity, access, scope source and agent assignment once per runtime. Each slot accepts at most
one contributor. Configuration and diagnostics must work before the database opens.

| Question | Read |
| --- | --- |
| Did package discovery find this id? | `FeatureDecision.installed` |
| Did this build include the extension? | `enabled` |
| Did the app supply an override or the extension supply a configuration hook? | `configured` |
| Does the payload allow use with the declared flag default? | `available_by_default` |
| Is the UI in the checked frontend bundle? | `bundled`, with `None` for an unchecked bundle |
| Is the feature available now? | `await runtime.feature_enabled(id)` or the live `/api/config` entry |

An absent feature has no entry. An inert or switched-off feature publishes `{"enabled": false}`.
An empty object means an active feature with no extra settings. Web plugins use `featureEnabled`
or `useFeature` and pass an empty object to parsers when disabled. The runtime takes a JSON
snapshot at build time. An unavailable feature's routes return 404. It contributes no turn
capabilities, read hooks or agent assignment. Turn hooks
also sit out unless explicitly opted in for compatibility. Switching the runtime flag off
suppresses even those hooks. A new database lifespan starts with a fresh flag cache.
Availability alone grants no access to a route.

## HTTP, streams and CLI

- Describe the request, response media type and expected failures in OpenAPI. Keep size limits
  and admission checks ahead of parsing a streamed body. `POST /agui` accepts JSON and returns
  `text/event-stream`.
- Use the common web transport and `requireApiSuccess` for ordinary requests. When a client
  throws for an HTTP refusal, derive its error from `ApiError`. Keep the status, readable
  response, string detail when present and retry delay in seconds. Preserve operation-specific
  error classes. Callers branch on fields, never on message wording.
- Use strict `RunAgentInput` message types for outbound requests. Keep replay readers tolerant
  of older stored events. Cross-origin methods must include the verbs used by extension clients.
- Deliver `RUN_FINISHED` and `RUN_ERROR` through `onEvent`. Report malformed or prematurely
  closed streams through `onError`. Match lifecycle IDs when present. An empty request
  `threadId` lets the server assign the thread. Deliberate cancellation skips `onError`. Call
  `onClose` exactly once in all cases. Keep local actions out of the wire stream and server
  replay. Cancel visible and background runs when switching accounts.
- Local launcher commands must verify deployment ownership across starts, configuration
  changes and shutdown. Report launcher and project readiness separately. Stop all local
  process groups on shutdown, including during startup. Require every local instance to be
  healthy for `--wait`. Remote workloads keep their own lifecycle.
- Keep CLI help accurate for terminals and pipes. Document flags and output modes only when
  implemented. Keep diagnostics separate from machine-readable output.

## Compatibility checks

The [Python snapshot](contract/public-api/python.txt) records public package and SDK exports,
including nested SDK packages, runtime signatures, overloads, enum values and methods
declared on exported classes. The [TypeScript snapshot](contract/public-api/typescript.txt)
records exports, re-exports and their public declarations. Test behavior, serialized shapes
and migration paths separately.

Run the same checks as CI from the repository root with the workspace Python and Node 22.

```sh
uv run python bin/public_api.py --check
(cd channels/web && node scripts/public-api.mjs --check)
```

For an intentional change, run the relevant command without `--check`, review the diff, and
include the snapshot, tests and corresponding website changes together. Prefer an additive
change or a compatibility alias. Explain any unavoidable break and its migration in the release
notes and mark the commit as breaking.
