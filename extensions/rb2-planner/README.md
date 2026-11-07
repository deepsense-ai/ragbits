# Planner

Install `rb2-planner` and turn it on with `app.use(planner(...))` to give the chat a **plan
canvas** for larger pieces of work — a two-week trip, a move, a launch — that break into several
distinct parts.

- When the person asks to plan something like that, the model makes a **plan**: a title, a goal and
  one **workstream** per bigger chunk of work (flights, hotels, transport, visas, attractions), each
  with a brief carrying every constraint already known. The plan opens as a canvas docked beside the
  chat (the chat's `dock` slot; a full-screen overlay on narrow screens).
- Each workstream has **Start** on the canvas: it opens a new conversation whose first message is
  `/workstream <id>` plus the brief. That turn binds the conversation to the workstream in its own
  commit; from then on the conversation is served as the workstream's — with the specialist's
  instructions, the brief, the findings so far and the rest of the plan in its context — and the
  canvas sits beside it too.
- A workstream conversation writes what it finds back with `planner__record_findings`; the plan's
  home conversation keeps the overall **summary** with `planner__update_plan`. Every change emits a
  `planner.plan` event: the open canvas refreshes and the transcript shows a card.

An application makes workstream conversations experts with **specialists**:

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
plan's home conversation erases the plan and offers its workstream conversations as dependents;
erasing a workstream conversation unbinds it and keeps its findings on the canvas.

Import `@ragbits-ext/planner/style.css` and the default plugin when composing a chat UI.
