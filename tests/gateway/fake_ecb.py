"""A local fake of the ECB's daily reference rates, in the XML that the ECB publishes."""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager

from fastapi import FastAPI, Response
from web_server import serving

# As published on 2026-12-24, with two currencies that Meridian does not use.
RATES = {"USD": "1.0695", "JPY": "173.21", "IDR": "19709.66", "SGD": "1.3894", "GBP": "0.83718"}
RATE_DATE = "2026-12-24"


def daily_rates(rates: Mapping[str, str] = RATES, rate_date: str = RATE_DATE) -> str:
    cubes = "\n".join(
        f"\t\t\t<Cube currency='{name}' rate='{rate}'/>" for name, rate in rates.items()
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<gesmes:Envelope xmlns:gesmes="http://www.gesmes.org/xml/2002-08-01" \
xmlns="http://www.ecb.int/vocabulary/2002-08-01/eurofxref">
\t<gesmes:subject>Reference rates</gesmes:subject>
\t<gesmes:Sender>
\t\t<gesmes:name>European Central Bank</gesmes:name>
\t</gesmes:Sender>
\t<Cube>
\t\t<Cube time='{rate_date}'>
{cubes}
\t\t</Cube>
\t</Cube>
</gesmes:Envelope>"""


class FakeEcb:
    def __init__(self, url: str) -> None:
        self.url = url
        self.body = daily_rates()
        self.status = 200
        self.requests = 0


@contextmanager
def fake_ecb_server() -> Iterator[FakeEcb]:
    app = FastAPI()

    async def answer() -> Response:
        ecb.requests += 1
        return Response(ecb.body, ecb.status, media_type="text/xml")

    app.add_api_route("/daily.xml", answer)
    with serving(app) as url:
        ecb = FakeEcb(f"{url}/daily.xml")
        yield ecb
