"""Serves the dashboard's build on the gateway's own origin.

So the session cookie stays `SameSite=Strict` and the streams stay open to their own origin only.
The dashboard keeps its place in the URL's fragment, so every path but its files is still a 404.
"""

from pathlib import Path

from fastapi import FastAPI, status
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_PAGE_PATHS = ("/", "/index.html")
_ASSETS_PATH = "/assets/"
_PAGE_HEADERS = {
    "Cache-Control": "no-cache",
    # The component library adds style elements for scroll locking.
    "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; "
    "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
}
# Vite puts a hash of the content in their names.
_ASSET_HEADERS = {
    "Cache-Control": "public, max-age=31536000, immutable",
    "X-Content-Type-Options": "nosniff",
}


def serve_dashboard(app: FastAPI, directory: Path) -> None:
    if not (directory / "index.html").is_file():
        raise ValueError(f"the dashboard directory {directory} has no index.html")
    app.frontend("/", directory=directory, fallback=None)
    app.add_middleware(_DashboardHeaders)


class _DashboardHeaders:
    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        headers = _headers_for(scope["path"]) if scope["type"] == "http" else None
        if headers is None:
            await self._app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if (
                message["type"] == "http.response.start"
                and message["status"] < status.HTTP_400_BAD_REQUEST
            ):
                MutableHeaders(scope=message).update(headers)
            await send(message)

        await self._app(scope, receive, send_with_headers)


def _headers_for(path: str) -> dict[str, str] | None:
    if path in _PAGE_PATHS:
        return _PAGE_HEADERS
    return _ASSET_HEADERS if path.startswith(_ASSETS_PATH) else None
