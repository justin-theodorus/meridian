-- The Ledger's login role, created before the first migration, which grants to it.
-- It owns no table and does not bypass row-level security (ADR 0010).
\getenv app_password LEDGER_APP_PASSWORD

CREATE ROLE ledger_app LOGIN PASSWORD :'app_password';
