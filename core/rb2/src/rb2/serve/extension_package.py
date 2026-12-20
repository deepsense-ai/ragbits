"""A project's extensions package: one file per configured extension, every file loaded.

    # extensions/search.py — the search extension, configured
    from rb2.search import search

    extension = search(result_limit=20)

    # server.py
    import extensions

    app.configure(rb2.load_extensions(extensions))

Every module of the package whose name does not start with an underscore is imported, in name order,
and its module-level ``extension`` is one entry of the list :meth:`RagbitsApp.configure` takes: a typed
factory's result, ``rb2.disabled(id)``, ``rb2.behind_feature_flag(...)`` or
``rb2.in_debug(...)``.
Adding a feature's configuration is adding a file; a file without an ``extension``, or two files
configuring one extension, fails the build naming the files.

Discovery is unchanged: an installed extension with no file is on with its defaults (or inert, for
one that waits to be configured). Turning one off is ``extension = rb2.disabled("<id>")``, or
uninstalling its distribution.
"""

from __future__ import annotations

import importlib
import pkgutil
from types import ModuleType

from rb2.core.extension import Extension, ExtensionSource, as_extension

from .application import Disabled, FeatureEntry, FeatureFlagged, InDebug

#: The module-level name each file of the package binds its entry to.
ENTRY_NAME = "extension"


def load_extensions(package: ModuleType | str) -> list[FeatureEntry]:
    """Import every module of ``package`` (a package or its dotted name) and return their
    ``extension`` entries, in module-name order, for ``app.configure(...)``."""
    if isinstance(package, str):
        package = importlib.import_module(package)
    search_path = getattr(package, "__path__", None)
    if search_path is None:
        raise TypeError(
            f"{package.__name__} is a module, not a package — load_extensions() reads a directory "
            "with an __init__.py, one file per extension"
        )
    entries: list[FeatureEntry] = []
    configured: dict[str, str] = {}
    for info in sorted(pkgutil.iter_modules(search_path), key=lambda found: found.name):
        if info.name.startswith("_"):
            continue
        module = importlib.import_module(f"{package.__name__}.{info.name}")
        where = getattr(module, "__file__", None) or module.__name__
        if not hasattr(module, ENTRY_NAME):
            raise ValueError(
                f"{where} defines no `{ENTRY_NAME}` — bind the configured extension to it "
                f'(`{ENTRY_NAME} = search(...)`, or `{ENTRY_NAME} = rb2.disabled("{info.name}")`), '
                "or start the file's name with an underscore to keep it out of the list"
            )
        entry = getattr(module, ENTRY_NAME)
        if not isinstance(entry, (Extension, ExtensionSource, Disabled, FeatureFlagged, InDebug)):
            raise TypeError(
                f"{where}: `{ENTRY_NAME}` is a {type(entry).__name__}, not a configured extension — "
                "call the extension's factory, or use rb2.disabled() / rb2.behind_feature_flag()"
            )
        if isinstance(entry, ExtensionSource):
            entry = as_extension(entry)
        for extension_id in _ids(entry):
            if extension_id in configured:
                raise ValueError(
                    f"extension {extension_id!r} is configured twice: {configured[extension_id]} and {where}"
                )
            configured[extension_id] = where
        entries.append(entry)
    return entries


def _ids(entry: FeatureEntry) -> set[str]:
    """The extension ids an entry names, where that is known without building it."""
    if isinstance(entry, Extension):
        return {entry.id}
    if isinstance(entry, Disabled):
        return {entry.id}
    if isinstance(entry, FeatureFlagged):
        return {entry.extension.id}
    if isinstance(entry, InDebug):
        return _ids(entry.normal) | _ids(entry.debug)
    return set()
