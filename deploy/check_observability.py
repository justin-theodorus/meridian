"""Checks a running stack's traces, metrics and dashboards through Grafana, as an Operator does.

Usage, with GRAFANA_ADMIN_PASSWORD in the environment:
  check_observability.py <Grafana URL> stack <Order ID>       everything is scraped and shown
  check_observability.py <Grafana URL> no-secrets <Order ID>  none of the words on stdin is recorded
  check_observability.py <Grafana URL> lag <events>           the Ledger is this far behind
"""

import base64
import json
import os
import sys
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

TIMEOUT_SECONDS = 90
DASHBOARDS = Path(__file__).parent / "grafana" / "dashboards"
SCRAPED = {
    *("gateway", "gateway-relay", "ledger", "ledger-api", "simulator"),
    *("redpanda", "tempo", "prometheus"),
}
ORDER_PATH = [
    ("gateway", "POST /v1/accounts/{account_id}/orders"),
    ("gateway", "record FillReported"),
    ("gateway-relay", "publish fills"),
    ("ledger", "process fill_recorded"),
]


class Grafana:
    def __init__(self, url: str) -> None:
        self._url = url
        login = f"admin:{os.environ['GRAFANA_ADMIN_PASSWORD']}".encode()
        self._headers = {"Authorization": f"Basic {base64.b64encode(login).decode()}"}

    def get(self, path: str, **parameters: str) -> Any:
        query = f"?{urlencode(parameters)}" if parameters else ""
        request = Request(f"{self._url}{path}{query}", headers=self._headers)
        with urlopen(request, timeout=10) as response:
            return json.load(response)

    def status_without_sign_in(self, path: str) -> int:
        try:
            with urlopen(f"{self._url}{path}", timeout=10) as response:
                status: int = response.status
                return status
        except HTTPError as error:
            return error.code

    def query(self, expression: str) -> list[dict[str, Any]]:
        answer = self.get("/api/datasources/proxy/uid/prometheus/api/v1/query", query=expression)
        series: list[dict[str, Any]] = answer["data"]["result"]
        return series

    def order_traces(self, order_id: str) -> list[dict[str, Any]]:
        """Every trace that names the Order."""
        found = self.get(
            "/api/datasources/proxy/uid/tempo/api/search",
            q=f'{{span.meridian.order_id="{order_id}"}}',
        )
        return [
            self.get(f"/api/datasources/proxy/uid/tempo/api/traces/{quote(each['traceID'])}")
            for each in found.get("traces") or []
        ]


def wait_until(is_true: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + TIMEOUT_SECONDS
    problem = ""
    while time.monotonic() < deadline:
        try:
            if is_true():
                print(f"ok: {what}")
                return
        except HTTPError as error:
            problem = f": HTTP {error.code} {error.read().decode(errors='replace')[:500]}"
        time.sleep(1)
    sys.exit(f"observability: not true within {TIMEOUT_SECONDS} s: {what}{problem}")


def paths(trace: dict[str, Any]) -> list[list[tuple[str, str]]]:
    """The service and name of each span and those above it, from the top of the trace."""
    spans = {}
    for batch in trace["batches"]:
        [service] = [
            each["value"]["stringValue"]
            for each in batch["resource"]["attributes"]
            if each["key"] == "service.name"
        ]
        for scope in batch["scopeSpans"]:
            for span in scope["spans"]:
                spans[span["spanId"]] = ((service, span["name"]), span.get("parentSpanId"))

    def path_to(span_id: str) -> list[tuple[str, str]]:
        name, parent = spans[span_id]
        return [*(path_to(parent) if parent in spans else []), name]

    return [path_to(span_id) for span_id in spans]


def check_stack(grafana: Grafana, order_id: str) -> None:
    wait_until(
        lambda: {each["metric"]["job"] for each in grafana.query("up == 1")} == SCRAPED,
        "every service is scraped",
    )
    wait_until(
        lambda: any(ORDER_PATH in paths(trace) for trace in grafana.order_traces(order_id)),
        "one trace spans the Order from its submit to the Ledger",
    )
    boards = {path.stem: json.loads(path.read_text()) for path in DASHBOARDS.glob("*.json")}
    uids = {board["uid"] for board in boards.values()}
    wait_until(
        lambda: uids <= {each["uid"] for each in grafana.get("/api/search", type="dash-db")},
        "the dashboards are provisioned",
    )

    def has_data(expression: str) -> bool:
        return bool(grafana.query(expression))

    for panel in boards["services"]["panels"]:
        for target in panel["targets"]:
            expression = target["expr"].replace("$__rate_interval", "1m")
            wait_until(
                partial(has_data, expression),
                f"'{panel['title']}' {target['refId']} has data",
            )
    for path, expected in (("/metrics", 404), ("/api/search", 401)):
        status = grafana.status_without_sign_in(path)
        if status != expected:
            sys.exit(f"observability: Grafana answered {path} without a sign-in with {status}")


def check_no_secrets(grafana: Grafana, order_id: str, secrets: list[str]) -> None:
    if len(secrets) < 3:
        sys.exit("observability: expected the password, the API key and the session token")
    recorded = json.dumps([grafana.order_traces(order_id), grafana.query('{__name__=~".+"}')])
    if order_id not in recorded or "meridian_order_to_ack_seconds" not in recorded:
        sys.exit("observability: read no traces or metrics to look for secrets in")
    if any(secret in recorded for secret in secrets):
        sys.exit("observability: a trace or metric holds a secret")
    print("ok: no secret in the Order's traces or in any metric")


def check_lag(grafana: Grafana, events: int) -> None:
    wait_until(
        lambda: (
            [float(each["value"][1]) for each in grafana.query("meridian:consumer_lag:events")]
            == [events]
        ),
        f"the Ledger's consumer lag is {events}",
    )


def main() -> None:
    url, check, argument = sys.argv[1:]
    grafana = Grafana(url)
    match check:
        case "stack":
            check_stack(grafana, argument)
        case "no-secrets":
            check_no_secrets(grafana, argument, sys.stdin.read().split())
        case "lag":
            check_lag(grafana, int(argument))
        case _:
            sys.exit(__doc__)


if __name__ == "__main__":
    main()
