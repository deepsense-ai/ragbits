"""Remember what each person asks the agent to remember, across their conversations.

The memory extension does the work: it stores the entries per person, encrypts them, and gives them to
the model at the start of every turn. This file decides what becomes an entry.
"""

from __future__ import annotations

from typing import Any

from config import config
from rb2.memory import FernetMemoryCipher, MemoryPolicy, explicit_request_extractor, memory

INSTRUCTIONS = """\
About remembering things for the user:
- What you know about them from earlier conversations is in your context. Use it without announcing it.
- A message that starts with "Remember that" is saved after your reply. Confirm it in one short sentence.
- Never ask for passwords, card numbers or health details, and do not offer to remember them.
- To see, change or delete what is kept, they open the Memory panel.
"""


class Policy(MemoryPolicy):
    max_entries_per_user = 100
    max_render_chars = 4_000  # what memory may add to one turn: every turn pays for it


def setup(app: Any) -> None:
    key = config.secrets.ragbits_memory_key
    if key:  # without a key the extension stays off, because it never stores an entry unencrypted
        # The extractor is a rule and calls no model: only an explicit request is kept.
        policy = Policy(extractor=explicit_request_extractor)
        app.configure([memory(cipher=FernetMemoryCipher(key), policy=policy)])
