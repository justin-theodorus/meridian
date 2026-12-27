from datetime import timedelta
from enum import StrEnum
from typing import Annotated, cast

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from meridian.gateway._credentials import (
    MAX_PASSWORD_LENGTH,
    USERNAME_PATTERN,
    PasswordVerifier,
    SignInThrottle,
    hash_token,
    new_token,
)
from meridian.gateway._dependencies import (
    SESSION_COOKIE,
    Database,
    SessionToken,
    refuse_foreign_origin,
)
from meridian.gateway.settings import GatewaySettings

SESSION_LIFETIME = timedelta(hours=12)

router = APIRouter(
    prefix="/v1/sessions", tags=["sessions"], dependencies=[Depends(refuse_foreign_origin)]
)


class Role(StrEnum):
    USER = "user"
    OPERATOR = "operator"


class SignIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: Annotated[str, Field(pattern=USERNAME_PATTERN)]
    password: Annotated[SecretStr, Field(max_length=MAX_PASSWORD_LENGTH)]


class SignedIn(BaseModel):
    username: str
    role: Role


def _settings(request: Request) -> GatewaySettings:
    return cast(GatewaySettings, request.app.state.settings)


def _password_verifier(request: Request) -> PasswordVerifier:
    return cast(PasswordVerifier, request.app.state.password_verifier)


def _throttle(request: Request) -> SignInThrottle:
    return cast(SignInThrottle, request.app.state.sign_in_throttle)


@router.post("", status_code=status.HTTP_201_CREATED)
async def sign_in(
    body: SignIn,
    response: Response,
    database: Database,
    settings: Annotated[GatewaySettings, Depends(_settings)],
    verifier: Annotated[PasswordVerifier, Depends(_password_verifier)],
    throttle: Annotated[SignInThrottle, Depends(_throttle)],
) -> SignedIn:
    throttle.begin(body.username)
    async with database.transaction() as connection:
        cursor = await connection.execute(
            "SELECT id, username, role, password_hash FROM users WHERE username = %s",
            (body.username,),
        )
        user = await cursor.fetchone()
    # Checked outside a transaction: it is slow on purpose and would hold a connection.
    is_correct = await verifier.is_correct(
        body.password.get_secret_value(), None if user is None else user["password_hash"]
    )
    if user is None or not is_correct:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Wrong username or password")
    throttle.succeeded(body.username)

    token = new_token()
    async with database.transaction() as connection:
        await connection.execute(
            "DELETE FROM sessions WHERE user_id = %s AND expires_at <= now()", (user["id"],)
        )
        await connection.execute(
            "INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (%s, %s, now() + %s)",
            (hash_token(token), user["id"], SESSION_LIFETIME),
        )
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=int(SESSION_LIFETIME.total_seconds()),
        httponly=True,
        secure=settings.is_cookie_secure,
        samesite="strict",
    )
    return SignedIn(username=user["username"], role=user["role"])


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
async def sign_out(
    response: Response,
    database: Database,
    session_token: SessionToken,
    settings: Annotated[GatewaySettings, Depends(_settings)],
) -> None:
    if session_token is not None:
        async with database.transaction() as connection:
            await connection.execute(
                "DELETE FROM sessions WHERE token_hash = %s", (hash_token(session_token),)
            )
    response.delete_cookie(
        SESSION_COOKIE, httponly=True, secure=settings.is_cookie_secure, samesite="strict"
    )
