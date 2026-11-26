"""rb2.core — the framework-free layer: the turn lifecycle and every seam (ADR 0037).

Nothing in this package imports a web framework. What it may import is stdlib, ``ag_ui``,
``pydantic``, ``rb2.db`` and ``rb2.history`` — enforced by the import-linter contracts in the
workspace root ``pyproject.toml`` (``lint-imports``), not by packaging: ``rb2.core`` and the HTTP
layer above it (``rb2.serve``) ship in the one ``rb2`` wheel.

Every seam is its own module, and a seam module holds nothing but the seam:

    runtime       AgentRuntime, TurnHandle, ConversationBusy — what a channel is handed
    adapter       AgentAdapter, TurnContext — how an agent SDK becomes servable
    hooks         TurnHooks — an extension's hooks into the turn lifecycle
    extension     Extension, discover_extensions, ... — what an installed feature contributes
    channel       Channel — the surface a user talks through (ADR 0034)
    principal     Principal — who a turn is for, vouched by the channel that admitted it
    registration  AgentRegistration, register_agent, build_adapters_for — entry-point loading
    capability    Capability, ContextBlock, CapabilityProvider — what an extension hands the model
    tools         ToolSpec, describe_tools, validation_errors — the tool contract every producer shares
    tool_schema   validate_declarations — the one gate on what every adapter can serve (ADR 0242)
    usage         record_llm_calls — bill a model call to the running turn (ADR 0163)

``events``, ``artifacts``, ``epilogue``, ``context``, ``store`` and ``config`` moved here as-is.
There are no re-exports at this level on purpose: a seam is imported from the module that names it.
"""
