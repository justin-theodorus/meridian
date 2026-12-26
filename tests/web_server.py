"""Serving an ASGI app on a real socket, for tests that need HTTP between two services."""

from collections.abc import Iterator
from contextlib import contextmanager
from threading import Thread

import uvicorn
from fastapi import FastAPI
from processes import until


@contextmanager
def serving(app: FastAPI) -> Iterator[str]:
    """Run the app in a thread and give its address."""
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_config=None))
    thread = Thread(target=server.run)
    thread.start()

    def has_started() -> bool:
        assert thread.is_alive(), "the app did not start"
        return server.started

    try:
        until(has_started, "the app has started")
        port = server.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join()
