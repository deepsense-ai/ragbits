---
title: Credential screening
eyebrow: Operate
lede: An agent that reads a config file to answer one question has read every key in it. Screening takes credentials out at two points: before a tool's result reaches the model, and before a turn's events are stored. This page says what is caught, what happens when the check itself fails, and which tool paths it cannot reach.
---

## Two boundaries

<div class="cards">
  <div class="card"><span class="id">Tool result</span><p>What a tool returns is scanned before it becomes a result. The credential never enters the model's context, so it is not in the reply, the memory or the log either. This is the stronger of the two.</p><span class="cfg">RAGBITS_TOOL_RESULT_SCREEN</span></div>
  <div class="card"><span class="id">Event log</span><p>A turn's events are scanned as they are written to the conversation record. This covers what no tool mediated, such as a key a person pasted into the chat. It protects the stored copy and whoever reads it later.</p><span class="cfg">RAGBITS_EVENT_LOG_REDACTION</span></div>
</div>

Both are on by default and neither is something you add to a tool. The first is applied where a tool is bound, so it covers a [connection](ext-connections.html)'s tools, the tools an extension gives the model, and any `ToolSpec` you build by hand.

## What is detected

Credentials only: shapes that are secret by construction. A match is replaced with a placeholder that names its kind, `[redacted:<kind>]`. Where the secret sits beside a name, the name stays and only the value goes:

```text
APP_NAME=helpdesk
ORDERS_API_SECRET=[redacted:credential-assignment]
DATABASE_URL=postgres://acme:[redacted:dsn-password]@db.internal/helpdesk
```

The model is told that a value was withheld, so it can ask the person for it or reach the goal another way.

| Kind | Matches |
| --- | --- |
| `private-key` | A PEM `PRIVATE KEY` block, from its `BEGIN` line to its `END` line, including RSA, EC, DSA, OpenSSH and PGP keys. |
| `aws-access-key-id` | An AWS access key id (`AKIA…`, `ASIA…`, `ABIA…`, `ACCA…`). |
| `github-token` | `ghp_`, `gho_`, `ghu_`, `ghs_` and `ghr_` tokens. |
| `slack-token` | `xoxb-`, `xoxp-` and the other `xox?-` tokens. |
| `stripe-key` | `sk_live_`, `sk_test_`, `rk_live_`, `rk_test_`. |
| `anthropic-key`, `openai-key` | `sk-ant-…`, and `sk-…` or `sk-proj-…`. |
| `google-api-key` | `AIza…` keys. |
| `jwt` | A JSON Web Token. |
| `dsn-password` | The password inside a connection URL, `scheme://user:password@host`. The rest of the URL stays. |
| `http-authorization` | The credential of an `Authorization` or `Proxy-Authorization` header: `Bearer`, `Basic`, `Token`, `Digest`, `ApiKey`. |
| `credential-assignment` | The value assigned to a name ending in `SECRET`, `TOKEN`, `PASSWORD`, `PASSWD`, `API_KEY`, `ACCESS_KEY` or `PRIVATE_KEY`, in any letter case, with `=` or `:`. A quoted value may contain spaces. An unquoted one ends at the first space. |
| `credential-field` | The string value, of six characters or more, of a field whose name ends in one of those words or is `Authorization`, in a mapping or a typed object: `{"api_key": "…"}`. `access_token` counts. `token_count` and `private_key_path` do not. |

The scan walks the whole result, not only plain text: strings inside dictionaries, lists and sets, the fields of dataclasses and Pydantic models, and bytes that decode as UTF-8. Keys and field names are read and never rewritten. In the event log, streamed text, reasoning and tool-call arguments are joined into whole messages before they are scanned, so a credential split across stream fragments is still found.

## What is not redacted, and why

- **Personal data.** Emails, phone numbers and other PII are not detected. A screen that is on by default must not put holes in the results of an agent whose job is to read a contact list.
- **The agent's memory.** The memory an agent replays to the model on later turns is never rewritten. Rewriting it would change the start of every later prompt and discard the provider's prompt cache for the rest of the conversation. A key a person pastes into the chat is therefore removed from the stored event log and stays in that conversation's memory.
- **The live response.** The event log is redacted on the way into storage, not on the way to the browser. A person sees what they typed while the turn runs, and a placeholder when the conversation is reloaded.
- **Anything already stored.** Redaction happens when events are written. Nothing written earlier is rewritten.

## Switching a screen off

Two environment variables on the application's server switch the screens.

| Variable | Values | Default | What it does |
| --- | --- | --- | --- |
| `RAGBITS_TOOL_RESULT_SCREEN` | off: `0`, `false`, `no`, `off`. On: unset, `1`, `true`, `yes`, `on` | on | Off, tool results reach the model as the tool returned them. An unrecognised value leaves the screen on and logs a warning once. |
| `RAGBITS_EVENT_LOG_REDACTION` | the same | on | Off, the event log is stored as it was streamed. |

Switch the tool screen off only for an agent whose work is credential-shaped data, such as a key-rotation tool, where placeholders would break it. There is no per-tool exemption.

## When the detector fails

Screening fails open. The detector fails on a value it cannot walk: nested deeper than 16 levels, more than 50,000 values, or a typed object it cannot rebuild after replacing a field. The content then goes through unchecked, the failure is logged at error level and counted, and the turn carries on. A screening bug never costs a person their turn.

## What the model and the person see

| Situation | The model | The person and the stored log |
| --- | --- | --- |
| A tool result holds a credential | The result with a placeholder in its place. | The same result, placeholder included, live and after a reload. |
| A person pastes a credential | The message as written. It is the person's own input. | The value while the turn runs. A placeholder in the stored log. |
| The detector fails on a tool result | The result as the tool returned it. The tool is not run again. | The same result. |
| The detector fails on the event log | Nothing changes. The turn has already run. | The events it failed on are stored as they were streamed. The rest of the turn is still redacted. |

## Which tool paths are screened

Tools that ragbits v2 binds are always screened: extension tools, connections and every `ToolSpec`, including one built by hand. A tool the agent SDK runs by itself returns its result straight to the model, where no screen can reach it. Such a tool still runs.

| Adapter | Not screened |
| --- | --- |
| Claude | The SDK's built-in tools, such as those named in `allowed_tools`. |
| Pi | Pi's built-in tools. |
| Pydantic AI | Tools and toolsets the agent carries itself. |
| OpenAI Agents | The agent's own tools, handoffs and MCP servers. |
| Ragbits | The agent's own tools, and anything a `ChatInterface` served through `RagbitsChatAdapter` runs. |

<div class="note"><span class="pet" data-pet="head"></span><p>A function-shaped agent is one registered with <code>@app.agent</code>: your function runs the SDK itself, so the server cannot see which tools it attaches. Tools it takes from the turn's capability, such as Pydantic AI's <code>RagbitsTools</code>, are screened. Its own tools are not.</p></div>

The event log still redacts what an unscreened tool returned, so the stored copy is clean. The model has seen the value by then, and it stays in that conversation's memory.

## Logs and metrics

| Log line | Level | Meaning |
| --- | --- | --- |
| `Withheld <kinds> from tool <name>'s result before the model saw it` | warning | A tool result was redacted. The line names the kinds found, never the value. |
| `Credential screening failed for tool <name> — passing its result through unscreened` | error | The detector failed on a tool result. |
| `Event-log redaction failed for conversation <id> — persisting it unredacted` | error | The detector failed on a turn's events. |

Failure lines carry neither the content nor the exception text. Two counters are published with the project's other metrics, described in [Health and metrics](operate-health.html):

| Counter | Counts | Labels |
| --- | --- | --- |
| `ragbits_screening_checks_total` | Tool calls and event-log writes that reached a boundary. | `boundary`: `tool`, `history`. |
| `ragbits_screening_failures_total` | Times the detector failed. | The same. |

A failure count above zero means unchecked content went through. Alert on it.

## Keep tokens out in the first place

Screening catches a credential that turned up where it should not be. The better defence is that the model never needs one. With [connections](ext-connections.html), the server looks up the credential for each turn, builds the tool with it, and hands the model only the tool's methods. The key stays inside the tool on the server, and the model calls `lookup_order` without ever holding what authorises it.

## Limits

- **Detection is pattern-based.** A secret with no recognisable shape, such as a bare random string with no name beside it, passes through. Screening lowers the chance of a leak. It is not a guarantee that no secret reaches the model or the record.
- **Very long values are cut.** An assigned value or a header credential longer than 4,096 characters has its first 4,096 replaced and the rest left.
- **A private key needs both ends.** A PEM block is replaced only when its `BEGIN` and `END` lines are both present.
- **Memory is exempt.** What a person pasted is removed from the stored log and remains in the agent's memory for that conversation.
- **It is not erasure.** Screening rewrites content as it arrives. Removing what is already stored is the job of [Retention and erasure](retention.html).

<div class="next">
  <a href="retention.html"><small>Previous</small>Retention and erasure</a>
  <a class="fwd" href="operate-health.html"><small>Next</small>Health and metrics →</a>
</div>
