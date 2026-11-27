---
title: breakdown
head_title: breakdown · ragbits v2 extensions
eyebrow: Extension
lede: A larger piece of work broken into sections on a canvas beside the chat, where any section can get a conversation of its own that writes back into it.
meta:
  - Package <code>rb2-breakdown</code>
  - Shows up in the chat, on a canvas docked beside it
---

## Use case {#use-case}

**Split a migration into sections.** A customer is moving 40 seats from Basic to Pro. That is four jobs (licences and billing, data, SSO, rollout) and each deserves its own conversation.
{: .uc }

Acme Helpdesk is the support agent every extension page uses as its example. With breakdown on, "Break down our migration to the Pro plan" produces a **breakdown**: a title, a goal, a running summary and one **section** per job, shown on a canvas beside the chat. The conversation it was made in, its **home conversation**, fills the sections as the person talks. A section that needs more gets a **deep dive**: a conversation of its own, nested under the home in the sidebar, that writes its findings back into the same section.

## Set it up {#set-it-up}

```bash
uv add rb2-breakdown
```

Installing the package changes nothing in the chat. Its tables and routes are there, but the model is offered no tools, `/breakdown` is not offered and the canvas never shows. It is on once the app lists `breakdown(...)` in `app.configure([...])`.

With no templates, every breakdown is a **free breakdown**: the model decides the sections from the conversation. `free` says who may start one.

```python title="server.py"
from rb2.breakdown import breakdown

app.configure([breakdown(free="both")])  # the model or the person may start a free breakdown
```

A **template** fixes the sections for one kind of work, so every breakdown of it has the same sections in the same order. Acme adds one for escalations that only a person may start:

```python title="server.py"
from rb2.breakdown import Section, Template, breakdown

app.configure(
    [
        breakdown(
            free="both",
            templates=[
                Template(
                    id="escalation",
                    title="Escalation",
                    description="A customer issue that needs more than one team",
                    invocation="user",  # only on request: /breakdown escalation ...
                    sections=(
                        Section(
                            id="facts", title="What happened", brief="Timeline, order ids, what the customer asked for."
                        ),
                        Section(id="owner", title="Who owns it", brief="The team and the person, and their deadline."),
                        Section(id="reply", title="Reply to the customer", brief="The message, once the fix is known."),
                    ),
                )
            ],
        )
    ]
)
```

A person starts one by opening a message with the command. The first word picks a template when it is the id of one the person may start; the rest says what to break down.

```text
/breakdown escalation Order A-10432 arrived damaged and the refund has not come through
```

The model keeps a breakdown through tools, and reads the breakdown itself, and a `/breakdown` request, as context blocks. So the agent must get both the turn's tools and its context blocks. Acme Helpdesk is a Pydantic AI agent, and `RagbitsTools(context=True)` gives it both:

```python title="server.py"
from rb2.adapters.pydantic import RagbitsTools

agent = Agent(MODEL, instructions=INSTRUCTIONS, capabilities=[RagbitsTools(context=True)])


@app.agent(name="helpdesk")
async def helpdesk(user_input, agui_history, agent_history, user_context, settings):
    async with agent.run_stream_events(user_input, message_history=agent_history) as events:
        async for event in events:
            yield event
```

Another SDK's agent function passes its adapter package's `build_tools()` and splices `build_context()` into its prompt itself.

## What people see {#what-people-see}

<figure class="shot"><a href="assets/tour/breakdown-canvas.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/breakdown-canvas.webp" width="1600" height="950" loading="lazy" alt="The breakdown canvas docked beside the chat: Move the team to Acme Pro, with a goal, a summary and four sections, each with Focus, Edit and Deep dive actions."></a><figcaption>The canvas beside the chat. <i>Focus</i> shows a section's brief, <i>Edit</i> changes the section, and <i>Deep dive</i> opens a conversation of its own that writes back into it.</figcaption></figure>

- **Beside the chat:** the canvas, docked on screens 1024px wide and up and a full-screen overlay below that. It shows the goal, the summary and every section with its status (to do, in progress, blocked, done). The person can edit all of it, and add or remove sections as far as the template allows.
- **In the transcript:** a card under each turn that changed the breakdown, saying what changed, with <i>Open breakdown</i>.
- **In the composer:** `/breakdown` in the command menu, while the person may start at least one kind of breakdown.
- **In the sidebar:** each deep dive nested under its home conversation. The canvas follows the person into a deep dive and back.
- **In the header:** a button that brings a closed canvas back.

## Options {#options}

`breakdown(...)` takes keyword arguments only. It raises at startup if it offers nothing: `free=None` with no templates.

| Option | Default | What it does |
| --- | --- | --- |
| `free` | `"both"` | Who may start a free breakdown: `"agent"` (the model, when the conversation calls for it), `"user"` (the person, with `/breakdown`) or `"both"`. `None` allows templates only. |
| `templates` | `()` | The app's fixed kinds of breakdown, as `Template` values. |
| `specialists` | `()` | Experts a deep dive can be run by: `Specialist(id, title, description, instructions)`. The model reads the description to choose one; the instructions are given to it in every turn of a deep dive that specialist runs. |
| `channels` | `("web",)` | The channels whose turns get the tools. Only the web chat has a canvas. `None` offers them on every channel. |

A `Template`:

| Option | Default | What it does |
| --- | --- | --- |
| `id` | required | What the person types after `/breakdown` and the model names. Lower-case letters, digits, `_` and `-`, starting with a letter or digit, at most 40 characters. |
| `title` | required | The name shown on the canvas. |
| `description` | required | When the template applies. The model reads it. |
| `sections` | required | A tuple of `Section` values, at least one. They are never removed from a breakdown. |
| `invocation` | `"both"` | Who may start a breakdown of this template: `"agent"`, `"user"` or `"both"`. |
| `extensible` | `False` | Whether the model and the person may add sections beyond the template's own. |
| `instructions` | `""` | Text given to the model in every turn of the home conversation. |

A `Section` of a template:

| Option | Default | What it does |
| --- | --- | --- |
| `id` | required | The section's key within the template, unique in it. Same characters as a template id. |
| `title` | required | The name shown on the canvas. |
| `brief` | `""` | What the section must find out or decide. A deep dive starts from it. |
| `schema` | `None` | A pydantic model. The section is then structured: its content is data validated against the model on every write, instead of markdown. |
| `widget` | `None` | The name of a custom renderer your chat UI registers to draw a structured section. Needs a `schema`. Without one the canvas shows the data as fields. |
| `specialist` | `None` | The id of the specialist that runs this section's deep dives. It must be one of `specialists`. |

The extension reads no environment variables.

## How it works {#how-it-works}

- **Storage.** One row per breakdown in the app's own database, keyed by tenant and breakdown id, with its sections inside it (24 at most). Two indexes say which breakdown a conversation is the home or a deep dive of, and which breakdown a section belongs to. A conversation is tied to at most one breakdown.
- **Ownership.** A breakdown belongs to the person who made it. Every route under `/api/breakdown` answers for the caller's own breakdowns only, and someone else's reads as 404. A turn with no identified person, or from a service account, gets no tools. A conversation shared with another person does not show them the canvas.
- **Before the turn.** What the model gets depends on the conversation. In one with no breakdown it gets `breakdown__start_breakdown` and a note on when a breakdown is worth making, if the model may start any. On a `/breakdown` turn it gets the same tool and the person's request. In the home conversation it gets the whole breakdown, each section's content in full up to 3,000 characters, and the tools to keep it: `write_section`, `update_section`, `add_section`, `update_breakdown` and `read_breakdown`. In a deep dive it gets that one section's brief and content, the specialist's instructions, and the tools to write it back.
- **In the commit.** A deep dive's first message is `/deep-dive <section id>` followed by the brief; the canvas sends it in a child conversation of the home. That turn binds the conversation to the section in its own commit, so a turn that failed or was stopped leaves nothing half-bound.
- **After a change.** Every change the model makes emits a `breakdown.changed` event. An open canvas refreshes and the transcript shows the card.
- **Edits by the person.** Each edit carries the revision the canvas read. If the model changed the breakdown in the meantime the edit is refused with 409, and the canvas reads the breakdown again and keeps what was typed. Data that does not fit a structured section, or removing a template's section, is refused with 422 and the reason. The model is told which content the person wrote, and to build on it.
- **Erasure.** Erasing the home conversation erases the breakdown and offers its deep dives to be erased with it. Erasing a deep dive unbinds it and keeps its content on the canvas. Erasing a tenant removes everything.
- **When it is off.** Installed but not listed, no tool or hook runs and `features.breakdown.enabled` is false, so the chat offers nothing. The tables and erasure stay, so breakdowns made earlier are still erased with their conversations.
- **What an operator can switch.** `RAGBITS_DISABLE_EXTENSIONS=breakdown` removes it at deploy. Wrap the entry in `behind_feature_flag(...)` to let an operator switch it from the console's Plugins page.

## Related {#related}

- [files](ext-files.html): files the agent generates, offered for download from the conversation.
- [shares](ext-shares.html): hand a conversation to a colleague. Its breakdown stays with its author.
- [onboarding](ext-onboarding.html): tell people about `/breakdown` in a release note.
- [Agents](agents.html): how tools from extensions reach the model on every SDK.
- [Configure in one place](extensions.html#configure-in-one-place): feature flags and what an operator can switch.
- Source: [`extensions/rb2-breakdown`](https://github.com/deepsense-ai/ragbits/tree/main/extensions/rb2-breakdown), used in [`examples/extension_tour`](https://github.com/deepsense-ai/ragbits/tree/main/examples/extension_tour).

<div class="next" data-ext-next></div>
