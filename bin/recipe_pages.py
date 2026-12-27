"""The website's recipe pages, from `recipes/<id>/`. The rules are in `recipes/README.md`.

Each recipe gives two files with the same facts: `recipe-<id>.html` for people, and `recipe-<id>.md` for a
coding agent, with the exact files, commands and edits first. `bin/build_website.py` calls this.
"""

from __future__ import annotations

import difflib
import html
import re
from dataclasses import dataclass
from pathlib import Path

import recipe_files

ROOT = recipe_files.ROOT
TEMPLATES = ROOT / "launcher/ragbits/assets/templates"
FRAMEWORKS = {
    "pydantic_ai": "Pydantic AI",
    "openai_agents": "OpenAI Agents SDK",
    "claude_agent": "Claude Agent SDK",
}
SECTIONS = {
    "goal": "Goal",
    "questions": "Questions this answers",
    "run-it": "Run it",
    "connect-it": "Connect it",
    "how-it-works": "How it works",
    "test-it": "Test it",
    "change-it": "Change it",
    "limits": "Limits",
}
OPTIONAL = {"connect-it"}
HEADING = re.compile(r"^## (?P<title>.+?) \{#(?P<id>[a-z-]+)\}\n", re.M)
INCLUDE = re.compile(r'^```(?P<lang>\S*)[ \t]+file="(?P<file>[^"]*)"[ \t]*\n(?P<body>.*?)^```[ \t]*$', re.M | re.S)
LINK = re.compile(r"\]\((?P<path>\.\./[^)#\s]*)(?P<anchor>#[^)\s]*)?\)")
MARKER = "  # ragbits:recipes"
NO_MARKER = "  # ragbits:no-recipes"


@dataclass(frozen=True)
class Recipe:
    manifest: dict
    files: dict[str, str]
    sections: dict[str, str]

    @property
    def id(self) -> str:
        return self.manifest["id"]

    @property
    def questions(self) -> list[str]:
        return re.findall(r"^### (.+)$", self.sections["questions"], re.M)


def read(recipes: Path) -> list[Recipe]:
    """Every recipe with its page, in list order."""
    found = []
    for manifest, files in recipe_files.load(recipes):
        page = recipes / manifest["id"] / "page.md"
        try:
            found.append(Recipe(manifest, files, split(page.read_text(encoding="utf-8"))))
        except ValueError as error:
            raise ValueError(f"{page}: {error}") from None
    return found


def split(text: str) -> dict[str, str]:
    """A page's sections by id. All of them, in the one order every page has."""
    parts = HEADING.split(text)
    sections = {parts[i + 1]: parts[i + 2].strip() for i in range(1, len(parts), 3)}
    titles = {parts[i + 1]: parts[i] for i in range(1, len(parts), 3)}
    expected = {id: title for id, title in SECTIONS.items() if id in sections or id not in OPTIONAL}
    if parts[0].strip() or list(titles.items()) != list(expected.items()):
        raise ValueError(f"the sections must be {', '.join(expected.values())}, in this order and with their ids")
    if "### " not in sections["questions"]:
        raise ValueError("name at least one question as a ### heading")
    return sections


def link(recipe: Recipe, text: str, known: set[str], suffix: str) -> str:
    """Repository links, which work on GitHub, as links between the site's files."""

    def target(match: re.Match[str]) -> str:
        path, anchor = match["path"], match["anchor"] or ""
        if page := re.fullmatch(r"\.\./\.\./website/pages/([a-z0-9-]+)\.md", path):
            if not (ROOT / "website/pages" / f"{page[1]}.md").is_file():
                raise ValueError(f"{recipe.id}: no page {path}")
            return f"]({page[1]}.html{anchor})"
        if (other := re.fullmatch(r"\.\./([a-z0-9-]+)/page\.md", path)) and other[1] in known:
            return f"](recipe-{other[1]}{suffix}{anchor})"
        raise ValueError(f"{recipe.id}: a link to {path}, which is no page of the site")

    return LINK.sub(target, text)


def block(lang: str, title: str, code: str) -> str:
    fence = "````" if "```" in code else "```"
    return f'{fence}{lang} title="{title}"\n{code.rstrip()}\n{fence}'


def include(recipe: Recipe, text: str, *, show: bool) -> str:
    """The files a page names, or for an agent, which gets them once and in full, only their names."""

    def file(match: re.Match[str]) -> str:
        name = f"recipes/{match['file']}"
        if name not in recipe.files:
            raise ValueError(f"{recipe.id}: no file {match['file']}")
        if not match["lang"] or match["body"]:
            raise ValueError(f"{recipe.id}: the fence of {match['file']} needs a language and no body")
        if "```" in recipe.files[name]:
            raise ValueError(f"{recipe.id}: {match['file']} holds ```, which the page cannot show")
        return block(match["lang"], name, recipe.files[name]) if show else f"(`{name}`: see [Files](#files))"

    return INCLUDE.sub(file, text)


def frameworks(recipe: Recipe) -> list[str]:
    return [name for id, name in FRAMEWORKS.items() if id in recipe.manifest["frameworks"]]


def packages(recipe: Recipe) -> list[str]:
    extensions = [f"rb2-{extension.replace('_', '-')}" for extension in recipe.manifest["extensions"]]
    return extensions + recipe.manifest["dependencies"]


def human(recipe: Recipe, recipes: list[Recipe]) -> tuple[dict, str]:
    """The page's front matter and its Markdown body."""
    body = "\n\n".join(f"## {SECTIONS[id]} {{#{id}}}\n\n{text}" for id, text in recipe.sections.items())
    body = link(recipe, include(recipe, body, show=True), {other.id for other in recipes}, ".html")
    prompt = f"Read <site>/recipe-{recipe.id}.md and add it to this project. Then test it as the file says."
    agent = (
        '<div class="note"><span class="pet" data-pet="head"></span><p>Let your coding agent add it. '
        f'<a href="recipe-{recipe.id}.md">Its version of this page</a> has the same files, with every edit and '
        f"check spelled out.</p></div>\n\n```text\n{prompt}\n```\n\n"
    )
    meta = {
        "title": html.escape(recipe.manifest["title"]),
        "head_title": html.escape(f"{recipe.manifest['title']} · ragbits v2 recipes"),
        "eyebrow": "Recipe",
        "lede": html.escape(recipe.manifest["goal"]),
        "description": recipe.manifest["goal"],
        "alternate": f"recipe-{recipe.id}.md",
        "meta": [f"Works with {', '.join(frameworks(recipe))}"],
    }
    return meta, agent + body + "\n\n" + neighbours(recipe, recipes)


def neighbours(recipe: Recipe, recipes: list[Recipe]) -> str:
    at = recipes.index(recipe)

    def anchor(other: Recipe, label: str, extra: str) -> str:
        return (
            f'<a{extra} href="recipe-{other.id}.html"><small>{label}</small>{html.escape(other.manifest["title"])}</a>'
        )

    links = [anchor(recipes[at - 1], "Previous", "")] if at else []
    links += [anchor(recipes[at + 1], "Next", ' class="fwd"')] if at + 1 < len(recipes) else []
    return f'<div class="next">{"".join(links)}</div>'


def resolved(template: Path, framework: str, with_recipes: bool) -> list[str]:
    """What the launcher writes for a template, with and without recipes (`recipes::resolve_markers`)."""
    keep, drop = (MARKER, NO_MARKER) if with_recipes else (NO_MARKER, MARKER)
    text = template.read_text(encoding="utf-8").replace("{{name}}", "my-agent")
    lines = text.replace("{{model_env}}", f"{framework.upper()}_MODEL").splitlines(True)
    return [line.replace(keep, "") for line in lines if not line.rstrip("\n").endswith(drop)]


def wiring(framework: str) -> str:
    """The lines that connect `recipes/` to a project. From the launcher's templates, so they cannot differ."""
    shown = []
    for template in sorted((TEMPLATES / framework).glob("*.py.tmpl")):
        name = template.name.removesuffix(".tmpl")
        changes = list(
            difflib.unified_diff(resolved(template, framework, False), resolved(template, framework, True), n=1)
        )
        if changes:
            # The launcher's own offline demo is not something an existing project has to copy.
            if name == "demo.py":
                continue
            shown.append(block("diff", name, "".join(changes[2:])))
    return "\n\n".join(shown)


def field(variable: dict) -> str:
    """The `config.py` field the launcher writes for a variable (`recipes::config`)."""
    secret = ", rb2.Secret()" if variable["secret"] else ""
    name = variable["name"]
    return (
        f'    {name.lower()}: Annotated[str | None, rb2.Env("{name}"){secret}] = None\n'
        f'    """{variable["description"]}"""\n'
    )


def agent(recipe: Recipe, recipes: list[Recipe]) -> str:
    """The same recipe for a coding agent: what to write and run first, the explanations after."""
    manifest, variables = recipe.manifest, recipe.manifest.get("env", [])
    names = ", ".join(frameworks(recipe))
    out = [
        f"# {manifest['title']}",
        manifest["goal"],
        "This file is for coding agents. It holds everything needed to add the recipe to a Ragbits v2 project. "
        f"People read [recipe-{recipe.id}.html](recipe-{recipe.id}.html).",
        "## What it adds",
        "\n".join(
            [
                f"- Files: {', '.join(f'`{name}`' for name in recipe.files)}",
                f"- Packages: {', '.join(f'`{name}`' for name in packages(recipe)) or 'none'}",
                f"- Works with: {names}",
                f"- Needs Ragbits: {manifest['requires']} or newer",
                "- Variables: " + (", ".join(f"`{v['name']}`" for v in variables) or "none"),
            ]
        ),
    ]
    if variables:
        rows = [
            f"| `{v['name']}` | `config.{'secrets.' if v['secret'] else ''}{v['name'].lower()}` | "
            f"{'yes' if v['required'] else 'no'} | {v['description']} |"
            for v in variables
        ]
        out.append("\n".join(["| Variable | Read as | Required | Meaning |", "| --- | --- | --- | --- |", *rows]))
    if manifest.get("init", True):
        out += [
            "## In a new project",
            "One command does every step of the next section. Then go to [Test it](#test-it).",
            f"```bash\nragbits init --name my-agent --framework {manifest['frameworks'][0]} --recipes {recipe.id}\n```",
            f"`--framework` takes {', '.join(f'`{id}`' for id in manifest['frameworks'])}.",
        ]
    out += [
        "## In an existing project",
        "These steps are for a project made by `ragbits init`, with `server.py` and `config.py` side by side. "
        "Leave out what is already there. If the project looks different, keep its structure and make the same "
        "connections.",
        "1. **Files.** Write each file under [Files](#files) at its path, unchanged. If `recipes/__init__.py` "
        "exists, keep it: it finds new modules by itself.",
    ]
    step = 2
    if names := packages(recipe):
        out.append(f"{step}. **Packages.** Run:")
        out.append("```bash\nuv add " + " ".join(f'"{n}"' if re.search(r"[<>\[]", n) else n for n in names) + "\n```")
        step += 1
    if variables:
        out.append(f"{step}. **Variables.** Declare them in `config.py`. Never put a value there: it goes in `.env`.")
        if secret := [field(v) for v in variables if v["secret"]]:
            out.append("At the end of `class Secrets`:\n\n```python\n" + "\n".join(secret) + "```")
        if plain := [field(v) for v in variables if not v["secret"]]:
            out.append("In `class Config`, above `welcome: Welcome`:\n\n```python\n" + "\n".join(plain) + "```")
        out.append(
            "In `.env.example`:\n\n```bash\n"
            + "\n".join(f"# {v['description']}\n# {v['name']}={v.get('offline', '')}" for v in variables)
            + "\n```"
        )
        step += 1
    out.append(
        f"{step}. **Connection.** Connect the `recipes` package to the agent, once for all recipes. If `server.py` "
        "already calls `recipes.setup(app)`, this is done. Use the part for the project's framework."
    )
    for id in manifest["frameworks"]:
        out.append(f"For {FRAMEWORKS[id]}:\n\n{wiring(id)}")
    step += 1
    if "connect-it" in recipe.sections:
        out.append(f"{step}. **This recipe's own edits.** Make those under [Connect it](#connect-it).")
        step += 1
    out.append(
        f"{step}. **Check.** This must print nothing and exit with 0. Then go through [Test it](#test-it).\n\n"
        '```bash\nuv run python -c "import server"\n```'
    )
    for id in ("run-it", "connect-it", "how-it-works", "test-it", "change-it", "limits"):
        if id in recipe.sections:
            # An agent gets the files once, below, and links to the other agents' versions.
            out.append(f"## {SECTIONS[id]}\n\n{include(recipe, recipe.sections[id], show=False)}")
    out.append("## Questions this answers\n\n" + "\n".join(f"- {question}" for question in recipe.questions))
    out.append("## Files")
    init = (TEMPLATES / "recipes/__init__.py.tmpl").read_text(encoding="utf-8")
    for name, text in {**recipe.files, "recipes/__init__.py": init}.items():
        lang = {".py": "python", ".md": "markdown", ".json": "json"}.get(Path(name).suffix, "text")
        out.append(block(lang, name, text))
    return link(recipe, "\n\n".join(out), {other.id for other in recipes}, ".md") + "\n"


def cards(recipes: list[Recipe]) -> str:
    """The overview's list."""
    return "\n".join(
        f'<a class="card" href="recipe-{recipe.id}.html"><span class="id">{html.escape(recipe.manifest["title"])}'
        f"</span><p>{html.escape(recipe.manifest['goal'])}</p>"
        f'<span class="more">{html.escape(recipe.questions[0])} →</span></a>'
        for recipe in recipes
    )


def listing(recipes: list[Recipe]) -> str:
    """The overview for a coding agent."""
    rows = [
        f"- [{r.manifest['title']}](recipe-{r.id}.md) (`{r.id}`): {r.manifest['goal']}"
        + ("" if r.manifest.get("init", True) else " Not in `ragbits init`: add it by hand.")
        for r in recipes
    ]
    return (
        "# Ragbits recipes\n\nEach adds one ability to a Ragbits v2 project. Open the one that fits: its file has "
        "every step, and how to test it.\n\n" + "\n".join(rows) + "\n\nSeveral at once, in a new project: "
        "`ragbits init --name my-agent --framework pydantic_ai --recipes <id>,<id>`.\n"
    )
