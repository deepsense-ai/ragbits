"""rb2 — wrap an agent, serve it over AG-UI.

Application code needs one import:

    import rb2

    app = rb2.create_app()

    @app.agent(name="my_agent")
    async def my_agent(user_input, agui_history, agent_history, user_context, settings):
        ...yield framework-native events...

    app.add_channel(rb2.WebChannel().set_welcome(title="Hi!", message="Ask me anything."))

    app.run()

(The older process-global ``@rb2.init_agent`` + ``rb2.run()`` flow still works.)

The names below are resolved lazily (PEP 562): the seams and helpers come from ``rb2.core``,
the application object and the server from ``rb2.serve``. Lazy so that importing a
``rb2.core`` module — which is what a channel or a test holding a runtime does — never drags
the HTTP layer (FastAPI) in through this package's ``__init__`` (ADR 0037).

``rb2`` is ragbits v2. It shares no import name with ragbits v1 (``ragbits.core``,
``ragbits.agents``, ``ragbits.chat``), so a v1 app and the v1 adapter import both side by side.
"""

from __future__ import annotations

import pkgutil

# Sibling distributions (rb2-db, rb2-auth, the adapters, ...) each ship an rb2.<x> subpackage from
# their own source root; extend_path lets them all resolve. The spec is kept in step with __path__
# so a tool that reads it instead of importing (import-linter's grimp) sees every sibling too.
__path__ = pkgutil.extend_path(__path__, __name__)
if __spec__ is not None:
    __spec__.submodule_search_locations = __path__

import importlib  # noqa: E402
from typing import TYPE_CHECKING, Any  # noqa: E402

from ._brand import BRAND, BRAND_DISPLAY, EVENT_NAMESPACE  # noqa: E402

if TYPE_CHECKING:
    from .core.app_config import AppConfig as AppConfig
    from .core.app_config import ConfigGroup as ConfigGroup
    from .core.app_config import Editable as Editable
    from .core.app_config import Env as Env
    from .core.app_config import Secret as Secret
    from .serve.application import RagbitsApp as RagbitsApp
    from .serve.application import UIConfig as UIConfig
    from .serve.application import behind_feature_flag as behind_feature_flag
    from .serve.application import create_app as create_app
    from .serve.application import disabled as disabled
    from .serve.application import in_debug as in_debug
    from .serve.extension_package import load_extensions as load_extensions
    from .web import WebChannel as WebChannel

_PUBLIC: dict[str, str] = {
    # the application object and the server — rb2.serve
    "RagbitsApp": "rb2.serve.application",
    "UIConfig": "rb2.serve.application",
    "behind_feature_flag": "rb2.serve.application",
    "create_app": "rb2.serve.application",
    "disabled": "rb2.serve.application",
    "in_debug": "rb2.serve.application",
    # the project's app config and extensions package (ADR 0279)
    "AppConfig": "rb2.core.app_config",
    "Editable": "rb2.core.app_config",
    "ConfigGroup": "rb2.core.app_config",
    "Env": "rb2.core.app_config",
    "Secret": "rb2.core.app_config",
    "load_extensions": "rb2.serve.extension_package",
    "ConsoleTool": "rb2.serve.tool_console",
    "DeclaredToolCatalog": "rb2.serve.tool_console",
    "ToolCatalog": "rb2.serve.tool_console",
    "tool_console": "rb2.serve.tool_console",
    # the web channel's configuration (ADR 0168) — rb2.web
    "WebChannel": "rb2.web",
    "run": "rb2.serve",
    # the seams and helpers an agent author reaches for — rb2.core
    "BackgroundTask": "rb2.core.background",
    "BackgroundTaskFailed": "rb2.core.background",
    "TaskContext": "rb2.core.background",
    "TaskState": "rb2.core.background",
    "AgentRegistration": "rb2.core.registration",
    "UserContext": "rb2.core.registration",
    "init_agent": "rb2.core.registration",
    "registered_agents": "rb2.core.registration",
    "Artifact": "rb2.core.artifacts",
    "emit_artifact": "rb2.core.artifacts",
    "emit_event": "rb2.core.turn_events",
    "current_context": "rb2.core.context",
    "current_capabilities": "rb2.core.capability",
    "record_llm_calls": "rb2.core.usage",
    "Capability": "rb2.core.capability",
    "ContextBlock": "rb2.core.capability",
    "ToolSpec": "rb2.core.tools",
    "ToolDescriptor": "rb2.core.tools",
    "ToolAnnotations": "rb2.core.tools",
    "annotate_tool": "rb2.core.tools",
    "ToolDeclaration": "rb2.core.tool_declaration",
    "declare_tool": "rb2.core.tool_declaration",
    "UNSPECIFIED": "rb2.core.tool_declaration",
    "validate_declarations": "rb2.core.tool_schema",
    "AfterReply": "rb2.core.after_reply",
    "AfterReplyProducer": "rb2.core.after_reply",
    "Epilogue": "rb2.core.epilogue",
    "EpilogueProducer": "rb2.core.epilogue",
    "annotations_card": "rb2.core.epilogue",
    "SubagentProgress": "rb2.core.events",
    "SubagentDeclaration": "rb2.core.subagents",
    "SubagentDriver": "rb2.core.subagents",
    "SubagentOutcome": "rb2.core.subagents",
    "declare_subagent": "rb2.core.subagents",
    "current_tool_call_id": "rb2.core.tools",
    "SubagentRow": "rb2.core.events",
    "text_message": "rb2.core.events",
    "document_source_event": "rb2.core.events",
}

__all__ = ["BRAND", "BRAND_DISPLAY", "EVENT_NAMESPACE", *sorted(_PUBLIC)]


def __getattr__(name: str) -> Any:
    module_name = _PUBLIC.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(module_name), name)
    globals()[name] = value  # resolve once
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
