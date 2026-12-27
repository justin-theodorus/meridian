"""Serves the dashboard's build on the gateway's own origin.

So the session cookie stays `SameSite=Strict` and the streams stay open to their own origin only.
The dashboard keeps its place in the URL's fragment, so every path but its files is still a 404.
"""

from pathlib import Path

from fastapi import FastAPI, status
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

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
    # They load scripts from elsewhere, which the page's policy would block.
    api_docs = {app.docs_url, app.redoc_url, app.swagger_ui_oauth2_redirect_url}
    app.add_middleware(_DashboardHeaders, excluded_paths=api_docs)


class _DashboardHeaders:
    def __init__(self, app: ASGIApp, excluded_paths: set[str | None]) -> None:
        self._app = app
        self._excluded_paths = excluded_paths

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in self._excluded_paths:
            await self._app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if (
                message["type"] == "http.response.start"
                and message["status"] < status.HTTP_400_BAD_REQUEST
            ):
                headers = MutableHeaders(scope=message)
                # By content, because paths such as `//` lead to the page too.
                if headers.get("content-type", "").startswith("text/html"):
                    headers.update(_PAGE_HEADERS)
                elif scope["path"].startswith(_ASSETS_PATH):
                    headers.update(_ASSET_HEADERS)
            await send(message)

        await self._app(scope, receive, send_with_headers)
