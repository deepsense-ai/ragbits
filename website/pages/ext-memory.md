---
title: memory
head_title: memory · ragbits v2 extensions
eyebrow: Extension
lede: Long-term memory per person: facts and preferences kept across conversations, encrypted at rest, and handed to the model at the start of every turn.
meta:
  - Package <code>rb2-memory</code>
  - Shows up in the chat and the workspace menu
---

## Use case {#use-case}

**Remember who the customer is.** Maya manages Acme's Kraków office and wants answers as bullet points. She should not have to say so in every conversation.
{: .uc }

Acme Helpdesk is the support agent every extension page uses as its example. With memory on, Maya says it once ("remember that I manage the Kraków office"), the agent confirms what it kept, and every later conversation starts with that fact already in the model's context.

## Set it up {#set-it-up}

```bash
uv add rb2-memory
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"   # the key; keep it secret
```

Memory does nothing until it has a cipher. Entries are plain text that lives indefinitely, so the extension refuses to store them unencrypted: installed with no cipher it stays off, and it fails at startup if you ask for it without one.

What gets remembered is a policy you choose. The shipped `explicit_request_extractor` is a rule, not a model: it saves a message that is itself a request to remember something.

```python title="server.py"
import os

from rb2.memory import FernetMemoryCipher, MemoryPolicy, explicit_request_extractor, memory

app.configure(
    [
        memory(
            cipher=FernetMemoryCipher(os.environ["MEMORY_KEY"]),
            policy=MemoryPolicy(extractor=explicit_request_extractor),
        )
    ]
)
```

To have preferences picked up in passing, pass your own extractor: an async function that receives the turn and the person's current entries and returns candidates. This is where an LLM call goes.

```python title="server.py"
from rb2.memory import MemoryCandidate, MemoryType


async def infer_preferences(turn, existing) -> list[MemoryCandidate]:
    found = await my_model.extract(turn.user_text, known=[entry.content for entry in existing])
    return [MemoryCandidate(content=text, type=MemoryType.PREFERENCE) for text in found]


memory(cipher=FernetMemoryCipher(os.environ["MEMORY_KEY"]), policy=MemoryPolicy(extractor=infer_preferences))
```

Entries reach the model as a context block ahead of the person's message, so the agent must hand its model the turn's context blocks. The Claude and Pi adapters add them to the prompt themselves. Acme Helpdesk is a Pydantic AI agent and attaches `RagbitsTools(context=True)`:

```python title="server.py"
from rb2.adapters.pydantic import RagbitsTools

agent = Agent(MODEL, instructions=INSTRUCTIONS, capabilities=[RagbitsTools(context=True)])
```

An OpenAI Agents or Ragbits agent function, or a Pydantic AI one without that option, splices `build_context()` from its adapter package into its prompt. Without either, entries are still saved and shown in the Memory panel, but the model never sees them. See [Tools that work on every SDK](agents.html#tools-that-work-on-every-sdk).

## What people see {#what-people-see}

<figure class="shot pair"><a href="assets/tour/memory-saved.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/memory-saved.webp" width="1600" height="950" loading="lazy" alt="The user asks the agent to remember that they manage the Kraków office; a card says Saved to your memory, with a Delete button."></a><a href="assets/tour/memory-panel.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/memory-panel.webp" width="1600" height="950" loading="lazy" alt="The Memory panel: a switch to use memory in conversations and one saved fact."></a><figcaption>In the chat, a save is announced under the reply with a button to undo it. Workspace → <i>Memory</i> lists every entry.</figcaption></figure>

- **In the turn:** a card under the reply names what was saved, with <i>Delete</i>.
- **In the workspace:** the Memory panel, where a person reads, writes, edits and deletes their entries, clears all of them, and switches memory off for themselves or for one conversation.
- **In Slack:** there is no panel to undo a save in, so the agent asks before keeping anything.

## Options {#options}

| Option | Default | What it does |
| --- | --- | --- |
| `cipher` | required | `FernetMemoryCipher(key)` encrypts every entry. `NoMemoryCipher()` is for a database that already encrypts every record. |
| `policy` | `MemoryPolicy()` | How a turn becomes entries. With no `extractor` nothing is saved from turns and the panel is the only writer. |
| `consent_default` | `ConsentMode.AUTO` | The mode a person starts in: `AUTO` saves at once, `ASK` holds each candidate as a proposal to accept or dismiss. |
| `consent_allowed` | the default only | The modes a person may pick. The panel offers the choice when there is more than one. |

Limits are attributes of `MemoryPolicy`; set them on a subclass:

| Attribute | Default | What it limits |
| --- | --- | --- |
| `max_entries_per_user` | 200 | Stored entries. The least reinforced, then oldest, is evicted first. |
| `max_render_chars` | 12,000 | What one turn injects. Over budget, entries are left out of the turn, never deleted. |
| `max_candidates_per_turn` | 3 | Entries one turn may create or update. |
| `min_confidence` | 0.6 | Candidates the extractor rates lower are dropped. |
| `max_content_chars` | 280 | The length of one entry. |
| `proposal_ttl_days` | 7 | How long a proposal waits for an answer in `ASK` mode. |

Without code, `RAGBITS_MEMORY_KEY=<fernet key>` turns memory on with the default policy. `RAGBITS_MEMORY_ENABLED=1` with no key is a startup error.

## How it works {#how-it-works}

- **Storage.** Entries are kept per tenant and person in the app's own database, encrypted with the cipher. Each has a type: a preference, fact or instruction holds until edited, a decision expires after 180 days and a note after 30.
- **Before the turn.** The person's live entries are selected to fit the budget and handed to the model as a `<user_memory>` block, marked as context rather than instructions. What the person typed into the panel themselves rides separately as `<user_notes>`.
- **After the turn commits.** The extractor's candidates are validated, de-duplicated against what is stored (a restatement reinforces the entry instead of adding a twin) and saved. The turn then emits `memory.saved`, which the chat shows as the card.
- **Erasure.** Deleting a conversation removes its unanswered proposals and its own on/off switch. The entries stay: they belong to the person, not to the conversation. Erasing a tenant removes everything.
- **Off means off.** With no cipher the routes under `/api/memory` answer 404, no hook runs and the panel never mounts.

## Related {#related}

- [settings](ext-settings.html): preferences a person picks from a form, rather than ones the agent learns.
- [search](ext-search.html): find what was said in an earlier conversation.
- [Channels](channels.html): how the Slack channel asks before saving.
- [Configure in one place](extensions.html#configure-in-one-place): feature flags and what an operator can switch.
- Source: [`extensions/rb2-memory`](https://github.com/deepsense-ai/ragbits/tree/main/extensions/rb2-memory), used in [`examples/extension_tour`](https://github.com/deepsense-ai/ragbits/tree/main/examples/extension_tour).

<div class="next" data-ext-next></div>
