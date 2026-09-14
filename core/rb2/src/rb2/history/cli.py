"""Compatibility imports for the history command, now composed in :mod:`rb2.history_cli`.

``python -m rb2.history`` remains the supported command. Storage implementation modules do
not import this shim: command orchestration owns extension discovery, not the storage layer.
"""

from rb2.history_cli import DUMP_FIELD_CHARS, MAX_COMPACT_PASSES, main

__all__ = ["DUMP_FIELD_CHARS", "MAX_COMPACT_PASSES", "main"]
