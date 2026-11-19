"""Run import-linter over the whole ``rb2`` package, sibling distributions included.

``rb2`` is a regular package whose ``__init__`` extends ``__path__`` (``pkgutil.extend_path``) over
every distribution's ``src/rb2``. import-linter's grimp finds a root package with
``importlib.util.find_spec``, which reads the spec without running ``__init__`` and so sees only
the core distribution's directory. Importing ``rb2`` first (it is lazy: nothing but its brand
constants loads) leaves the extended spec in ``sys.modules``, where ``find_spec`` reads it.

Run by ``mise run check`` and CI in place of a bare ``lint-imports``; arguments pass through.
"""

from __future__ import annotations

import sys

import rb2  # noqa: F401 - see above
from importlinter.cli import lint_imports_command

if __name__ == "__main__":
    sys.exit(lint_imports_command())
