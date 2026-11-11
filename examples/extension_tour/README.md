# Extension tour — Acme Helpdesk

One Pydantic AI support agent with **every shipped extension** configured in one `app.configure([...])`
call. It is the source of the website's [Extension use cases](../../website/extension-tour.html) page:
each section there turns one extension on in this file, and every screenshot is taken from it.

The model is scripted (`scripted_model.py`, a Pydantic AI `FunctionModel`): it picks a tool by keyword
and answers the same way every time, so the tour runs with **no API key**. Set `PYDANTIC_AI_MODEL`
(and that provider's key) to use a real model; nothing else changes.

```sh
mise run dev extension_tour     # chat at http://localhost:8000/, console at /admin/
```

Open the owner-setup link the launcher prints, choose **Continue with Developer**, tick `admin`, and
sign in. Then try the conversation starters, or:

| Say | Extension at work |
| --- | --- |
| *Where is my order A-10432?* | `connections`: `acme-orders__lookup_order` with a key the model never sees |
| *I'd like a refund for order A-10432* | `skills`: the model reads `skills/refund_policy/SKILL.md`; `pets`: the whale unlocks |
| *Remember that I manage the Kraków office* | `memory`: saved, encrypted, listed under Memory |
| *How do I reset my password?* | `vector_store`: `search_docs` over the help-centre index |
| *Export this week's support report* | `files`: a downloadable CSV |
| *Break down our migration to the Pro plan* | `breakdown`: four sections on the canvas |

Settings, the tour and What's new, pets, search, shares, feedback and bug reports are in the chat's
workspace and message actions. Analytics, evaluations, simulations, workflows, the vector store,
reports and roles are console pages. `voice` is served for the desktop channel (`SilentVoice` stands in
for Voxtral or ElevenLabs), and `rb2-otel` traces turns when `OTEL_ENABLED=1`.

The `ACME_ORDERS_KEY` and memory key defaults are demo values; a real deployment sets both in its
environment.

## Retaking the website's screenshots

```sh
uv run --with playwright --with pillow examples/extension_tour/capture_screenshots.py
```

Needs the launcher built (`cargo build -p ragbits`), the chat UI and console built, and Chromium for
Playwright (`uv run --with playwright playwright install --with-deps chromium`). It starts from an
empty `.ragbits/`, plays the chat scenes, seeds a month of synthetic analytics, plays the console scenes
and writes WebP files to `website/assets/tour/`. A scene that no longer matches the UI is reported and
skipped; the others still run.
