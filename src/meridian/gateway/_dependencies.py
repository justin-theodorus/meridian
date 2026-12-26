"""What route handlers ask for: the database and the authenticated caller."""

from typing import Annotated, cast

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import APIKeyCookie, HTTPBearer
from fastapi.security.http import HTTPAuthorizationCredentials

from meridian.gateway._credentials import hash_token
from meridian.gateway.database import (
    ApiKeyPrincipal,
    GatewayDatabase,
    Principal,
    SessionPrincipal,
)

SESSION_COOKIE = "meridian_session"

_session_cookie = APIKeyCookie(name=SESSION_COOKIE, auto_error=False)
_bearer = HTTPBearer(description="An Account's API key", auto_error=False)


def get_database(request: Request) -> GatewayDatabase:
    return cast(GatewayDatabase, request.app.state.database)


Database = Annotated[GatewayDatabase, Depends(get_database)]
SessionToken = Annotated[str | None, Depends(_session_cookie)]


async def authenticate(
    request: Request,
    database: Database,
    session_token: SessionToken,
    bearer: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Principal:
    principal: Principal | None = None
    # A request that presents an API key is never upgraded to a session by a cookie next to it.
    if "authorization" in request.headers:
        if bearer is not None:
            principal = await _find_api_key(database, bearer.credentials)
    elif session_token is not None:
        principal = await _find_session(database, session_token)
    if principal is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return principal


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
