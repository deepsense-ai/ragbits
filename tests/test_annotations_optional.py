"""``rb2-annotations`` is an optional dependency: the serve layer imports and runs without it.

Since the pivot the annotation *wiring* lives in the distribution itself
(``rb2.annotations.serve`` — a serve extension the app enables with ``app.use(annotations(...))``),
so core carries no annotation code at all. The contract to pin is simply that ``import rb2`` and
building an app work with the package absent.

The package now declares a ``rb2.extensions`` entry point, so an *installed* one is discovered and
on (inert until a dimension is registered). That does not weaken this contract — an absent package
declares no entry point, so there is nothing to discover — but it does mean the absence has to be
proved with discovery out of the way, which the explicit ``extensions={}`` below does.

The absence is simulated in a subprocess with a real import-blocking finder — the honest proof,
since the package IS installed in this workspace.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap


def test_core_imports_and_builds_without_the_package():
    """In a fresh interpreter with ``rb2.annotations`` blocked at import: ``import rb2`` works
    and an app (with no annotations extension) builds its FastAPI surface."""
    script = textwrap.dedent(
        """
        import sys
        import importlib.abc

        class _Block(importlib.abc.MetaPathFinder):
            def find_spec(self, name, path, target=None):
                if name == "rb2.annotations" or name.startswith("rb2.annotations."):
                    raise ImportError("rb2-annotations blocked for test")
                return None

        sys.meta_path.insert(0, _Block())
        sys.modules.pop("rb2.annotations", None)

        import rb2  # must not raise

        app = rb2.create_app()  # building an app without the extension is unaffected
        app.fastapi(extensions={})  # and so is constructing the FastAPI surface
        print("BUILT")
        """
    )
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert "BUILT" in result.stdout


def test_extension_validates_annotator_instances():
    """The extension factory is the opt-in boundary: a bare classify callable — the natural
    mistake with the ``**kwargs`` API — is rejected at registration, not deep on the turn path."""
    import pytest
    from rb2.annotations.serve import annotations

    with pytest.raises(TypeError, match="must be an annotations.Annotator"):
        annotations(topic=object())
