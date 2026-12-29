"""The load test's Accounts and their API keys, made through the gateway's API and kept in a file.

Every Account is routed to the Simulator, so nothing here can reach the testnet.
"""

import asyncio
import os
import stat
import subprocess
from collections.abc import Sequence
from pathlib import Path
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, SecretStr, field_serializer

SPARE_ACCOUNTS = 1
"""For the Bot that breaks its submit limit on purpose, besides those that are measured."""
_VENUE = "simulator"
_AT_ONCE = 4
_SAVE_EVERY = 100
_TIMEOUT_SECONDS = 30


class AccountsFileError(Exception):
    """The file cannot be used, or belongs to another stack."""


class BotAccount(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: UUID
    api_key: SecretStr

    @field_serializer("api_key", when_used="json")
    def _reveal(self, api_key: SecretStr) -> str:
        return api_key.get_secret_value()


class _AccountsFile(BaseModel):
    accounts: list[BotAccount]


def load_accounts(path: Path) -> list[BotAccount]:
    try:
        with path.open("rb") as file:
            if os.fstat(file.fileno()).st_mode & (stat.S_IRWXG | stat.S_IRWXO):
                raise AccountsFileError(f"{path} holds API keys and others can read it: chmod 600")
            content = file.read()
    except FileNotFoundError:
        raise AccountsFileError(f"{path} does not exist; run `provision` first") from None
    try:
        return _AccountsFile.model_validate_json(content).accounts
    except ValueError:
        # Without its cause, which quotes the file.
        raise AccountsFileError(f"{path} is not a file of Accounts") from None


def save_accounts(path: Path, accounts: Sequence[BotAccount]) -> None:
    """Replace the file as a whole, so that a crash never loses the keys it had."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(f"{path.name}.partial")
    partial.unlink(missing_ok=True)
    descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        file.write(_AccountsFile(accounts=list(accounts)).model_dump_json(indent=1) + "\n")
    partial.replace(path)


def refuse_tracked_path(path: Path) -> None:
    """Raise if the file would be in a Git repository that does not ignore it."""
    path = path.absolute()
    directory = next(parent for parent in path.parents if parent.is_dir())
    try:
        check = subprocess.run(
            ["git", "-C", str(directory), "check-ignore", "--quiet", str(path)],
            capture_output=True,
            check=False,
        )
    except FileNotFoundError:
        return
    # 0 is ignored, 128 outside of any repository.
    if check.returncode == 1:
        raise AccountsFileError(f"git does not ignore {path}, which would hold API keys")


async def provision(
    gateway_url: str, username: str, password: str, bots: int, path: Path
) -> list[BotAccount]:
    """Bring the User up to `bots` Accounts and the spare one, each with a key in the file.

    Repeating it adds only what is missing. An Account whose key was lost gets a new one.
    """
    wanted = bots + SPARE_ACCOUNTS
    accounts = load_accounts(path) if path.exists() else []
    async with await _sign_in(gateway_url, username, password) as http:
        listed = (await http.get("/v1/accounts")).raise_for_status().json()
        owned = [UUID(each["id"]) for each in listed if each["venue"] == _VENUE]
        saved = {account.id for account in accounts}
        if not saved <= set(owned):
            raise AccountsFileError(
                f"{path} has Accounts that {username} does not own at this gateway. It is from "
                "another stack: name another file, or delete it if that stack is gone"
            )
        without_key = [account_id for account_id in owned if account_id not in saved]
        limit = asyncio.Semaphore(_AT_ONCE)

        async def add() -> BotAccount:
            async with limit:
                account_id = without_key.pop() if without_key else await _create_account(http)
                created = await http.post(f"/v1/accounts/{account_id}/api-keys")
                return BotAccount(
                    id=account_id, api_key=created.raise_for_status().json()["secret"]
                )

        while (missing := wanted - len(accounts)) > 0:
            batch = await asyncio.gather(*(add() for _ in range(min(missing, _SAVE_EVERY))))
            accounts = [*accounts, *batch]
            save_accounts(path, accounts)
    return accounts


async def _create_account(http: httpx.AsyncClient) -> UUID:
    response = await http.post("/v1/accounts", json={"venue": _VENUE})
    return UUID(response.raise_for_status().json()["id"])


async def _sign_in(gateway_url: str, username: str, password: str) -> httpx.AsyncClient:
    # Never through a proxy from the environment, which would see the password and every key.
    async with httpx.AsyncClient(
        base_url=gateway_url, timeout=_TIMEOUT_SECONDS, trust_env=False
    ) as http:
        response = await http.post(
            "/v1/sessions", json={"username": username, "password": password}
        )
    if response.status_code == httpx.codes.UNAUTHORIZED:
        raise AccountsFileError(f"the gateway does not know {username} with this password")
    response.raise_for_status()
    # As a plain header, because a cookie jar keeps a Secure cookie from http, also to this machine.
    cookies = "; ".join(f"{name}={value}" for name, value in response.cookies.items())
    return httpx.AsyncClient(
        base_url=gateway_url,
        headers={"Cookie": cookies},
        timeout=_TIMEOUT_SECONDS,
        trust_env=False,
    )
