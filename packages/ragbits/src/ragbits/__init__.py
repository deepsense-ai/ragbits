"""ragbits — wrap an agent, serve it over AG-UI.

The public surface is re-exported from :mod:`rb2.serve`, so application code needs one import:

    import rb2

    app = rb2.create_app()

    @app.agent(name="my_agent")
    async def my_agent(user_input, agui_history, agent_history, user_context, settings):
        ...yield framework-native events...

    app.run()
"""

from ._brand import BRAND, BRAND_DISPLAY, EVENT_NAMESPACE
from .serve import *  # noqa: F401,F403 — the serve surface IS the package surface
from .serve import __all__ as _serve_all

__all__ = ["BRAND", "BRAND_DISPLAY", "EVENT_NAMESPACE", *_serve_all]
