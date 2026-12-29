"""What the harness does to a running stack, wherever its services run."""

import asyncio
import logging
import time
from abc import ABC, abstractmethod
from collections.abc import Iterable
from datetime import datetime
from typing import ClassVar

COMMAND_TIMEOUT_SECONDS = 60
HEALTHY_TIMEOUT_SECONDS = 120
_POLL_SECONDS = 0.2

logger = logging.getLogger(__name__)


class StackError(Exception):
    """The stack is not as the run needs it, or Docker refused a command."""


class Stack(ABC):
    """A stack of which only services that ran at the start are ever broken."""

    replaces_what_was_killed: ClassVar[bool]
    """Whether a killed service comes back by itself, at once."""

    def __init__(self, services: Iterable[str]) -> None:
        self._services = tuple(services)
        self._broken: set[str] = set()

    async def kill(self, service: str) -> None:
        """SIGKILL, with nothing in between."""
        self._broken.add(service)
        await self._kill(service)
        logger.info("Killed %s", service)

    async def pause(self, service: str) -> None:
        """Freeze every process of it, and keep its connections open."""
        self._broken.add(service)
        await self._pause(service)
        logger.info("Froze %s", service)

    async def restart(self, service: str) -> None:
        """Stop it in an orderly way and start it again."""
        self._broken.add(service)
        await self._restart(service)
        logger.info("Restarted %s", service)

    @abstractmethod
    async def repair(self, service: str) -> None:
        """Have the service run again, whatever was done to it, without waiting for its health."""

    async def repair_all(self) -> None:
        """Repair what this run broke, and wait until all of the stack is healthy.

        A service that cannot be repaired does not keep the others from it.
        """
        failures = []
        for service in sorted(self._broken):
            try:
                await self.repair(service)
            except StackError as error:
                failures.append(f"{service}: {error}")
        if failures:
            raise StackError(f"could not repair {'; '.join(failures)}")
        for service in self._services:
            await self.wait_until_healthy(service)

    async def wait_until_healthy(self, service: str) -> None:
        deadline = time.monotonic() + HEALTHY_TIMEOUT_SECONDS
        while (ailment := await self._ailment(service)) is not None:
            if time.monotonic() > deadline:
                raise StackError(f"{service} is {ailment}, not healthy")
            await asyncio.sleep(_POLL_SECONDS)

    @abstractmethod
    async def ended_at(self, service: str) -> datetime:
        """When the service last stopped running, by the clock of the machine it runs on."""

    @abstractmethod
    async def execute(
        self,
        service: str,
        *command: str,
        stdin: str = "",
        timeout_seconds: float = COMMAND_TIMEOUT_SECONDS,
    ) -> str:
        """Run a command in the service's container and return what it prints."""

    @abstractmethod
    async def address(self, service: str, port: int) -> str:
        """The host and port at which the host reaches a port of the service."""

    @abstractmethod
    async def _kill(self, service: str) -> None: ...

    @abstractmethod
    async def _pause(self, service: str) -> None: ...

    @abstractmethod
    async def _restart(self, service: str) -> None: ...

    @abstractmethod
    async def _ailment(self, service: str) -> str | None:
        """What keeps the service from being healthy, if anything does."""


async def docker(
    *arguments: str, stdin: str = "", timeout_seconds: float = COMMAND_TIMEOUT_SECONDS
) -> str:
    process = await asyncio.create_subprocess_exec(
        "docker",
        *arguments,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(timeout_seconds):
            output, errors = await process.communicate(stdin.encode())
    except TimeoutError:
        raise StackError(f"docker {arguments[0]} did not end in time") from None
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode:
        raise StackError(f"docker {arguments[0]} failed: {errors.decode().strip()}")
    return output.decode()
