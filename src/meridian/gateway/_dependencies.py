"""What route handlers ask for: the database and the authenticated caller."""

from collections.abc import Awaitable
from typing import Annotated, cast
from urllib.parse import urlsplit

import anyio
from fastapi import Depends, HTTPException, Request, WebSocket, status
from fastapi.requests import HTTPConnection
from fastapi.security import APIKeyCookie, HTTPBearer
from fastapi.security.http import HTTPAuthorizationCredentials
from fastapi.security.utils import get_authorization_scheme_param

from meridian.gateway._credentials import hash_token
from meridian.gateway.database import (
    ApiKeyPrincipal,
    GatewayDatabase,
    Principal,
    SessionPrincipal,
)

SESSION_COOKIE = "meridian_session"

_session_cookie = APIKeyCookie(name=SESSION_COOKIE, auto_error=False)
_SAFE_METHODS = frozenset({"GET", "HEAD"})
_bearer = HTTPBearer(description="An Account's API key", auto_error=False)


def get_database(request: HTTPConnection) -> GatewayDatabase:
    return cast(GatewayDatabase, request.app.state.database)


Database = Annotated[GatewayDatabase, Depends(get_database)]
SessionToken = Annotated[str | None, Depends(_session_cookie)]


async def authenticate(
    request: Request,
    database: Database,
    session_token: SessionToken,
    bearer: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Principal:
    if request.method not in _SAFE_METHODS:
        _refuse_foreign_origin(request)
    api_key = None if bearer is None else bearer.credentials
    principal = await _find_principal(database, request, api_key, session_token)
    if principal is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return principal


async def authenticate_websocket(
    websocket: WebSocket, database: GatewayDatabase
) -> Principal | None:
    """Who opened the WebSocket, or None if its credentials are not, or no longer, valid."""
    # FastAPI's security schemes work only on HTTP requests.
    scheme, secret = get_authorization_scheme_param(websocket.headers.get("authorization"))
    api_key = secret if scheme.lower() == "bearer" and secret else None
    return await _find_principal(
        database, websocket, api_key, websocket.cookies.get(SESSION_COOKIE)
    )


async def authenticate_new_websocket(websocket: WebSocket, database: GatewayDatabase) -> Principal:
    """Who is opening the WebSocket. Refuses a browser's from another site, and strangers."""
    _refuse_foreign_origin(websocket)
    principal = await authenticate_websocket(websocket, database)
    if principal is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not authenticated")
    return principal


def _refuse_foreign_origin(connection: HTTPConnection) -> None:
    """Browsers let any page open a WebSocket or send a simple POST.

    They may add the session cookie to it, even a `SameSite=Strict` one if the page comes from
    another port of the same host.
    """
    origin = connection.headers.get("origin")
    if origin is None or "authorization" in connection.headers:
        return
    if urlsplit(origin).netloc.lower() != connection.headers.get("host", "").lower():
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not allowed from this origin")


async def until_disconnected(websocket: WebSocket, sending: Awaitable[None]) -> None:
    """Run `sending` until it is done or the client leaves. What the client sends is ignored."""

    async def wait_for_disconnect(sending_scope: anyio.CancelScope) -> None:
        while (await websocket.receive())["type"] != "websocket.disconnect":
            pass
        sending_scope.cancel()

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(wait_for_disconnect, tasks.cancel_scope)
        await sending
        tasks.cancel_scope.cancel()


async def _find_principal(
    database: GatewayDatabase,
    connection: HTTPConnection,
    api_key: str | None,
    session_token: str | None,
) -> Principal | None:
    # A request that presents an API key is never upgraded to a session by a cookie next to it.
    if "authorization" in connection.headers:
        return None if api_key is None else await _find_api_key(database, api_key)
    return None if session_token is None else await _find_session(database, session_token)


async def _find_api_key(database: GatewayDatabase, secret: str) -> ApiKeyPrincipal | None:
    key_hash = hash_token(secret)
    async with database.transaction(api_key_hash=key_hash) as connection:
        cursor = await connection.execute(
            "SELECT account_id FROM api_keys WHERE key_hash = %s AND revoked_at IS NULL",
            (key_hash,),
        )
        row = await cursor.fetchone()
    return None if row is None else ApiKeyPrincipal(account_id=row["account_id"])


async def _find_session(database: GatewayDatabase, token: str) -> SessionPrincipal | None:
    async with database.transaction() as connection:
        cursor = await connection.execute(
            "SELECT user_id FROM sessions WHERE token_hash = %s AND expires_at > now()",
            (hash_token(token),),
        )
        row = await cursor.fetchone()
    return None if row is None else SessionPrincipal(user_id=row["user_id"])


Caller = Annotated[Principal, Depends(authenticate)]


async def require_session(caller: Caller) -> SessionPrincipal:
    if not isinstance(caller, SessionPrincipal):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "An API key cannot do this; sign in instead")
    return caller


SignedInUser = Annotated[SessionPrincipal, Depends(require_session)]
