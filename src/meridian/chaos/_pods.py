"""The stack of `deploy/kind/stack.sh`, whose services are pods in a kind cluster of one node.

Everything runs inside the node, through the Docker CLI: `kubectl` with the node's own credentials,
so that no kubeconfig of this machine can point a run at another cluster, and the signals.
"""

import json
import logging
from collections.abc import Collection
from datetime import datetime
from typing import Any, Literal, Self

from meridian.chaos._stack import COMMAND_TIMEOUT_SECONDS, Stack, StackError, docker

_NAMESPACE = "meridian"
_KUBECTL = (
    *("kubectl", "--kubeconfig", "/etc/kubernetes/admin.conf"),
    *("--namespace", _NAMESPACE),
)
_END_POD = f"""
container=$1 pod=$2 how=$3
delete() {{ {" ".join(_KUBECTL)} delete pod --wait=false "$@" "$pod" >&2; }}
pid=$(crictl inspect --output go-template --template '{{{{.info.pid}}}}' "$container")
# Zero would be every process of this script.
[ "$pid" -gt 0 ]
if [ "$how" = kill ]; then kill -KILL "$pid"; else delete; fi
while [ -e "/proc/$pid" ]; do sleep 0.01; done
date --utc +%FT%T.%6NZ
# Before the kubelet starts the container again in the same pod.
[ "$how" != kill ] || delete --grace-period=1
"""
"""Ends a pod's only container and prints when it had ended."""
_CTR = "ctr --namespace k8s.io tasks"
_RESUME = f"""
tasks=$({_CTR} list)
if grep --quiet "^$1 .*PAUSED" <<<"$tasks"; then {_CTR} resume "$1"; fi
"""

logger = logging.getLogger(__name__)


class PodStack(Stack):
    """A killed service is a killed pod: its processes die by SIGKILL, then the pod is deleted.

    Never by a forced deletion, which frees the pod's name while it may still run. A second gateway
    or Simulator could then start beside the first (ADR 0022).
    """

    replaces_what_was_killed = True

    def __init__(self, node: str, services: Collection[str]) -> None:
        super().__init__(services)
        self._node = node
        self._ended_at: dict[str, datetime] = {}
        self._frozen: dict[str, str] = {}
        """The containers this run froze, by service."""

    @classmethod
    async def find(cls, cluster: str, services: Collection[str]) -> Self:
        """Find the cluster's node. Raises StackError unless each service has one running pod."""
        found = await docker(
            *("ps", "--quiet", "--no-trunc", "--filter", "status=running"),
            *("--filter", f"label=io.x-k8s.kind.cluster={cluster}"),
        )
        nodes = found.split()
        if len(nodes) != 1:
            raise StackError(f"the kind cluster {cluster} has {len(nodes)} running nodes, not one")
        stack = cls(nodes[0], services)
        for service in services:
            if (ailment := await stack._ailment(service)) is not None:
                raise StackError(f"in the kind cluster {cluster}, {service} is {ailment}")
        return stack

    async def repair(self, service: str) -> None:
        """Let it go on if it was frozen. Kubernetes repairs everything else by itself."""
        if (container := self._frozen.get(service)) is None:
            return
        await self._in_node("bash", "-euc", _RESUME, "bash", container)
        del self._frozen[service]
        logger.info("%s runs again", service)

    async def ended_at(self, service: str) -> datetime:
        return self._ended_at[service]

    async def execute(
        self,
        service: str,
        *command: str,
        stdin: str = "",
        timeout_seconds: float = COMMAND_TIMEOUT_SECONDS,
    ) -> str:
        name = (await self._pod(service))["metadata"]["name"]
        return await self._in_node(
            *(*_KUBECTL, "exec", "--stdin", name, "--", *command),
            stdin=stdin,
            timeout_seconds=timeout_seconds,
        )

    async def address(self, service: str, port: int) -> str:
        services = json.loads(await self._kubectl("get", "services", "--output", "json"))["items"]
        node_ports = [
            each["nodePort"]
            for found in services
            if found["spec"].get("selector") == _labels(service)
            for each in found["spec"]["ports"]
            if each["port"] == port and "nodePort" in each
        ]
        if len(node_ports) != 1:
            raise StackError(f"port {port} of {service} is not reachable from outside the cluster")
        return (await docker("port", self._node, f"{node_ports[0]}/tcp")).splitlines()[0]

    async def _kill(self, service: str) -> None:
        await self._end(service, "kill")

    async def _pause(self, service: str) -> None:
        container = _container(await self._pod(service))
        # Noted first, because a command that fails may still have frozen it.
        self._frozen[service] = container
        await self._in_node(*_CTR.split(), "pause", container)

    async def _restart(self, service: str) -> None:
        await self._end(service, "stop")

    async def _end(self, service: str, how: Literal["kill", "stop"]) -> None:
        pod = await self._pod(service)
        ended_at = await self._in_node(
            *("bash", "-euc", _END_POD, "bash", _container(pod), pod["metadata"]["name"], how)
        )
        self._ended_at[service] = datetime.fromisoformat(ended_at.strip())

    async def _ailment(self, service: str) -> str | None:
        pods = await self._pods(service)
        if len(pods) != 1:
            return f"{len(pods)} pods"
        status = pods[0]["status"]
        conditions = {each["type"]: each["status"] for each in status.get("conditions", [])}
        if conditions.get("Ready") == "True":
            return None
        return f"{status['phase']} and not ready"

    async def _pod(self, service: str) -> dict[str, Any]:
        pods = await self._pods(service)
        if len(pods) != 1:
            raise StackError(f"{service} has {len(pods)} pods, not one")
        return pods[0]

    async def _pods(self, service: str) -> list[dict[str, Any]]:
        """Its pods that are not on their way out."""
        [(label, value)] = _labels(service).items()
        answer = await self._kubectl(
            *("get", "pods", "--selector", f"{label}={value}", "--output", "json")
        )
        return [
            pod for pod in json.loads(answer)["items"] if "deletionTimestamp" not in pod["metadata"]
        ]

    async def _kubectl(self, *arguments: str) -> str:
        return await self._in_node(*_KUBECTL, *arguments)

    async def _in_node(
        self, *command: str, stdin: str = "", timeout_seconds: float = COMMAND_TIMEOUT_SECONDS
    ) -> str:
        return await docker(
            *("exec", "--interactive", self._node, *command),
            stdin=stdin,
            timeout_seconds=timeout_seconds,
        )


def _labels(service: str) -> dict[str, str]:
    return {"app.kubernetes.io/name": service}


def _container(pod: dict[str, Any]) -> str:
    """The ID of its only container."""
    [status] = pod["status"]["containerStatuses"]
    container_id: str = status["containerID"]
    return container_id.removeprefix("containerd://")
