# `_shared/` — infrastructure the examples share, not an example itself

Nothing here is a demo you run. These are the pieces more than one example needs, kept in one place
so the examples cannot drift apart on things that must be identical: what a Google tool does, and
which callback URLs the apps ask their issuers to redirect to.

The leading underscore says it: not a numbered example, and not something to copy wholesale into
your own project. Copy the *file* you need.

## What is in here

| File | What it is | Used by |
| --- | --- | --- |
| [`calendar_tools.py`](calendar_tools.py) | `GoogleCalendarTools` — add, list and cancel calendar events | the four travel examples |
| [`gmail_tools.py`](gmail_tools.py) | `GmailTools` — search the mailbox, read a message, save a **draft** (never sends) | `pydantic_travel`, `openai_travel`, `claude_travel` |
| [`drive_tools.py`](drive_tools.py) | `GoogleDriveTools` — save, list, read, revise and deliver documents, scoped to `drive.file` | `pydantic_travel`, `openai_travel`, `claude_travel` |
| [`sign_in.py`](sign_in.py) | `sign_in_providers()` — the four ways into the app, as a list | `pydantic_travel`, `openai_travel`, `claude_travel` |
| [`dev_oidc_issuer.py`](dev_oidc_issuer.py) | A throwaway OIDC issuer on `:9000`, standing in for a company IdP | started by `mise run dev`; the `corp` provider in `sign_in.py` points at it |

Two groups, and it is worth being clear which is which, because they are often confused:

- **The three tool classes are agent skills** — what the model may *do* on a user's behalf, once
  that user has connected the matching account.
- **`sign_in.py` and `dev_oidc_issuer.py` are authentication** — *who the user is* in the first
  place. They are two halves of one thing: the issuer is the server, and `sign_in.py`'s `corp`
  provider is the client that talks to it (`CORP_ISSUER = "http://localhost:9000"`).

Sign-in is not decoration on top of the tools; the tools depend on it. A connection's grant is
stored per `(user, connection_id)`, keyed on a real `user_id`, and restricted connections require
the corresponding `connections:<id>` scope. Run with `RAGBITS_AUTH_DISABLED` and everyone collapses into one
synthetic anonymous principal — one shared conversation history, and one shared Google grant, so
whoever connects first is the account everybody else's agent then acts on.

## Why shared rather than copied

The tool classes are shared so a fix lands once for every SDK, and so the examples stay a genuine
comparison: when the same `GoogleCalendarTools` runs under Pydantic AI, the OpenAI Agents SDK, the
Claude Agent SDK and ragbits v1, the only variable left is the SDK.

`sign_in.py` is shared for a sharper reason. Every provider's `redirect_uri` is built from
`BASE_URL`, and each has to be registered at its issuer **character for character**. Three copies of
that list would be three chances to drift into three different callback URLs, of which at most one
is registered — a failure that surfaces as `redirect_uri_mismatch` in a browser, far from the line
that caused it. One list means one set of URLs per origin.

## How the examples reach it

`_shared/` is not a package and is not installed. Each server puts it on the path and imports the
modules by name:

```python
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "_shared"))

from calendar_tools import GoogleCalendarTools  # noqa: E402
from sign_in import sign_in_providers  # noqa: E402
```

That is deliberate: a tool class stays a plain module you can read top to bottom and lift into your
own project, rather than an import from a framework package that would suggest ragbits ships Google
tools. It does not — it ships the seam they plug into.

## What these files may and may not import

**None of them imports an agent SDK** — no `pydantic_ai`, no `agents`, no `claude_agent_sdk`, no
`ragbits`. That is precisely what lets one file serve four examples on four different SDKs, and it
is the property to preserve when editing them.

What they do import is framework-neutral: `httpx` for the API calls, and in `drive_tools.py` also
`rb2.emit_artifact`, to hand an exported document to the user as a download card rather than
returning its bytes into the model's context. The framework instantiates each class with an
already-resolved credential, so none of them does OAuth itself. `sign_in.py` touches only `ragbits`
and `rb2.auth`.

## Tests

The three tool classes are covered by [`tests/test_calendar_tools.py`](../../tests/test_calendar_tools.py),
[`tests/test_gmail_tools.py`](../../tests/test_gmail_tools.py) and
[`tests/test_drive_tools.py`](../../tests/test_drive_tools.py), which put this directory on
`sys.path` the same way the examples do. They cover the paths that matter when a network call goes
wrong: an API that errors or times out degrades that one tool call into a message the model can
react to, never a failed turn.
