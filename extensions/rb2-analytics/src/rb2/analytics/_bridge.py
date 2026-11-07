"""Restore the existing Python fact interfaces from the shared calculation's flat rows."""

from datetime import datetime


def decode_fact(cls, row: dict):
    values = {key: value for key, value in row.items() if key in cls.__dataclass_fields__}
    for key in ("created_at", "last_activity_at", "at", "conv_created_at", "started_at"):
        if isinstance(values.get(key), str):
            values[key] = datetime.fromisoformat(values[key])
    if "time_exact" in values:
        values["time_exact"] = bool(values["time_exact"])
    return cls(**values)
