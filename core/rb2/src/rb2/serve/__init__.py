"""rb2.serve — the HTTP API over the runtime.

The FastAPI app factory, its lifespan, the :class:`RagbitsApp` application object and the HTTP
endpoints any deployment serves (``/api/conversations``, ``/blobs``, ``/health``). Features that
not every deployment wants — sharing, feedback, sign-in — are extensions, and mount their own
routes. The turn lifecycle and every seam live one layer down in ``rb2.core``,
which never imports a web framework; the public application surface (``rb2.create_app()``,
``rb2.emit_artifact``, ...) is assembled in :mod:`ragbits` itself.

See ``core/rb2/README.md`` for the design decisions.
"""

from __future__ import annotations

from .application import RagbitsApp, UIConfig, create_app
from .feature_plan import FeatureDecision, FeaturePlan
from .mounts import LifespanFactory, Mount, StaticSite

__all__ = [
    "FeatureDecision",
    "FeaturePlan",
    "LifespanFactory",
    "Mount",
    "RagbitsApp",
    "StaticSite",
    "UIConfig",
    "create_app",
]
