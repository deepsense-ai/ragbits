---
title: settings
head_title: settings · ragbits v2 extensions
eyebrow: Extension
lede: A settings form the app declares once: the chat renders it, each person's answers are stored on the server, and every turn receives them as <code>settings</code>.
meta:
  - Package <code>rb2-settings</code>
  - Shows up in the workspace menu
---

## Use case {#use-case}

**Answer in my language, in my tone.** Acme's support staff in Kraków and Berlin want answers in their own language, and some want them short.
{: .uc }

Acme Helpdesk is the support agent every extension page uses as its example. With settings on, each person opens <i>Settings</i> once, picks a tone and a language, and every conversation after that is answered that way, on any device. Nothing is inferred: the answers are exactly what the person chose in the form.

## Set it up {#set-it-up}

```bash
uv add rb2-settings
```

Installing the package changes nothing. Until the app declares a form there is no <i>Settings</i> entry, nothing is read per turn and nothing can be saved. It is on once the app passes `settings(form=...)` to `app.use(...)`.

Write the form as a pydantic model. Each field becomes one control; its `title` is the label and its default is what the form shows before the person saves anything.

```python title="server.py"
from typing import Literal

from pydantic import BaseModel, Field


class Preferences(BaseModel):
    """How this person likes their answers."""

    tone: Literal["friendly", "concise", "formal"] = Field("friendly", title="Tone")
    language: Literal["English", "Polski", "Deutsch"] = Field("English", title="Answer in")
    cite_sources: bool = Field(True, title="Cite help-centre articles")
```

Hand the extension the model class. The example imports the factory as `settings_form`, which keeps the name `settings` for the agent function's argument.

```python title="server.py"
from rb2.settings import settings as settings_form

app.use(settings_form(form=Preferences))
```

The extension reads the class's JSON Schema once, when the app is configured. Passing that schema yourself, as `form=Preferences.model_json_schema()`, declares the same form.

Request `settings` in the agent function and annotate it with the model. The extension combines saved answers with valid overrides for this turn, and the function receives them as a `Preferences` instance. A field the person never saved has the model's default.

```python title="server.py"
from rb2.adapters.pydantic import stream_run


@app.agent
def helpdesk(user_input, agent_history, settings: Preferences):
    prompt = f"{user_input}\n\n(Answer in {settings.language}, {settings.tone} tone.)"
    return stream_run(agent.run_stream_events(prompt, message_history=agent_history))
```

Typed settings are opt-in. Without an annotation, or with `settings: dict`, the function receives a dictionary of the answers, and a field the person never saved is missing from it. Read it with `settings.get("language", "English")`.

## What people see {#what-people-see}

<figure class="shot"><a href="assets/tour/settings-panel.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/settings-panel.webp" width="1600" height="950" loading="lazy" alt="The Settings dialog with Tone, Answer in, and a Cite help-centre articles checkbox."></a><figcaption>Workspace → <i>Settings</i>. The form is flat: one control per field, with <i>Cancel</i> and <i>Save</i>.</figcaption></figure>

- **In the workspace menu:** a <i>Settings</i> entry that opens the dialog. It is a workspace entry, not a conversation action, because the answers apply to every conversation.
- **In the dialog:** the person's saved answers, or the form's defaults when they have saved none. A field the dialog cannot render is named in a line under the form.
- **In the chat:** nothing of its own. The answers show only in how your agent replies.

## Options {#options}

| Option | Default | What it does |
| --- | --- | --- |
| `form` | required | The settings form: a pydantic model class, or the JSON Schema object `Model.model_json_schema()` returns. `None` leaves the extension installed but off. A model instance is refused with `TypeError`. |

The form must be flat. These field types are rendered and validated:

| Field type | Control | Limit |
| --- | --- | --- |
| `bool` | Checkbox | None. |
| `str` | Text input | 2,048 characters. |
| `Literal[...]` of strings, or a string `Enum` | Select | The value must be one of the choices. |
| `int`, `float` | Number input | A finite number between -10<sup>12</sup> and 10<sup>12</sup>. |
| `list[str]` | A list of text inputs | 128 items and 2,048 characters in total. |

Anything else (a nested model, a list of something other than strings) is left out of the form, named in the dialog as not shown, and logged as a warning at startup. The extension reads no environment variables.

## How it works {#how-it-works}

- **Storage.** One row per tenant and person in the app's own database: the answers and when they were saved. They are not tied to a conversation, so the same answers apply to all of them. A caller with no user id is refused with 401.
- **Before the turn.** A hook loads the person's stored answers and overlays any settings the client sent with that run, which win for that run only. Both are checked against the form field by field, and a value the form does not accept is dropped. The adapter then passes the result to the agent function as the `settings` argument.
- **Typed settings.** A function that annotates `settings` with a pydantic model class receives the answers validated as that model. A model can be stricter than its form, for example with a validator. If it refuses a value, that field falls back to its default and the other answers stay. Give every field a default: a required field that nobody saved fails the turn with a `ValueError` naming the agent. The annotation is resolved when the agent is registered; one that cannot be resolved there, such as a class defined inside a function under `from __future__ import annotations`, leaves the function receiving a dictionary.
- **Not a context block.** The extension gives the model no tools and adds nothing to the prompt. The model sees a setting only if your function puts it there.
- **Routes.** `GET /api/settings` returns the caller's answers, `PUT` replaces them and `PATCH` updates only the fields sent. A write with a field the form does not declare, or a value of the wrong type, is refused with 422. The row is keyed by who is asking, never by the payload.
- **When the form changes.** Stored answers are checked again on every read. Remove a field from the model and only that answer is dropped; the rest of the person's answers stay.
- **Erasure.** Erasing a conversation removes nothing, because the answers were never that conversation's content. Erasing a tenant removes every person's answers in it.
- **When it is off.** If the agent roster or a feature flag skips the installed hook, the agent receives an empty `settings` dictionary, or a typed function receives the model's defaults. With an active hook and no form, `features.settings` publishes `{"enabled": false}`, the dialog stays hidden and all settings routes return 404. In that case, as when the extension is absent, clients can forward unchecked values for compatibility.
- **What an operator can switch.** `RAGBITS_DISABLE_EXTENSIONS=settings` removes it at deploy. Wrap the entry in `behind_feature_flag(...)` to let an operator switch it from the console's Plugins page.

## Related {#related}

- [memory](ext-memory.html): facts the agent keeps about a person from what they say, rather than answers they pick in a form.
- [onboarding](ext-onboarding.html): a tour that points new people at the <i>Settings</i> entry.
- [auth](ext-auth.html): sign-in, which gives each person the user id their answers are stored under.
- [Agents](agents.html): the agent function and the arguments it receives.
- [Configure in one place](extensions.html#configure-in-one-place): feature flags and what an operator can switch.
- Source: [`extensions/rb2-settings`](https://github.com/deepsense-ai/ragbits/tree/main/extensions/rb2-settings), used in [`examples/extension_tour`](https://github.com/deepsense-ai/ragbits/tree/main/examples/extension_tour).

<div class="next" data-ext-next></div>
