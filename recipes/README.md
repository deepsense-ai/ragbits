# Recipes

A recipe is one goal, written once and used twice: as a page on the website (`recipe-<id>.html`)
and as a project from `ragbits init --recipe <id>`. The page shows the same files the command
writes. Recipes are embedded in the `ragbits` binary at build time, so they always match its version.

```text
recipes/<id>/
  recipe.toml        the manifest
  page.md            the website page; it includes the code below by reference
  agent.py           overlay: every other file goes into the project
  server.py          overlay, only when uploads, channels or registration differ from the template
  tools.py, extensions/<id>.py, data/faq.md, ...
```

Everything not in the folder comes from the framework's template in `launcher/ragbits/assets/templates`.
A directory here is a recipe when it holds a `recipe.toml`. [chat-with-pdfs](chat-with-pdfs/recipe.toml)
is the one to copy.

## recipe.toml

An unknown key, a missing required key or a wrong type is an error for every consumer.

| Key | Type | Required | Meaning |
| --- | --- | --- | --- |
| `id` | string | yes | The folder's name. A valid project name: `[a-z0-9-]+`, no hyphen at either end. |
| `title` | string | yes | The page's `<h1>` and the name in lists. |
| `goal` | string | yes | One sentence, one line: what the reader ends up with. The page's lede and description. |
| `order` | integer | yes | Position in lists, unique. Leave gaps of 10. |
| `framework` | string | yes | `pydantic_ai`, `openai_agents`, `claude_agent` or `langgraph`. |
| `dependencies` | list of strings | yes, may be `[]` | Extra requirements for `pyproject.toml`. Not `rb2`, the adapter, or what `extensions` adds. |
| `extensions` | list of strings | yes, may be `[]` | Every extension id the recipe turns on or configures, wherever it does so. Each adds `rb2-<id>`, with `_` written as `-`. Channels are not extensions: `rb2-slack` is a dependency. |
| `[model]` | table | yes | Which model runs. |
| `model.env` | string | yes | The variable `config.model` reads. For a framework `init` offers, the one in `MODEL_SETTINGS` (`scaffold.rs`). |
| `model.default` | string | yes | The default written to `config.py`. |
| `model.offline` | string | yes | The value that runs a turn with no key and no network. `test` for Pydantic AI. An SDK with no such model needs a stub in the recipe's code that this value selects. |
| `[welcome]` | table | yes | The chat's landing page, written to `Welcome` in `config.py`. |
| `welcome.title`, `welcome.message` | string | yes | One line each. |
| `welcome.conversation_starters` | list of strings | yes, 1 to 4 | The prompt chips. The first is also the text of the offline test's turn. |
| `[[env]]` | array of tables | no | One per variable the reader may set, other than `model.env`. |
| `env.name` | string | yes | `[A-Z][A-Z0-9_]*`, unique. |
| `env.description` | string | yes | One line, no `"""` and no backslash. |
| `env.required` | boolean | yes | Needed with the recipe's defaults to do its job. Never needed to start the server. |
| `env.secret` | boolean | yes | Whether the console must hide the value. |
| `env.offline` | string | no | The value the offline test sets. Without it the variable is unset. Never a real credential. |

## Overlay files

- Every file except `recipe.toml` and `page.md` is copied to the same path in the project. It
  replaces the template's file of that name, or is added.
- UTF-8 text only. Path parts match `[A-Za-z0-9_][A-Za-z0-9_.-]*`, so no dotfiles.
- Not allowed: `config.py`, `pyproject.toml`, `uv.lock`, `ragbits.toml`, `extensions/__init__.py`,
  `CLAUDE.md`, `AGENTS.md`. `init` writes the first two from the manifest, so a change to the template
  reaches every recipe.
- `langgraph` has no template of its own: its recipes bring both `agent.py` and `server.py`.
- An `extensions/<id>.py` whose name does not start with `_` must be listed in `extensions`. A listed
  id uses the recipe's file, else the template `init` has for it, else its defaults with no file.
- Read settings from `config`, never `os.environ`. Keep `config.house_style` and `config.model` in use.
- Channels and uploads go in `server.py`: no other file can set them.

`{{name}}` is the only placeholder. It stands for the project name and is replaced in `.py` files and
in `[welcome]`. In Python it may appear only in a plain string literal or a comment. Do not rely
on the file parsing to prove that: a bare `{{name}}` is valid Python (a set in a set), and in an
f-string it means the text `{name}`. Any other `{{word}}` in a `.py` file is an error.

## What the manifest writes

`[welcome]` and `model.default` replace the template's values in `config.py`. Strings are written as
JSON string literals, which are also valid Python. Each `[[env]]` entry that `config.py` does not already
bind becomes a field named after the variable in lower case, and a commented line in `.env.example`:

```python
    # secret = true: the last field of class Secrets, read as config.secrets.slack_bot_token
    slack_bot_token: Annotated[str | None, rb2.Env("SLACK_BOT_TOKEN"), rb2.Secret()] = None
    """The description."""

    # secret = false: in class Config after house_style, read as config.slack_team_id
    slack_team_id: Annotated[str | None, rb2.Env("SLACK_TEAM_ID")] = None
    """The description."""
```

```text
# The description.
# SLACK_BOT_TOKEN=
```

## page.md

No front matter: the title, lede and description come from the manifest. Then these `##`
sections, all five, in this order, with these ids:

1. `## Goal {#goal}`: what the reader gets, and what this is not.
2. `## Run it {#run-it}`: `ragbits init --recipe <id>`, each required variable by name, `ragbits up`,
   what to try, and how to run it without a key.
3. `## How it works {#how-it-works}`: the included files and what happens in a turn.
4. `## Change it {#change-it}`: the likely edits and the file each is in.
5. `## Limits {#limits}`: cost, scale, safety, and what was left out.

Include a file with an empty fence. The path is relative to the recipe, and the language is required:

````markdown
```python file="agent.py"
```
````

The whole file is shown, with the path as its label and `{{name}}` as the recipe's id. There are no
partial includes: they need markers that would end up in the user's project. If a file is too long to
show, shorten it or link to it. A fence with a body is for commands, output, and code
that is not in the project. Never paste an overlay file.

Link to a website page as `../../website/pages/agents.md#anchor` and to a recipe as
`../<id>/page.md`. These work on GitHub and pass `mise run docs:check`. The build rewrites them.

## Offline rule

Every recipe starts and completes a turn with no API key and no network, on `model.offline`:

- Importing `server` contacts nothing. Clients for other services are made on first use.
- A missing `[[env]]` value never stops the server. Leave the part that needs it out, or have its tool
  answer with a sentence that names the variable.
- Pydantic AI's `test` model calls every tool with made-up arguments (`"a"`, `0`). A tool returns a
  sentence for an unknown id or a bad value. It does not raise.

## What each consumer does

**Launcher** (`ragbits init --recipe <id>`)

- Embeds this directory the way `skills.rs` embeds `skills/`, and adds it to `build.rs`. Skips
  dotfiles, `__pycache__` and `*.pyc`, which the embedding would otherwise pick up from a checkout.
- Takes `--name` (default: the id), `--dir`, and `--extensions` to add more. The recipe's own
  `extensions/<id>.py` wins over the template's.
- Renders the template, the manifest and the overlay as one set, with the checks `init` already makes
  before writing the first file. Then does the rest of `init` unchanged. Prints the required variables.
- Rejects `--framework` with `--recipe`, an unknown id (listing each id and goal), and anything this
  file calls an error. Does not add `langgraph` to the frameworks the wizard offers.
- Validates every embedded recipe in a unit test, so a bad one fails the build and not a user.

**Website** (`bin/build_website.py`)

- Writes `recipe-<id>.html` for each recipe from the `doc` layout, with `title`, `goal` as lede and
  description, and `Recipe` as the eyebrow. Lists recipes in `order` in the sidebar, adds Previous /
  Next, and rebuilds when a file here changes.
- Escapes included code as code. Does not run Markdown on it.
- Rejects front matter, missing or reordered sections, a `file=` fence with a body or no language, a
  path outside the recipe or to `recipe.toml` or `page.md`, a missing file, a link to a page or recipe
  that does not exist, and a name an existing page has.
- `bin/check_docs_refs.py` must learn that `recipe-<id>.html` exists before a website page links to one.

**Tests** (offline, in CI)

- Render every recipe under a name other than its id, then boot it in a fresh interpreter as
  `tests/test_scaffold_projects.py` does. Never import from this directory: it leaves
  `__pycache__` behind.
- Remove `*_API_KEY`, `RAGBITS_*` and every variable the manifest names, set the offline values, disable every
  installed extension not in `extensions`, and refuse outgoing connections.
- Send the first conversation starter. Expect `RUN_FINISHED` and no `RUN_ERROR`.
- Check the placeholder rule by token, that no placeholder is left, that imports outside the project
  and the standard library are covered by the dependencies, that every overlay `.py` file is on the
  page, and that the page names each required variable.
- What a text turn does not reach (an attachment, a webhook) gets a test of its own in the test file,
  not a manifest key.

**Coding-agent skill** (`skills/`)

- Lists each id with its goal and says to start from `ragbits init --recipe <id>` when one matches,
  then edit the project. A test holds the list to the manifests.
- Does not copy recipe code, and does not apply a recipe to an existing project by overwriting files.
