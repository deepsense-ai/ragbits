---
title: annotations
head_title: annotations · ragbits v2 extensions
eyebrow: Extension
lede: Labels for every conversation: each turn is classified into a closed set you declare, and only the label is stored, never the text.
meta:
  - Package <code>rb2-annotations</code>
  - Shows up in the chat, when you ask for the card, and in the console
---

## Use case {#use-case}

**Label every turn, never quote it.** Acme's support lead wants to know which topics come in, and how many conversations touch something sensitive, without keeping or reading what customers wrote.
{: .uc }

Acme Helpdesk is the support agent every extension page uses as its example. With annotations on, each turn is sorted into one of eight topics and marked sensitive or not. The stored value is always one of the labels Acme declared, so the lead can still count refund questions after the conversations themselves have expired.

## Set it up {#set-it-up}

```bash
uv add rb2-annotations
```

The extension is on as soon as it is installed, and does nothing until a dimension exists: with none, no classifier runs and no label is written. A **dimension** is one closed set of labels plus a **classifier**, the function that picks from that set.

Write the classifiers first. Each receives the turn's text as a `TurnText` and returns one label, a list of labels, or `None` to make no call. Acme uses keyword rules so the example runs offline. A small model that returns the same labels has the same signature.

```python title="server.py"
from rb2.annotations import TurnText

TOPICS = ("billing", "account_access", "product_info", "shipping", "refunds", "integrations", "complaint", "other")


async def classify_topic(turn: TurnText) -> str:
    text = (turn.user_text or "").casefold()
    for label, words in {
        "refunds": ("refund", "return"),
        "shipping": ("order", "deliver", "parcel"),
        "billing": ("invoice", "report", "bill", "seat"),
        "account_access": ("password", "sso", "sign in", "remember"),
        "product_info": ("pro", "plan", "migrat"),
    }.items():
        if any(w in text for w in words):
            return label
    return "other"


async def classify_sensitive(turn: TurnText) -> str:
    text = (turn.user_text or "").casefold()
    return "sensitive" if any(w in text for w in ("password", "card number", "iban", "pesel")) else "other"
```

Then declare the dimensions in the app's one `app.configure([...])` call. The keyword is the dimension's name.

```python title="server.py"
from rb2.annotations import Annotator, single_label
from rb2.annotations.serve import annotations

app.configure(
    [
        annotations(
            topic=Annotator(labels=TOPICS, classify=classify_topic, render=single_label, version="v1"),
            sensitive=Annotator(
                labels=("other", "sensitive"), classify=classify_sensitive, render=single_label, version="v1"
            ),
        )
    ]
)
```

To show a turn's labels under the reply, register the built-in card as an epilogue: a follow-up the server appends to the response once the turn is saved. `classify_inline=True` makes classification finish before the card is built.

```python title="server.py"
from rb2 import annotations_card

app.set_epilogue(annotations_card, classify_inline=True)
```

The card is sent on the live response only. It is not part of the event log, so it does not come back when the conversation is reloaded. The labels themselves are stored with the conversation.

To let a label shape the answer, declare the dimension with `phase="before"`. It is then classified before the agent runs, and the agent function can read the result:

```python title="server.py"
from rb2.annotations.serve import before_labels

labels = before_labels()  # {"sensitive": ["sensitive"]} or {"sensitive": ["other"]}; {} when nothing was classified
```

## What people see {#what-people-see}

<figure class="shot"><a href="assets/tour/connections-tool-call.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/connections-tool-call.webp" width="1600" height="950" loading="lazy" alt="Under the order answer, an Annotations card shows topic: shipping and sensitive: other."></a><figcaption>The annotations card under a reply. You would usually leave it off for end users. Analytics and evaluations read the labels either way.</figcaption></figure>

- **In the chat:** nothing, unless the app registers `annotations_card`. Then a card under the reply lists each dimension and its label for that turn.
- **In the console:** the <i>Annotation dimensions</i> page lists the dimensions declared in code, read-only. An operator with the manage permission can add **configured dimensions** there: a label set and a prompt that a model classifies with. A draft can be tried on a sample message before it is saved, and each saved one shows whether it is running.
- **On other console pages:** Analytics counts conversations and spend per label, and Evaluations selects conversations by label.

## Options {#options}

| Option | Default | What it does |
| --- | --- | --- |
| `<name>=Annotator(...)` | none | One dimension per keyword argument. A value that is not an `Annotator` raises a `TypeError` when the app is built. |
| `classify_inline` | `None` | Where classification after the reply runs when an epilogue is registered. `True` runs it on the response stream so the card gets its labels. `False` keeps it in the background. `None` follows `set_epilogue(classify_inline=...)`. |

A dimension is configured by the fields of `Annotator`:

| Field | Default | What it does |
| --- | --- | --- |
| `labels` | required | The closed set. Anything else the classifier returns is dropped and logged. |
| `classify` | required | <code>TurnText -&gt; label &#124; [labels] &#124; None</code>. A plain function runs in a worker thread. An `async def` is awaited, and cancelled if the client disconnects. |
| `render` | `ranked_labels` | The shape stored for the turn. `ranked_labels` keeps the first label as `main` and the rest as `additional`. `single_label` keeps only `main`. |
| `version` | `"1"` | The revision of the label set, stamped on what is stored. Change it when a label's meaning changes, including a rewritten classifier prompt. |
| `phase` | `"after"` | `"after"` classifies once the turn is saved and can read the reply. `"before"` classifies the user's message before the agent answers. |
| `mode` | `"inline"` | `"deferred"` is reserved for a batch engine that does not exist yet. A deferred dimension is skipped with a warning. |

Configured dimensions need the model client: install `rb2-annotations[llm]`. A dimension that names no model uses `PYDANTIC_AI_MODEL`. `RAGBITS_ANNOTATIONS_CLASSIFY_TIMEOUT_S` (20) limits one of their classifications, and `RAGBITS_ANNOTATIONS_REFRESH_S` (30) is how often a running server re-reads them from the launcher.

## How it works {#how-it-works}

- **Storage.** Labels live on the conversation's own row, keyed by tenant and conversation, one record per dimension. The record holds the latest turn's labels, `seen` (every label the conversation has ever received), the version and the turn that wrote it. Each turn replaces the current labels and `seen` only grows, so a conversation that was sensitive once stays findable.
- **Before the turn.** Dimensions with `phase="before"` classify the user's message. Their labels ride as a short context block ahead of that message, which reaches the model once the agent hands it the turn's context blocks: `RagbitsTools(context=True)` on a Pydantic AI agent, or `build_context()` spliced into the prompt by the agent function. They are written in the same commit as the turn, so they are kept even when the reply fails.
- **After the turn commits.** The other dimensions classify with the reply and every user message of the conversation to hand. By default this runs as a background task, so the response does not wait for it.
- **Best effort.** A classifier that raises, or returns nothing from its set, is logged and skipped. An annotation never fails a turn.
- **Retention and erasure.** A retention purge deletes a conversation's content and keeps its row, so the labels survive. Erasing a conversation or a tenant removes them.
- **Configured dimensions.** The launcher holds them. Each server pulls them at start and on the refresh interval, and a turn in progress keeps the set it started with. A dimension declared in code wins a name clash.
- **Routes.** `POST /api/annotations/preview` and `GET /api/annotations/status` answer only calls the launcher signed. The console page is guarded by `admin:annotations:read` and `admin:annotations:manage`.
- **Off.** With no dimension, every hook returns at once. `RAGBITS_DISABLE_EXTENSIONS=annotations` removes the extension at deploy, and `behind_feature_flag(annotations(...))` gives an operator a switch on the console's Plugins page.

## Related {#related}

- [Annotation dimensions](annotation-dimensions.html): the operator's guide to defining dimensions in the console.
- [App hooks](app-hooks.html): the epilogue the labels card is registered with.
- [analytics](ext-analytics.html): counts conversations and spend per label.
- [evaluations](ext-evaluations.html): selects recorded conversations by label and scores them.
- [simulations](ext-simulations.html): rehearses scenarios against a test target before customers see a change.
- [Evaluation](evaluation.html): how annotations, evaluations and simulations fit together.
- [Configure in one place](extensions.html#configure-in-one-place): feature flags and what an operator can switch.
- Source: [`extensions/rb2-annotations`](https://github.com/deepsense-ai/ragbits/tree/main/extensions/rb2-annotations), used in [`examples/extension_tour`](https://github.com/deepsense-ai/ragbits/tree/main/examples/extension_tour).

<div class="next" data-ext-next></div>
