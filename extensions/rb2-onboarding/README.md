# rb2-onboarding

First-run guidance for the chat widget, as a serve extension (ADR 0149):

- **Take a tour** — a guided walk over the widget's controls, started unprompted for a person who has
  not finished it; finishing is a per-person milestone the server keeps.
- **What's new** — the newest of the application's release notes, opened unprompted for a reader
  coming back after a release.

Both are off until the application declares them:

```python
from pathlib import Path

from rb2.onboarding import onboarding

app.configure([onboarding(tour=True, release_notes=Path(__file__).parent / "release_notes")])
```

Release notes are one Markdown file per release, `YYYY-MM-DD.md` or `YYYY-MM-DD-slug.md`, optionally
opening with a `title:` frontmatter block. Every file is checked at registration, so a misnamed file
or an impossible date fails the app at startup.
