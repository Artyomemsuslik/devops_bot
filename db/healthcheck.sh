#!/usr/bin/env bash
set -euo pipefail
export PGPASSWORD="$POSTGRES_PASSWORD"
psql -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc \
  "SELECT NOT pg_is_in_recovery() AND EXISTS (SELECT 1 FROM pg_replication_slots WHERE slot_name = 'bot_replica') AND to_regclass('public.users') IS NOT NULL AND to_regclass('public.info') IS NOT NULL" | grep -qx t
