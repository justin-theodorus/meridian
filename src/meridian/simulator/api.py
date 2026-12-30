"""The Venue interface over HTTP. It has no authentication, so only the gateway may reach it."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Path, Query, Request, status
from fastapi.responses import JSONResponse

from meridian.engine import TimeInForce
from meridian.simulator.core import (
    ConflictError,
    OrderKey,
    OrderRejectedError,
    SimulatedOrder,
    Simulator,
    SimulatorStoppedError,
    from_units,
    to_units,
)
from meridian.simulator.messages import (
    ORDER_NOT_FOUND,
    Balances,
    OrderNotFound,
    OrderView,
    Progress,
    Rejection,
    SubmitRequest,
    UpdateBatch,
)
from meridian.simulator.tape_codec import SubmitCommand
from meridian.telemetry import FASTAPI_TELEMETRY_OFF, HttpTelemetry

MAX_WAIT_SECONDS = 30
_ORDER_KINDS = {("LIMIT", "GTC"), ("LIMIT", "IOC"), ("MARKET", "IOC")}

router = APIRouter(prefix="/v1")


def create_app(simulator: Simulator) -> FastAPI:
    app = FastAPI(title="Meridian live Simulator", telemetry=FASTAPI_TELEMETRY_OFF)
    app.add_middleware(HttpTelemetry)
    app.state.simulator = simulator
    app.add_exception_handler(OrderRejectedError, _rejected)
    app.add_exception_handler(ConflictError, _conflict)
    app.add_exception_handler(SimulatorStoppedError, _stopped)
    app.include_router(router)
    app.add_api_route("/healthz", _health, include_in_schema=False)
    return app


async def _simulator(request: Request) -> Simulator:
    simulator: Simulator = request.app.state.simulator
    return simulator


async def _order_key(
    account_id: UUID,
    venue_client_order_id: Annotated[str, Path(pattern=r"^[A-Za-z0-9._-]{1,64}$")],
) -> OrderKey:
    return account_id, venue_client_order_id


CurrentSimulator = Annotated[Simulator, Depends(_simulator)]
Key = Annotated[OrderKey, Depends(_order_key)]

ORDER_PATH = "/accounts/{account_id}/orders/{venue_client_order_id}"


@router.put(
    ORDER_PATH,
    responses={
        status.HTTP_409_CONFLICT: {"description": "The ID is taken, or a lookup overtook this"},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"model": Rejection},
    },
)
async def submit_order(key: Key, body: SubmitRequest, simulator: CurrentSimulator) -> OrderView:
    """Place an order. Repeating it is safe and returns the order as it is now."""
    if (body.type, body.time_in_force) not in _ORDER_KINDS:
        raise OrderRejectedError(
            f"the Simulator does not support {body.type} {body.time_in_force} orders"
        )
    if (body.price is None) != (body.type == "MARKET"):
        raise OrderRejectedError("a limit order needs a price and a market order takes none")
    account_id, venue_client_order_id = key
    command = SubmitCommand(
        account_id=account_id,
        venue_client_order_id=venue_client_order_id,
        symbol=body.symbol,
        side=body.side,
        price=None if body.price is None else to_units(body.price, "price"),
        quantity=to_units(body.quantity, "quantity"),
        time_in_force=TimeInForce[body.time_in_force],
    )
    return _view(await simulator.submit(command, body.lookup_id))


@router.get(
    ORDER_PATH,
    response_model=OrderView,
    responses={status.HTTP_404_NOT_FOUND: {"model": OrderNotFound}},
)
async def look_up_order(key: Key, simulator: CurrentSimulator) -> OrderView | JSONResponse:
    found = await simulator.look_up(key)
    if isinstance(found, SimulatedOrder):
        return _view(found)
    return JSONResponse(OrderNotFound(lookup_id=found).model_dump(), status.HTTP_404_NOT_FOUND)


@router.delete(ORDER_PATH, status_code=status.HTTP_202_ACCEPTED, response_model=None)
async def cancel_order(key: Key, simulator: CurrentSimulator) -> JSONResponse | None:
    """Request a cancel. The updates say whether a fill beat it."""
    if await simulator.cancel(key):
        return None
    return JSONResponse({"detail": ORDER_NOT_FOUND}, status.HTTP_404_NOT_FOUND)


@router.get("/updates")
async def read_updates(
    simulator: CurrentSimulator,
    after: Annotated[int | None, Query(ge=0)] = None,
    wait_seconds: Annotated[float, Query(ge=0, le=MAX_WAIT_SECONDS)] = 0,
    tape_id: Annotated[int | None, Query()] = None,
) -> UpdateBatch:
    """The fill stream, by long polling: what became of every Account's orders, in Tape order.

    `after` is the cursor of the last batch and says that batch is dealt with, so one reader at a
    time. A reader that lost its cursor leaves it out. After a restart of the Simulator every
    update after the cursor comes again, with the fill IDs it had.

    `tape_id` is that of the batch the cursor came with. With another Tape's, or with a cursor past
    the end of the Tape, the answer is 409 and nothing is forgotten.
    """
    return await simulator.updates_after(after, wait_seconds, tape_id)


@router.get("/accounts/{account_id}/balances")
async def read_balances(account_id: UUID, simulator: CurrentSimulator) -> Balances:
    return Balances(balances=simulator.balances(account_id))


@router.get("/progress")
async def read_progress(simulator: CurrentSimulator) -> Progress:
    """How far each engine got, with its output hash, to compare a rebuilt Simulator by."""
    return simulator.progress()


def _view(order: SimulatedOrder) -> OrderView:
    return OrderView(
        symbol=order.command.symbol,
        side=order.command.side,
        price=None if order.command.price is None else from_units(order.command.price),
        quantity=from_units(order.command.quantity),
        filled_quantity=from_units(order.filled),
        state=order.state,
    )


async def _rejected(_: Request, error: Exception) -> JSONResponse:
    return JSONResponse(
        Rejection(reason=str(error)).model_dump(), status.HTTP_422_UNPROCESSABLE_CONTENT
    )


async def _conflict(_: Request, error: Exception) -> JSONResponse:
    return JSONResponse({"detail": str(error)}, status.HTTP_409_CONFLICT)


async def _stopped(_: Request, __: Exception) -> JSONResponse:
    return JSONResponse(
        {"detail": "The Simulator is stopping"}, status.HTTP_503_SERVICE_UNAVAILABLE
    )


async def _health() -> dict[str, str]:
    return {"status": "ok"}
