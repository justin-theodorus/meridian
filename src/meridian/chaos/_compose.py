"""A Docker Compose project, broken and repaired through the Docker CLI.

Containers are found by the labels Compose gives them, so neither its files nor its settings are
needed here. Only containers that ran at the start are ever touched, and none is ever created.
"""

import json
import logging
from collections.abc import Collection
from datetime import datetime
from typing import Any, Self

from meridian.chaos._stack import COMMAND_TIMEOUT_SECONDS, Stack, StackError, docker

logger = logging.getLogger(__name__)


class ComposeStack(Stack):
    # Docker does not start a container again that was killed with `docker kill`.
    replaces_what_was_killed = False

    def __init__(self, containers: dict[str, str]) -> None:
        super().__init__(containers)
        self._containers = containers

    @classmethod
    async def find(cls, project: str, services: Collection[str]) -> Self:
        """Find the project's running containers. Raises StackError unless each service has one."""
        containers = {}
        for service in services:
            found = await docker(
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

    async def repair(self, service: str) -> None:
        state = await self._state(service)
        if state["Paused"]:
            await docker("unpause", self._containers[service])
        elif not state["Running"]:
            await docker("start", self._containers[service])
        else:
            return
        logger.info("%s runs again", service)

    async def ended_at(self, service: str) -> datetime:
        return datetime.fromisoformat((await self._state(service))["FinishedAt"])

    async def execute(
        self,
        service: str,
        *command: str,
        stdin: str = "",
        timeout_seconds: float = COMMAND_TIMEOUT_SECONDS,
    ) -> str:
        return await docker(
            *("exec", "--interactive", self._containers[service], *command),
            stdin=stdin,
            timeout_seconds=timeout_seconds,
        )

    async def address(self, service: str, port: int) -> str:
        published = await docker("port", self._containers[service], f"{port}/tcp")
        return published.splitlines()[0].replace("0.0.0.0", "127.0.0.1")

    async def _kill(self, service: str) -> None:
        await docker("kill", self._containers[service])

    async def _pause(self, service: str) -> None:
        await docker("pause", self._containers[service])

    async def _restart(self, service: str) -> None:
        await docker("restart", self._containers[service])

    async def _ailment(self, service: str) -> str | None:
        state = await self._state(service)
        # A service without a health check only has to run.
        health = state.get("Health", {}).get("Status", "healthy")
        if state["Running"] and not state["Paused"] and health == "healthy":
            return None
        return f"{state['Status']} and {health}"

    async def _state(self, service: str) -> dict[str, Any]:
        state: dict[str, Any] = json.loads(
            await docker("inspect", "--format", "{{json .State}}", self._containers[service])
        )
        return state
