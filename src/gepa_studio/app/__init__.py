"""Local studio application (contract B §4.2–§4.4).

Public entry points:

- ``create_app(...)`` — FastAPI application factory (security middleware,
  task/run/provider/connection endpoints, static-from-root);
- ``python -m gepa_studio.app [--port 8765] [--demo]`` — CLI launcher that
  binds uvicorn to 127.0.0.1 ONLY, with a Russian message on a busy port.

The workstream does NOT create app/static (workstream C owns the frontend);
GET / serves static/index.html when it exists, otherwise a Russian stub page.
"""

from .main import AppContext, create_app

__all__ = ["AppContext", "create_app"]
