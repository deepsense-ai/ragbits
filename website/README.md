# ragbits v2 website

The public-facing site: a landing page, docs and tutorials, in deepsense.ai branding with the
pixel rabbit from `extensions/rb2-pets` as its mascot. Plain static HTML with no build step:
shared chrome, the rabbit sprites, code blocks and the on-this-page list come from
`assets/site.js`, and the styles from `assets/site.css`.

| Page | What it covers |
| --- | --- |
| `index.html` | Landing page |
| `docs.html` | Overview: the pieces, a turn end to end, the two histories, the five integration kinds |
| `tutorial-first-agent.html` | Tutorial: scaffold, run, brand and extend a first agent |
| `agents.html` | Setting up an agent on every supported SDK |
| `channels.html` | Web chat, embedding, Slack, writing a channel |
| `extensions.html` | The catalog of shipped extensions and how to configure them |
| `evaluation.html` | Annotations, evaluations and simulations |
| `tutorial-build-extension.html` | Tutorial: build and package an extension |
| `extension-reference.html` | Every extension part, hook and contract |
| `skills.html` | The coding-agent skills in [`../skills`](../skills/README.md) |

Preview it from the repository root, so the skills page can load `../skills/*/SKILL.md`:

```sh
python3 -m http.server 8080   # then open http://localhost:8080/website/
```

Every snippet is checked against the code as it is. When an API a page shows changes, change the
page (and the matching skill) in the same pull request.
