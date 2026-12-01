#!/usr/bin/env bash
set -Eeuo pipefail
PGDATA="${PGDATA:-/var/lib/postgresql/data}"
PRIMARY_HOST="${PRIMARY_HOST:-db}"
PRIMARY_PORT="${PRIMARY_PORT:-5432}"
export PGDATA PRIMARY_HOST PRIMARY_PORT

if [ "$(id -u)" = 0 ]; then
    install -d -o postgres -g postgres -m 700 "$PGDATA"
    install -d -o postgres -g postgres -m 755 /var/log/postgresql /var/run/postgresql
    exec gosu postgres "$0" "$@"
fi

# .pgpass is outside PGDATA so a new base backup has an empty target.
# Escape libpq password-file separators; never include the password in arguments.
repl_password=${REPLICATION_PASSWORD//\\/\\\\}
repl_password=${repl_password//:/\\:}
export PGPASSFILE=/var/lib/postgresql/.pgpass
umask 077
printf '%s:%s:replication:replicator:%s\n' "$PRIMARY_HOST" "$PRIMARY_PORT" "$repl_password" > "$PGPASSFILE"

if [ ! -s "$PGDATA/PG_VERSION" ]; then
    # Only a marked interrupted bootstrap may be replaced; never erase an unknown volume.
    if [ -f "$PGDATA/.lab-bootstrap" ]; then
        find "$PGDATA" -mindepth 1 -maxdepth 1 ! -name .lab-bootstrap -exec rm -rf -- {} +
    elif [ -n "$(find "$PGDATA" -mindepth 1 -maxdepth 1 -print -quit)" ]; then
        echo 'Refusing to overwrite a nonempty, unrecognized replica volume' >&2
        exit 1
    fi
    touch "$PGDATA/.lab-bootstrap"
    # pg_basebackup needs an empty directory: use a staging subdirectory.
    stage="$PGDATA/bootstrap"
    mkdir -p "$stage"
    echo 'Creating streaming replica from primary...'
    pg_basebackup -h "$PRIMARY_HOST" -p "$PRIMARY_PORT" -U replicator \
        -D "$stage" -Fp -Xs -P -R --checkpoint=fast --slot=bot_replica
    # Keep the marker until every file has been moved; PG_VERSION moves last.
    find "$stage" -mindepth 1 -maxdepth 1 ! -name PG_VERSION -exec mv -t "$PGDATA" -- {} +
    mv "$stage/PG_VERSION" "$PGDATA/PG_VERSION"
    rmdir "$stage"
    rm "$PGDATA/.lab-bootstrap"
fi

if [ ! -f "$PGDATA/standby.signal" ]; then
    echo 'Refusing to start as primary: standby.signal missing from replica volume' >&2
    exit 1
fi
exec "$@"
