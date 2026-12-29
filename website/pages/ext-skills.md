---
title: skills
head_title: skills · ragbits v2 extensions
eyebrow: Extension
lede: Procedures written as files: the model sees one line per skill and opens the full instructions only when a request calls for them.
meta:
  - Package <code>rb2-skills</code>
  - Shows up in the chat and the workspace menu
---

## Use case {#use-case}

**The refund procedure as a file.** Refunds follow a written procedure: check the order, 30 days, refund to the card, say what happens next. Support leads edit it as a document, not as a prompt.
{: .uc }

Acme Helpdesk is the support agent every extension page uses as its example. With skills on, the procedure is a `SKILL.md` file next to the app. The model reads it when a customer asks for a refund and follows it, and a support agent can run it directly by typing `/refund_policy A-10432`.

## Set it up {#set-it-up}

```bash
uv add rb2-skills
```

Skills is on as soon as it is installed, but with nothing shipped: people can write and import personal skills (their own, private to them), and the app's own skills are read from the directory `RAGBITS_SKILLS_DIR` names, if it is set. To ship skills with the app, list the extension with a directory.

A skill is stored as a skill bundle: a directory holding one `SKILL.md` in the Claude Code skill format, plus any files beside it. The directory name is the skill's name. The example uses the [Acme Orders tool](ext-connections.html#set-it-up). The file starts with frontmatter (a YAML block of fields such as `description`), then the procedure in markdown:

```markdown title="skills/refund_policy/SKILL.md"
---
description: How to handle a refund request — the checks, the wording, and when to escalate.
argument-hint: "[order id]"
---

## When a customer asks for a refund

1. Look the order up first (`acme-orders__lookup_order`). Never promise a refund for an order you have not seen.
2. Within 30 days of delivery and unused: refund to the original payment method, 3–5 business days.
3. Past 30 days, or used: offer store credit, and say a person will review an exception.
4. Close by naming exactly what happens next and when.
```

Point the extension at the directory that holds the bundles. Each subdirectory becomes one shipped skill: loaded and checked when the server starts, the same for everyone.

```python title="server.py"
from pathlib import Path

import rb2
from rb2.skills import skills
from rb2.web import WebChannel

app = rb2.create_app()
app.add_channel(WebChannel())

HERE = Path(__file__).resolve().parent

app.use(skills(HERE / "skills"))
```

The model opens a skill through a tool, and it learns which skills exist from the skill menu, a context block. A `/skill` the person picks arrives as a context block too. So the agent must get both the turn's tools and its context blocks. The Claude and Pi adapters attach both themselves. Acme Helpdesk is a Pydantic AI agent, and `RagbitsTools(context=True)` gives it both. Use your own `MODEL` and `INSTRUCTIONS` here.

```python title="server.py"
from pydantic_ai import Agent
from rb2.adapters.pydantic import RagbitsTools

agent = Agent(MODEL, instructions=INSTRUCTIONS, capabilities=[RagbitsTools(context=True)])
app.add_agent(agent, name="helpdesk")
```

Another SDK's agent function passes its adapter package's `build_tools()` and splices `build_context()` into its prompt itself. Without the context blocks the read tool is offered and the menu is not, so the model has no list of skills to choose from. See [Tools that work on every SDK](agents.html#tools-that-work-on-every-sdk).

## What people see {#what-people-see}

<figure class="shot pair"><a href="assets/tour/skills-refund.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/skills-refund.webp" width="1600" height="950" loading="lazy" alt="A refund request: the agent calls skills__read_skill, then answers with the refund timeline."></a><a href="assets/tour/skills-panel.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/skills-panel.webp" width="1600" height="950" loading="lazy" alt="The Skills panel on its Core tab: the shipped /refund_policy skill, beside the Marketplace, Personal and Submissions tabs."></a><figcaption>The model reads <code>refund_policy</code> before answering. Workspace → <i>Skills</i> opens the panel with its four tabs.</figcaption></figure>

- **In the turn:** a `skills__read_skill` tool call before the answer, so the transcript says which skill drove it.
- **At the composer:** the slash pick, a strip above the composer listing the skills a person may invoke. Typing `/` offers the same list. Sending `/refund_policy A-10432` runs the skill with the order id as its argument.
- **In the workspace menu:** the Skills panel, in four tabs. **Marketplace** lists the company skills a person can switch on, **Core** the ones everyone has (the company's core skills and those shipped with the app), **Personal** their own, and **Submissions** what they sent for review.
- **On a skill's page:** **Open** on a row shows the skill's files, its owner and version, and which parts of its bundle are not run. On a personal skill a person can edit every text file, rename, export, submit or delete it. **Fork** copies a company or shipped skill into a new personal skill under another name.
- **In the console:** the Tools page lists the two skill tools, so an operator can try them against the shipped skills that are not restricted.

## Company skills {#company}

Open **Workspace → Skills** to browse the tenant’s shared procedures. Every identified user in the tenant gets the **core** skills, listed under **Core**. The **contrib** skills are under **Marketplace**: open one and switch it on to use it, or off to take it off your own menu. If both repositories contain the same name, core replaces the contrib copy and clears its per-user selections.

A bare name such as `/refund_policy` selects your personal copy first, then an available company skill, then the shipped skill. Use `/company/refund_policy` to try the shared version while editing a draft, or `/shipped/refund_policy` to run the original. The read tools accept the same qualified names without the leading slash.

### Connect the repositories {#company-sync}

The app supplies the repository reader and schedules the sync. To accept contributions, it also supplies a `SkillPublisher`. The extension ships neither a GitHub client nor a poller. Acme Helpdesk uses `skills(HERE / "skills")` without a publisher or repository sync.

Replace the earlier `app.configure` call with the following for a single tenant. Here `read_main(tier)` is your async reader for each repository’s main branch. Return the commit SHA and a complete list of `MirroredSkill(name, files, path, url=None, updated_at=None)` objects. Each path names a bundle directory and each files mapping contains relative names and bytes, including `SKILL.md`. `url` is the web page of that directory, which the skill's page links to. `updated_at` is the date of the last commit that touched it, shown as **Updated**.

```python title="server.py"
import asyncio
import logging

from rb2.skills import SkillPublisher


def install_company_skills(tenant_id: str, read_main, publisher: SkillPublisher):
    procedures = skills(HERE / "skills", publisher=publisher)
    app.use(procedures)

    async def sync_company(task):
        db = task.runtime.db
        company = procedures.company_for(db)
        submissions = procedures.submissions_for(db)
        while True:
            try:
                for tier in ("core", "contrib"):
                    commit, bundles = await read_main(tier)
                    await company.sync(tenant_id, tier, commit, bundles)
                await submissions.refresh(tenant_id)
                task.ready()
            except Exception:
                logging.exception("Company skill sync failed")
            await asyncio.sleep(60)

    app.background("company_skills", sync_company)
```

Call `install_company_skills(tenant_id, read_main, publisher)` before starting the server. **Raise on an incomplete repository read.** Sync retires names missing from the snapshot, including their per-user selections. A malformed bundle present by name is skipped and its previous revision stays available. To mirror without publishing, omit `publisher` and both lines involving `submissions`.

### Publish and review {#publishing}

Implement two async methods on the app’s publisher. Both return `PullRequest(number, url, state)` from `rb2.skills`.

- `propose(name, files, *, author, kind, notes, author_email=None)` opens the contrib pull request. Record the stable user ID in `author`. The optional email and notes are for reviewers. Raise `NameTaken` on a repository or review conflict.
- `status(number)` reads the current review state from GitHub. Sync the repositories **before** calling `refresh(tenant_id)` so it can reconcile merges with the mirror.

Choose **Submit** on a personal skill's page, or **New** under **Submissions**, for a first submission (`publish`). The recorded author of a company skill can **Pull** it into a personal copy, change that and submit it as a new version (`version`). The panel checks first and says why a submission would be refused: an unchanged version, a bundle flagged for code execution, a name that is taken, contains `_`, `--`, `claude` or `anthropic`, or a description over 1,024 characters.

A copy shows whether it matches the marketplace version, and **Pull** replaces it with that version. The author can submit again while their own pull request is open: that updates it, which is how they answer a review or fix failed checks. A skill cannot be renamed or deleted while it is in review.

| Pull request state | What happens |
| --- | --- |
| `open` or `changes_requested` | The panel links to the review. The name is reserved across the tenant while review continues. |
| `checks_failed` | The repository's checks refused the skill. The name stays reserved, and the author fixes the skill and submits again. |
| `closed` | The draft stays under **Personal**, and **Submissions** shows it as **Not accepted**. The author can resubmit. Refresh still checks for a reopened review. |
| `merged` | The name stays reserved until the mirror catches up. For a first publication, refresh records the author and adds the contrib skill for them. It removes only the submitted personal revision, preserving later edits. If the mirror names another author, the draft stays untouched. |

## Options {#options}

| Option | Default | What it does |
| --- | --- | --- |
| `directory` | `None` | The directory of shipped skills, one bundle per subdirectory. Omitted, `RAGBITS_SKILLS_DIR` decides. With neither, nothing is shipped and personal skills still work. |
| `files` | `None` | Where personal and mirrored bundles are kept: a `FileStorage`, or a function that takes the database and returns one. By default the app's database. |
| `commands` | `()` | Slash commands your server handles itself, such as `compact`. No skill may take one of these names, and typing one never invokes a skill. |
| `publisher` | `None` | App implementation of `SkillPublisher`. Without it the panel shows submitting as unavailable and the publish endpoint returns 404. Pulling and forking still work. |
| `picker` | `"above"` | Where the chat shows the slash pick: `"above"` the composer, `"composer"` for inside its bar, or `"off"`, which leaves the `/` menu as the only way in. |
| `ui` | `SkillsUi()` | The panel's words and lists for this deployment, below. |

`SkillsUi` names the app (`app_name`), the owners (`core_owner`, `shipped_owner`), the `organization` skills are shared with, and what a review is called (`review_noun`). `source_label` labels the link to a skill's source, and `tags` lists the tags a skill may carry. Each `SkillClient` in `clients` adds a row to **Try it out** on a skill's page, for another place the skill works: a `link`, a `command` to copy, an `export` as a zip, or `soon`. Everything here is sent in the public config, so put no secrets in it.

```python title="server.py"
from rb2.skills import SkillClient, SkillsUi

app.use(
    skills(
        HERE / "skills",
        ui=SkillsUi(
            app_name="Acme Helpdesk",
            organization="Acme",
            review_noun="pull request",
            source_label="GitHub",
            tags=("Support", "Billing"),
            clients=(
                SkillClient(
                    "Claude Code",
                    "Install it as a plugin.",
                    action="command",
                    command="/plugin install {name}@{marketplace}",
                    marketplaces={"core": "acme-core", "contrib": "acme-skills"},
                    namespaces=("company",),
                ),
            ),
        ),
    )
)
```

Three environment variables cover a server that was not configured in code. An argument passed to `skills()` wins over its variable.

| Variable | What it sets |
| --- | --- |
| `RAGBITS_SKILLS_DIR` | The directory of shipped skills. |
| `RAGBITS_SKILLS_FILES_DIR` | A directory for personal and mirrored bundles in place of the database. |
| `RAGBITS_SKILLS_PICKER` | `above`, `composer` or `off`. |

## How it works {#how-it-works}

- **Storage.** Shipped skills stay on disk and are read once at start. A malformed one stops the start, with every problem listed. A personal skill is stored per tenant, person and name. Each save makes a new revision, and a person can keep up to 200 skills.
- **Before the turn.** Shipped, personal and available company skills are snapshotted once, so the whole turn reads the same revision of each. The model gets the skill menu in the system prompt: one line per skill, its name and description. The instructions are not in it, so the prompt grows by a line per skill.
- **Tools for the model.** `skills__read_skill(name, arguments)` returns one skill's instructions. `skills__read_skill_file(name, path)` returns a text file from its bundle, up to 64 KB.
- **Slash pick.** A message of the form `/name args` is expanded by the server: the skill's instructions ride ahead of the message for that turn. Arguments fill `$ARGUMENTS` or `$0`, `$1` in the body. When the body has no placeholder, they are appended as `ARGUMENTS: …`.
- **Who may invoke.** Frontmatter decides: `user-invocable: false` hides a skill from the slash pick, `disable-model-invocation: true` keeps it out of the menu. `metadata: {restricted: true}` offers a shipped skill only to people who hold the scope `skills:<name>`. `skills(...).scopes()` returns those scopes for the permissions extension to grant.
- **How the panel lists it.** `metadata: {works_in: app_only}` marks a skill that needs this app's tools, `outside_app` one made for other tools, and `everywhere` one for both. `metadata: {tags: "Support, Billing"}` gives it up to three tags to filter by, from `SkillsUi.tags` when the app sets them.
- **Tools only.** A bundle's shell commands, hooks and scripts are kept and listed, never run. The model is told which parts are unavailable before it reads the instructions.
- **Routes.** The panel uses `/api/skills` (list), `/api/skills/skill` (read one), `/api/skills/file` (one text file), `/api/skills/import`, `/api/skills/personal` (save, delete), `/api/skills/personal/rename` and `/api/skills/export`. A save with `create` refuses a name the person already uses, and one with `base_revision` refuses to overwrite a newer revision, both with 409. Company skills use `GET /api/skills/company`, `PUT` or `DELETE` on `/api/skills/company/added?name=…`, `POST /api/skills/company/edit` (the author's copy; `replace` pulls over an existing one) and `POST /api/skills/company/fork`. Publishing uses `GET /api/skills/personal/publish/check` and `POST /api/skills/personal/publish`.
- **Erasure.** Deleting a conversation leaves skills intact. Tenant erasure removes personal and mirrored records, selections and submissions. The repositories remain external.
- **What an operator can switch.** The three variables above. `RAGBITS_DISABLE_EXTENSIONS=skills` removes the extension at deploy, and `behind_feature_flag(skills(...))` puts it on the console's Plugins page. A turn with no skills at all gets no menu and no tools.

## Related {#related}

- [connections](ext-connections.html): the tools a procedure tells the agent to call, such as the order lookup.
- [permissions](ext-permissions.html): who holds the scope of a restricted skill.
- [memory](ext-memory.html): facts about one person, where a skill is a procedure for everyone.
- [Setting up an agent](agents.html): how extension tools reach each SDK.
- [Configure in one place](extensions.html#configure-in-one-place): feature flags and what an operator can switch.
- Source: [`extensions/rb2-skills`](https://github.com/deepsense-ai/ragbits/tree/main/extensions/rb2-skills), used in [`examples/extension_tour`](https://github.com/deepsense-ai/ragbits/tree/main/examples/extension_tour).

<div class="next" data-ext-next></div>
