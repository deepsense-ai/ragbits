"""rb2 — wrap an agent, serve it over AG-UI.

A Pydantic AI application with the offline test model:

    import rb2
    from pydantic_ai import Agent

    app = rb2.create_app()
    agent = Agent("test")
    app.add_agent(agent, name="my_agent")

    app.add_channel(rb2.WebChannel().set_welcome(title="Hi!", message="Ask me anything."))

    app.run()

The names below are resolved lazily (PEP 562): the seams and helpers come from ``rb2.core``,
the application object and the server from ``rb2.serve``. Lazy so that importing a
``rb2.core`` module — which is what a channel or a test holding a runtime does — never drags
the HTTP layer (FastAPI) in through this package's ``__init__``.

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
    __spec__.submodule_search_locations = list(__path__)

import importlib  # noqa: E402
from typing import TYPE_CHECKING, Any  # noqa: E402

from ._brand import BRAND, BRAND_DISPLAY, EVENT_NAMESPACE  # noqa: E402

if TYPE_CHECKING:
    from .core.adapter import AgentAdapter as AgentAdapter
    from .core.after_reply import AfterReply as AfterReply
    from .core.after_reply import AfterReplyProducer as AfterReplyProducer
    from .core.app_config import AppConfig as AppConfig
    from .core.app_config import ConfigGroup as ConfigGroup
    from .core.app_config import Editable as Editable
    from .core.app_config import Env as Env
    from .core.app_config import Secret as Secret
    from .core.artifacts import Artifact as Artifact
    from .core.artifacts import emit_artifact as emit_artifact
    from .core.background import BackgroundTask as BackgroundTask
    from .core.background import BackgroundTaskFailed as BackgroundTaskFailed
    from .core.background import TaskContext as TaskContext
    from .core.background import TaskState as TaskState
    from .core.background import TaskWork as TaskWork
    from .core.capability import Capability as Capability
    from .core.capability import ContextBlock as ContextBlock
    from .core.capability import current_capabilities as current_capabilities
    from .core.context import current_context as current_context
    from .core.epilogue import Epilogue as Epilogue
    from .core.epilogue import EpilogueProducer as EpilogueProducer
    from .core.epilogue import annotations_card as annotations_card
    from .core.events import SubagentProgress as SubagentProgress
    from .core.events import SubagentRow as SubagentRow
    from .core.events import document_source_event as document_source_event
    from .core.events import text_message as text_message
    from .core.extension import ExtensionRoster as ExtensionRoster
    from .core.extension import RestPlacement as RestPlacement
    from .core.extension import Roster as Roster
    from .core.persistence import PersistencePolicy as PersistencePolicy
    from .core.persistence import TurnRecord as TurnRecord
    from .core.registration import AdapterRegistration as AdapterRegistration
    from .core.registration import AgentRegistration as AgentRegistration
    from .core.registration import Registration as Registration
    from .core.registration import UserContext as UserContext
    from .core.subagents import SubagentDeclaration as SubagentDeclaration
    from .core.subagents import SubagentDriver as SubagentDriver
    from .core.subagents import SubagentOutcome as SubagentOutcome
    from .core.subagents import TypedSubagentDriver as TypedSubagentDriver
    from .core.subagents import declare_subagent as declare_subagent
    from .core.tool_declaration import UNSPECIFIED as UNSPECIFIED
    from .core.tool_declaration import ToolDeclaration as ToolDeclaration
    from .core.tool_declaration import declare_tool as declare_tool
    from .core.tool_schema import validate_declarations as validate_declarations
    from .core.tools import ToolAnnotations as ToolAnnotations
    from .core.tools import ToolDescriptor as ToolDescriptor
    from .core.tools import ToolSpec as ToolSpec
    from .core.tools import annotate_tool as annotate_tool
    from .core.tools import current_tool_call_id as current_tool_call_id
    from .core.turn_events import emit_event as emit_event
    from .core.usage import record_llm_calls as record_llm_calls
    from .history.memory_journal import PayloadCipher as PayloadCipher
    from .serve.application import Disabled as Disabled
    from .serve.application import FeatureEntry as FeatureEntry
    from .serve.application import FeatureFlagged as FeatureFlagged
    from .serve.application import InDebug as InDebug
    from .serve.application import RagbitsApp as RagbitsApp
    from .serve.application import UIConfig as UIConfig
    from .serve.application import behind_feature_flag as behind_feature_flag
    from .serve.application import create_app as create_app
    from .serve.application import disabled as disabled
    from .serve.application import in_debug as in_debug
    from .serve.extension_package import load_extensions as load_extensions
    from .serve.options import ServeOptions as ServeOptions
    from .serve.tool_console import ConsoleTool as ConsoleTool
    from .serve.tool_console import DeclaredToolCatalog as DeclaredToolCatalog
    from .serve.tool_console import ToolCatalog as ToolCatalog
    from .serve.tool_console import tool_console as tool_console
    from .web import WebChannel as WebChannel

_PUBLIC: dict[str, str] = {
    # the application object and the server — rb2.serve
    "RagbitsApp": "rb2.serve.application",
    "UIConfig": "rb2.serve.application",
    "behind_feature_flag": "rb2.serve.application",
    "create_app": "rb2.serve.application",
    "disabled": "rb2.serve.application",
    "in_debug": "rb2.serve.application",
    "ServeOptions": "rb2.serve.options",
    # what a ``configure`` list holds and what ``disabled``/``behind_feature_flag``/``in_debug`` return
    "FeatureEntry": "rb2.serve.application",
    "Disabled": "rb2.serve.application",
    "FeatureFlagged": "rb2.serve.application",
    "InDebug": "rb2.serve.application",
    # the project's app config and extensions package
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
    # the web channel's configuration — rb2.web
    "WebChannel": "rb2.web",
    # the seams and helpers an agent author reaches for — rb2.core
    "BackgroundTask": "rb2.core.background",
    "BackgroundTaskFailed": "rb2.core.background",
    "TaskContext": "rb2.core.background",
    "TaskState": "rb2.core.background",
    "TaskWork": "rb2.core.background",
    "AgentAdapter": "rb2.core.adapter",
    "Roster": "rb2.core.extension",
    "AdapterRegistration": "rb2.core.registration",
    "AgentRegistration": "rb2.core.registration",
    "Registration": "rb2.core.registration",
    "ExtensionRoster": "rb2.core.extension",
    "RestPlacement": "rb2.core.extension",
    # what ``RagbitsApp.fastapi()`` takes beyond the declarations: content and memory policies
    "PersistencePolicy": "rb2.core.persistence",
    "TurnRecord": "rb2.core.persistence",
    "PayloadCipher": "rb2.history.memory_journal",
    "UserContext": "rb2.core.registration",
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
    "TypedSubagentDriver": "rb2.core.subagents",
    "declare_subagent": "rb2.core.subagents",
    "current_tool_call_id": "rb2.core.tools",
    "SubagentRow": "rb2.core.events",
    "text_message": "rb2.core.events",
    "document_source_event": "rb2.core.events",
    "cite_document": "rb2.core.citations",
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
