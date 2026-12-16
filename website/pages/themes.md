---
title: Themes
eyebrow: Guide
lede: A theme gives the chat and the admin console your look: colours in a light and a dark half, a typeface and a corner radius. You write it once as data, and ragbits v2 renders it for both interfaces.
---

## What a theme is

A theme is one of the six kinds of thing that plug into ragbits v2, beside adapters, extensions, channels, providers and app hooks. It is an extension whose only part is a `Theme`: two palettes of named colour roles, plus fonts and a radius. It has no routes, hooks, tables or UI components.

```python title="server.py"
from rb2.ext import Extension
from rb2.ext.theme import Palette, Theme

acme = Extension(
    "acme",
    theme=Theme(
        label="Acme",
        light=Palette(accent="#e4002b", page="#fffaf9", ink="#1d1416"),
        dark=Palette(accent="#ff5a6e", page="#160d0f", surface="#211417", ink="#fbeff1"),
        radius="8px",
    ),
)

app.add_theme(acme)
app.channel("web").set_themes(["acme", "acme-dark", "acme-system", "deepsense"], default="acme")
```

The chat receives a generated stylesheet. The console receives token values only, never CSS.

<div class="cards">
  <div class="card"><span class="id">A theme can</span><p>Recolour the chat and the console in both halves. Set fonts and corners. Add CSS rules to the chat for what tokens cannot express. Ship as a package that several apps install.</p></div>
  <div class="card"><span class="id">A theme cannot</span><p>Change the console's layout, or hide, move or overlay an operator's controls. Add behaviour. Ship fonts or images. Replace or rename the chat's built-in looks.</p></div>
</div>

Something that changes what the chat *does* is an extension with a web surface: see [Extend the chat UI](chat-plugins.html).

## The Theme object {#the-theme-object}

| Field | Default | What it is |
| --- | --- | --- |
| `light` | required | A `Palette`. |
| `dark` | `None` | A `Palette`. Without it the theme can only be worn under its bare name. |
| `label` | the id | How the theme is named to people. |
| `extends` | `"deepsense"` | The built-in look the chat lays the tokens over: `deepsense`, `ragbits` or `default`. |
| `font_sans`, `font_mono` | `None` | Font-family lists. Name faces the page already loads. |
| `radius` | `None` | The base corner, in `px`, `rem` or `em`. Other corners are derived from it. |
| `stylesheet` | `None` | A path to a CSS file, served to the chat only, after the generated tokens. |

Every value is checked when the `Theme` is built. A colour is a hex value, a CSS colour function (`rgb()`, `hsl()`, `hwb()`, `lab()`, `lch()`, `oklab()`, `oklch()`) or a keyword. A value outside the rules raises, so a theme cannot close a CSS rule, inject a declaration or load a URL.

## Palette roles {#palette-roles}

A palette names roles, not either interface's token names. Every role is optional, and **a role you leave unset keeps the base look's value**, so the smallest useful theme is one accent colour.

| Role | Means | Chat token | Console token |
| --- | --- | --- | --- |
| `accent` | Identity and the primary action | `--agui-accent`, `--agui-cat-text` | `--accent` |
| `accent_contrast` | Text on an accent fill | `--agui-accent-contrast` | `--on-accent` |
| `page` | The ground behind everything | `--agui-bg` | `--ground` |
| `surface` | A card or panel on the page | `--agui-surface` | `--surface` |
| `sunken` | A recessed fill: the composer, a table stripe | `--agui-surface-sunken` | `--wash` |
| `ink` | Body text | `--agui-ink` | `--ink` |
| `ink_muted` | Secondary text | `--agui-ink-muted` | `--ink-dim` |
| `ink_faint` | Metadata | `--agui-ink-faint`, `--agui-cat-lifecycle` | `--ink-faint`, `--ink-mute` |
| `line` | A hairline | `--agui-line` | `--line` |
| `alert` | Error status | `--agui-alert` | `--bad` |
| `success` | Success status | `--agui-success`, `--agui-cat-state` | `--ok` |
| `warning` | Warning status | `--agui-warning` | `--warn` |
| `user_bubble` | The fill behind the person's own message | `--agui-user-bubble` | none |

Derived tokens are mixed in CSS with `color-mix()` from the roles you set: the accent's soft wash, the user bubble when you do not set one, an alert's background, and the console's hover, border and status tints. Change the accent and everything derived from it follows.

The two halves are independent. In the chat, a role the dark palette leaves unset falls back to the base look's dark value, never to your light one. The console has a light look only, so its dark half starts from the `ragbits` dark palette and your dark palette overrides it role by role.

## Choose the chat's themes {#choose-the-chats-themes}

Installing a theme package makes the theme available. An app wears it by adding it and then naming it in the web channel's switcher:

```python title="server.py"
from rb2.web import WebChannel

app.add_theme("forest")  # an installed theme, by id
app.add_theme(acme)  # a theme written in code

app.add_channel(WebChannel().set_themes(["forest", "forest-dark", "forest-system", "deepsense"], default="forest"))
```

- `set_themes(names, default=)` sets the order the switcher cycles through and the theme a fresh browser starts on. `default` must be in the list; unset, it is the first name.
- A theme's id is the base of its names: `forest` is the light half, `forest-dark` the dark half, and `forest-system` follows the reader's operating system.
- The built-in looks take the same suffixes: `deepsense`, `ragbits` and `default`. A web channel that never calls `set_themes` offers `deepsense`, `deepsense-dark`, `deepsense-system` and `default`, starting on `deepsense`.
- Naming `forest-dark` for a theme with no dark half is refused when the server starts. A name that matches no added theme is passed to the chat unchecked, as one of its built-in looks.
- `add_theme` refuses a second theme under an id already added, and an id with no installed theme behind it.

The chat lists each added theme in `GET /api/config` under `ui.themes.custom` and loads its stylesheet from `GET /api/themes/{id}.css`. Both are public, because the chat needs its look before anyone signs in.

## What the console wears {#what-the-console-wears}

The console wears one theme per project, picked in this order:

1. The name the app sets with `app.set_console_theme("acme-dark")`. It takes the same three name forms and must name an added theme.
2. Otherwise the web channel's default theme, when that is an added theme.
3. Otherwise none, and the console keeps its own look.

An app with no web channel names the console's theme with `set_console_theme` too. A theme with no dark half is worn light whatever was asked.

An operator can wear another look in their own browser. The console's **Plugins** page has a **Themes** panel listing *Project default* (the pick above), *Console* (the console's own look) and every theme the project added. A theme with a dark half also offers *Light*, *Dark* and *Follow system*. The choice is stored per browser and per project and never reaches the project.

<div class="note"><span class="pet" data-pet="head"></span><p>The console remembers the last theme it wore in the browser, so the next load, including the sign-in screen, is already themed.</p></div>

## Write a theme {#write-a-theme}

The steps below build one theme up from a single colour to a package. Stop at the step that covers what you need.

### 1. Start with one accent colour

```python title="server.py"
import rb2
from rb2.ext import Extension
from rb2.ext.theme import Palette, Theme
from rb2.web import WebChannel

acme = Extension("acme", theme=Theme(label="Acme", light=Palette(accent="#e4002b")))

app = (
    rb2.create_app()
    .add_theme(acme)
    .add_channel(WebChannel().set_themes(["acme", "deepsense", "deepsense-dark"], default="acme"))
)
```

That is a whole theme. Every other role keeps the `ragbits` look's value, and because `acme` is the web channel's default, the console wears it too. The id is an extension id: lower case, starting with a letter, then letters, digits and `_`. Browsers store it as a reader's theme choice, so keep it stable.

### 2. Fill in the palette

```python
Theme(
    label="Acme",
    light=Palette(
        accent="#e4002b",
        accent_contrast="#ffffff",  # text on an accent fill
        page="#fffaf9",
        surface="#ffffff",
        sunken="#f7eeef",  # the composer, table stripes
        ink="#1d1416",
        ink_muted="#5e4a4e",
        ink_faint="#8c7579",
        line="#efdfe1",
    ),
)
```

Check contrast as you go: `ink` on `page`, `ink_muted` on `page`, and `accent_contrast` on `accent`. A light accent that cannot carry white text needs a dark `accent_contrast`.

### 3. Add a dark half

```python
Theme(
    label="Acme",
    light=Palette(...),
    dark=Palette(
        accent="#ff5a6e",
        accent_contrast="#160d0f",
        page="#160d0f",
        surface="#211417",
        sunken="#2b1b1f",
        ink="#fbeff1",
        ink_muted="#c5adb2",
        ink_faint="#8f7a7e",
        line="#3a272b",
    ),
)
```

With `dark` set, the theme answers to `acme`, `acme-dark` and `acme-system`. Offer the ones you want: `set_themes(["acme-system", "acme", "acme-dark"], default="acme-system")`.

### 4. Set fonts and corners

```python
Theme(..., font_sans="'Inter', system-ui, sans-serif", font_mono="'JetBrains Mono', monospace", radius="8px")
```

A theme ships no fonts. Name faces the page already loads and end each list with a generic fallback. The stock chat app loads Outfit for the `deepsense` look; the console loads Outfit and JetBrains Mono. For any other face, the page hosting the chat must load it. From `radius` the chat derives its small (×0.5) and large (×1.5) corners, and the console its control (×2) and panel (×3) corners.

### 5. Choose the look you extend

`extends` picks the built-in look whose component rules your tokens land on: `ragbits` (the default) with bubbles, a sidebar rail and a raised composer, `ragbits`, or `default`, the chat's base palette with no look applied. Your tokens replace that look's colours, fonts and corners. Its shapes stay.

### 6. Go past tokens, in the chat only

```python
from pathlib import Path

Theme(..., stylesheet=Path(__file__).parent / "acme.css")
```

```text title="acme.css"
/* every selector keyed on the theme */
[data-ragbits-theme='acme'] .agui-user {
    border-radius: var(--agui-radius-lg) var(--agui-radius-lg) 2px var(--agui-radius-lg);
}
```

The file is appended to the generated `/api/themes/acme.css`, so it can use every `--agui-*` token the theme sets. Key every selector on `[data-ragbits-theme='<id>']`. The sheet is linked into the page the chat lives in, which may be your own product's page when the chat is [embedded](embed.html), and the key keeps the rules inside the chat. To use an image, serve it from the app with `app.mount_static` and refer to it from the stylesheet.

<div class="note warn"><span class="glyph">!</span><p>The console never receives this file. It sets only the token names its own stylesheets read, and checks each value again on its side.</p></div>

### 7. Package it

A theme for more than one app is a distribution. Its factory takes no arguments and goes under the `rb2.themes` entry point, with the entry-point name equal to the theme's id:

```toml title="pyproject.toml"
[project]
name = "ragbits-theme-acme"
dependencies = ["rb2"]

[project.entry-points."rb2.themes"]
acme = "ragbits_theme_acme:extension"
```

```python title="src/ragbits_theme_acme/__init__.py"
from pathlib import Path

from rb2.ext import Extension
from rb2.ext.theme import Palette, Theme


def extension() -> Extension:
    return Extension(
        "acme",
        theme=Theme(
            label="Acme",
            light=Palette(...),
            dark=Palette(...),
            stylesheet=Path(__file__).parent / "acme.css",
        ),
    )
```

An app then adds it by id with `app.add_theme("acme")`. Ship the stylesheet inside the package. A theme declared under `rb2.extensions` instead is a boot error, because it would be on by being installed.

[`extensions/rb2-theme-forest`](https://github.com/deepsense-ai/ragbits/tree/main/extensions/rb2-theme-forest) is the worked example: a palette for each half, a radius and one stylesheet rule. [`examples/branded_starter`](https://github.com/deepsense-ai/ragbits/tree/main/examples/branded_starter) writes a theme in `server.py` instead, next to a title and a logo.

### 8. Check it

```python title="tests/test_theme.py"
from rb2.ext.testing import conformance
from rb2.ext.theme import chat_stylesheet
from ragbits_theme_acme import extension


def test_the_theme_conforms():
    assert conformance(extension, entry_point="acme") == []


def test_the_chat_gets_its_tokens():
    ext = extension()
    assert "--agui-accent: #e4002b;" in chat_stylesheet(ext.id, ext.theme)
```

`conformance` returns one sentence per rule the extension breaks. Given the entry-point name, it checks that the name equals the id and that the theme is not also declared under `rb2.extensions`. A bad colour, font list or radius already raises when the `Theme` is built.

Then look at it. Run the project with `ragbits up`, cycle the chat's switcher through your names in both halves, and open the console at `/admin/`. The console polls for the project's theme every five seconds.

<div class="next">
  <a href="chat-plugins.html"><small>Previous</small>Extend the chat UI</a>
  <a class="fwd" href="write-an-adapter.html"><small>Next</small>Write an adapter →</a>
</div>
