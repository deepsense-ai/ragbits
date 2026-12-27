---
title: Recipes
head_title: Recipes for AI agents · ragbits v2
eyebrow: Recipes
lede: Add one ability to your agent at a time. Each recipe is a small, complete piece of code with the edits it needs and a way to test it.
description: Step-by-step recipes for AI agent apps: search documents, connect MCP servers, remember users, track costs, evaluate answers and keep chats private.
alternate: recipes.md
---

## Pick one {#pick-one}

Each recipe starts from questions about building agents, and links to public threads about them.

<div class="cards">
<!-- recipes -->
</div>

## Use several {#use-several}

Recipes are written to work together. In a new project, name the ones you want:

```bash
ragbits init --name my-assistant --framework pydantic_ai --recipes search-docs,track-answer-cost
```

`ragbits init` without options asks you instead. Two recipes change files of your own project, so you add them afterwards: [Offer several models](recipe-choose-model.html) and [Add sign-in](recipe-add-sign-in.html).

## Give one to your coding agent {#coding-agent}

Every recipe has a second version for a coding agent. It has the same files, and spells out what to write where, what connects to what, and how to check it. Paste this into your agent in the project's directory:

```text
Read <site>/recipes.md, pick the recipe for what I need, add it to this project and test it.
```

The [agent skills](skills.html) teach your coding agent the rest of Ragbits.
