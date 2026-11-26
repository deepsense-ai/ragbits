# rb2-settings

A **server-declared user settings form** for the ragbits chat UI — a serve extension.

An application declares a form (a JSON Schema, which is what a pydantic model produces); the chat UI
renders it as a panel behind a gear button; the user's answers are stored **per user** and handed to
every turn as `settings`.

```python
from rb2.settings import settings

app.configure([settings(form=MyPreferences.model_json_schema())])
```

Until an app supplies a form, the feature is inert: no panel, no per-turn read, nothing stored.

Answers are scoped to the tenant and user and apply across their conversations.
Adapters read them through `rb2.core.registration.settings_for`.

There is deliberately **no** `on_erase` hook — erasing a conversation must not reset a user's
preferences, which were never that conversation's content.

## The rendered subset

Flat forms only: `boolean`, `string` (with or without `enum`), `number`, `integer` — exactly what
`model_json_schema()` emits for a realistic settings model. Anything else (nested objects, arrays,
`$ref`) is listed in the panel as unrendered rather than silently dropped, and logged at boot.

## Validation is a trust boundary

`PUT /api/settings` accepts only fields the declared form declares, in the declared type; anything
else is a 422. These values reach a served agent's prompt, so an unvalidated blob is not an option.
Stored values are re-validated on read too: a form can change between a save and a later turn.
