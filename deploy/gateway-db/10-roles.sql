-- Login roles for the gateway database, created before the first migration, which grants to them.
-- None owns a table or bypasses row-level security (ADR 0010).
\getenv app_password GATEWAY_APP_PASSWORD
\getenv operator_password GATEWAY_OPERATOR_PASSWORD
\getenv relay_password GATEWAY_RELAY_PASSWORD

CREATE ROLE gateway_app LOGIN PASSWORD :'app_password';
CREATE ROLE gateway_operator LOGIN PASSWORD :'operator_password';
CREATE ROLE gateway_relay LOGIN PASSWORD :'relay_password';
