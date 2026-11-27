---
title: onboarding
head_title: onboarding · ragbits v2 extensions
eyebrow: Extension
lede: A guided tour of the chat for someone who has not taken it, and a <i>What's new</i> panel that shows the latest release note to someone coming back after a release.
meta:
  - Package <code>rb2-onboarding</code>
  - Shows up in the chat and the workspace menu
---

## Use case {#use-case}

**A tour on day one, release notes after.** New support staff at Acme get shown around the chat once. Everyone else hears about new features the first time they come back after a release.
{: .uc }

Acme Helpdesk is the support agent every extension page uses as its example. With onboarding on, a person's first visit starts a short **tour**: a card that moves from control to control and says what each is for. After that the tour stays out of the way, and a new **release note** (one Markdown file you add per release) opens by itself the next time they visit.

## Set it up {#set-it-up}

```bash
uv add rb2-onboarding
```

Installing the package changes nothing. Both parts are off until the app declares them: the chat shows nothing and the routes answer 404. Turn on either or both by listing `onboarding(...)` in `app.configure([...])`.

```python title="server.py"
from pathlib import Path

from rb2.onboarding import onboarding

HERE = Path(__file__).resolve().parent

app.configure([onboarding(tour=True, release_notes=HERE / "release_notes")])
```

The tour needs nothing more. For <i>What's new</i>, put one Markdown file per release in that directory, named `YYYY-MM-DD.md` or `YYYY-MM-DD-slug.md`. A `title:` line between two `---` lines at the top is optional.

```markdown title="release_notes/2026-11-01-memory-and-voice.md"
---
title: Memory, voice and a breakdown canvas
---

- **Memory**: say *"remember that …"* and Acme Helpdesk keeps it for your next conversations. Review or delete anything under *Memory*.
- **Voice**: in the Acme desktop app, hold the hotkey to ask out loud and hear the answer.
- **Breakdowns**: type `/breakdown` to split a bigger job into sections on a canvas beside the chat.
```

The date in the file name is the release date, and the newest one that has arrived is the note shown. To publish a note, add a file: the directory is read on every request, so no restart is needed. A file dated in the future waits for its day.

Every file is checked when the app starts. A missing directory, a file name that is not a date, an impossible date or a `---` block that never closes stops the app with a message naming each problem.

## What people see {#what-people-see}

<figure class="shot pair"><a href="assets/tour/onboarding-tour.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/onboarding-tour.webp" width="1600" height="950" loading="lazy" alt="The first step of the tour over the chat: Welcome, 1 of 11, with Skip and Next."></a><a href="assets/tour/onboarding-whats-new.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/onboarding-whats-new.webp" width="1600" height="950" loading="lazy" alt="The What's new panel showing the release note."></a><figcaption>The tour starts by itself for someone who has not finished it. <i>What's new</i> opens by itself for a reader returning after a release.</figcaption></figure>

- **Over the chat:** the tour. A welcome card, one stop for each control on screen (new chat, the conversation list, the message box, then the workspace entries), and a closing card. <i>Skip</i> or Esc ends it.
- **In the workspace menu:** <i>Take a tour</i> replays the tour at any time. <i>What's new</i> opens the latest release note and carries a <i>New</i> badge until it has been read.
- **In a side panel:** <i>What's new</i>, which opens over the chat with the note's title and its Markdown rendered.
- **When the chat is embedded in another page:** nothing opens by itself. Both entries still work.

## Options {#options}

| Option | Default | What it does |
| --- | --- | --- |
| `tour` | `False` | `True` offers the tour: the <i>Take a tour</i> entry, and the automatic start for a person who has not finished it. |
| `release_notes` | `None` | The directory of release notes, as a `str` or `Path`. Setting it turns on <i>What's new</i>. |

With neither set, the extension is installed but serves nothing. It reads no environment variables.

A note's title is its `title:` line. Without one it is the slug with hyphens turned into spaces (`2026-11-01-memory-and-voice.md` reads "Memory and voice"), and without a slug it is "Release of 2026-11-01". A slug is lower-case letters and digits separated by single hyphens.

## How it works {#how-it-works}

- **Storage.** One row per tenant and person in the app's own database: when they first finished the tour. This is the **onboarding milestone**. It is kept on the server so it follows the person across devices, and a second completion never moves it.
- **Starting the tour.** The full-page chat asks the server whether the person has the milestone and starts the tour if not. Finishing the tour, <i>Skip</i> and Esc all set it, so the tour does not come back. A visitor with no user id is not offered it unprompted.
- **Tour stops.** The stops are built when the tour starts, from the controls on screen at that moment. An entry whose extension is off (<i>Settings</i>, <i>Memory</i>, <i>Connections</i>, <i>Skills</i>) drops its stop, which is why the number of steps differs between apps.
- **Which note is new.** The browser remembers the newest note it has seen, per application, in local storage and not on the server. A first visit records the current note as seen and shows nothing. A later visit that finds a newer note opens the panel, but never over a running tour.
- **The turn.** Nothing. The extension has no hooks and gives the model no tools or context.
- **Routes.** `GET /api/onboarding/tour` and `POST /api/onboarding/tour/completed` read and set the caller's milestone and answer 401 without a user id. `GET /api/onboarding/release-notes/latest` needs no sign-in, because the notes belong to the deployment, and answers 204 when no note has been released yet.
- **A note that breaks later.** A file that became unreadable after startup is logged and skipped, and the newest good note is shown.
- **Erasure.** Erasing a conversation removes nothing. Erasing a tenant removes its milestones.
- **When it is off.** A part the app did not declare answers 404 on its routes and adds no entry to the workspace menu.
- **What an operator can switch.** `RAGBITS_DISABLE_EXTENSIONS=onboarding` removes it at deploy. Wrap the entry in `behind_feature_flag(...)` to let an operator switch it from the console's Plugins page.

## Related {#related}

- [settings](ext-settings.html): a per-person form in the workspace menu, and one of the tour's stops.
- [memory](ext-memory.html): what the agent keeps about a person, also a stop on the tour.
- [pets](ext-pets.html): companions people earn by using the chat.
- [Try them in one app](extensions.html#run): run Acme Helpdesk and see the tour on first sign-in.
- [Configure in one place](extensions.html#configure-in-one-place): feature flags and what an operator can switch.
- Source: [`extensions/rb2-onboarding`](https://github.com/deepsense-ai/ragbits/tree/main/extensions/rb2-onboarding), used in [`examples/extension_tour`](https://github.com/deepsense-ai/ragbits/tree/main/examples/extension_tour).

<div class="next" data-ext-next></div>
