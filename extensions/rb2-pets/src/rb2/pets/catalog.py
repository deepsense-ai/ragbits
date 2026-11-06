"""The built-in collection and its server-owned achievement rules."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass

WORD = re.compile(r"\w+")


@dataclass(frozen=True)
class Pet:
    """One pet. It is earned after ``completed_turns`` successful turns or ``active_days`` days with
    one (whichever it sets); with neither, only an achievement or an admin grant unlocks it."""

    id: str
    name: str
    description: str
    completed_turns: int = 0
    active_days: int = 0

    def wire(self) -> dict:
        return asdict(self)

    def earned_by(self, completed_turns: int, active_days: int) -> bool:
        return bool(
            (self.completed_turns and completed_turns >= self.completed_turns)
            or (self.active_days and active_days >= self.active_days)
        )


@dataclass(frozen=True)
class Achievement:
    """An application's way to earn a pet in one successful turn.

    The pet is earned when the person's message contains any of ``words`` (whole words, any case)
    or the turn called any of ``tools``. ``hint`` tells a person with the pet locked how to get it.
    """

    hint: str
    words: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        # A bare string would be read as its characters: words="pear" would match any "a".
        if isinstance(self.words, str) or isinstance(self.tools, str):
            raise TypeError("words and tools are tuples of strings")
        if any(not WORD.fullmatch(word) for word in self.words):
            raise ValueError("Each achievement word is one whole word")

    def met(self, text: str | None, tools: Sequence[str]) -> bool:
        if text and self.words:
            said = {word.casefold() for word in WORD.findall(text)}
            if any(word.casefold() in said for word in self.words):
                return True
        return any(tool in self.tools for tool in tools)


PETS = (
    Pet("rabbit", "Rabbit", "Your curious companion. Available to everyone."),
    Pet("whale", "Whale", "A little ocean explorer. Complete ten successful turns or receive an admin unlock.", 10),
)


def collection(extra: Sequence[Pet] = ()) -> tuple[Pet, ...]:
    """Ragbits's pets followed by the application's own, refused when an id repeats."""
    pets = (*PETS, *extra)
    if len({pet.id for pet in pets}) != len(pets):
        raise ValueError("Pet ids must be unique")
    return pets


def checked(achievements: Mapping[str, Achievement], pets: Sequence[Pet] = PETS) -> dict[str, Achievement]:
    """The application's achievements, refused when one names no pet or the always-available one."""
    ids = {pet.id for pet in pets}
    for pet_id in achievements:
        if pet_id not in ids or pet_id == PETS[0].id:
            raise ValueError(f"No lockable pet {pet_id!r} to earn")
    return dict(achievements)
