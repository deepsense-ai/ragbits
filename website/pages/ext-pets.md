---
title: pets
head_title: pets · ragbits v2 extensions
eyebrow: Extension
lede: A small animated companion in the chat: everyone has the rabbit, and further pets are earned by using the assistant or granted by an administrator.
meta:
  - Package <code>rb2-pets</code>
  - Shows up in the chat, the workspace menu and the console
---

## Use case {#use-case}

**A reason to come back.** Acme's support team spends the day in the helpdesk chat. A small reward for using it makes the tool feel like theirs: the rabbit from this site visits new chats, and the whale has to be earned.
{: .uc }

Acme Helpdesk is the support agent every extension page uses as its example. With pets on, each person has a pet collection: the pet they chose, whether it is shown, and which pets they have unlocked. The server decides what is unlocked, so a pet cannot be claimed from the browser. Pets never change an answer.

## Set it up {#set-it-up}

```bash
uv add rb2-pets
```

Pets works as soon as it is installed and needs no configuration. With the defaults, everyone has the rabbit and the whale unlocks after ten successful turns. List it in `app.configure([...])` only to change something.

Acme adds an achievement: a rule that lets a person earn a pet in one turn. Here the first message containing the word "refund" unlocks the whale.

```python title="server.py"
from rb2.pets import Achievement
from rb2.pets import extension as pets

app.configure(
    [
        pets(achievements={"whale": Achievement("Ask about a refund", words=("refund",))}),
    ]
)
```

The first argument is the hint shown on the locked pet. `words` are whole words looked for in the person's message, in any case. `tools` are names of tools: the pet is earned when the turn called one of them. The ten-turn rule still applies next to the achievement.

To add a pet of your own, describe it and say how it unlocks: after a number of successful turns, or after a number of days with at least one.

```python title="server.py"
from rb2.pets import Pet

pets(pets=[Pet("kettle", "Kettle", "Acme's own. Use the helpdesk on five days.", active_days=5)])
```

The server only lists the pet. Its drawings (every animation frame) are added to the chat UI's catalog with `addPets(...)` from `@ragbits-ext/pets`, before the chat renders.

## What people see {#what-people-see}

<figure class="shot pair"><a href="assets/tour/pets-panel.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/pets-panel.webp" width="1600" height="950" loading="lazy" alt="Your pets: a switch to show a pet, the rabbit chosen, and the whale unlocked."></a><a href="assets/tour/pets-console.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/pets-console.webp" width="1600" height="950" loading="lazy" alt="The console's Pets page previewing the rabbit and the whale, with a lookup for one person's collection."></a><figcaption>People pick their pet in the workspace; operators preview every animation and grant or revoke pets from the console.</figcaption></figure>

- **In the chat:** the chosen pet hops into the corner of a new chat, sits for a while and leaves. The first message sends it off. It also reacts to a few events, such as a run that failed. Only the full chat shows pets, not the embedded widget.
- **In the workspace:** <i>Pets</i> opens <i>Your pets</i>: a switch to show a pet at all, the pets to choose from, and on each locked pet the hint for how to earn it.
- **In the console:** the Pets page previews every animation of the built-in pets, looks up one person's collection, and grants or revokes a pet for them.

## Options {#options}

| Option | Default | What it does |
| --- | --- | --- |
| `achievements` | none | Maps a pet id to an `Achievement(hint, words=(...), tools=(...))`. Naming the rabbit or a pet that does not exist fails at startup, and so does a word that is not one whole word. |
| `pets` | `()` | The app's own `Pet(id, name, description, completed_turns=0, active_days=0)` entries, listed after the built-in two. A pet with neither number set unlocks only through an achievement or an administrator. |
| `workspace_entry` | `True` | `False` removes the <i>Pets</i> entry and its dialog, for an app that offers the collection in its own settings. The pets still visit. |

There are no environment variables.

## How it works {#how-it-works}

- **Storage.** One collection per tenant (the organisation a person signs in under) and person: the chosen pet, the on/off switch, the count of successful turns and active days, the pets earned and any administrator override. A second table keeps, per conversation and person, the last turn that was counted.
- **In the commit.** A successful turn is counted in the same transaction that saves the turn, so the count and the turn cannot disagree. Failed and cancelled turns do not count, and neither does a turn that only resumes after a confirmation. A turn delivered twice is counted once. The first successful turn of a UTC day also counts an active day.
- **Unlocks.** A pet is earned when a count reaches its threshold or the turn meets its achievement. An administrator can grant a pet, revoke it, or return it to automatic. A revocation wins over an achievement, and a person whose chosen pet is revoked falls back to the rabbit. The rabbit cannot be revoked.
- **Routes.** `GET` and `PUT /api/pets` read and save the caller's own collection. Choosing a locked pet answers 403, and so does a caller with no person behind it, such as a service account. The console uses `/api/console/pets`, which only the launcher can call, with separate permissions for reading (`pets-read`) and managing (`pets-manage`).
- **Erasure.** Deleting a conversation removes its counting record and keeps the totals and earned pets: they belong to the person. Erasing a tenant removes every collection.
- **Switching it off.** Each person can hide the pet for themselves. `RAGBITS_DISABLE_EXTENSIONS=pets` removes the extension at deploy. Wrapped in `behind_feature_flag(pets())`, an operator can switch it from the console's Plugins page.

## Related {#related}

- [onboarding](ext-onboarding.html): a first-run tour and release notes, the other extension aimed at people coming back.
- [settings](ext-settings.html): preferences a person picks from a form, also kept per person.
- [Configure in one place](extensions.html#configure-in-one-place): feature flags and what an operator can switch.
- [Build an extension](tutorial-build-extension.html): how a feature with its own tables, routes and erasure is put together.
- Source: [`extensions/rb2-pets`](https://github.com/deepsense-ai/ragbits/tree/main/extensions/rb2-pets), used in [`examples/extension_tour`](https://github.com/deepsense-ai/ragbits/tree/main/examples/extension_tour).

<div class="next" data-ext-next></div>
