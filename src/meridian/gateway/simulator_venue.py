"""The live Simulator as a Venue, spoken to over HTTP."""

import time
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import Protocol, Self

import httpx

from meridian.gateway.venue import (
    CancelReported,
    ExpiryReported,
    FillReported,
    Symbol,
    UnknownOrderError,
    VenueOrder,
    VenueOrderRef,
    VenueRejectedError,
    VenueUpdate,
)
from meridian.marketdata import Side
from meridian.simulator.messages import (
    ORDER_NOT_FOUND,
    ExpireUpdate,
    FillUpdate,
    OrderNotFound,
    OrderUpdate,
    Rejection,
    SubmitRequest,
    UpdateBatch,
)

_TIMEOUT_SECONDS = 10
_POLL_SECONDS = 20
# The address of a pod that was replaced does not answer, and until a poll gives up on it no fill
# arrives. Long enough to send a lost first packet again.
_CONNECT_SECONDS = 2
# Less than the 5 seconds after which uvicorn closes an idle connection, so that no submit is sent
# on one that is closing.
_KEEPALIVE_SECONDS = 2
_SAVE_SECONDS = 1.0
"""Between two saves of the cursor. A restart repeats what came after the last one."""


@dataclass(frozen=True, slots=True)
class TapePosition:
    cursor: int
    """Every update up to this Tape offset is dealt with."""
    tape_id: int | None
    """None if the Simulator did not say."""


class CursorStore(Protocol):
    """Where the cursor survives a restart of the gateway."""

    async def load(self) -> TapePosition | None: ...

    async def save(self, position: TapePosition) -> None: ...


class WrongTapeError(Exception):
    """The Simulator's Tape is not the one the cursor is of, so updates may be missing."""


class SimulatorVenue:
    """Implements `VenueAdapter`.

    A submit is safe to repeat here, because the Simulator never takes a Venue client order ID
    twice. A lookup that finds nothing also shuts out every submit sent before it.
    """

    def __init__(self, base_url: str, cursors: CursorStore | None = None) -> None:
        # Open polls and submits would otherwise share httpx's limit of 100 connections.
        limits = httpx.Limits(
            max_connections=None,
            max_keepalive_connections=100,
            keepalive_expiry=_KEEPALIVE_SECONDS,
        )
        # Never through a proxy from the environment, which could deliver a submit late (ADR 0011).
        self._http = httpx.AsyncClient(
            base_url=base_url, timeout=_TIMEOUT_SECONDS, limits=limits, trust_env=False
        )
        self._lookup_ids: dict[VenueOrderRef, str] = {}
        """Orders the Simulator said it lacks, with what a submit of them now has to carry."""
        self._cursors = cursors
        self._position: TapePosition | None = None
        self._saved: TapePosition | None = None
        self._saved_at = float("-inf")
        self._waiting_since: float | None = None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self._http.aclose()

    async def submit(self, order: VenueOrder) -> None:
        request = SubmitRequest(
            symbol=order.symbol,
            side=Side(order.side),
            type=order.type,
            time_in_force=order.time_in_force,
            price=order.price,
            quantity=order.quantity,
            lookup_id=self._lookup_ids.get(order.ref),
        )
        response = await self._http.put(_path(order.ref), json=request.model_dump(mode="json"))
        # A 422 without a reason is a malformed request, which says nothing about the order.
        if response.status_code == httpx.codes.UNPROCESSABLE_ENTITY and "reason" in response.json():
            raise VenueRejectedError(Rejection.model_validate_json(response.content).reason)
        response.raise_for_status()
        self._lookup_ids.pop(order.ref, None)

    async def has_order(self, order: VenueOrder) -> bool:
        response = await self._http.get(_path(order.ref))
        if response.status_code == httpx.codes.NOT_FOUND:
            # Anything but the Simulator's own answer, such as a proxy's 404, fails to parse.
            answer = OrderNotFound.model_validate_json(response.content)
            self._lookup_ids[order.ref] = answer.lookup_id
            return False
        response.raise_for_status()
        return True

    async def cancel(self, ref: VenueOrderRef, symbol: Symbol) -> None:
        response = await self._http.delete(_path(ref))
        if (
            response.status_code == httpx.codes.NOT_FOUND
            and response.json().get("detail") == ORDER_NOT_FOUND
        ):
            raise UnknownOrderError(ref)
        response.raise_for_status()

    async def updates(self) -> AsyncGenerator[VenueUpdate]:
        timeout = httpx.Timeout(_POLL_SECONDS + _TIMEOUT_SECONDS, connect=_CONNECT_SECONDS)
        if self._position is None and self._cursors is not None:
            self._position = self._saved = await self._cursors.load()
        handling_seconds = 0.0
        while True:
            response = await self._http.get(
                "/v1/updates", params=self._poll_parameters(), timeout=timeout
            )
            if response.status_code == httpx.codes.CONFLICT:
                raise WrongTapeError(
                    f"{response.json().get('detail')}: the gateway is at {self._position}, and "
                    "records no fills of the Simulator until their data is of the same moment; "
                    "see docs/runbooks/README.md"
                )
            response.raise_for_status()
            batch = UpdateBatch.model_validate_json(response.content)
            answered_at = time.monotonic()
            # They came after the last answer, but the poll itself may have been a wait for them. So
            # this is up to one batch's work too early, and never too early by an idle wait.
            self._waiting_since = answered_at - handling_seconds if batch.updates else None
            try:
                for update in batch.updates:
                    yield _reported(update)
                if batch.cursor is not None:
                    self._position = TapePosition(batch.cursor, batch.tape_id)
                    await self._save_position(self._position)
            finally:
                self._waiting_since = None
            handling_seconds = time.monotonic() - answered_at

    def waiting_since(self) -> float | None:
        return self._waiting_since

    def _poll_parameters(self) -> dict[str, int]:
        parameters = {"wait_seconds": _POLL_SECONDS}
        if self._position is not None:
            parameters["after"] = self._position.cursor
            if self._position.tape_id is not None:
                parameters["tape_id"] = self._position.tape_id
        return parameters

    async def _save_position(self, position: TapePosition) -> None:
        if (
            self._cursors is None
            or position == self._saved
            or time.monotonic() - self._saved_at < _SAVE_SECONDS
        ):
            return
        await self._cursors.save(position)
        self._saved, self._saved_at = position, time.monotonic()


def _path(ref: VenueOrderRef) -> str:
    return f"/v1/accounts/{ref.account_id}/orders/{ref.venue_client_order_id}"


def _reported(update: OrderUpdate) -> VenueUpdate:
    ref = VenueOrderRef(update.account_id, update.venue_client_order_id)
    if isinstance(update, FillUpdate):
        return FillReported(
            ref=ref,
            venue_fill_id=update.fill_id,
            price=update.price,
            quantity=update.quantity,
            fee=update.fee,
            fee_asset=update.fee_asset,
            filled_at=update.filled_at,
        )
    return ExpiryReported(ref) if isinstance(update, ExpireUpdate) else CancelReported(ref)
