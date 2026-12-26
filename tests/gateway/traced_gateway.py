"""The gateway as a process of its own, as deployed but on the fake Binance testnet.

Usage: traced_gateway.py <port> <testnet URL> <testnet WebSocket URL>
"""

import sys

import uvicorn

from meridian.gateway import create_app
from meridian.gateway.binance_testnet import BinanceTestnet

if __name__ == "__main__":
    port, url, websocket_url = sys.argv[1:]
    app = create_app(binance_testnet=BinanceTestnet(url, websocket_url))
    uvicorn.run(app, host="127.0.0.1", port=int(port), access_log=False)
