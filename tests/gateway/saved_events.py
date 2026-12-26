"""Reads the outbox as the owner of the gateway database, whom row-level security does not hide."""

import json
from typing import Any

import psycopg

from .conftest import GatewayDatabaseUrls


def query(url: str, sql: str, *parameters: object) -> list[tuple[Any, ...]]:
    with psycopg.connect(url) as connection:
        return connection.execute(sql.encode(), parameters).fetchall()


def outbox(database: GatewayDatabaseUrls, topic: str) -> list[dict[str, Any]]:
    rows = query(
        database.owner, "SELECT payload FROM outbox WHERE topic = %s ORDER BY position", topic
    )
    return [json.loads(payload) for (payload,) in rows]
