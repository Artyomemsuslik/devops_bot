#!/usr/bin/env bash
set -Eeuo pipefail

: "${POSTGRES_USER:?Не задан POSTGRES_USER}"
: "${POSTGRES_DB:?Не задан POSTGRES_DB}"
: "${REPLICATION_PASSWORD:?Не задан REPLICATION_PASSWORD}"

psql -v ON_ERROR_STOP=1 \
    --username "$POSTGRES_USER" \
    --dbname "$POSTGRES_DB" \
    --set=repl_password="$REPLICATION_PASSWORD" <<'SQL'
CREATE TABLE users (
    id SERIAL PRIMARY KEY,
    name VARCHAR(100) NOT NULL,
    email VARCHAR(30) NOT NULL UNIQUE
);

CREATE TABLE info (
    id SERIAL PRIMARY KEY,
    phone VARCHAR(20) NOT NULL UNIQUE,
    home VARCHAR(100) NOT NULL
);

CREATE ROLE replicator
    WITH LOGIN REPLICATION PASSWORD :'repl_password';

SELECT pg_create_physical_replication_slot('bot_replica');

SQL

printf '\nhost replication replicator all scram-sha-256\n' \
    >> "$PGDATA/pg_hba.conf"
