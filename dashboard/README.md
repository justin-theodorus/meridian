# Dashboard

The signed-in web page of Meridian: Vite, React, Tailwind, shadcn/ui and Lucide icons. The gateway serves its build at `/` (ADR 0019).

## Commands

Run `npm ci` once, then, in this directory:

- `npm run dev`: the page at `http://localhost:5173`, with `/v1` forwarded to the gateway at `MERIDIAN_GATEWAY_URL` (default `http://127.0.0.1:8000`). In Safari, the gateway needs `GATEWAY_COOKIE_SECURE=false`.
- `npm run check`: everything CI checks here: lint, format, types, tests and build.
- `npm run format`: fix the format.
- `npm run smoke`: the browser tests in `smoke/` against a running stack on the smoke test's fake market. They need `DASHBOARD_URL`, `DASHBOARD_USERNAME` and `DASHBOARD_PASSWORD`, and `npx playwright install chromium` once. `deploy/smoke-test.sh` starts such a stack and runs them.

## Where things go

- `src/screens/<name>/`: one screen. Its `index.ts` exports a `screen` (see `src/app/screens.ts`), which gives it a path and a link in the header. Adding a screen changes no other file. `useAccount()` gives the Account it is for, and it is mounted anew for another Account.
- `src/app/AccountControls.tsx`: what the header shows about the current Account, on every screen. The Kill switch is in `KillSwitchControl.tsx`.
- `src/api/<resource>.ts`: the calls for one resource, through `request` in `client.ts`, with a schema for every answer. Amounts are decimal strings: show them with `src/lib/format.ts` and never turn them into numbers, except to place a point in a chart.
- `src/components/`: what several screens share. `ui/` holds the shadcn/ui components as generated; add one with `npx shadcn@latest add <name>`.
- `src/test/`: a fake gateway for tests of the whole page. Add answers for other paths to `FakeGateway.answers`.
- `smoke/<name>.spec.ts`: one browser test per screen, and one for the Kill switch.
