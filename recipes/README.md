# Recipes

A recipe adds one ability to a project: read attached PDFs, answer from an FAQ. People pick any number of
them, in the installer or with `ragbits init --recipes a,b`. Each is also a page on the website
(`recipe-<id>.html`) that shows the same files the command writes, and a file for coding agents
(`recipe-<id>.md`) that also spells out every edit. The site publishes the recipes and
`ragbits init` downloads the ones picked, so a recipe can be added or fixed between releases. Each names the
oldest Ragbits version it works with in `requires`.

```text
recipes/
  <id>/
    recipe.toml                  the manifest
    page.md                      the website page; it includes the code by reference
    <module>.py                  the recipe
    <module>_data/...            its data files, if any
```

`<module>` is the id with `_` for `-`. A project with recipes gets a `recipes/` package holding
`__init__.py`, and `<module>.py` and `<module>_data/` of each one picked. A recipe adds only those files.
It never replaces `agent.py`, `server.py`, `config.py` or another recipe's files. A directory here is
a recipe when it holds a `recipe.toml`.

`recipes/__init__.py` belongs to the launcher, not to a recipe: the launcher's own template lines call it, and
two recipes fetched together must not bring two copies. It is
[a template](../launcher/ragbits/assets/templates/recipes/__init__.py.tmpl) beside the others. What it calls in a
module is part of the format.

## recipe.toml

An unknown key, a missing required key or a wrong type is an error for every consumer.

| Key | Type | Required | Meaning |
| --- | --- | --- | --- |
| `id` | string | yes | The folder's name: `[a-z][a-z0-9-]*`, no hyphen at the end. |
| `title` | string | yes | The name in lists and the page's `<h1>`. At most 22 characters, the installer's column. |
| `goal` | string | yes | One sentence: what the reader ends up with. The page's lede and description. |
| `order` | integer | yes | Position in lists, unique. Leave gaps of 10. |
| `requires` | string | yes | The oldest Ragbits version it works with, such as `2.0.0rc3`: a release, not a range. Never below `2.0.0rc3`, the first release whose `ragbits init` takes `--recipes`. Raise it when the recipe uses something newer. |
| `frameworks` | list of strings | yes | The frameworks it works with, from the ones `init` offers. Always includes `pydantic_ai`, whose test model runs it offline. |
| `dependencies` | list of strings | yes, may be `[]` | Extra requirements for `pyproject.toml`, such as `rb2-slack`. |
| `extensions` | list of strings | yes, may be `[]` | Every extension id the recipe needs. Each adds `rb2-<id>`, with `_` written as `-`, and the file `init` has for it, if any. |
| `explain` | list of strings | yes, 2 or 3 | What the installer shows beside the rabbit: what the recipe does and what it needs, such as an API key or a Slack app. At most 48 characters a line. |
| `outfit` | string | yes | The id of the rabbit's outfit. The artwork is in `website/init`. |
| `init` | boolean | no | `false` for a recipe that needs edits `ragbits init` cannot make, such as one in `server.py`. It is then only a page: neither the site's lists nor a launcher offer it. |
| `[welcome]` | table | yes | `title` and `message` (strings, one line, the message at most 160 characters) and `conversation_starters` (1 to 4 strings). |
| `[[env]]` | array of tables | no | One per variable the recipe itself reads. Not the model or its key: those belong to the framework. |
| `env.name` | string | yes | `[A-Z][A-Z0-9_]*`. In lower case it must not be a field `config.py` already has, such as `model`. |
| `env.description` | string | yes | One line, no `"""`, no backslash, and no `"` at the end: it becomes a docstring. |
| `env.required` | boolean | yes | Needed for the recipe to do its job. Never needed to start the server. |
| `env.secret` | boolean | yes | Whether the console must hide the value. |
| `env.offline` | string | no | The value the offline test sets. Without it the variable is unset. Never a real credential. |

`title` and `explain` end up in a shell script: printable ASCII, without `|`, `\`, `` ` ``, `$` or `"`.

## The module

A module may define four names. `recipes/__init__.py` gathers them.

| Name | What it is |
| --- | --- |
| `INSTRUCTIONS` | Text added to the agent's instructions. Start with when it applies ("When the user asks about an attached PDF:"). Never say who the agent is or what it may not do in general: other recipes are there too. |
| `TOOLS` | Plain functions with annotated parameters and a docstring with `Args:`, so all three frameworks take them. |
| `UPLOADS` | `allowed_mime_types`, `max_count`, `max_bytes` and `max_total_bytes`, all four. Never call `app.set_uploads`. |
| `setup(app)` | Everything else: a channel, a configured extension. |

- One module per recipe, readable from top to bottom. It does not import another recipe.
- Read variables as `config.<name>`, never `os.environ`.
- Data files are UTF-8 text, found with `Path(__file__).with_name("<module>_data")`. No dotfiles. Names use only
  ASCII letters, digits, `.`, `-` and `_`, and no two differ only in case.
- There are no placeholders: files are copied unchanged.

## Combining recipes

| What | Rule |
| --- | --- |
| Instructions, tools, `setup` | All of them, in module name order. A recipe must not depend on the order. |
| Uploads | Every accepted type, and the largest of each limit. |
| Two tools with one name | The server does not start. |
| `dependencies` | Identical entries are written once. Two entries for one package that differ are an error. |
| `extensions` | Written once, together with `--extensions`. |
| Configuring an extension | `app.configure` keeps the last call and says nothing, so at most one recipe may configure an id, and never one `init` has a file for. |
| `[[env]]` | The same name must be the same entry, and is written once. |
| Welcome text, one recipe | Its `[welcome]`. |
| Welcome text, several | Title `What can I help with?`, the messages joined with a space in `order`, and up to 4 starters: the first of each recipe in `order`, then the second of each, and so on. |

There is no way to declare two recipes incompatible. Tests hold the shipped set to these rules, so a conflict
is fixed here and the picker never has to explain one.

A recipe adds to an agent. Something that needs its own agent, such as a LangGraph graph, is an
example or a website page, not a recipe.

## What `init` writes

With no recipe picked, a project has no `recipes/` and no line about them. A template line that ends with
`# ragbits:recipes` is written only when at least one is picked, and one that ends with
`# ragbits:no-recipes` only when none is. The marker itself is never written. With at least one recipe,
`config.py` and `.env.example` change too:

- `[welcome]` replaces the values of class `Welcome`. Strings are written as JSON string literals,
  which are also valid Python.
- Each `[[env]]` entry that `config.py` does not already bind becomes a field named after the variable in
  lower case, and a commented line under `# --- recipes ---` in `.env.example`:

```python
    # secret = true: the last field of class Secrets, read as config.secrets.slack_bot_token
    slack_bot_token: Annotated[str | None, rb2.Env("SLACK_BOT_TOKEN"), rb2.Secret()] = None
    """The description."""

    # secret = false: in class Config after house_style, read as config.slack_team_id
    slack_team_id: Annotated[str | None, rb2.Env("SLACK_TEAM_ID")] = None
    """The description."""
```

## page.md

One source, two readers. `recipe-<id>.html` is this page as written, for people. `recipe-<id>.md` is for a coding agent:
the build puts the files, packages, `config.py` fields and connecting lines first, taken from the manifest and the launcher's
templates, and then the sections below. So write the page for a person, and keep exact
names in it: the agent reads "How it works", "Connect it" and "Test it" word for word.

Titles are commands: "Track answer cost", not "Cost tracking".

No front matter: the title, lede and description come from the manifest. Then these `##`
sections, in this order, with these ids. Only "Connect it" may be left out:

1. `## Goal {#goal}`: what the reader gets, and what this is not.
2. `## Questions this answers {#questions}`: the questions the recipe came from, each as a `###` heading in the words
   people search with, a short answer that is useful by itself, and a link to a public thread about it, under its own
   title. Do not say how often it is asked without a number and a source.
3. `## Run it {#run-it}`: the `ragbits init` command with `--recipes <id>`, each required variable by
   name, `ragbits up`, what to try, and how to run it without a key.
4. `## Connect it {#connect-it}`: the edits outside `recipes/`, if the recipe needs any. An edit to `server.py` is a `diff`
   fence that fits the template, under a `###` heading per framework when they differ. A test applies those.
5. `## How it works {#how-it-works}`: the included files, a table of what connects to what, and what happens in a turn.
6. `## Test it {#test-it}`: numbered steps with the exact input and the expected result, and one that must fail.
7. `## Change it {#change-it}`: the likely edits and where each is made.
8. `## Limits {#limits}`: cost, scale, safety, and what was left out.

Include a file with an empty fence. The path is relative to this recipe's folder, the language is
required, and the page shows it as `recipes/<path>`:

````markdown
```python file="help_centre.py"
```
````

The whole file is shown. There are no partial includes: they need markers that would end up in the
user's project. If a file is too long to show, shorten it. A fence with a body is for commands,
output, and code that is not in the project. Never paste a recipe's file.

Link to a website page as `../../website/pages/agents.md#anchor` and to a recipe as
`../<id>/page.md`. These work on GitHub and pass `mise run docs:check`. The build rewrites them.

## Offline rule

Every recipe, alone and with all the others, starts and completes a turn with no API key and no network,
with `PYDANTIC_AI_MODEL=test`:

- Importing the module and running `setup` contact nothing. Clients are made on first use.
- A missing variable never stops the server. Leave the part that needs it out, or have its tool
  answer with a sentence that names the variable.
- A tool returns something readable for an unknown id or a bad value. It does not raise. The tests call
  every tool with made-up arguments (`"a"`, `0`).

What answers in a new project is not Pydantic AI's own test model but the starter's `demo.py`, which
says that its replies are a demo. It knows no recipe by name, and a recipe supplies nothing for it:

| The message | The demo's reply |
| --- | --- |
| Has a file attached | The file's type and size, and that no model read it. |
| Has an order number such as `A-1042` | The result of a sample order tool. |
| Says "attached", with no file | That no file is attached. |
| Anything else | What the first recipe tool that has exactly one required parameter returned for the message, in module name order. Without such a tool: how to see a tool call and how to connect a model. |

So a lookup tool that takes one text shows its real result offline.

## What the site publishes

Under `<site>/recipes/v1/`. `v1` is the version of this format. A change that a launcher already in use would
refuse, such as a new manifest key, is published under `v2`, and `v1` stays for the older launchers. Only
`index.json` may gain keys: a launcher ignores the ones it does not know there.

`index.json`:

```json
{"format": 1, "recipes": [{"id": "help-centre", "title": "...", "goal": "...", "order": 20,
  "frameworks": ["pydantic_ai"], "explain": ["..."], "outfit": "support", "requires": "2.0.0rc3",
  "file": "help-centre-0123456789abcdef.json", "sha256": "0123456789abcdef...", "size": 4321}]}
```

`file` is `<id>-<first 16 hex digits of sha256>.json`, next to the index. It never changes once published: a
fixed recipe is a new file and a new index. `sha256` and `size` are those of its bytes. Neither the index nor
a recipe may be larger than 1 MiB (1,048,576 bytes).

`recipes.txt` beside it is the same list as plain lines, for the shell installer.

A recipe file:

```json
{"format": 1, "id": "help-centre", "manifest": {"id": "help-centre", "...": "all of recipe.toml"},
  "files": {"recipes/help_centre.py": "...", "recipes/help_centre_data/faq.md": "..."}}
```

`files` holds the module and its data by their path in the project, as UTF-8 text. It does not hold
`recipe.toml`, `page.md` or `recipes/__init__.py`.

**What the checksum does not do.** It finds a damaged download, and a file that does not belong to this index.
It does not protect against a compromised site, which would publish a matching checksum. A recipe is
code that runs on the user's machine, trusted exactly as far as the site and its HTTPS connection are.

## What each consumer does

**Launcher** (`ragbits init --recipes a,b`)

- Reads `<site>/recipes/v1`, where `<site>` is the one its packages come from, or `https://ragbits.dev`.
  `RAGBITS_RECIPES_URL` replaces the whole address. Without that, a source checkout (`RAGBITS_REPO`, or one
  around the binary or the working directory) is read from its `recipes/` instead, and `requires` is not compared:
  the packages come from the same checkout.
- Downloads over HTTPS only, or HTTP from this machine. Follows no redirect, not even within the site. Stops at the
  size limit and after 20 seconds.
- Checks size and checksum, then the manifest and every path against this file, and only then writes the
  first project file. A refused recipe leaves nothing behind.
- Takes the list with `--name` and `--framework`, and drops repeats. At the end it prints where the recipes came
  from and the required variables.
- Checks every file for a collision before writing the first, as `init` does now.
- Rejects an unknown id (listing each id and goal), a recipe that does not support the framework (naming
  the ones that do), one that needs a newer version (naming both and the command to update), and anything this file
  calls an error. The wizard does not offer a recipe that needs a newer version.
- Contacts nothing for recipes without `--recipes`. When the list cannot be read, the wizard says so in one line and
  goes on without the question, and `--recipes` fails.
- Holds this directory to these rules in its unit tests, so a bad recipe fails CI and not a user.

**Installer** (`website/init`)

- Asks before the CLI is installed, so it cannot ask the CLI. It shows `title`, `explain` and `outfit` from what the
  site publishes. The launcher downloads and checks the recipe itself.
- Lists recipes in `order`, dims those without the chosen framework, and passes the ids to `--recipes`.
- Falls back to the plain rabbit for an outfit it does not know. A test fails on one.

**Website** (`bin/build_website.py`)

- `bin/recipe_files.py` writes `recipes/v1/` as above, from this directory. ragbits.dev gets it from the deployment
  workflow, which never removes a published recipe file (`deploy/site/README.md`).
- `bin/recipe_pages.py` writes `recipe-<id>.html` from the `doc` layout, with `Recipe` as the eyebrow, `recipe-<id>.md`
  for coding agents, and `recipes.md`, their list. Lists recipes in
  `order` in the sidebar, adds Previous / Next, and rebuilds when a file here changes.
- Escapes included files as code. Does not run Markdown on them.
- Rejects front matter, missing or reordered sections, a `file=` fence with a body or no language, a
  path outside the recipe or to `recipe.toml` or `page.md`, a missing file, and a link to a page or
  recipe that does not exist.

**Tests** (offline, in CI)

- For every framework: no recipe, each recipe that supports it, each pair, and all of them. Render, boot in a
  fresh interpreter as `tests/test_scaffold_projects.py` does, and check the agent has every
  recipe's tools and instructions. With no recipe, the project has no trace of them.
- Remove `*_API_KEY`, `RAGBITS_*` and every variable the manifests name, set the offline values, disable
  every installed extension not in `extensions`, and refuse outgoing connections.
- With `pydantic_ai`, send the first starter. Expect `RUN_FINISHED`, no `RUN_ERROR` and a reply labelled
  as a demo.
- Check the combination rules over the whole set, that imports are covered by the dependencies, that
  every file is on the page, and that the page names each required variable.
- What a text turn does not reach (an attachment, a webhook) gets a test of its own in the test file.
- Never import from this directory: it leaves `__pycache__` behind.

**Coding-agent skill** (`skills/`)

- Lists each id with its goal. For a new project, starts from `--recipes`. In a project that has them, edits
  `recipes/<module>.py` and does not replace it. A test holds the list to the manifests.
- Does not copy recipe code.
