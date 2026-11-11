# Breakdown

Install `rb2-breakdown` and turn it on with `app.configure([breakdown(...)])` to give the chat a
**breakdown canvas**: a larger piece of work (a two-week trip, a move, a launch) broken into smaller
**sections**, docked beside the chat. On narrow screens it is a full-screen overlay.

## Who decides the sections

- **Free**: the model decides them from the conversation, one section per bigger chunk of work,
  each with a brief carrying every constraint already known.
- **A template**: the application decides them. Every breakdown of that template has the same
  sections, in the same order, and they are never removed. `extensible=True` lets the model and the
  person add free sections beyond the template's own.

## Who may start one

Each mode (free, and every template) has an `invocation`, the same way a skill's audience works:

| `invocation` | Started by                                                   |
| ------------ | ------------------------------------------------------------ |
| `"agent"`    | the model, when the conversation calls for it                |
| `"user"`     | the person only, with `/breakdown [template] what to break down` |
| `"both"`     | either                                                       |

`free=None` turns free breakdowns off. While any mode is user-startable, the web plugin offers
`/breakdown` in the composer's menu, with a hint naming the user-startable templates; the extension
reads the command off the message itself, so only a leading `/breakdown` counts.

```python
from pydantic import BaseModel
from rb2.breakdown import Section, Specialist, Template, breakdown


class Flight(BaseModel):
    carrier: str
    route: str
    price_eur: float


class FlightShortlist(BaseModel):
    options: list[Flight]
    chosen: str | None = None


app.configure(
    [
        breakdown(
            free="agent",  # the model may break any big task down by itself
            templates=[
                Template(
                    id="trip",
                    title="Trip",
                    description="Planning a trip: travel, stays and paperwork",
                    invocation="user",  # only on request: /breakdown trip Japan in April
                    sections=(
                        Section(
                            id="flights",
                            title="Flights",
                            brief="Compare at least three itineraries",
                            schema=FlightShortlist,  # structured: validated data
                            widget="trip.flights",  # drawn by renderers.custom['trip.flights']
                            specialist="flights",
                        ),
                        Section(id="stays", title="Stays", brief="Where to sleep each night"),
                        Section(id="paperwork", title="Visas & insurance"),
                    ),
                )
            ],
            specialists=[
                Specialist(
                    id="flights",
                    title="Flight researcher",
                    description="Finding and comparing flights",
                    instructions="Compare at least three itineraries on price, duration and layovers...",
                ),
            ],
        ),
    ]
)
```

## Structured sections and widgets

A template `Section` with a `schema` (a pydantic model) is **structured**. Its content is `data`,
validated against the model on every write, whether it comes from the model's `write_section` or
the person's edit on the canvas. A free section holds markdown `content`. The model sees the schema
inline.

A structured section's `widget` is a name in the AG-UI renderer registry. Your own chat plugin
registers the component the same way it would for a CUSTOM event:

```tsx
const tripPlugin: ChatPlugin = {
    name: 'trip',
    renderers: { custom: { 'trip.flights': FlightShortlistCard } }, // gets { item: { data } }
}
```

Without a registered widget the canvas shows the data as fields, and a list of objects as a table.

## Working a breakdown

- The home conversation fills the sections: as the person talks with the model there, the model
  writes each section with `breakdown__write_section` and keeps the overall **summary** with
  `breakdown__update_breakdown`. Every turn it sees every section's content (in full up to 3,000
  characters each), and which parts of it the person wrote.
- The person **edits** the canvas directly: the title, the goal and the summary; every section's
  title, focus (brief) and content or data. Free sections can also be added and removed, as far as a
  template allows. Each edit carries the breakdown's `revision`. If the model changed the breakdown
  in the meantime, the edit is refused with 409. The canvas then reads the breakdown again and keeps
  what the person typed, so they can save again. Data that does not fit a section's shape is refused
  with 422 and the reason.
- A section that needs more gets a **Deep dive**: a new conversation that is a *child* of the home
  (nested under it in the sidebar). Its first message is `/deep-dive <id>` followed by the brief.
  That turn binds the conversation to the section in its own commit. From then on it is served as the
  section's conversation: the specialist's instructions, the brief, the shape, the content so far
  and the rest of the breakdown are in its context, and it writes back to the same section.
- Every change the model makes emits a `breakdown.changed` event: an open canvas refreshes and the
  transcript shows a card.

Installed but not used, the extension is off: no agent is offered its tools, `/breakdown` is not
offered and the canvas never shows. Its tables and erasure still apply. `channels=` decides which
channels' turns get the tools; by default only the web chat, which is the one with a canvas. A
breakdown belongs to its author: every route answers for the caller's own breakdowns only.

- Erasing a breakdown's home conversation erases the breakdown and offers its deep dives as
  dependents.
- Erasing a deep dive unbinds it and keeps its content on the canvas.
- Removing a section on the canvas unbinds its deep dives.

Import `@ragbits-ext/breakdown/style.css` and the default plugin when composing a chat UI.
