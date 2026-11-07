"""A stand-in for ``pi --mode rpc``, for the Pi adapter's tests (no Node, no model, no network).

Speaks the slice of Pi's RPC protocol the adapter uses — ``prompt``, ``abort``, the extension UI
sub-protocol — and keeps a real session file at ``--session`` the way Pi does: a header on first
write, then one appended line per entry. ``FAKE_PI_SCENARIO`` picks what a prompt does; with
``FAKE_PI_LOG`` set, every start (argv, cwd, the tool manifest, how many session lines it found)
and every command received is appended there as a JSON line for the test to read.
"""

from __future__ import annotations

import json
import os
import queue
import sys
import threading
import time
import uuid

ARGV = sys.argv[1:]
SCENARIO = os.environ.get("FAKE_PI_SCENARIO", "text")
LOG = os.environ.get("FAKE_PI_LOG")
SESSION = ARGV[ARGV.index("--session") + 1] if "--session" in ARGV else None
MODEL = {"provider": "fake-provider", "model": "fake-model"}

commands: queue.Queue[dict | None] = queue.Queue()


def log(record: dict) -> None:
    if LOG:
        with open(LOG, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")


def out(record: dict) -> None:
    sys.stdout.write(json.dumps(record) + "\n")
    sys.stdout.flush()


def read_stdin() -> None:
    for line in sys.stdin:
        if line.strip():
            command = json.loads(line)
            log({"command": command})
            commands.put(command)
    commands.put(None)


class Session:
    def __init__(self, path: str | None) -> None:
        self.path = path
        self.entries: list[dict] = []
        if path and os.path.exists(path):
            with open(path, encoding="utf-8") as handle:
                self.entries = [json.loads(line) for line in handle if line.strip()]
        self.loaded = len(self.entries)

    def append(self, kind: str, **fields: object) -> None:
        if not self.entries:
            self.entries.append(
                {"type": "session", "version": 3, "id": str(uuid.uuid4()), "timestamp": "t", "cwd": os.getcwd()}
            )
            self._write(self.entries[0])
        parent = self.entries[-1]["id"] if len(self.entries) > 1 else None
        entry = {"type": kind, "id": uuid.uuid4().hex[:8], "parentId": parent, "timestamp": "t", **fields}
        self.entries.append(entry)
        self._write(entry)

    def _write(self, entry: dict) -> None:
        if self.path:
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry) + "\n")


session = Session(SESSION)


def usage(inp: int, output: int, cache_read: int = 0, cost: float = 0.001) -> dict:
    return {
        "input": inp,
        "output": output,
        "cacheRead": cache_read,
        "cacheWrite": 0,
        "totalTokens": inp + output + cache_read,
        "cost": {"total": cost},
    }


def delta(kind: str, index: int, **fields: object) -> dict:
    return {"type": "message_update", "assistantMessageEvent": {"type": kind, "contentIndex": index, **fields}}


def user_message(text: str) -> None:
    message = {"role": "user", "content": [{"type": "text", "text": text}], "timestamp": 1}
    out({"type": "message_start", "message": message})
    out({"type": "message_end", "message": message})
    session.append("message", message=message)


def assistant(content: list, stop: str = "stop", **extra: object) -> dict:
    message = {"role": "assistant", "content": content, **MODEL, "usage": usage(10, 5, 2), "stopReason": stop, **extra}
    out({"type": "message_end", "message": message})
    session.append("message", message=message)
    return message


def start_assistant() -> None:
    out({"type": "message_start", "message": {"role": "assistant", "content": [], **MODEL, "stopReason": "pending"}})


def settle() -> None:
    out({"type": "turn_end"})
    out({"type": "agent_end", "messages": [], "willRetry": False})
    out({"type": "agent_settled"})


def wait_for(predicate) -> dict:
    while True:
        command = commands.get()
        if command is None:
            sys.exit(0)
        if predicate(command):
            return command
        handle_side_command(command)


def handle_side_command(command: dict) -> None:
    if command.get("type") == "abort":
        out({"id": command.get("id"), "type": "response", "command": "abort", "success": True})


def stream_text(text_chunks: list[str], index: int = 0) -> None:
    out(delta("text_start", index))
    for chunk in text_chunks:
        out(delta("text_delta", index, delta=chunk))
    out(delta("text_end", index, content="".join(text_chunks)))


def scenario_text(prompt: dict) -> None:
    user_message(prompt["message"])
    start_assistant()
    out(delta("thinking_start", 0))
    out(delta("thinking_delta", 0, delta="Let me think"))
    out(delta("thinking_end", 0, content="Let me think"))
    stream_text(["Hello", " world"], index=1)
    assistant([{"type": "thinking", "thinking": "Let me think"}, {"type": "text", "text": "Hello world"}])
    settle()


def scenario_tool(prompt: dict) -> None:
    manifest = json.load(open(os.environ["RAGBITS_PI_TOOLS"], encoding="utf-8"))
    name = manifest[0]["name"]
    arguments = json.loads(os.environ.get("FAKE_PI_TOOL_ARGS", '{"city": "Warsaw"}'))
    user_message(prompt["message"])
    start_assistant()
    out(delta("toolcall_start", 0, id="call_1", toolName=name))
    encoded = json.dumps(arguments)
    out(delta("toolcall_delta", 0, delta=encoded[:5]))
    out(delta("toolcall_delta", 0, delta=encoded[5:]))
    call = {"type": "toolCall", "id": "call_1", "name": name, "arguments": arguments}
    out(delta("toolcall_end", 0, toolCall=call))
    assistant([call], stop="toolUse")
    out({"type": "tool_execution_start", "toolCallId": "call_1", "toolName": name, "args": arguments})
    request = {"toolCallId": "call_1", "name": name, "arguments": arguments}
    out(
        {
            "type": "extension_ui_request",
            "id": "ui-1",
            "method": "input",
            "title": "ragbits.tool_call",
            "placeholder": json.dumps(request),
        }
    )
    reply = json.loads(wait_for(lambda c: c.get("type") == "extension_ui_response" and c.get("id") == "ui-1")["value"])
    result = {"content": [{"type": "text", "text": reply["text"]}], "details": {}}
    out(
        {
            "type": "tool_execution_end",
            "toolCallId": "call_1",
            "toolName": name,
            "result": result,
            "isError": bool(reply.get("isError")),
        }
    )
    tool_result = {
        "role": "toolResult",
        "toolCallId": "call_1",
        "toolName": name,
        **result,
        "isError": bool(reply.get("isError")),
    }
    out({"type": "message_start", "message": tool_result})
    out({"type": "message_end", "message": tool_result})
    session.append("message", message=tool_result)
    start_assistant()
    stream_text(["Done: ", reply["text"]])
    assistant([{"type": "text", "text": "Done: " + reply["text"]}])
    settle()


def scenario_error(prompt: dict) -> None:
    user_message(prompt["message"])
    start_assistant()
    stream_text(["Half an ans"])
    message = {
        "role": "assistant",
        "content": [{"type": "text", "text": "Half an ans"}],
        **MODEL,
        "usage": usage(10, 3),
        "stopReason": "error",
        "errorMessage": "429 rate limited by provider",
    }
    out({"type": "message_end", "message": message})
    session.append("message", message=message)
    settle()


def scenario_overflow(prompt: dict) -> None:
    user_message(prompt["message"])
    start_assistant()
    message = {
        "role": "assistant",
        "content": [],
        **MODEL,
        "usage": usage(0, 0, cost=0),
        "stopReason": "error",
        "errorMessage": "prompt is too long: 250000 tokens > 200000 maximum",
    }
    out({"type": "message_end", "message": message})
    session.append("message", message=message)
    out({"type": "compaction_start", "reason": "overflow"})
    out(
        {
            "type": "compaction_end",
            "reason": "overflow",
            "result": None,
            "aborted": False,
            "willRetry": False,
            "errorMessage": "summarization failed",
        }
    )
    settle()


def scenario_crash(prompt: dict) -> None:
    user_message(prompt["message"])
    start_assistant()
    out(delta("text_start", 0))
    out(delta("text_delta", 0, delta="partial"))
    sys.stderr.write("fatal: the fake pi fell over\n")
    sys.stderr.flush()
    os._exit(3)


def scenario_slow(prompt: dict) -> None:
    """Streams until it is aborted, then records the aborted message as Pi does."""
    user_message(prompt["message"])
    start_assistant()
    out(delta("text_start", 0))
    text = ""
    for i in range(400):
        try:
            command = commands.get(timeout=0.02)
        except queue.Empty:
            command = None
        if command is not None and command.get("type") == "abort":
            assistant([{"type": "text", "text": text}], stop="aborted")
            out({"type": "turn_end"})
            out({"type": "agent_end", "messages": [], "willRetry": False})
            out({"id": command.get("id"), "type": "response", "command": "abort", "success": True})
            out({"type": "agent_settled"})
            return
        chunk = f"word{i} "
        text += chunk
        out(delta("text_delta", 0, delta=chunk))
    out(delta("text_end", 0, content=text))
    assistant([{"type": "text", "text": text}])
    settle()


def scenario_dialog(prompt: dict) -> None:
    out({"type": "extension_ui_request", "id": "dlg-1", "method": "confirm", "title": "Allow?", "message": "?"})
    out({"type": "extension_ui_request", "id": "note-1", "method": "notify", "message": "fyi"})
    answer = wait_for(lambda c: c.get("type") == "extension_ui_response" and c.get("id") == "dlg-1")
    log({"dialog_answer": answer})
    scenario_text(prompt)


def scenario_whole(prompt: dict) -> None:
    """A provider that streams nothing: every block only arrives on message_end."""
    user_message(prompt["message"])
    start_assistant()
    call = {"type": "toolCall", "id": "call_w", "name": "noop", "arguments": {"x": 1}}
    assistant([{"type": "thinking", "thinking": "hmm"}, {"type": "text", "text": "Whole reply"}, call])
    settle()


SCENARIOS = {
    "text": scenario_text,
    "tool": scenario_tool,
    "error": scenario_error,
    "overflow": scenario_overflow,
    "crash": scenario_crash,
    "slow": scenario_slow,
    "dialog": scenario_dialog,
    "whole": scenario_whole,
}


def main() -> None:
    manifest = os.environ.get("RAGBITS_PI_TOOLS")
    log(
        {
            "start": {
                "argv": ARGV,
                "cwd": os.getcwd(),
                "session_lines": session.loaded,
                "session_header": session.entries[0] if session.entries else None,
                "tools": json.load(open(manifest, encoding="utf-8")) if manifest else None,
            }
        }
    )
    threading.Thread(target=read_stdin, daemon=True).start()
    while True:
        command = commands.get()
        if command is None:
            return
        if command.get("type") != "prompt":
            handle_side_command(command)
            continue
        if SCENARIO == "refuse":
            out(
                {
                    "id": command.get("id"),
                    "type": "response",
                    "command": "prompt",
                    "success": False,
                    "error": "No model selected",
                }
            )
            continue
        out({"id": command.get("id"), "type": "response", "command": "prompt", "success": True})
        out({"type": "agent_start"})
        out({"type": "turn_start"})
        SCENARIOS[SCENARIO](command)
        time.sleep(0)


if __name__ == "__main__":
    main()
