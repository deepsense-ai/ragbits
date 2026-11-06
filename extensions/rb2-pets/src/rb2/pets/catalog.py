"""The built-in collection and its server-owned achievement rules."""

from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Pet:
    id: str
    name: str
    description: str
    completed_turns: int = 0

    def wire(self) -> dict:
        return asdict(self)


PETS = (
    Pet("rabbit", "Rabbit", "Your curious companion. Available to everyone."),
    Pet("whale", "Whale", "A little ocean explorer. Complete ten successful turns or receive an admin unlock.", 10),
)
BY_ID = {pet.id: pet for pet in PETS}
