---
title: Annotation dimensions from the console
eyebrow: Guide
lede: Define, test and maintain the label sets your conversations are classified into, from the console and without a deploy. Every running instance picks a change up within about half a minute.
---

## What a dimension is

A **dimension** is a closed set of labels a conversation is classified into as its turns are written, such as `intent` with `question`, `complaint` and `other`. Only a label from the set is ever stored, never the text it was chosen from.

A dimension comes from one of two places:

<div class="cards">
  <div class="card"><span class="id">Declared in code</span><p>A classifier function passed to <code>annotations(topic=Annotator(...))</code>. Changing it is a deploy. <a href="ext-annotations.html">annotations</a> and <a href="evaluation.html">Evaluation</a> cover it.</p></div>
  <div class="card"><span class="id">Configured in the console</span><p>A label set and a prompt that a model classifies with. The launcher holds the record, so it can be edited while the project is stopped and is the same for every instance. This page covers it.</p></div>
</div>

## Before you start

- **The model client.** A configured dimension is classified by a model, which needs the `llm` extra in the project: `uv add "rb2-annotations[llm]"`.
- **A model and its credentials.** A dimension that names no model uses `PYDANTIC_AI_MODEL` from the project's environment (`openai:gpt-4o-mini` when unset), with the provider key the project already has.
- **The launcher.** Instances read the record back from the launcher that started them. A server started on its own runs only the dimensions declared in its code.
- **A permission.** `admin:annotations:read` to open the page, `admin:annotations:manage` to change anything. See [Permissions](#permissions).

## Open the page

In the console, open **Configuration → Annotation dimensions** (`/admin/annotations`). It has two lists:

- **Declared in code** is read-only: each dimension's name, labels and when it runs. The agent's own code may read these labels while it answers, so they are edited there. When the project is not running, the list cannot be read and the page says so.
- **Configured here** has one card per dimension with its version, its status, its labels, its prompt and what it has labelled so far.

## The form, field by field

*Add a dimension* opens the form. *Edit* on a card opens the same form with the stored values.

| Field | What it decides | Rules |
| --- | --- | --- |
| **Name** | The dimension's identity. Analytics shows it as the column `ann_<name>`. | Starts with a letter; lower-case letters, digits and underscores; at most 64 characters. It cannot be changed after the first save. |
| **Display name** | How the dimension reads on this page. Optional. | At most 120 characters. |
| **Labels** | The closed set. Anything else the model answers is dropped before it is stored. | One per line or comma-separated. 2 to 64 labels, each lower-case letters, digits, underscores and hyphens, at most 64 characters. Duplicates are removed. |
| **Several labels may apply at once** | Off: one label per turn. On: the model picks a primary label and any others that apply. | &nbsp; |
| **Prompt** | The instructions the model follows to choose. It is sent on every turn of every conversation, so keep it short and say what each label means. | Required, at most 8,000 characters. |
| **Model** | The model for this dimension alone, as `provider:model`. Empty uses the project's default. | At most 200 characters. |
| **When it runs** | *After the reply* classifies once the turn is saved and adds nothing to the response time. *Before the reply* classifies first, which delays the first token, and hands the labels to the agent. Choose it only when the agent reads them. | &nbsp; |
| **Classify the whole conversation** | Off: the classifier reads the latest message. On: it reads every message the person has sent in the conversation so far, for a dimension that judges the conversation and not one message. | &nbsp; |

A configured classifier reads what the person wrote. It does not read the agent's replies.

## Test before you save

A saved prompt runs on every turn, so try it first.

1. Fill in the form until it shows no field errors.
2. Paste a message a person might send into *Try it on a message*. A sample is at most 8,000 characters.
3. Choose *Test*.

The classification runs in the project, on its model and its credentials, so the answer is what a turn would store. Nothing is saved: the draft is classified once and discarded. Testing needs a running project and `admin:annotations:manage`, because it spends the project's model budget.

<div class="table"><table>
<thead><tr><th>Answer</th><th>Meaning</th></tr></thead>
<tbody>
<tr><td><em>Classified as <b>complaint</b> in 412 ms.</em></td><td>It works, and you know what it adds in latency.</td></tr>
<tr><td><em>The model answered outside the label set, so a turn would store nothing.</em></td><td>The prompt asks for something the labels do not offer.</td></tr>
<tr><td><em>The classifier made no call on this sample.</em></td><td>The classifier returned nothing. A model client that could not be created, as with a missing provider key, also reads this way: the reason is in the project's log.</td></tr>
<tr><td><em>This project has no LLM client</em></td><td>Install <code>rb2-annotations[llm]</code> in the project.</td></tr>
<tr><td><em>The model did not answer in time.</em></td><td>The classification passed its time limit. Shorten the prompt or name a faster model.</td></tr>
<tr><td>The provider's own message</td><td>A missing key, an unknown model or a refusal, passed through as the provider wrote it.</td></tr>
</tbody></table></div>

## Save, switch off, delete

- **Save** writes the whole set of dimensions at once. If someone else saved while your form was open, your save is refused, the page reloads what they saved, and you apply your change again.
- **After a save** each running instance re-reads the record on its next refresh, 30 seconds apart by default, and an instance that starts later reads it at start. A turn already in progress finishes with the set it started with. Until the project has caught up the page shows which revision it is still running.
- **The switch** on a card stops a dimension classifying without deleting it.
- **Delete** stops new labels. Labels the dimension already wrote stay on their conversations.

A new dimension appears on the Analytics page once a conversation carries one of its labels.

## Status badges

Each enabled card reports what one running instance has observed. It is a reading, not a prediction: the model client is created on the first classification, so a dimension with a missing key loads without complaint and fails only when a turn arrives.

| Badge | Meaning |
| --- | --- |
| **running** | The model has answered a classification since this revision was applied. |
| **not used yet** | Loaded, and no turn has asked it yet. Use *Test* to check it now. |
| **not classifying** | Its model client could not be created, or its last classification failed: a rate limit, a refusal, a timeout. The reason is printed on the card. The next successful classification clears it. |
| **not loaded** | The project could not build the dimension at all. |
| **no model client** | The project has no `rb2-annotations[llm]`, so no configured dimension is classified. |
| **overridden by code** | The project's code declares a dimension of this name, and the code wins. |
| **on** | An instance answered but has no reading for this dimension, because it was not enabled in the revision that instance last applied. |
| **on · unverified** | No running instance could be asked, as with a stopped project. |
| **off** | Switched off on its card. |

The reading comes from one instance. On a deployment with several replicas it does not say that every replica has applied your save.

## Label roles and the sticky seen set

For each dimension a conversation keeps one record. Each turn that classifies the dimension replaces the current labels and adds to the history:

| Stored | Holds |
| --- | --- |
| `main` | The primary label of the latest classification. |
| `additional` | The other labels of the latest classification. Only when several labels may apply. |
| `seen` | Every label the conversation has ever received for this dimension. It only grows, so a conversation that was a complaint once stays findable after later turns move on. |
| `version`, `turn_index` | The taxonomy version and the turn that last wrote the record. |

Analytics turns this into one row per label with a role: `main`, `additional`, or `seen_only` for a label that is in `seen` and no longer current. Counting `main` answers what conversations are about. Counting every role answers what they have ever touched, which is the larger number.

## The label distribution

A status says the classifier works. The distribution says whether the label set is any use. Each card shows how many conversations the dimension has labelled and a bar for its busiest labels. *Statistics* opens the full table:

- **Leading** counts conversations whose primary label is this one, and **Share** is its part of all labelled conversations.
- **Also seen** counts conversations that carry the label without leading with it.
- Every label is listed, including those with a count of zero, and the panel names the labels nothing has landed on. A label the model never picks is unnecessary or not explained by the prompt. One label taking nearly everything means the prompt does not discriminate.
- A label marked *retired* is in the data and no longer in the set.

The counts come from the project's analytics, so they also need `admin:analytics:read`. Without it the card shows no numbers and everything else works. The count is capped, and when the cap is reached the panel says it covers only the most recent conversations.

## Taxonomy versions

Each dimension has a version, shown as **v1**, **v2** and so on, and stamped on every record it writes. The launcher computes it. You do not set it.

- The version moves up by one when a save changes the labels, the prompt, the model, when it runs, whether several labels apply, or what the classifier reads. Rewriting only the prompt counts: the same label chosen under different instructions is not the same label. The form warns before such a save.
- Changing the display name or the switch does not move it.
- Conversations already labelled are not reclassified. A record keeps the version it was written under until a later turn of that conversation classifies the dimension again, and labels in `seen` may come from an earlier version.
- When the data holds more than one version, the statistics panel lists how many conversations sit under each. Do not add them up as if they meant the same thing.
- A dimension deleted and added again under the same name starts over at version 1.

## Seed dimensions from a file

A project can ship a starting set as `annotations.json` in the project directory. When the launcher starts, it adopts the file once, and only if the project has never had dimensions saved.

```json title="annotations.json"
{
  "dimensions": [
    {
      "name": "intent",
      "display_name": "Customer intent",
      "labels": ["question", "complaint", "cancel", "other"],
      "prompt": "Classify what the customer wants in this message. `question`: asks how something works. `complaint`: reports a problem. `cancel`: wants to cancel or get a refund. `other`: anything else.",
      "model": null,
      "phase": "after",
      "multi_label": false,
      "input": "message",
      "enabled": true
    }
  ]
}
```

`name`, `labels` and `prompt` are required. `phase` is `"after"` or `"before"`, and `input` is `"message"` or `"conversation"`. The list may also be the whole file, without the `dimensions` key. The file is checked by the same rules as a save, and a file that fails them is logged and ignored: the project still starts.

After the first save from the console the file is not read again. A redeploy does not revert your edits, and a dimension you deleted does not come back.

## Code-declared and console-defined dimensions

A name declared in code always wins. The form refuses a name the running project declares. If a clash appears later, because the code gained a dimension of that name, the project ignores the configured one, logs it once, and the card reads **overridden by code**. Rename the configured dimension or remove the one in code.

## Permissions {#permissions}

| Permission | Allows | Built-in roles |
| --- | --- | --- |
| `admin:annotations:read` | Open the page: the configured dimensions, their prompts and their status. | Viewer, Manager |
| `admin:annotations:manage` | Create, edit, switch, delete and test. | Manager |
| `admin:analytics:read` | The counts on each card. | Viewer, Manager |
| `admin:projects:read` | The list of dimensions declared in code. | Viewer, Manager |

The built-in roles are written once, into an empty role table. If your roles have been edited since, grant these permissions under **Access → Roles &amp; permissions**.

## Limits

- A project holds at most 64 configured dimensions. Each enabled one is a model call on every turn.
- One classification may take 20 seconds before it is abandoned. Set `RAGBITS_ANNOTATIONS_CLASSIFY_TIMEOUT_S` in the project's environment to change it.
- Instances re-read the record every 30 seconds. `RAGBITS_ANNOTATIONS_REFRESH_S` changes the interval. If the launcher cannot be reached, an instance keeps the set it last loaded.
- A classification that fails or times out costs that turn's label for that dimension. It never fails the turn.
- Only the latest classification and the `seen` set are kept per conversation. The label a conversation had three turns ago is not recoverable, beyond its presence in `seen`.
- Testing and status are answered by the project, so both need it running. The record stays editable either way.

<div class="next">
  <a href="insights.html"><small>Previous</small>Insights</a>
  <a class="fwd" href="analytics-datasets.html"><small>Next</small>Analytics datasets →</a>
</div>
