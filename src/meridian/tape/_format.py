"""On-disk layout of a Tape record, shared by the writer and the reader.

Every record is a little-endian header followed by the payload:

    length     u32   payload length in bytes
    crc32      u32   CRC32 of every other byte of the record (length, the fields below, payload)
    offset     u64   Tape offset, one more than the previous record's
    timestamp  i64   event time in nanoseconds since the Unix epoch
    type       u16   record type, so market events and order commands share one format
    payload    length bytes
"""

import struct
import zlib
from dataclasses import dataclass

_HEADER = struct.Struct("<IIQqH")
HEADER_SIZE = _HEADER.size
_CRC_FIELD = slice(4, 8)

_MAX_U16 = 2**16 - 1
_MAX_U32 = 2**32 - 1
_MAX_U64 = 2**64 - 1
_MIN_I64 = -(2**63)
_MAX_I64 = 2**63 - 1


class TapeCorruptError(Exception):
    """The Tape breaks its structure somewhere a torn tail cannot explain."""


@dataclass(frozen=True, slots=True)
class TapeRecord:
    offset: int
    timestamp_ns: int
    record_type: int
    payload: bytes


def encode(record: TapeRecord) -> bytes:
    _validate(record)
    header = bytearray(
        _HEADER.pack(len(record.payload), 0, record.offset, record.timestamp_ns, record.record_type)
    )
    struct.pack_into("<I", header, _CRC_FIELD.start, _crc(header, record.payload))
    return bytes(header) + record.payload


def payload_length(header: bytes) -> int:
    length: int = _HEADER.unpack(header)[0]
    return length


def decode_record(header: bytes, payload: bytes) -> TapeRecord | None:
    """Return the record, or None when its CRC does not match."""
    _, stored_crc, offset, timestamp_ns, record_type = _HEADER.unpack(header)
    if _crc(header, payload) != stored_crc:
        return None
    return TapeRecord(offset, timestamp_ns, record_type, payload)


def _crc(header: bytes | bytearray, payload: bytes) -> int:
    crc = zlib.crc32(header[: _CRC_FIELD.start])
    crc = zlib.crc32(header[_CRC_FIELD.stop :], crc)
    return zlib.crc32(payload, crc)


def _validate(record: TapeRecord) -> None:
    if not 0 <= record.offset <= _MAX_U64:
        raise ValueError(f"Tape offset {record.offset} does not fit in u64")
    if not _MIN_I64 <= record.timestamp_ns <= _MAX_I64:
        raise ValueError(f"timestamp_ns {record.timestamp_ns} does not fit in i64")
    if not 0 <= record.record_type <= _MAX_U16:
        raise ValueError(f"record_type {record.record_type} does not fit in u16")
    if len(record.payload) > _MAX_U32:
        raise ValueError(f"payload of {len(record.payload)} bytes does not fit in u32")
