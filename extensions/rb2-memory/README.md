# rb2-memory

Long-term memory per person for a ragbits agent. Facts and preferences are kept across conversations,
encrypted at rest, and handed to the model at the start of every turn. People read, edit and delete
their own entries in the chat's Memory panel. Imports as `rb2.memory`.

## Install

```sh
uv add rb2 rb2-memory rb2-adapters-pydantic
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

The second command prints an encryption key. Keep it secret and set it as `MEMORY_KEY` for the
example below. Entries encrypted with a lost key cannot be read.

## Example

Save this as `server.py`. Pydantic AI's test model needs no API key.

```python
import os

import rb2
from pydantic_ai import Agent
from rb2.adapters.pydantic import RagbitsTools
from rb2.memory import FernetMemoryCipher, MemoryPolicy, explicit_request_extractor, memory

agent = Agent("test", capabilities=[RagbitsTools(context=True)])

app = rb2.create_app().add_channel(rb2.WebChannel())
app.add_agent(agent, name="helpdesk")
app.use(
    memory(
        cipher=FernetMemoryCipher(os.environ["MEMORY_KEY"]),
        policy=MemoryPolicy(extractor=explicit_request_extractor),
    )
)

if __name__ == "__main__":
    app.run()
```

For a local test without sign-in, run it with `RAGBITS_AUTH_DISABLED=1 uv run server.py`. Remove that
variable before you expose the service to anyone else.

`explicit_request_extractor` is a rule, not a model. It saves a message that is itself a request to
remember something, such as "remember that I manage the Kraków office". To pick up preferences in
passing, pass your own async extractor.

`RagbitsTools(context=True)` is what puts the entries in front of a Pydantic AI model. The Claude and
Pi adapters do this themselves. With another SDK, add `build_context()` from its adapter package to
your prompt. Without it, entries are saved but the model never sees them.

## Limits

- Memory is off until it has a cipher. `RAGBITS_MEMORY_KEY` set to a Fernet key turns it on without
  code, using the default policy.
- The default policy has no extractor, so only the Memory panel adds entries.
- By default a person has at most 200 entries of up to 280 characters each, and one turn receives at
  most 12,000 characters of them. Change these on a `MemoryPolicy` subclass.
- Decisions expire after 180 days and notes after 30. Preferences, facts and instructions stay until
  edited.
- Entries belong to the person. Deleting a conversation does not delete them. Erasing a tenant does.

## Documentation

[Memory](https://ragbits.dev/ext-memory.html) covers every option, custom extractors, asking before
saving, and what people see.
