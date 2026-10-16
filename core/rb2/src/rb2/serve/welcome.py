"""The welcome screen an app with no channel serves at ``/`` (ADR 0168).

A channel is only there when the main file adds one, so a fresh app — or one that serves only the
AG-UI endpoint to clients of its own — would otherwise answer ``/`` with a bare 404. This page says
what is running, where the admin console is when the launcher handed its URL down, where the docs
are, and how to add a channel: the snippet to paste and a coding-agent command that does it.

It is not a channel and configures none: it reads ``RAGBITS_CONSOLE_URL`` only to show a link.
"""

from __future__ import annotations

import html
import os

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from rb2._brand import BRAND_DISPLAY, DOCS_URL

#: Where "add a channel" is explained: the Channels section of the create-an-app how-to.
CHANNELS_DOCS_URL = f"{DOCS_URL}/how-to/serving/create_an_app.md#channels"

ADD_CHANNEL_SNIPPET = """\
import os

from rb2.web import WebChannel

app.add_channel(
    WebChannel()
    .set_frontend(os.environ.get("RAGBITS_FRONTEND_DIST"))  # the built chat UI; None is headless
    .set_console_url(os.environ.get("RAGBITS_CONSOLE_URL"))
    .set_title("My assistant")
)"""

ADD_CHANNEL_COMMAND = (
    'claude "Add the web channel to this ragbits app: in its main file, after create_app(), call '
    "app.add_channel(WebChannel()...) from rb2.web, passing the dist from RAGBITS_FRONTEND_DIST and "
    f'the console URL from RAGBITS_CONSOLE_URL. See {CHANNELS_DOCS_URL}"'
)

_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{brand} — no channel yet</title>
<style>
:root {{ color-scheme: light dark; --fg: #1d1d1f; --muted: #5f6368; --bg: #fafafa; --card: #fff;
  --line: #e2e2e5; --accent: #2f5bea; --code: #f2f2f5; }}
@media (prefers-color-scheme: dark) {{ :root {{ --fg: #ececf1; --muted: #a0a0ab; --bg: #141416;
  --card: #1d1d21; --line: #33333a; --accent: #7d9bff; --code: #26262c; }} }}
* {{ box-sizing: border-box; }}
body {{ margin: 0; background: var(--bg); color: var(--fg);
  font: 15px/1.55 system-ui, -apple-system, "Segoe UI", sans-serif; }}
main {{ max-width: 44rem; margin: 0 auto; padding: 3rem 1rem; }}
h1 {{ font-size: 1.5rem; margin: 0 0 .5rem; }}
p {{ margin: .5rem 0; }}
.muted {{ color: var(--muted); }}
section {{ background: var(--card); border: 1px solid var(--line); border-radius: 10px;
  padding: 1rem 1.25rem; margin: 1rem 0; }}
h2 {{ font-size: 1rem; margin: 0 0 .25rem; }}
a {{ color: var(--accent); }}
code, pre {{ font: 13px/1.5 ui-monospace, SFMono-Regular, Menlo, monospace; }}
pre {{ background: var(--code); border-radius: 8px; padding: .75rem; overflow-x: auto;
  white-space: pre-wrap; word-break: break-word; margin: .5rem 0; }}
summary {{ display: inline-block; cursor: pointer; list-style: none; background: var(--accent);
  color: #fff; border-radius: 8px; padding: .5rem 1rem; font-weight: 600; }}
summary::-webkit-details-marker {{ display: none; }}
details[open] summary {{ margin-bottom: .75rem; }}
button.copy {{ font: inherit; font-size: 13px; border: 1px solid var(--line); background: var(--card);
  color: var(--fg); border-radius: 6px; padding: .2rem .6rem; cursor: pointer; }}
</style>
</head>
<body>
<main>
<h1>{brand} is running — with no channel yet</h1>
<p class="muted">This app serves the AG-UI endpoint (<code>POST /agui</code>) and its HTTP API, but no
channel a person can open: no chat UI, no bot. A channel is added in the app's main file.</p>

<section>
<h2>Admin console</h2>
{console}
</section>

<section>
<h2>Documentation</h2>
<p><a href="{docs}">The {brand} docs</a> — and <a href="{channels_docs}">how channels are added</a>.</p>
</section>

<section>
<details>
<summary>Add a channel</summary>
<p>Add the web channel — the chat UI and <code>/api/config</code> — in the main file, after
<code>create_app()</code>:</p>
<pre id="snippet">{snippet}</pre>
<button class="copy" data-copy="snippet">Copy snippet</button>
<p>Or let a coding agent do it — run this in the project's directory:</p>
<pre id="command">{command}</pre>
<button class="copy" data-copy="command">Copy command</button>
<p class="muted">Restart the app afterwards; this page is replaced by the channel.</p>
</details>
</section>
</main>
<script>
document.querySelectorAll("button.copy").forEach(function (button) {{
  button.addEventListener("click", function () {{
    var text = document.getElementById(button.dataset.copy).textContent;
    navigator.clipboard.writeText(text).then(function () {{
      var label = button.textContent; button.textContent = "Copied";
      setTimeout(function () {{ button.textContent = label; }}, 1500);
    }});
  }});
}});
</script>
</body>
</html>
"""


def render_welcome() -> str:
    """The page, with the console link when the launcher handed one down."""
    console_url = os.getenv("RAGBITS_CONSOLE_URL", "").strip()
    if console_url:
        console = (
            f'<p><a href="{html.escape(console_url)}">Open the admin console</a> — users, access, '
            "feature switches and the conversation record for this project.</p>"
        )
    else:
        console = (
            '<p class="muted">No console URL is known: this app is not supervised by a launcher '
            "(<code>RAGBITS_CONSOLE_URL</code> is unset).</p>"
        )
    return _PAGE.format(
        brand=html.escape(BRAND_DISPLAY),
        console=console,
        docs=html.escape(DOCS_URL),
        channels_docs=html.escape(CHANNELS_DOCS_URL),
        snippet=html.escape(ADD_CHANNEL_SNIPPET),
        command=html.escape(ADD_CHANNEL_COMMAND),
    )


def welcome_router() -> APIRouter:
    """``GET /`` — mounted by ``build_fastapi_app`` only when the server has no channel."""
    router = APIRouter()

    @router.get("/", response_class=HTMLResponse, include_in_schema=False)
    async def welcome() -> HTMLResponse:
        return HTMLResponse(render_welcome())

    return router


__all__ = ["ADD_CHANNEL_COMMAND", "ADD_CHANNEL_SNIPPET", "CHANNELS_DOCS_URL", "render_welcome", "welcome_router"]
