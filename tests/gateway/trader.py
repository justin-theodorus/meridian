from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from httpx2 import Response

from meridian.gateway.venue import VenueOrderRef

LIMIT_BUY = {
    "symbol": "BTCUSDT",
    "side": "BUY",
    "type": "LIMIT",
    "price": "60000",
    "quantity": "1.5",
}
MARKET_SELL = {"symbol": "ETHUSDT", "side": "SELL", "type": "MARKET", "quantity": "2"}


@dataclass(frozen=True)
class Trader:
    """A User's client together with one of their Accounts."""

    client: TestClient
    account_id: str

    @property
    def orders_url(self) -> str:
        return f"/v1/accounts/{self.account_id}/orders"

    def submit(self, body: dict[str, Any] | None = None, *, key: str | None = None) -> Response:
        return self.client.post(
            self.orders_url,
            json=body or LIMIT_BUY,
            headers={"Idempotency-Key": key or str(uuid4())},
        )

    def place(self, body: dict[str, Any] | None = None) -> VenueOrderRef:
        """Submit an Order the Venue acknowledges, and return how the Venue knows it."""
        response = self.submit(body)
        assert response.status_code == 201, response.text
        return self.ref(response.json()["id"])

    def ref(self, order_id: str) -> VenueOrderRef:
        return VenueOrderRef(UUID(self.account_id), order_id)

    def cancel(self, ref: VenueOrderRef) -> Response:
        return self.client.delete(f"{self.orders_url}/{ref.venue_client_order_id}")

    def list(self, **filters: Any) -> list[dict[str, Any]]:
        response = self.client.get(self.orders_url, params=filters)
        assert response.status_code == 200, response.text
        orders: list[dict[str, Any]] = response.json()
        return orders

    def order(self, ref: VenueOrderRef) -> dict[str, Any]:
        [order] = [order for order in self.list() if order["id"] == ref.venue_client_order_id]
        return order

    def progress(self, ref: VenueOrderRef) -> tuple[str, str]:
        order = self.order(ref)
        return order["status"], order["filled_quantity"]
