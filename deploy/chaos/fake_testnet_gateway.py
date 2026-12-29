"""The gateway with a fake of the Binance testnet, for the stack of chaos-test.sh only.

The product has no setting for the testnet's address, so that none can point it at mainnet.
"""

import os

from fastapi import FastAPI

from meridian.gateway import create_app as create_gateway
from meridian.gateway.binance_testnet import BinanceTestnet


def create_app() -> FastAPI:
    testnet = BinanceTestnet(os.environ["FAKE_TESTNET_URL"], os.environ["FAKE_TESTNET_STREAM_URL"])
    return create_gateway(binance_testnet=testnet)
