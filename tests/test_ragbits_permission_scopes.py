"""The ragbits adapter hands a v1 ``ChatInterface`` the scopes ``rb2-permissions`` published.

The extension's turn hook writes ``ctx.extras["permissions"] = {"scopes": [...]}`` before the turn;
the adapter surfaces that on ``ChatContext.permission_scopes`` so a v1 app can narrow its tools with
``permitted_tools`` and a console grant or deny takes effect on the next turn. ``None`` (the hook did
not run) and ``[]`` (it ran and found nothing) stay distinct, so an app can keep its own
authorization as the fallback for a roster without the extension.
"""

from ag_ui.core import RunAgentInput
from ag_ui.core import UserMessage as AguiUserMessage
from rb2.adapters.ragbits.chat_interface import PERMISSIONS_EXTRA_KEY, _chat_context
from rb2.core.adapter import TurnContext


def _ctx() -> TurnContext:
    run_input = RunAgentInput(
        thread_id="t1",
        run_id="r1",
        messages=[AguiUserMessage(id="u1", role="user", content="hi")],
        tools=[],
        context=[],
        state=None,
        forwarded_props={},
    )
    return TurnContext(tenant_id="t", conversation_id="c1", run_input=run_input)


def test_published_scopes_reach_the_chat_context_sorted_and_strings_only():
    ctx = _ctx()
    ctx.extras[PERMISSIONS_EXTRA_KEY] = {"scopes": ["tools:notion", "tools:core", 7], "roles": ["x"]}
    assert _chat_context(ctx, {}, []).permission_scopes == ["tools:core", "tools:notion"]


def test_a_turn_the_hook_did_not_run_on_reports_none_not_an_empty_list():
    assert _chat_context(_ctx(), {}, []).permission_scopes is None
    ctx = _ctx()
    ctx.extras[PERMISSIONS_EXTRA_KEY] = {"scopes": []}
    assert _chat_context(ctx, {}, []).permission_scopes == []
