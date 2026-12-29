"""One Docker Compose project, broken and repaired through the Docker CLI.

Containers are found by the labels Compose gives them, so neither its files nor its settings are
needed here. Only containers that ran at the start are ever touched, and none is ever created.
"""

import asyncio
import json
import logging
import time
from collections.abc import Collection
from datetime import datetime
from typing import Any, Self

_COMMAND_TIMEOUT_SECONDS = 60
HEALTHY_TIMEOUT_SECONDS = 120
_POLL_SECONDS = 0.2

logger = logging.getLogger(__name__)


class StackError(Exception):
    """The stack is not as the run needs it, or Docker refused a command."""


class Stack:
    def __init__(self, containers: dict[str, str]) -> None:
        self._containers = containers
        self._broken: set[str] = set()

    @classmethod
    async def find(cls, project: str, services: Collection[str]) -> Self:
        """Find the project's running containers. Raises StackError unless each service has one."""
        containers = {}
        for service in services:
            found = await _docker(
                *("ps", "--quiet", "--no-trunc", "--filter", "status=running"),
                *("--filter", f"label=com.docker.compose.project={project}"),
                *("--filter", f"label=com.docker.compose.service={service}"),
                *("--filter", "label=com.docker.compose.oneoff=False"),
            )
            ids = found.split()
            if len(ids) != 1:
                raise StackError(
                    f"the Compose project {project} has {len(ids)} running containers of the "
                    f"service {service}, not one"
                )
            containers[service] = ids[0]
        return cls(containers)

    async def kill(self, service: str) -> None:
        """SIGKILL. Docker does not start a container again that was killed this way."""
        self._broken.add(service)
        await _docker("kill", self._containers[service])
        logger.info("Killed %s", service)

    async def pause(self, service: str) -> None:
        """Freeze every process of it, and keep its connections open."""
        self._broken.add(service)
        await _docker("pause", self._containers[service])
        logger.info("Froze %s", service)

    async def ended_at(self, service: str) -> datetime:
        """When the service last stopped running, by the clock of the machine it runs on."""
        return datetime.fromisoformat((await self._state(service))["FinishedAt"])

    async def restart(self, service: str) -> None:
        self._broken.add(service)
        await _docker("restart", self._containers[service])
        logger.info("Restarted %s", service)

    async def repair(self, service: str) -> None:
        """Have the service run again, whatever was done to it, without waiting for its health."""
        state = await self._state(service)
        if state["Paused"]:
            await _docker("unpause", self._containers[service])
        elif not state["Running"]:
            await _docker("start", self._containers[service])
        else:
            return
        logger.info("%s runs again", service)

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
        for service in self._containers:
            await self.wait_until_healthy(service)

    async def wait_until_healthy(self, service: str) -> None:
        deadline = time.monotonic() + HEALTHY_TIMEOUT_SECONDS
        while True:
            state = await self._state(service)
            # A service without a health check only has to run.
            health = state.get("Health", {}).get("Status", "healthy")
            if state["Running"] and not state["Paused"] and health == "healthy":
                return
            if time.monotonic() > deadline:
                raise StackError(f"{service} is {state['Status']} and {health}, not healthy")
            await asyncio.sleep(_POLL_SECONDS)

    async def execute(
        self,
        service: str,
        *command: str,
        stdin: str = "",
        timeout_seconds: float = _COMMAND_TIMEOUT_SECONDS,
    ) -> str:
        """Run a command in the service's container and return what it prints."""
        return await _docker(
            *("exec", "--interactive", self._containers[service], *command),
            stdin=stdin,
            timeout_seconds=timeout_seconds,
        )

    async def _state(self, service: str) -> dict[str, Any]:
        state: dict[str, Any] = json.loads(
            await _docker("inspect", "--format", "{{json .State}}", self._containers[service])
        )
        return state

    async def address(self, service: str, port: int) -> str:
        """The host and port at which the host reaches a port of the service."""
        published = await _docker("port", self._containers[service], f"{port}/tcp")
        return published.splitlines()[0].replace("0.0.0.0", "127.0.0.1")


async def _docker(
    *arguments: str, stdin: str = "", timeout_seconds: float = _COMMAND_TIMEOUT_SECONDS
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
