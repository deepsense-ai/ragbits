"""``python -m rb2.serve`` — run the unified AG-UI server."""

import uvicorn

from rb2.core.config import serve_bind_kwargs, serve_shutdown_kwargs

if __name__ == "__main__":
    uvicorn.run("rb2.serve.app:app", **serve_bind_kwargs(), **serve_shutdown_kwargs())
