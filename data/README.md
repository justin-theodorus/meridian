# data

Local Tape segments and vendor downloads (Tardis free days) live here. Everything in this
directory except this file is gitignored, and CI fails if any other file under `data/` is tracked.
Market data is never committed.

## Tardis free days

Tardis.dev gives away the raw Binance data of the first day of every month, from April 2019 on. One
command downloads such a day for BTCUSDT and ETHUSDT and imports it, raw and normalized:

```sh
uv run python -m meridian.tardis 2024-01-01
```

- `data/tardis/binance/<day>/` keeps the download. An interrupted one resumes where it stopped, and
  the directory can be deleted once the day is imported.
- `data/tapes/tardis-binance/<day>/` is the day's own Tape. Importing a day again does nothing while
  it exists; delete it to import the day afresh.

See which times of a Tape have a complete book, and where its Gaps are, before picking a range:

```sh
uv run python -m meridian.coverage data/tapes/tardis-binance/2024-01-01
```

**This data may not be redistributed.** The [Tardis.dev terms](https://docs.tardis.dev/legal/terms-of-service)
cover the free days too: never commit, publish or share the downloads or any Tape made from them.
Everyone downloads their own copy. Charts and statistics may be published.
