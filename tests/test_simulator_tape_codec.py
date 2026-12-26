"""The Tape layout of order commands. The service tests read it back through the C++ decoder."""

from dataclasses import replace
from uuid import UUID

import pytest

from meridian.engine import QueueModel, TimeInForce
from meridian.marketdata import Side
from meridian.simulator.tape_codec import (
    CancelCommand,
    OrderCommand,
    OrderRecordType,
    SubmitCommand,
    decode_order_command,
    encode_order_command,
    encode_queue_model,
)

SUBMIT = SubmitCommand(UUID(int=7), "order-1", "BTCUSDT", Side.SELL, 10_050_000_000, 2**63 - 1)
IOC = replace(SUBMIT, time_in_force=TimeInForce.IOC)
MARKET = replace(IOC, price=None)
CANCEL = CancelCommand("ETHUSDT", 2**64 - 1)


@pytest.mark.parametrize("command", [SUBMIT, IOC, MARKET, CANCEL])
def test_commands_survive_the_tape(command: OrderCommand) -> None:
    assert decode_order_command(*encode_order_command(command)) == command


def test_recorded_tapes_stay_readable() -> None:
    record_type, payload = encode_order_command(SUBMIT)

    assert record_type == 256
    assert payload.hex() == (
        "00000000000000000000000000000007"
        "076f726465722d31"
        "0742544355534454"
        "020101"
        "80d4065702000000"
        "ffffffffffffff7f"
    )
    assert encode_order_command(IOC) == (256, payload[:-17] + b"\x02" + payload[-16:])
    assert encode_order_command(MARKET) == (
        256,
        payload[:-18] + b"\x02\x02" + b"\0" * 8 + payload[-8:],
    )
    assert encode_order_command(CANCEL)[0] == 257
    assert encode_order_command(CANCEL)[1].hex() == "0745544855534454" + "ff" * 8
    assert encode_queue_model(QueueModel.PROPORTIONAL) == (258, b"\x01")
    assert encode_queue_model(QueueModel.PESSIMISTIC) == (258, b"\x02")


@pytest.mark.parametrize("command", [SUBMIT, CANCEL])
def test_malformed_payloads_are_refused(command: OrderCommand) -> None:
    record_type, payload = encode_order_command(command)

    for malformed in (b"", payload[:-1], payload + b"\0"):
        with pytest.raises(ValueError, match="malformed payload"):
            decode_order_command(record_type, malformed)
    with pytest.raises(ValueError, match="18"):
        decode_order_command(18, payload)


@pytest.mark.parametrize("position", [-19, -18, -17])
def test_unknown_codes_are_refused(position: int) -> None:
    _, payload = encode_order_command(SUBMIT)
    changed = bytearray(payload)
    changed[position] = 9

    with pytest.raises(ValueError, match="malformed payload"):
        decode_order_command(OrderRecordType.SUBMIT, bytes(changed))
