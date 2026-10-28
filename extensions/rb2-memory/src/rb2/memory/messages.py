from typing import Final

MEMORY_FULL: Final = "Your memory is full and nothing could be evicted. Delete something first."
MEMORY_OFF: Final = "Memory is turned off, so nothing can be saved. Turn it on in the Memory panel and try again."
MEMORY_OFF_IN_CONVERSATION: Final = (
    "Memory is turned off for the conversation this came from. Turn it back on there to save it."
)
MEMORY_UPDATE_TARGET_GONE: Final = "The memory this would change was deleted, so there is nothing left to update."
MEMORY_PROPOSAL_UNSAVABLE: Final = "This can no longer be saved."
MEMORY_SCREEN_UNAVAILABLE: Final = "Memory couldn't check this just now, so nothing was saved. Try again in a moment."
MEMORY_WITHHELD_BLANK: Final = "A memory needs some text."
MEMORY_WITHHELD_CREDENTIAL: Final = (
    "This mentions a password, PIN, key or token. Memory never keeps those, so remove it and try again."
)
MEMORY_WITHHELD_PLACEHOLDER: Final = "Part of this was hidden for privacy, so it can't be kept as a memory."
