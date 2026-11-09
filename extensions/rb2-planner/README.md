# Planner

Install `rb2-planner` and turn it on with `app.use(planner(...))` to give the chat a **plan
canvas** for larger pieces of work — a two-week trip, a move, a launch — that break into several
distinct parts.

- When the person asks to plan something like that, the model makes a **plan**: a title, a goal and
  one **section** (a *workstream*) per bigger chunk of work (flights, hotels, transport, visas,
  attractions), each with a brief carrying every constraint already known. The plan opens as a canvas
  docked beside the chat (the chat's `dock` slot; a full-screen overlay on narrow screens).
- The plan's own conversation fills it: as the person talks with the model there, it writes each
  section's content with `planner__record_findings` and keeps the overall **summary** with
  `planner__update_plan`. Every turn it sees every section's content (in full up to 3,000 characters
  each), and which of it the person wrote.
- The person **edits** the canvas directly: the plan's title, goal and summary, every section's title,
  focus (brief) and content, and adds or removes sections. Each edit carries the plan's `revision`;
  when the model changed the plan meanwhile it is refused (409), the canvas reads the plan again and
  keeps what the person typed for a second save. Content the person wrote is marked `edited_by: user`,
  and the model is told to keep it.
- A section the main conversation cannot do justice to gets a **Deep dive**: it opens a new
  conversation whose first message is `/workstream <id>` plus the brief. That turn binds the
  conversation to the section in its own commit; from then on it is served as the section's — with
  the specialist's instructions, the brief, the content so far and the rest of the plan in its
  context — and writes back to the same section. Every change the model makes emits a `planner.plan`
  event: the open canvas refreshes and the transcript shows a card.

An application makes deep dives experts with **specialists**:

```python
from rb2.planner import Specialist, planner

app.use(
    planner(
        specialists=[
            Specialist(
                id="flights",
                title="Flight researcher",
                description="Finding and comparing flights",
                instructions="Compare at least three itineraries on price, duration and layovers...",
            ),
        ]
    )
)
```

Installed but not used, the planner is off: no agent is offered its tools and the canvas never
shows, while its tables and erasure stay. `channels=` decides which channels' turns get the tools
(the web chat only by default — the one with a canvas). A plan is its author's: every route answers for the caller's own plans only. Erasing a
plan's home conversation erases the plan and offers its deep dives as dependents; erasing a deep dive
unbinds it and keeps its content on the canvas; removing a section on the canvas unbinds its deep dives.

Import `@ragbits-ext/planner/style.css` and the default plugin when composing a chat UI.
