"""Build the ragbits v2 website: `website/pages/` + `website/layouts/` -> `dist/website`.

A page is one file in `website/pages/`: a front-matter block, then the body.

- `<name>.md` — Markdown (tables, `{#id}` / `{: .class}` attribute lists, raw HTML wherever Markdown
  has no word for the markup). A fenced block becomes the `<pre data-lang data-file><code>` that
  `assets/site.js` decorates: ```` ```python title="server.py" ````.
- `recipes/<id>/page.md` becomes `recipe-<id>.html`, and `recipe-<id>.md` for coding agents (`bin/recipe_pages.py`).
- `<name>.html` — the body as HTML, for a page that is all bespoke markup (the landing page).

Front matter is `key: value` lines between two `---` lines; a key with no value followed by
`  - item` lines is a list. `layout` names a file in `website/layouts/` (default `doc`); every
other key fills that layout's `{{ key }}` placeholder. `title` is the page's `<h1>`; the browser
title is `head_title`, or `<title> · ragbits v2` without one.

By default source links target main and the installer remains a template for the dev server.
For a static release, assemble artifacts with bin/build_site.py --strict into a fresh staging
directory FIRST (it clears its output). Then build into that same directory with --out,
--source-ref <published commit> and --dist-url https://<public-host>. Serve at the origin root.

Usage: `uv run --group website python bin/build_website.py [--out DIR]` (or `mise run website:build`).
"""

from __future__ import annotations

import argparse
import html
import json
import re
import shutil
import xml.etree.ElementTree as etree
from pathlib import Path
from urllib.parse import urlsplit

import markdown
import recipe_files
import recipe_pages
from markdown.extensions import Extension
from markdown.preprocessors import Preprocessor
from markdown.treeprocessors import Treeprocessor

ROOT = Path(__file__).resolve().parent.parent
WEBSITE = ROOT / "website"
RECIPES = ROOT / "recipes"
PAGES = WEBSITE / "pages"
LAYOUTS = WEBSITE / "layouts"
OUT = ROOT / "dist/website"

#: What is source rather than something to serve.
NOT_STATIC = {"pages", "layouts", "README.md"}

FENCE = re.compile(
    r'^```(?P<lang>[\w+-]*)(?:[ \t]+title="(?P<file>[^"]*)")?[ \t]*\n(?P<code>.*?)^```[ \t]*$', re.M | re.S
)
#: Where `website/pages/recipes.md` gets its cards, and `assets/site.js` its sidebar entries.
CARDS = "<!-- recipes -->"
NAV_RECIPES = 'var RECIPES = [["recipes.html", "Overview"]];'
PLACEHOLDER = re.compile(r"\{\{ *(\w+) *\}\}")

SOURCE_LINK = re.compile(
    r"""(<a\b[^<>]*?\shref=["']https://github\.com/deepsense-ai/ragbits/)(tree|blob)/main/([^"'?#]+)"""
)
INSTALLER = "init"


def validate_source_ref(value: str) -> str:
    """Accept commit IDs and a URL-safe subset of Git branch and tag names."""
    if (
        not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_./-]*", value)
        or ".." in value
        or value.endswith(".")
        or any(not part or part.startswith(".") or part.endswith(".lock") for part in value.split("/"))
    ):
        raise ValueError(f"invalid source ref: {value!r}")
    return value


def installer_origin(value: str) -> str:
    """Only interpolate a bare HTTP(S) origin into shell source, including for proxy headers."""
    if re.fullmatch(r"https?://(?:[a-zA-Z0-9.-]+|\[[0-9a-fA-F:]+\])(?::[0-9]{1,5})?/?", value):
        url = urlsplit(value)
        if (
            url.port != 0
            and url.hostname
            and all(
                label and not label.startswith("-") and not label.endswith("-") for label in url.hostname.split(".")
            )
        ):
            return value.removesuffix("/")
    raise ValueError(f"expected an HTTP(S) origin, got {value!r}")


class _Fences(Preprocessor):
    """Top-level fenced blocks, rendered to the markup the site's code blocks are written in."""

    def run(self, lines: list[str]) -> list[str]:
        def block(match: re.Match[str]) -> str:
            attrs = f' data-lang="{match["lang"]}"' if match["lang"] else ""
            if match["file"]:
                attrs += f' data-file="{html.escape(match["file"])}"'
            code = html.escape(match["code"].removesuffix("\n"), quote=False)
            return self.md.htmlStash.store(f"<pre{attrs}><code>{code}</code></pre>")

        return FENCE.sub(block, "\n".join(lines)).split("\n")


class _Tables(Treeprocessor):
    """A Markdown table gets the scrolling `<div class="table">` the stylesheet expects around it."""

    def run(self, root: etree.Element) -> None:
        for parent in list(root.iter()):
            for index, child in enumerate(list(parent)):
                if child.tag == "table":
                    wrapper = etree.Element("div", {"class": "table"})
                    wrapper.tail, child.tail = child.tail, None
                    parent[index] = wrapper
                    wrapper.append(child)


class _SiteExtension(Extension):
    def extendMarkdown(self, md: markdown.Markdown) -> None:  # noqa: N802 - the library's naming
        md.preprocessors.register(_Fences(md), "site_fences", 26)  # before raw HTML is stashed (20)
        md.treeprocessors.register(_Tables(md), "site_tables", 1)


def render_markdown(text: str) -> str:
    md = markdown.Markdown(extensions=["tables", "attr_list", "md_in_html", _SiteExtension()], output_format="html")
    return md.convert(text)


def read_page(path: Path) -> tuple[dict[str, str | list[str]], str]:
    """Split a page into its front matter and its body."""
    text = path.read_text()
    meta: dict[str, str | list[str]] = {}
    if not text.startswith("---\n"):
        return meta, text
    head, _, body = text[4:].partition("\n---\n")
    key = ""
    for line in head.splitlines():
        if line.startswith("  - ") and isinstance(meta.get(key), list):
            meta[key].append(line[4:].strip())  # type: ignore[union-attr]
        elif line.strip():
            key, sep, value = line.partition(":")
            if not sep:
                raise SystemExit(f"{path}: front matter line is not `key: value`: {line!r}")
            key = key.strip()
            meta[key] = value.strip() or []
    return {k: ("" if v == [] else v) for k, v in meta.items()}, body.lstrip("\n")


def fill(template: str, values: dict[str, str], source: Path) -> str:
    def value(match: re.Match[str]) -> str:
        if match[1] not in values:
            raise SystemExit(f"{source}: the layout needs `{match[1]}` and the page does not set it")
        return values[match[1]]

    return PLACEHOLDER.sub(value, template)


def build_page(path: Path) -> str:
    meta, body = read_page(path)
    return render_page(path, meta, body)


def render_page(path: Path, meta: dict[str, str | list[str]], body: str) -> str:
    layout = LAYOUTS / f"{meta.pop('layout', 'doc')}.html"
    values = {k: v for k, v in meta.items() if isinstance(v, str)}
    values["content"] = render_markdown(body) if path.suffix == ".md" else body.rstrip("\n")
    values.setdefault("head_title", f"{values.get('title', path.stem)} · ragbits v2")
    # The two optional lines: a description in the head, the facts under a doc page's lede.
    description = values.pop("description", "")
    values["description"] = f'<meta name="description" content="{html.escape(description)}">\n' if description else ""
    if alternate := values.pop("alternate", ""):  # the same page for coding agents
        values["description"] += f'<link rel="alternate" type="text/markdown" href="{alternate}">\n'
    facts = meta.get("meta") or []
    values["meta"] = f'  <div class="meta">{"".join(f"<span>{fact}</span>" for fact in facts)}</div>\n' if facts else ""
    values["head"] = fill((LAYOUTS / "head.html").read_text().rstrip("\n"), values, path)
    return fill(layout.read_text(), values, path)


def build_recipes(out: Path, recipes: list[recipe_pages.Recipe]) -> None:
    """`recipe-<id>.html` and `.md` for each recipe, and the list of them for coding agents."""
    for recipe in recipes:
        source = RECIPES / recipe.id / "page.md"
        (out / f"recipe-{recipe.id}.html").write_text(render_page(source, *recipe_pages.human(recipe, recipes)))
        (out / f"recipe-{recipe.id}.md").write_text(recipe_pages.agent(recipe, recipes))
    (out / "recipes.md").write_text(recipe_pages.listing(recipes))


def sources() -> list[Path]:
    return sorted([*PAGES.glob("*.md"), *PAGES.glob("*.html")])


def build(out: Path = OUT, *, source_ref: str = "main", dist_url: str | None = None) -> int:
    """Write the whole site to `out`; returns how many pages were built."""
    validate_source_ref(source_ref)
    if dist_url is not None:
        dist_url = installer_origin(dist_url)
    out.mkdir(parents=True, exist_ok=True)
    # Incremental builds may still contain the former standalone installer.
    (out / "install.sh").unlink(missing_ok=True)
    pages = sources()
    recipes = recipe_pages.read(RECIPES) if RECIPES.is_dir() else []
    names = [page.stem for page in pages] + [f"recipe-{recipe.id}" for recipe in recipes]
    if len(set(names)) != len(names):
        raise SystemExit(f"two pages share a name: {sorted(n for n in set(names) if names.count(n) > 1)}")
    for stale in [*out.glob("*.html"), *out.glob("recipe-*.md")]:
        if stale.stem not in names:
            stale.unlink()

    def source_link(match: re.Match[str]) -> str:
        # Some contract documents are linked as trees. Use GitHub's file URL for those too.
        kind = "blob" if (ROOT / match[3]).is_file() else match[2]
        return f"{match[1]}{kind}/{source_ref}/{match[3]}"

    for page in pages:
        rendered = SOURCE_LINK.sub(source_link, build_page(page)).replace(CARDS, recipe_pages.cards(recipes))
        (out / f"{page.stem}.html").write_text(rendered)
    build_recipes(out, recipes)
    for skill in (ROOT / "skills").glob("ragbits-*/**/*.md"):
        target = out / skill.relative_to(ROOT)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(skill, target)
    shutil.rmtree(out / "recipes", ignore_errors=True)
    if RECIPES.is_dir():
        # For a preview or a self-hosted site: what this checkout's launcher accepts. ragbits.dev gets
        # its recipes from deploy-docs.yml instead.
        version = re.search(r'^version = "(.+)"', (ROOT / "pyproject.toml").read_text(), re.M)[1]
        recipe_files.build(RECIPES, out / "recipes/v1", version)
    for entry in WEBSITE.iterdir():
        if entry.name in NOT_STATIC or entry.name.startswith("."):
            continue
        if entry.name == INSTALLER and dist_url is not None:
            (out / entry.name).write_text(
                entry.read_text().replace("@DIST_URL@", dist_url).replace("@ARTIFACT_SOURCE@", "local")
            )
        elif entry.is_dir():
            shutil.copytree(entry, out / entry.name, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".DS_Store"))
        else:
            shutil.copy2(entry, out / entry.name)
    script = out / "assets/site.js"
    entries = [["recipes.html", "Overview"], *([f"recipe-{r.id}.html", r.manifest["title"]] for r in recipes)]
    code = script.read_text().replace(NAV_RECIPES, f"var RECIPES = {json.dumps(entries)};")
    if source_ref != "main":
        # The skill viewer constructs its fallback GitHub link in JavaScript.
        code = code.replace('REPO + "/blob/main/"', f'REPO + "/blob/{source_ref}/"')
    script.write_text(code)
    return len(names)


def newest_source() -> float:
    """The latest modification time of what a build reads, to tell whether it is stale."""
    files = [*WEBSITE.rglob("*"), *RECIPES.rglob("*"), *recipe_pages.TEMPLATES.rglob("*")]
    return max(path.stat().st_mtime for path in files if path.is_file())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=OUT)
    parser.add_argument("--source-ref", default="main", help="published GitHub branch, tag or commit (default: main)")
    parser.add_argument("--dist-url", help="static installer origin, e.g. https://example.org (default: templates)")
    args = parser.parse_args()
    try:
        count = build(args.out.resolve(), source_ref=args.source_ref, dist_url=args.dist_url)
    except ValueError as error:
        parser.error(str(error))
    print(f"{count} pages -> {args.out}")


if __name__ == "__main__":
    main()
